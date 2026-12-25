"""Wait out a verified Clash outage without reusing a runner's input plans."""
import time

from loguru import logger

from coc_bot.stop import interrupted_sleep
from coc_bot.vision.popups import foreground, fresh_pair


class ConnectionRecovery:
    """One retry budget per managed service, even across loading transitions."""

    def __init__(self):
        self.waiting = False
        self.last_attempt = float('-inf')
        self.delay = 0

    def run(self, owner, device, registry):
        from coc_bot.adb.capture import ScreenCapture
        from coc_bot.adb.client import AdbClient
        from coc_bot.adb.input import InputController
        from coc_bot.config import load_config
        from coc_bot.control.game_updates import PACKAGE
        from coc_bot.runtime.device_lease import DeviceLease

        service = owner.service

        def stopped():
            state = service.controller.snapshot()
            return state.stop_requested or state.closing or service.settings_update is not None

        def guard():
            owner.verify_accounts(registry)
            runtime = service.platform.snapshot()
            if not runtime['ready'] or runtime['busy']:
                raise RuntimeError('Android is busy during connection recovery')

        guard()
        with owner.store.scope():
            config = load_config()
        if config.adb_device != device or config.coc_package != PACKAGE:
            raise RuntimeError('The managed Clash installation changed')
        with DeviceLease(device):
            client = AdbClient(device)
            client.stop_check = stopped
            capture = ScreenCapture(client)
            inputs = InputController(client)
            capture.bind_input(inputs)
            self.waiting = True
            try:
                logger.warning('Clash connection lost. Waiting to reconnect before checking the village.')
                while not stopped():
                    # Do not poll Android or spend the switch timeout while offline.
                    remaining = self.last_attempt + self.delay - time.monotonic()
                    if remaining > 0 and interrupted_sleep(remaining, stopped):
                        return False
                    guard()
                    # No route means a retry cannot help. An Android build
                    # without this diagnostic can still use the game prompt.
                    network = client.run_shell(
                        'dumpsys connectivity | grep "Active default network:"',
                        timeout=10, check=False).stdout
                    if network.strip().lower() in ('active default network: none',
                                                    'active default network: null',
                                                    'active default network: -1'):
                        if interrupted_sleep(20, stopped):
                            return False
                        continue
                    first = capture.screenshot()
                    view = foreground(first)
                    if view.kind != 'connection':
                        # Hand ALL other screens, including a mandatory update,
                        # to normal startup. Only a new identity check can resume work.
                        logger.info('Connection prompt cleared. Rechecking the loaded account.')
                        return True
                    resumed = client.run_shell(
                        'dumpsys activity activities | grep "topResumedActivity="', timeout=10, check=False).stdout
                    if len(resumed.splitlines()) != 1 or f' {PACKAGE}/' not in resumed:
                        raise RuntimeError('Clash is no longer the foreground game')
                    guard()
                    second = capture.screenshot()
                    if not fresh_pair(capture, first, second):
                        raise RuntimeError('Cannot verify the connection prompt on independent screenshots')
                    if foreground(second) != view:
                        return True
                    guard()
                    if stopped():
                        return False
                    now = time.monotonic()
                    self.delay = 20 if now - self.last_attempt >= 180 else min(60, self.delay * 2)
                    self.last_attempt = now
                    logger.info('Retrying Clash connection. Next retry in at least {}s.', self.delay)
                    inputs.tap(*view.point, jitter=0)
                    if interrupted_sleep(2, stopped):
                        return False
                    # Avoid waiting a full backoff once the game responds.
                    if foreground(capture.screenshot()).kind != 'connection':
                        guard()
                        return True
                return False
            finally:
                self.waiting = False
