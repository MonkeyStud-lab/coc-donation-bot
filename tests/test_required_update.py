"""Exercise the native capture path without a device or a network source."""
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import cv2
import numpy as np

from coc_bot.accounts.navigation import AccountNavigator, PopupBlocked
from coc_bot.accounts.store import AccountStore, write
from coc_bot.adb.capture import ScreenCapture
from coc_bot.adb.capture_coordinator import native_observer
from coc_bot.control.lifecycle import RunOptions
from coc_bot.control.platform import Platform
from coc_bot.control.required_updates import RequiredUpdates
from coc_bot.control.service import ControlService
from coc_bot.progression.home import recover_home_overlay
from coc_bot.vision.notices import _reference, optional_update_visible, required_update_visible
from coc_bot.vision.popups import foreground
from coc_bot.vision.screens import ScreenClassifier, ScreenType


def gate():
    # Only the title, explanatory text, single Update action and boot label
    # are retained from the incident. The surrounding artwork is arbitrary.
    frame = np.full((1048, 1853, 3), 90, np.uint8)
    frame[414:570, 546:1306] = _reference('required_update')
    frame[878:906, 842:1011] = _reference('required_update_loading')
    return frame


def camera(*frames):
    client = SimpleNamespace(device='test-android', stop_check=None)
    capture = ScreenCapture(client)
    capture._capture_png_exec_out = MagicMock(side_effect=frames)
    return capture


class UpdateVisionTests(unittest.TestCase):
    def test_loading_screen_with_required_update_blocks_every_fallback(self):
        nav = MagicMock()
        nav.classifier = ScreenClassifier(SimpleNamespace(template_threshold=.8))
        for size in ((1853, 1048), (1920, 1080), (1280, 720)):
            image = cv2.resize(gate(), size, interpolation=cv2.INTER_AREA)
            with self.subTest(size=size):
                view = foreground(image, nav.classifier)
                self.assertEqual(view.kind, 'required_update')
                self.assertIsNone(view.point)
                self.assertTrue(view.blocked)
                self.assertFalse(optional_update_visible(image))
                self.assertEqual(nav.classifier.classify(image), ScreenType.POPUP)
                self.assertFalse(recover_home_overlay(nav, image, view=view))
                with self.assertRaisesRegex(PopupBlocked, 'requires an update'):
                    AccountNavigator(nav).recover_home_popup(image, view)
        self.assertEqual(nav.input.mock_calls, [])
        self.assertEqual(nav.app.mock_calls, [])
        nav._dismiss_popup.assert_not_called()

    def test_loading_alone_missing_words_competing_buttons_and_other_prompts(self):
        for bounds in ((414, 570, 546, 1306), (414, 456, 546, 775),
                       (459, 492, 546, 987), (533, 566, 546, 620),
                       (878, 906, 842, 1011), (540, 556, 1120, 1180)):
            image = gate()
            t, b, l, r = bounds
            image[t:b, l:r] = (255 if l == 1120 else 27)
            self.assertFalse(required_update_visible(image), bounds)
        frame = gate()
        frame[284:760, 508:1346] = cv2.resize(_reference('optional_update'), (838, 476))
        self.assertFalse(required_update_visible(frame))
        for bad in (None, 'mock', np.zeros((50, 50)), np.zeros((540, 960, 4)), gate().astype(float)):
            self.assertFalse(required_update_visible(bad))

    def test_stable_loading_after_the_only_relaunch_stops_the_retry_loop(self):
        session = MagicMock()
        nav = AccountNavigator(session)
        nav.switch_profiles = (object(), ())
        session.navigator.classifier.looks_like_live_replay.return_value = False
        session.navigator.classifier._template_visible.return_value = True
        image = np.zeros_like(gate())
        nav._loading_relaunched = True
        with patch('coc_bot.accounts.navigation.time.monotonic', side_effect=[0, 181]):
            self.assertTrue(nav.waiting_for_switch(image))
            with self.assertRaisesRegex(PopupBlocked, 'loading screen'):
                nav.waiting_for_switch(image)
        session.app.launch.assert_not_called()


class RequiredUpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = AccountStore(self.root)
        self.accounts = [dict(id=str(i)*32, nickname=f'Account {i}', tag='#PPPP'+str(i),
                              roles=['donating'], original=i == 2) for i in (2, 8)]
        self.previous, self.target = (a['id'] for a in self.accounts)
        self.registry = dict(version=1, accounts=self.accounts, active=self.previous,
                             pending=dict(kind='switch', previous=self.previous, target=self.target))
        write(self.store.path, self.registry)
        self.service = ControlService()
        self.service.accounts = SimpleNamespace(store=self.store)
        self.service.operation = 'bot'
        self.service.platform = Platform()
        self.service.platform.update('ready', 'Ready', ready=True)
        self.updates = self.service.required_updates = RequiredUpdates(self.service)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, COC_AUTO_UPDATE_REQUIRED='1'))
        self.config = SimpleNamespace(adb_device='test-android', coc_package='com.supercell.clashofclans',
                                      data_dir=self.root/'data')
        self.stack.enter_context(patch('coc_bot.config.load_config', return_value=self.config))
        self.controller = self.service.controller

    def drive(self, *frames):
        first = MagicMock()
        source = camera(*frames)
        first.run.side_effect = source.screenshot
        resumed = MagicMock()
        factory = MagicMock(side_effect=[first, resumed])
        self.assertTrue(self.controller.start(RunOptions(), factory=factory, updates=self.updates))
        self.assertTrue(self.controller.wait(8))
        self.assertIsNone(native_observer.get())
        return first, resumed

    def test_update_recreates_runner_only_after_the_first_worker_exits(self):
        with patch.object(self.updates, 'install', return_value='Updated Clash') as update:
            first, resumed = self.drive(gate(), gate())
        first.request_stop.assert_called_once()
        resumed.run.assert_called_once()
        update.assert_called_once_with('test-android')
        self.assertEqual(self.store.load(), self.registry)
        self.assertEqual(RequiredUpdates(self.service).notice['stage'], 'updated')
        self.assertEqual(self.controller.snapshot().generation, 1)
        self.assertFalse(self.service.platform.snapshot()['busy'])

    def test_one_frame_or_changed_prompt_cannot_update(self):
        with patch.object(self.updates, 'install') as update:
            first, second = self.drive(gate(), np.zeros_like(gate()))
        first.request_stop.assert_not_called()
        second.run.assert_not_called()
        update.assert_not_called()
        self.assertFalse(self.updates.notice)

    def test_duplicate_capture_has_no_authority(self):
        image = gate()
        with patch.object(self.updates, 'install') as update:
            _, second = self.drive(image, image)
        self.assertIn('independent screenshots', self.controller.snapshot().error)
        self.assertEqual(self.updates.notice['stage'], 'blocked')
        second.run.assert_not_called()
        update.assert_not_called()

    def test_disabled_automatic_update_gives_a_persistent_alert_only(self):
        with patch.dict(os.environ, COC_AUTO_UPDATE_REQUIRED='0'), patch.object(self.updates, 'install') as update:
            _, second = self.drive(gate(), gate())
        update.assert_not_called()
        second.run.assert_not_called()
        alert = RequiredUpdates(self.service).notice
        self.assertEqual(alert['stage'], 'blocked')
        self.assertIn('Update Clash', alert['message'])
        self.assertEqual(self.store.load(), self.registry)

    def test_repeat_after_restart_does_not_reinstall(self):
        self.updates.report('installing', 'Updating', reserve=True)
        self.updates = RequiredUpdates(self.service)
        self.assertEqual(self.updates.notice['stage'], 'blocked')
        with patch.object(self.updates, 'install') as update:
            _, second = self.drive(gate(), gate())
        update.assert_not_called()
        second.run.assert_not_called()
        self.assertIn('last hour', self.updates.notice['message'])

    def test_failed_verification_leaves_switch_pending_and_worker_failed(self):
        with patch.object(self.updates, 'install', side_effect=ValueError('Signer mismatch')):
            _, second = self.drive(gate(), gate())
        self.assertEqual(self.controller.snapshot().state, 'failed')
        self.assertFalse(self.service.platform.snapshot()['busy'])
        self.assertIn('Signer mismatch', self.updates.notice['message'])
        self.assertEqual(self.store.load(), self.registry)
        second.run.assert_not_called()

    def test_manual_stop_cannot_resume_a_worker_after_install(self):
        def stop(_):
            self.service.stop()
            return 'Updated'
        with patch.object(self.updates, 'install', side_effect=stop):
            _, second = self.drive(gate(), gate())
        self.assertEqual(self.controller.snapshot().state, 'stopped')
        second.run.assert_not_called()
        self.assertFalse(self.service.platform.snapshot()['busy'])

    def mock_device(self, *images):
        self.lease = self.stack.enter_context(patch('coc_bot.runtime.device_lease.DeviceLease', return_value=nullcontext()))
        self.client = self.stack.enter_context(patch('coc_bot.adb.client.AdbClient')).return_value
        self.client.run_shell.return_value.stdout = 'topResumedActivity=ActivityRecord{abc u0 com.supercell.clashofclans/com.supercell.titan.GameApp}'
        self.stack.enter_context(patch('coc_bot.adb.capture.ScreenCapture', return_value=camera(*images)))
        self.app = self.stack.enter_context(patch('coc_bot.adb.app.AppController')).return_value
        self.app.is_running.return_value = True
        self.backups = self.stack.enter_context(patch('coc_bot.control.required_updates.backup'))
        self.install = self.stack.enter_context(patch('coc_bot.control.game_updates.update_game'))
        self.stack.enter_context(patch('coc_bot.accounts.startup.idle_for_restart', return_value=True))

    def offline(self):
        return cv2.imread(str(Path(__file__).parent/'fixtures/accounts/connection-compact.png'))

    def outage(self, *images):
        self.mock_device(*images)
        self.tap = self.stack.enter_context(patch('coc_bot.adb.input.InputController.tap'))
        self.clock = self.stack.enter_context(patch('coc_bot.control.connection_recovery.time'))
        self.clock.monotonic.return_value = 0
        def wait(seconds, stopped):
            self.assertTrue(self.updates.connection.waiting)
            self.clock.monotonic.return_value += seconds
            return stopped()
        self.sleep = self.stack.enter_context(patch(
            'coc_bot.control.connection_recovery.interrupted_sleep', side_effect=wait))

    def test_extended_outage_resumes_saved_switch_with_a_new_runner(self):
        from coc_bot.accounts.rotation import AccountFleet
        fleet = AccountFleet(self.store, RunOptions())
        fleet.rotation = MagicMock()
        fleet.rotation.load.return_value = dict(enabled=True, primary_id=self.previous)
        session = MagicMock(config=self.config)
        session.capture = camera(self.offline(), self.offline())
        clear = np.zeros_like(self.offline())
        self.outage(*(self.offline() for _ in range(20)), clear)
        times = []
        def retry(x, y, jitter):
            self.assertTrue(fleet.cancel.is_set())
            fleet.rotation.pause.assert_called_once()
            self.assertEqual(self.store.load(), self.registry)
            self.assertEqual((x, y, jitter), (591, 548, 0))
            times.append(self.clock.monotonic())
        self.tap.side_effect = retry
        resumed = MagicMock()
        with patch('coc_bot.control.diagnostics.DebugSession', return_value=session):
            self.assertTrue(self.controller.start(factory=MagicMock(side_effect=[fleet, resumed]),
                                                  updates=self.updates))
            self.assertTrue(self.controller.wait(12))
        self.assertIsNone(self.controller.snapshot().error)
        self.assertEqual(times, [0, 20, 60, 120, 180, 240, 300])
        self.assertEqual(self.lease.call_count, 2)
        self.assertFalse(self.updates.connection.waiting)
        self.assertFalse(self.updates.notice)
        self.install.assert_not_called()
        session.nav_input.tap.assert_not_called()
        session.app.force_stop.assert_not_called()
        resumed.run.assert_called_once()
        self.assertEqual(self.controller.snapshot().generation, 1)
        self.assertEqual(self.store.load(), self.registry)

    def test_stop_during_outage_cancels_backoff_without_restarting(self):
        self.outage(self.offline(), self.offline(), self.offline())
        def stop(seconds, stopped):
            if seconds > 2:
                self.controller.stop()
            return stopped()
        self.sleep.side_effect = stop
        _, resumed = self.drive(self.offline(), self.offline())
        self.tap.assert_called_once_with(591, 548, jitter=0)
        resumed.run.assert_not_called()
        self.assertFalse(self.updates.connection.waiting)
        self.assertIsNone(self.controller.snapshot().error)

    def test_no_android_route_waits_without_repeated_inputs(self):
        self.outage(self.offline(), self.offline(), np.zeros_like(self.offline()))
        absent = SimpleNamespace(stdout='  Active default network: none\n')
        connected = SimpleNamespace(stdout='Active default network: 100')
        app = self.client.run_shell.return_value
        self.client.run_shell.side_effect = [absent, absent, connected, app]
        self.tap.side_effect = lambda *a, **kw: self.assertEqual(self.clock.monotonic(), 40)
        _, resumed = self.drive(self.offline(), self.offline())
        self.assertIsNone(self.controller.snapshot().error)
        self.tap.assert_called_once_with(591, 548, jitter=0)
        resumed.run.assert_called_once()

    def test_connection_cooldown_survives_a_brief_loading_transition(self):
        clear = np.zeros_like(self.offline())
        self.outage(self.offline(), self.offline(), clear, self.offline(), self.offline(), clear.copy())
        times = []
        self.tap.side_effect = lambda *a, **kw: times.append(self.clock.monotonic())
        runners = [MagicMock() for _ in range(3)]
        for bot in runners[:2]:
            bot.run.side_effect = camera(self.offline(), self.offline()).screenshot
        self.assertTrue(self.controller.start(factory=MagicMock(side_effect=runners), updates=self.updates))
        self.assertTrue(self.controller.wait(8))
        self.assertIsNone(self.controller.snapshot().error)
        self.assertEqual(times, [0, 20])
        runners[2].run.assert_called_once()

    def test_changed_connection_prompt_cannot_tap_an_update(self):
        self.outage(self.offline(), gate())
        _, resumed = self.drive(self.offline(), self.offline())
        self.tap.assert_not_called()
        self.install.assert_not_called()
        resumed.run.assert_called_once()

    def test_connection_recovery_does_not_interrupt_unsettled_actions(self):
        self.outage()
        with patch('coc_bot.accounts.startup.idle_for_restart', side_effect=[True, False]):
            first, resumed = self.drive(self.offline(), self.offline())
        first.request_stop.assert_not_called()
        self.lease.assert_not_called()
        self.tap.assert_not_called()
        resumed.run.assert_not_called()

    def test_stale_frame_during_reconnect_has_no_authority(self):
        image = self.offline()
        self.outage(image, image)
        _, resumed = self.drive(self.offline(), self.offline())
        self.assertIn('independent screenshots', self.controller.snapshot().error)
        self.tap.assert_not_called()
        resumed.run.assert_not_called()

    def test_wrong_foreground_app_cannot_receive_retry(self):
        self.outage(self.offline(), self.offline())
        self.client.run_shell.return_value.stdout = 'topResumedActivity=other/game'
        _, resumed = self.drive(self.offline(), self.offline())
        self.assertIn('foreground game', self.controller.snapshot().error)
        self.tap.assert_not_called()
        resumed.run.assert_not_called()

    def test_changed_switch_during_outage_blocks_the_next_retry(self):
        self.outage(self.offline(), self.offline(), self.offline())
        def change(*_):
            write(self.store.path, dict(self.registry, active=self.target, pending=None))
            return False
        self.sleep.side_effect = change
        _, resumed = self.drive(self.offline(), self.offline())
        self.assertIn('selection changed', self.controller.snapshot().error)
        self.tap.assert_called_once()
        resumed.run.assert_not_called()

    def test_fresh_lease_confirmations_backup_and_saved_intent(self):
        self.mock_device(gate(), gate(), gate(), gate())
        def install(client, data_dir, report, cancel, *, before_install):
            self.assertEqual(data_dir, self.root/'data')
            before_install()
            self.assertEqual(self.backups.call_count, 2)
            return 'Updated Clash'
        self.install.side_effect = install
        _, resumed = self.drive(gate(), gate())
        self.assertIsNone(self.controller.snapshot().error)
        self.lease.assert_called_once_with('test-android')
        self.install.assert_called_once()
        self.app.launch.assert_called_once()
        self.client.health_check.assert_called_once()
        resumed.run.assert_called_once()
        self.assertEqual(self.store.load(), self.registry)

    def test_unfinished_destination_never_downloads_or_installs(self):
        self.mock_device()
        with patch('coc_bot.accounts.startup.idle_for_restart', side_effect=[True, False]):
            _, resumed = self.drive(gate(), gate())
        self.install.assert_not_called()
        self.app.launch.assert_not_called()
        self.assertIn('unfinished action', self.updates.notice['message'])
        resumed.run.assert_not_called()

    def test_different_foreground_app_never_installs(self):
        self.mock_device()
        self.client.run_shell.return_value.stdout = 'topResumedActivity=ActivityRecord{other}'
        self.drive(gate(), gate())
        self.assertIn('foreground game', self.updates.notice['message'])
        self.install.assert_not_called()

    def test_prompt_change_during_download_cancels_install(self):
        self.mock_device(gate(), gate(), gate(), np.zeros_like(gate()))
        self.install.side_effect = lambda *a, before_install: before_install()
        _, resumed = self.drive(gate(), gate())
        self.assertIn('prompt changed', self.updates.notice['message'])
        self.app.launch.assert_not_called()
        resumed.run.assert_not_called()

    def test_changed_account_during_download_cancels_install(self):
        self.mock_device(gate(), gate())
        def update(*args, before_install):
            write(self.store.path, dict(self.registry, active=self.target, pending=None))
            before_install()
        self.install.side_effect = update
        _, resumed = self.drive(gate(), gate())
        self.assertIn('selection changed', self.updates.notice['message'])
        self.assertEqual(self.store.load()['active'], self.target)
        self.app.launch.assert_not_called()
        resumed.run.assert_not_called()

    def test_actual_fleet_saved_switch_unwinds_before_the_update(self):
        from coc_bot.accounts.rotation import AccountFleet
        fleet = AccountFleet(self.store, RunOptions())
        fleet.rotation = MagicMock()
        fleet.rotation.load.return_value = dict(enabled=True, primary_id=self.previous)
        session = MagicMock(config=self.config)
        session.capture = camera(gate(), gate())
        replacement = MagicMock()
        self.mock_device(gate(), gate(), gate(), gate())
        def update(*args, before_install):
            fleet.rotation.pause.assert_called_once()
            self.assertTrue(fleet.cancel.is_set())
            self.assertEqual(self.store.load(), self.registry)
            before_install()
            return 'Updated Clash'
        self.install.side_effect = update
        with patch('coc_bot.control.diagnostics.DebugSession', return_value=session):
            self.assertTrue(self.controller.start(factory=MagicMock(side_effect=[fleet, replacement]),
                                                  updates=self.updates))
            self.assertTrue(self.controller.wait(8))
        self.assertIsNone(self.controller.snapshot().error)
        self.assertEqual(self.updates.notice['stage'], 'updated')
        session.nav_input.tap.assert_not_called()
        session.app.force_stop.assert_not_called()
        self.assertEqual(self.store.load(), self.registry)
        self.assertEqual(self.lease.call_count, 2)
        replacement.run.assert_called_once()

    def test_second_prompt_in_fresh_runner_cannot_start_an_update_loop(self):
        runners = [MagicMock(), MagicMock()]
        for runner in runners:
            runner.run.side_effect = camera(gate(), gate()).screenshot
        factory = MagicMock(side_effect=runners)
        def installed(device):
            self.updates.report('installing', 'Installing', reserve=True)
            return 'Updated Clash'
        with patch.object(self.updates, 'install', side_effect=installed) as update:
            self.assertTrue(self.controller.start(factory=factory, updates=self.updates))
            self.assertTrue(self.controller.wait(8))
        self.assertEqual(factory.call_count, 2)
        update.assert_called_once()
        self.assertEqual(self.controller.snapshot().state, 'failed')
        self.assertIn('last hour', RequiredUpdates(self.service).notice['message'])

    def test_invalid_history_preserves_dashboard_but_prevents_immediate_retry(self):
        write(self.updates.path, dict(stage='updated', message='Old update', at=None))
        self.updates = RequiredUpdates(self.service)
        self.assertEqual(self.updates.notice['stage'], 'blocked')
        with patch.object(self.updates, 'install') as update:
            self.drive(gate(), gate())
        update.assert_not_called()

    def test_practice_and_unrelated_jobs_have_no_observer(self):
        with patch.object(self.controller, 'start', return_value=True) as start:
            self.service._start_bot(RunOptions(dry_run=True))
        self.assertNotIn('updates', start.call_args.kwargs)
        source = camera(gate())
        self.assertTrue(self.controller.start_job(lambda options: SimpleNamespace(run=source.screenshot)))
        self.assertTrue(self.controller.wait(5))
        self.assertFalse(self.updates.notice)
        self.assertIsNone(self.controller.snapshot().error)
