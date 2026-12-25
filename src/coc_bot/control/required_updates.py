"""Handle managed Clash interruptions that invalidate the current runner."""
import math
import os
import threading
import time

from loguru import logger

from coc_bot.accounts.store import backup, read, write
from coc_bot.adb.capture_coordinator import native_observer
from coc_bot.adb.client import AdbStopped
from coc_bot.control.connection_recovery import ConnectionRecovery

RETRY_SECONDS = 3600


class RequiredUpdates:
    """Keep controller ownership, but retire the old runner before installation."""

    def __init__(self, service):
        self.service = service
        self.store = service.accounts.store
        self.connection = ConnectionRecovery()
        self.path = self.store.root / 'data/runtime/required-update.json'
        try:
            self.notice = read(self.path, {})
            if self.notice and (self.notice.get('stage') not in ('installing', 'blocked', 'updated')
                                or not isinstance(self.notice.get('message'), str)
                                or any(type(self.notice.get(key)) not in (int, float)
                                       or not 0 <= self.notice[key] < math.inf for key in ('at', 'attempted'))):
                raise ValueError('Invalid update history')
        except ValueError:
            # Keep the dashboard usable. An unreadable attempt ledger is
            # never permission to retry a possibly completed installation.
            self.notice = dict(stage='blocked', at=time.time(), attempted=time.time(),
                               message='Check the saved Clash update history. It could not be read.')
            logger.error(self.notice['message'])
        if self.notice.get('stage') == 'installing':
            self.report('blocked', 'Clash update interrupted. Check the installed version before resuming.')

    def report(self, stage, message, *, reserve=False):
        now = time.time()
        self.notice = dict(stage=stage, message=message, at=now,
                           attempted=now if reserve else self.notice.get('attempted', 0))
        write(self.path, self.notice)
        if stage == 'blocked':
            logger.error(message)
        elif stage == 'installing':
            logger.warning(message)
        else:
            logger.info(message)

    def check(self):
        state = self.service.controller.snapshot()
        if state.stop_requested or state.closing:
            raise AdbStopped('Clash recovery canceled by Stop')
        if (not state.active or self.service.operation != 'bot' or self.service.manual_owner
                or self.service.settings_update or self.service.controller.options.dry_run
                or any(p.controller.snapshot().active or p.manual_owner or p.settings_update
                       for p in self.service.peers)):
            raise RuntimeError('Clash recovery requires exclusive bot control')

    def run(self, bot):
        """Retire this runner before reconnecting or installing an update."""
        from coc_bot.vision.connection_dialog import connection_retry_button
        from coc_bot.vision.notices import required_update_visible
        from coc_bot.vision.popups import foreground, fresh_pair

        device = None
        disconnected = None
        owner = threading.get_ident()

        def observe(capture, frame):
            nonlocal device, disconnected
            if threading.get_ident() != owner or device is not None:
                return frame
            if not required_update_visible(frame):
                if connection_retry_button(frame) is None:
                    return frame
                view = foreground(frame)
                if view.kind != 'connection':
                    return frame
                self.check()
                registry = self.store.load()
                # Active battles, placements and unconfirmed payments keep
                # their own recovery. Never retire their runner for a retry.
                if not self.accounts_idle(registry):
                    return frame
                fresh = capture.screenshot()
                if foreground(fresh) != view:
                    return fresh
                if not fresh_pair(capture, frame, fresh):
                    raise RuntimeError('Cannot verify the connection prompt on independent screenshots')
                self.verify_accounts(registry)
                disconnected = registry
                device = capture.client.device
                bot.request_stop()
                raise AdbStopped('Clash lost its connection')
            self.check()
            fresh = capture.screenshot()
            if not required_update_visible(fresh):
                return fresh
            if not fresh_pair(capture, frame, fresh):
                message = 'Cannot verify the Clash update on independent screenshots'
                self.report('blocked', message)
                raise RuntimeError(message)
            device = capture.client.device
            bot.request_stop()
            raise AdbStopped('Clash requires an update')

        token = native_observer.set(observe)
        try:
            # The controller may still have the profile context from Start
            # while the fleet has moved on to another saved account.
            with self.store.scope():
                bot.run()
        except AdbStopped:
            if device is None:
                raise
        finally:
            native_observer.reset(token)
        if device is None:
            return False
        if disconnected is not None:
            return self.connection.run(self, device, disconnected)

        # The old runner has exited its lease and saved any interrupted work.
        # There is no background thread that can restart after a user's Stop.
        platform = self.service.platform
        try:
            with self.service.lock:
                self.check()
                runtime = platform.snapshot()
                if not runtime['ready'] or runtime['busy']:
                    raise RuntimeError('Android is busy')
                if os.getenv('COC_AUTO_UPDATE_REQUIRED', '0') != '1':
                    raise RuntimeError('Automatic required updates are disabled. Use Tools → System → Update Clash.')
                if time.time() - self.notice.get('attempted', 0) < RETRY_SECONDS:
                    raise RuntimeError('An update was already attempted in the last hour. Check the installed version.')
                platform.recovering = True
            try:
                self.report('installing', 'Clash requires an update. Checking the game and saved accounts.')
                platform.update('updating_game', 'Checking the required Clash update')
                result = self.install(device)
                self.check()
                platform.game_update = result
                platform.update('ready', 'Clash updated. Rechecking account identity.', ready=True)
                self.report('updated', result)
                return True
            finally:
                platform.recovering = False
        except Exception as exc:
            message = f'Clash requires an update. {exc}'
            self.report('blocked', message)
            if platform.snapshot()['stage'] == 'updating_game':
                platform.update('error', message, error=message)
            raise

    def accounts_idle(self, registry):
        from coc_bot.accounts.startup import idle_for_restart
        from coc_bot.config import load_config
        self.check()
        if self.store.load() != registry:
            raise RuntimeError('The account selection changed')
        for account in registry['accounts'] or [None]:
            with self.store.scope(account['id'] if account else None):
                if not idle_for_restart(load_config()):
                    return False
        with self.store.scope():
            self.store.require_ready(allow_switch_recovery=True)
        return True

    def verify_accounts(self, registry):
        if not self.accounts_idle(registry):
            raise RuntimeError('An unfinished action needs review before Clash recovery')

    def install(self, device):
        from coc_bot.adb.app import AppController
        from coc_bot.adb.capture import ScreenCapture
        from coc_bot.adb.client import AdbClient
        from coc_bot.config import load_config
        from coc_bot.control.game_updates import PACKAGE, update_game
        from coc_bot.runtime.device_lease import DeviceLease
        from coc_bot.vision.notices import required_update_visible
        from coc_bot.vision.popups import fresh_pair

        registry = self.store.load()
        with self.store.scope():
            config = load_config()
        if config.adb_device != device or config.coc_package != PACKAGE:
            raise RuntimeError('The managed Clash installation changed')
        with DeviceLease(device):
            client = AdbClient(device)
            client.stop_check = lambda: self.service.controller.snapshot().stop_requested
            capture = ScreenCapture(client)
            app = AppController(client, config, capture)
            app.stop_check = client.stop_check

            def confirm():
                self.verify_accounts(registry)
                resumed = client.run_shell(
                    'dumpsys activity activities | grep "topResumedActivity="', timeout=10, check=False).stdout
                if not app.is_running() or len(resumed.splitlines()) != 1 or f' {PACKAGE}/' not in resumed:
                    raise RuntimeError('Clash is no longer the foreground game')
                first = capture.screenshot()
                second = capture.screenshot()
                if not (fresh_pair(capture, first, second) and required_update_visible(first)
                        and required_update_visible(second)):
                    raise RuntimeError('The required update prompt changed')
                self.check()

            def before_install():
                for account in registry['accounts'] or [None]:
                    self.check()
                    backup(self.store.profile(account))
                confirm()

            confirm()
            self.report('installing', 'Clash requires an update. Checking for a signed replacement.', reserve=True)

            def progress(text):
                self.service.platform.update('updating_game', text)

            result = update_game(client, self.store.root / 'data', progress, self.check,
                                 before_install=before_install)
            self.verify_accounts(registry)
            progress('Reopening Clash and checking the connection')
            app.launch()
            for _ in range(30):
                self.check()
                if app.is_running():
                    client.health_check()
                    return result
                time.sleep(1)
            raise RuntimeError('Clash did not reopen after the update')
