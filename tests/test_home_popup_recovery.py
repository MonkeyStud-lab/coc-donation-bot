from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from coc_bot.accounts.navigation import AccountNavigator, SwitchNotReady
from coc_bot.accounts.store import write
from coc_bot.attack.navigator import AttackNavigator
from coc_bot.attack.recovery import _return_notice
from coc_bot.bot import DonationBot
from coc_bot.config import load_config
from coc_bot.donation.navigator import Navigator
from coc_bot.progression.home import stalled_home_popup
from coc_bot.runtime.verification import ActionNeedsReview
from coc_bot.vision import notices
from coc_bot.vision.screens import ScreenType


FIXTURES = Path(__file__).parent / 'fixtures'


def unknown_popup():
    frame = cv2.imread(str(FIXTURES / 'accounts/hammer-jam.png'))
    frame[636:950, 300:1560] = 35
    return frame


def cosmetics():
    # Retain just the three controls from the real notice, no account screenshot.
    frame = unknown_popup()
    for name, x, y in (('complete_set_title', 540, 657), ('complete_set_dismiss', 764, 838),
                       ('black_friday_close', 1548, 84)):
        anchor = notices._reference(name)
        h, w = anchor.shape[:2]
        frame[y:y+h, x:x+w] = anchor
    return frame


class HomePopupTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = replace(load_config(), data_dir=Path(tmp.name), dry_run=False)
        self.input = Mock()
        self.capture = Mock()
        self.chat = Navigator(self.config, self.capture, self.input)
        self.attack = AttackNavigator(self.config, self.capture, self.input, donation_navigator=self.chat)
        self.attack._sleep = Mock(return_value=False)
        self.session = SimpleNamespace(config=self.config, input=self.input, capture=self.capture,
                                       navigator=self.chat, app=Mock())

    def test_cosmetics_uses_real_x_at_two_resolutions_and_requires_all_anchors(self):
        frame = cosmetics()
        self.assertEqual(_return_notice(frame), (1586, 120))
        self.assertEqual(_return_notice(cv2.resize(frame, (1280, 724))), (1096, 83))
        self.assertIsNone(_return_notice((frame * .5).astype(np.uint8)))
        for y0, y1, x0, x1 in ((650, 745, 520, 1350), (825, 961, 740, 1100), (60, 180, 1510, 1660)):
            bad = frame.copy()
            bad[y0:y1, x0:x1] = 0
            self.assertIsNone(_return_notice(bad))

    def test_post_battle_closes_only_confirmed_x_before_chat_and_defers_unknown(self):
        known, unknown = cosmetics(), unknown_popup()
        self.capture.screenshot.side_effect = [known, known.copy(), unknown]
        self.attack._confirm_leave_via_clan_chat = Mock()
        self.assertFalse(self.attack.return_home_from_attack())
        self.input.tap.assert_called_once_with(1586, 120, jitter=0)
        self.input.back.assert_not_called()
        self.attack._confirm_leave_via_clan_chat.assert_not_called()

    def test_changed_second_frame_never_sends_a_stale_close_or_chat_tap(self):
        self.capture.screenshot.side_effect = [cosmetics(), unknown_popup()]
        self.assertEqual(self.attack._confirm_leave_via_clan_chat(), 'blocked')
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_mask_requires_dimmed_village_and_bright_foreground(self):
        covered = unknown_popup()
        self.assertTrue(notices.dimmed_home_popup(covered))
        self.assertFalse(notices.same_home_popup(covered, cosmetics()))
        self.assertFalse(notices.same_home_popup(covered, cv2.resize(covered, (1280, 724))))
        for name in ('resource_visits/settings.png', 'builder_base/resources-cart.png',
                     'battle_completion/one-star-victory.png', 'accounts/searching-opponents.png',
                     'attack/outer-default.png', 'progression/early-hall-resource-controls.png'):
            with self.subTest(name=name):
                image = cv2.imread(str(FIXTURES / name))
                self.assertIsNotNone(image)
                self.assertFalse(notices.dimmed_home_popup(image))
        for y0, y1, x0, x1 in ((800, 1048, 0, 230), (800, 1048, 1610, 1853), (0, 1048, 250, 1600)):
            bad = covered.copy()
            bad[y0:y1, x0:x1] = 0
            self.assertFalse(notices.dimmed_home_popup(bad))

    def test_combat_or_stop_vetoes_an_apparent_popup_on_either_frame(self):
        popup = unknown_popup()
        classifier = Mock()
        classifier.looks_like_live_replay.return_value = False
        classifier.looks_like_surrender_dialog.return_value = False
        for unsafe in ('active_battle_ready', 'battlefield_ready'):
            with patch('coc_bot.vision.battle_menu.' + unsafe, side_effect=[False, True]):
                self.assertFalse(stalled_home_popup(popup, popup, classifier, lambda: False))
        classifier.looks_like_live_replay.return_value = True
        self.assertFalse(stalled_home_popup(popup, popup, classifier, lambda: False))
        self.assertFalse(stalled_home_popup(popup, popup, classifier, lambda: True))

    @patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False)
    def test_switch_requires_unchanged_intent_and_clear_actions_and_restarts_once(self, _sleep):
        popup = unknown_popup()
        nav = AccountNavigator(self.session)
        store = Mock()
        nav.switch_profiles = (store, ('a', 'b'))
        nav.switch_restart_safe = Mock(return_value=False)
        self.capture.screenshot.return_value = popup
        with self.assertRaises(SwitchNotReady):
            nav.recover_home_popup(popup)
        nav.switch_restart_safe.return_value = True
        store.load.return_value = {'active': 'a', 'pending': None}
        with self.assertRaisesRegex(ValueError, 'switch changed'):
            nav.recover_home_popup(popup)
        self.session.app.force_stop.assert_not_called()
        store.load.return_value['pending'] = {'kind': 'switch', 'previous': 'a', 'target': 'b'}
        self.assertTrue(nav.recover_home_popup(popup))
        with self.assertRaises(SwitchNotReady):
            nav.recover_home_popup(popup)
        self.session.app.force_stop.assert_called_once()
        self.session.app.launch.assert_called_once()
        self.input.tap.assert_not_called()

    def test_chat_rechecks_identity_then_needs_fresh_chat(self):
        self.capture.screenshot.side_effect = [unknown_popup(), np.zeros((540, 960, 3), np.uint8)]
        self.chat.recover_blocked_chat = Mock(return_value=True)
        self.chat.classify = Mock(return_value=ScreenType.CLAN_CHAT)
        self.chat.classifier.is_global_chat = Mock(return_value=False)
        self.chat.navigate_to_donation_requests = Mock()
        with patch('coc_bot.progression.home.recover_home_overlay', return_value=False):
            self.assertTrue(self.chat.ensure_clan_chat())
        self.chat.recover_blocked_chat.assert_called_once()
        self.chat.navigate_to_donation_requests.assert_called_once()
        self.input.tap.assert_not_called()

    def test_unsettled_actions_or_wrong_identity_block_chat_recovery(self):
        bot = SimpleNamespace(config=replace(self.config, account_tag='#PQQYY88'), should_stop=lambda: False,
                              _verified_handoff=object())
        with patch('coc_bot.accounts.navigation.verify_session', side_effect=ValueError('wrong village')) as verify:
            for path, state in (('reinforcements/state.json', {'status': 'send_unconfirmed'}),
                                ('upgrades/state.json', {'pending': {'phase': 'paying'}}),
                                ('layouts/state.json', {'last_survey': {'payment': True}}),
                                ('builder_base/visit.json', {'phase': 'placing'})):
                file = self.config.data_dir / path
                write(file, state)
                self.assertFalse(DonationBot._verify_after_popup(bot))
                write(file, {})
            verify.assert_not_called()
            with self.assertRaisesRegex(ActionNeedsReview, 'wrong village'):
                DonationBot._verify_after_popup(bot)
            self.assertNotIn('_verified_handoff', bot.__dict__)
