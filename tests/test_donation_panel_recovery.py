"""Offline replay of a troop-only donation panel left open at a handoff."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from coc_bot.accounts.navigation import AccountNavigator, PopupBlocked, verify_session
from coc_bot.accounts.store import write
from coc_bot.config import load_config
from coc_bot.donation.navigator import Navigator
from coc_bot.vision.donation_calibration import donation_header


FIXTURES = Path(__file__).parent / 'fixtures'


class PanelRecoveryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.config = replace(load_config(), data_dir=self.data, dry_run=False,
                              tap_points={'tap_outside_donation': [178, 311]})
        self.frame = cv2.imread(str(FIXTURES / 'requests/troop-only-open.png'))
        self.scrolled = self.frame.copy()
        grid = self.scrolled[473:807, 748:1672]
        grid[:] = np.roll(grid, 57, axis=1)
        self.capture = Mock()
        self.capture.native_pair.return_value = True
        self.capture.screenshot.side_effect = self.scrolled.copy
        self.input = Mock()
        self.chat = Navigator(self.config, self.capture, self.input)
        self.chat._sleep = Mock(return_value=False)
        self.session = SimpleNamespace(capture=self.capture, input=self.input, config=self.config,
                                       navigator=self.chat, app=Mock())
        self.nav = AccountNavigator(self.session)
        self.nav.allow_popup_restart = True

    def assert_untouched(self):
        self.input.back.assert_not_called()
        self.input.tap.assert_not_called()
        self.session.app.force_stop.assert_not_called()
        self.session.app.launch.assert_not_called()

    def test_fixed_header_survives_scrolling_and_requires_all_three_bright_anchors(self):
        for size in ((1853, 1048), (1920, 1080), (1280, 720)):
            first = cv2.resize(self.frame, size)
            self.assertIsNotNone(donation_header(first))
            self.assertEqual(donation_header(first), donation_header(cv2.resize(self.scrolled, size)))
            self.assertIsNone(donation_header((first * .4).astype(np.uint8)))
        for y, x in ((329, 755), (425, 744), (313, 1548)):
            covered = self.frame.copy()
            covered[y:y+77, x:x+200] = 0
            self.assertIsNone(donation_header(covered))
        for name in ('requests/donor-chat-request.png', 'progression/army-covered-inactivity.png',
                     'accounts/defense-results.png', 'layouts/discard-confirm.png'):
            self.assertIsNone(donation_header(cv2.imread(str(FIXTURES / name))), name)

    def test_normal_exit_survives_lost_grid_and_rechecks_the_destination(self):
        self.chat.classifier.is_donation_panel = Mock(return_value=False)
        self.capture.screenshot.side_effect = [self.scrolled, np.zeros_like(self.frame)]
        self.chat.close_donation_panel(self.frame)
        self.input.tap.assert_called_once_with(178, 311, jitter=0)
        self.input.back.assert_not_called()
        self.assertEqual(self.capture.screenshot.call_count, 2)

    def test_changed_covered_repeated_or_untrusted_pair_cannot_close(self):
        idle = cv2.imread(str(FIXTURES / 'progression/army-covered-inactivity.png'))
        self.capture.screenshot.side_effect = [self.frame, idle, self.scrolled, self.scrolled.copy()]
        self.chat.close_donation_panel(self.frame)
        self.chat.close_donation_panel(self.frame)
        self.capture.native_pair.return_value = False
        self.chat.close_donation_panel(self.frame)
        self.nav.recover_donation_panel(self.frame)
        self.assert_untouched()

    def test_stop_or_a_new_prompt_between_captures_cannot_authorize_input(self):
        from coc_bot.vision.popups import CLEAR, Foreground
        with patch('coc_bot.vision.popups.foreground',
                   side_effect=[CLEAR, Foreground('confirmation')]):
            self.nav.recover_donation_panel(self.frame)
        self.nav.stop = Mock(side_effect=[False, True, True])
        with self.assertRaisesRegex(ValueError, 'stopped'):
            self.nav.recover_donation_panel(self.frame)
        self.assert_untouched()

    def test_automated_startup_closes_once_then_still_requires_the_saved_tag(self):
        self.capture.screenshot.side_effect = [self.frame, self.scrolled, np.zeros_like(self.frame)]
        self.chat.classifier._clan_chat_anchor_visible = Mock(return_value=True)
        with patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False), \
             patch('coc_bot.accounts.navigation.find',
                   side_effect=lambda _, name, bounds: name in ('my_profile', 'menu_close')), \
             patch('coc_bot.progression.home.recover_home_overlay', return_value=False), \
             patch('coc_bot.progression.preparation.picker_editor_visible', return_value=False), \
             patch('coc_bot.progression.troop_info.read_info', return_value=None), \
             patch('coc_bot.upgrades.vision.UpgradeReader.menu_kind', return_value=None):
            self.assertFalse(self.nav.menu().any())
        self.input.back.assert_called_once()
        self.session.app.launch.assert_not_called()
        self.session.config = SimpleNamespace(account_tag='#EXPECTED')
        with patch.object(AccountNavigator, 'identity', return_value={'tag': '#OTHER'}):
            with self.assertRaisesRegex(ValueError, 'differs'):
                verify_session(self.session)
        self.input.tap.assert_not_called()

    @patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False)
    def test_persistent_panel_has_one_back_one_relaunch_and_no_retry_loop(self, sleep):
        self.nav.recover_donation_panel(self.frame)
        self.nav.recover_donation_panel(self.frame)
        sleep.assert_called_once()
        with self.assertRaisesRegex(PopupBlocked, 'persisted'):
            self.nav.recover_donation_panel(self.frame)
        self.input.back.assert_called_once()
        self.session.app.force_stop.assert_called_once()
        self.session.app.launch.assert_called_once()
        self.input.tap.assert_not_called()

    def test_no_restart_or_dismissal_in_manual_practice_or_unsettled_states(self):
        self.nav.allow_popup_restart = False
        self.assertFalse(self.nav.recover_donation_panel(self.frame))
        self.nav.allow_popup_restart = True
        self.session.config = replace(self.config, dry_run=True)
        with self.assertRaises(PopupBlocked):
            self.nav.recover_donation_panel(self.frame)
        self.session.config = self.config
        for name, state in [('attack-planner/attack-pending.json', {'phase': 'battle'}),
                            ('upgrades/state.json', {'pending': {'phase': 'confirming'}}),
                            ('layouts/state.json', {'draft': {'placement': {'phase': 'held'}}}),
                            ('builder_base/setup.json', {'pending_payment': {'cost': 500}}),
                            ('builder_base/upgrades.json', {'pending': {'cost': 500}}),
                            ('reinforcements/state.json', {'status': 'send_unconfirmed'})]:
            with self.subTest(name=name):
                write(self.data/name, state)
                with self.assertRaises(PopupBlocked):
                    self.nav.recover_donation_panel(self.frame)
                (self.data/name).unlink()
        self.assert_untouched()

    @patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False)
    def test_action_started_while_waiting_blocks_the_restart(self, sleep):
        self.nav.recover_donation_panel(self.frame)
        sleep.side_effect = lambda *_: write(self.data/'upgrades/state.json', {'pending': {'cost': 1}})
        with self.assertRaises(PopupBlocked):
            self.nav.recover_donation_panel(self.frame)
        self.session.app.force_stop.assert_not_called()

    @patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False)
    def test_battle_evidence_on_second_capture_blocks_relaunch(self, sleep):
        self.nav.recover_donation_panel(self.frame)
        with patch('coc_bot.vision.battle_menu.active_battle_ready', return_value=True):
            with self.assertRaisesRegex(PopupBlocked, 'battle'):
                self.nav.recover_donation_panel(self.frame)
        self.session.app.force_stop.assert_not_called()
        self.session.app.launch.assert_not_called()

    def test_stalled_loading_before_a_switch_has_a_single_recovery_budget(self):
        frame = np.zeros_like(self.frame)
        classifier = self.chat.classifier
        classifier._template_visible = Mock(side_effect=lambda _, key: key == 'loading')
        self.capture.screenshot.side_effect = frame.copy
        with patch('coc_bot.accounts.navigation.time.monotonic', return_value=0) as clock:
            self.assertTrue(self.nav.waiting_for_switch(frame))
            clock.return_value = 46
            self.capture.native_pair.return_value = False
            self.nav.waiting_for_switch(frame)
            self.assert_untouched()
            self.capture.native_pair.return_value = True
            self.nav.waiting_for_switch(frame)
            self.nav.waiting_for_switch(frame)
            clock.return_value = 230
            with self.assertRaisesRegex(PopupBlocked, 'loading screen'):
                self.nav.waiting_for_switch(frame)
        self.session.app.force_stop.assert_called_once()
        self.session.app.launch.assert_called_once()
