from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from coc_bot.accounts.navigation import AccountNavigator, PopupBlocked, SwitchNotReady
from coc_bot.accounts.store import write
from coc_bot.adb.capture import ScreenCapture
from coc_bot.attack.navigator import AttackNavigator
from coc_bot.attack.recovery import _return_notice
from coc_bot.bot import DonationBot
from coc_bot.config import load_config
from coc_bot.donation.navigator import Navigator
from coc_bot.progression.home import recover_home_overlay, recover_optional_update, stalled_home_popup
from coc_bot.runtime.verification import ActionNeedsReview
from coc_bot.vision import notices
from coc_bot.vision.popups import foreground, fresh_pair, review_proposal
from coc_bot.vision.screens import BotMode, ScreenClassifier, ScreenType


FIXTURES = Path(__file__).parent / 'fixtures'


def unknown_popup():
    frame = cv2.imread(str(FIXTURES / 'accounts/hammer-jam.png'))
    frame[636:950, 300:1560] = 35
    return frame


def shortfall_prompt():
    frame = unknown_popup()
    frame[255:792, 478:1374] = (83, 84, 92)
    frame[392:775, 495:1354] = (228, 232, 234)
    frame[585:746, 750:1100] = (50, 216, 137)
    frame[295:355, 620:1228] = notices._reference('matchmaking_gold_title')
    frame[278:361, 1264:1349] = notices._reference('matchmaking_gold_close')
    return frame


def system_prompt():
    frame = unknown_popup()
    frame[360:625, 438:1415] = (29, 28, 26)
    frame[395:408, 470:745] = 242
    frame[577:589, 1240:1378] = (250, 238, 144)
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


def update_offer():
    frame = unknown_popup()
    frame[284:760, 508:1346] = cv2.resize(notices._reference('optional_update'), (838, 476),
                                          interpolation=cv2.INTER_NEAREST)
    return frame


def pick_rewards():
    frame = np.zeros((1048, 1853, 3), np.uint8)
    frame[54:983, 197:1658] = cv2.imread(str(FIXTURES / 'accounts/gold-pass-pick.jpg'))
    return frame


class HomePopupTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = replace(load_config(), data_dir=Path(tmp.name), dry_run=False)
        self.input = Mock()
        self.capture = Mock()
        self.capture.native_pair.return_value = True
        self.chat = Navigator(self.config, self.capture, self.input)
        self.attack = AttackNavigator(self.config, self.capture, self.input, donation_navigator=self.chat)
        self.attack._sleep = Mock(return_value=False)
        self.session = SimpleNamespace(config=self.config, input=self.input, capture=self.capture,
                                       navigator=self.chat, app=Mock())

    @patch('coc_bot.adb.capture.publish_frame')
    def test_only_two_consecutive_native_frames_can_confirm_even_if_pixels_are_identical(self, _publish):
        capture = ScreenCapture(SimpleNamespace(device='popup-replay', stop_check=None))
        image = cosmetics()
        capture._capture_png_exec_out = Mock(side_effect=lambda: image.copy())
        first, second = capture.screenshot(), capture.screenshot()
        self.assertTrue(fresh_pair(capture, first, second))
        for invalid in (first, second.copy(), second.view(), second[:400]):
            self.assertFalse(fresh_pair(capture, first, invalid))
        self.assertFalse(fresh_pair(SimpleNamespace(), first, second))
        third = capture.screenshot()
        self.assertFalse(fresh_pair(capture, first, second))
        self.assertTrue(fresh_pair(capture, second, third))

    @patch('coc_bot.adb.capture.publish_frame')
    def test_native_battle_observation_replaces_the_previous_confirmation(self, _publish):
        client = Mock(device='popup-replay', stop_check=None)
        capture = ScreenCapture(client)
        frame = cosmetics()
        capture._capture_png_exec_out = Mock(side_effect=frame.copy)
        def pull(args, **kwargs):
            self.assertEqual(args[0], 'pull')
            self.assertTrue(cv2.imwrite(args[2], frame))
        client.run.side_effect = pull
        first = capture.screenshot()
        observed = capture.observe()
        last = capture.screenshot()
        self.assertFalse(fresh_pair(capture, first, last))
        self.assertTrue(fresh_pair(capture, observed, last))

    def test_expired_battle_timer_cannot_tap_through_a_popup(self):
        self.attack._save_battle_end_frame = Mock()
        for frame in (unknown_popup(), cosmetics(), system_prompt(), shortfall_prompt()):
            self.capture.screenshot.return_value = frame
            self.assertEqual(self.attack.wait_for_battle_end(timeout=0), ScreenType.POPUP)
            self.assertFalse(self.attack._tap_return_home_coords(frame))
            self.assertEqual(self.attack.last_battle_end_reason, 'popup_obstructed')
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()
        self.capture.screenshot.return_value = cv2.imread(str(FIXTURES/'battle_completion/one-star-victory.png'))
        self.assertEqual(self.attack.wait_for_battle_end(timeout=0), ScreenType.BATTLE_RESULTS)
        self.input.tap.assert_called_once()

    def test_obstructed_battle_breaks_both_early_finish_sequences(self):
        self.capture.observe.return_value = system_prompt()
        self.attack._sleep = Mock(return_value=True)
        self.attack.battle_completion.detect = Mock(return_value=(700, 500))
        with patch('coc_bot.attack.star_finish.starred_end_button') as star:
            self.assertEqual(self.attack.wait_for_battle_end(timeout=30, finish_after_star=True), ScreenType.UNKNOWN)
            self.attack.battle_completion.detect.assert_not_called()
            star.assert_not_called()
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_normal_return_reserves_dismissal_for_a_fresh_recovery_worker(self):
        from coc_bot.attack.recovery import AttackCheckpoint, RecoveryRequired, recover_attack
        checkpoint = AttackCheckpoint(self.config)
        checkpoint.begin('returning_home')
        image = cosmetics()
        self.capture.screenshot.side_effect = image.copy
        def reserved(*args, **kwargs):
            self.assertEqual(checkpoint.load()['closed_announcements'], ['complete_set'])
        self.input.tap.side_effect = reserved
        self.assertEqual(self.attack._return_overlay(image), 'handled')
        self.session.attack_nav = AttackNavigator(self.config, self.capture, self.input,
            donation_navigator=Navigator(self.config, self.capture, self.input))
        self.session.client = SimpleNamespace(stop_check=lambda: False)
        with self.assertRaisesRegex(RecoveryRequired, 'persisted'):
            recover_attack(self.session)
        self.input.tap.assert_called_once_with(1586, 120, jitter=0)
        self.assertEqual(checkpoint.load()['notice_taps'], 1)

    def test_normal_return_cannot_close_when_the_attack_changes(self):
        from coc_bot.attack.recovery import AttackCheckpoint, RecoveryRequired
        checkpoint = AttackCheckpoint(self.config)
        checkpoint.begin('returning_home')
        image = cosmetics()
        def capture():
            checkpoint.update('matchmaking')
            return image.copy()
        self.capture.screenshot.side_effect = capture
        with self.assertRaisesRegex(RecoveryRequired, 'pending action'):
            self.attack._return_overlay(image)
        self.assertNotIn('notice_taps', checkpoint.load())
        self.input.tap.assert_not_called()

    def test_dimmer_th19_reference_does_not_authorize_the_covered_x(self):
        frame = unknown_popup()
        for name, x, y in (('th19_title', 508, 665), ('th19_watch', 793, 864), ('th19_close', 1562, 82)):
            anchor = notices._reference(name)
            h, w = anchor.shape[:2]
            frame[y:y+h, x:x+w] = anchor
        self.assertIsNone(notices.town_hall_19_close_button(frame))
        self.assertEqual(foreground(frame).kind, 'uncertain')
        self.assertIsNone(review_proposal(frame))

    @patch.object(ScreenClassifier, 'arm_live_replay_watch')
    def test_inactivity_wins_even_over_a_bright_event_x(self, _arm):
        from test_idle_dialog import dialog_frame
        frame = cv2.resize(cosmetics(), (1280, 724))
        frame[245:455, 305:971] = dialog_frame()[245:455, 305:971]
        self.assertIsNotNone(notices.home_announcement_close_button(frame))
        self.assertIsNone(review_proposal(frame))
        for mode in BotMode:
            self.assertEqual(self.chat.classifier._classify(frame, mode), ScreenType.POPUP)
        for handle in (lambda: recover_home_overlay(self.chat, frame),
                       lambda: self.attack._return_overlay(frame), lambda: self.chat._dismiss_popup(frame)):
            self.chat._idle_reload_times.clear()
            self.capture.screenshot.return_value = frame.copy()
            self.assertTrue(handle())
            self.input.tap.assert_called_once_with(415, 381, jitter=0)
            self.input.back.assert_not_called()
            self.input.reset_mock()
        self.chat._idle_reload_times.clear()
        self.capture.screenshot.return_value = cv2.resize(cosmetics(), (1280, 724))
        self.assertFalse(recover_home_overlay(self.chat, frame))
        self.input.tap.assert_not_called()

    def test_identical_x_different_announcement_or_art_cancels_input(self):
        original, changed = cosmetics(), pick_rewards()
        self.assertEqual(foreground(original).point, foreground(changed).point)
        redrawn = original.copy()
        redrawn[220:560, 300:1520] = 0
        small = original.copy()
        small[323:414, 892:984] = 0
        self.assertEqual(foreground(original), foreground(redrawn))
        self.assertEqual(foreground(original), foreground(small))
        for other in (changed, redrawn, small, original, cv2.resize(original, (1280, 724))):
            self.capture.screenshot.return_value = other
            self.assertFalse(recover_home_overlay(self.chat, original))
            self.assertEqual(self.attack._return_overlay(original), 'blocked')
            self.input.tap.assert_not_called()
            self.input.back.assert_not_called()

    def test_independent_second_notice_then_fresh_chat_and_no_repeat_tap(self):
        one, two = cosmetics(), pick_rewards()
        chat = np.zeros_like(one)
        self.capture.screenshot.side_effect = [one, one.copy(), two, two.copy(), chat]
        self.chat._sleep = Mock(return_value=False)
        self.chat.classify = Mock(return_value=ScreenType.CLAN_CHAT)
        self.chat.classifier.is_global_chat = Mock(return_value=False)
        self.chat.navigate_to_donation_requests = Mock()
        self.assertTrue(self.chat.ensure_clan_chat(timeout=10))
        self.chat.navigate_to_donation_requests.assert_called_once_with(chat, None)
        self.assertEqual(self.input.tap.call_count, 2)
        self.capture.screenshot.side_effect = [one, one.copy(), one.copy()]
        self.chat.recover_blocked_chat = Mock(return_value=True)
        self.assertFalse(self.chat.ensure_clan_chat(timeout=10))
        self.chat.recover_blocked_chat.assert_not_called()
        self.assertEqual(self.input.tap.call_count, 3)
        self.input.back.assert_not_called()

    def test_unfamiliar_x_suggestion_is_observation_only_even_with_background_chat(self):
        frame = unknown_popup()
        self.assertEqual(review_proposal(frame), [1594, 114])
        self.assertIsNone(foreground(frame).point)
        self.chat.classifier._template_visible = Mock(return_value=True)
        self.assertFalse(self.chat.classifier._clan_chat_anchor_visible(frame))
        self.assertFalse(self.chat.classifier._open_chat_icon_visible(frame))
        self.assertFalse(self.chat.classifier._is_home_screen(frame))
        self.assertFalse(self.chat.classifier.is_donation_panel(frame))
        for mode in BotMode:
            self.assertEqual(self.chat.classifier._classify(frame, mode), ScreenType.POPUP)
        self.config.tap_points = {'dismiss_popup': (900, 562), 'close_chat': (86, 300)}
        self.assertFalse(self.chat._dismiss_popup(frame))
        self.chat._open_clan_chat(frame)
        self.chat.close_clan_chat(frame)
        self.chat.close_donation_panel(frame)
        self.chat.tap_request_jump_if_visible(frame)
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_dark_card_without_x_or_village_icons_suppresses_background_controls(self):
        frame = unknown_popup()
        frame[:, :175], frame[:, 1670:] = 25, 25
        frame[76:157, 1535:1635] = 40
        frame[154:879, 260:1600] = 10  # Stronger inner edge than the card border.
        self.assertFalse(notices.dimmed_home_popup(frame))
        self.assertIsNone(review_proposal(frame))
        self.assertEqual(foreground(frame).kind, 'uncertain')
        self.assertTrue(self.chat.classifier.looks_like_blocking_popup(frame))
        self.capture.screenshot.side_effect = frame.copy
        self.attack.attack_button_visible = Mock(return_value=True)
        self.chat.classifier.is_global_chat = Mock(return_value=True)
        with patch('coc_bot.progression.home.recover_reward_summary') as reward:
            self.assertFalse(self.chat.ensure_clan_chat())
            self.assertTrue(self.chat.popup_review_required)
            self.assertFalse(self.attack.open_attack_menu())
            self.assertFalse(self.attack.start_unranked_battle())
            self.assertFalse(self.attack.leave_chat_for_home())
            self.assertFalse(self.attack.return_home_from_attack())
            self.assertIsNone(_return_notice(frame))
            reward.assert_not_called()
        self.session.app.force_stop.assert_not_called()
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_other_event_templates_can_suggest_but_never_close_a_held_out_event(self):
        for file, excluded, expected in (
                ('hammer-jam.png', 'hammer_jam_close', (1594, 114)),
                ('black-friday-notice.jpg', 'black_friday_close', (1096, 83)),
                ('gold-pass-offer.png', 'gold_pass_offer_close', None)):
            image = cv2.imread(str(FIXTURES / 'accounts' / file))
            with self.subTest(file=file), patch('coc_bot.vision.popups.home_announcement', return_value=None), \
                    patch('coc_bot.vision.popups._reference',
                          side_effect=lambda key: None if key == excluded else notices._reference(key)):
                suggestion = review_proposal(image)
                if expected is None:
                    self.assertIsNone(suggestion)
                else:
                    self.assertLessEqual(max(abs(x-y) for x,y in zip(suggestion, expected)), 4)
                self.assertIsNone(foreground(image).point)
                self.assertFalse(recover_home_overlay(self.chat, image))
                self.assertEqual(self.attack._return_overlay(image), 'blocked')
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_permission_and_purchase_prompt_never_authorize_a_generic_restart_or_tap(self):
        for frame, name in ((system_prompt(), 'system'), (shortfall_prompt(), 'single_action')):
            with self.subTest(layout=name):
                view = foreground(frame)
                self.assertEqual((view.kind, view.name, view.point), ('confirmation', name, None))
                self.assertIsNone(review_proposal(frame))
                self.assertFalse(recover_home_overlay(self.chat, frame))
                nav = AccountNavigator(self.session)
                nav.allow_popup_restart = True
                with self.assertRaises(PopupBlocked):
                    nav.recover_home_popup(frame)
                self.assertEqual(self.attack._return_overlay(frame), 'blocked')
        self.capture.screenshot.assert_not_called()
        self.session.app.force_stop.assert_not_called()
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_search_cannot_tap_army_or_accept_opponent_beneath_system_prompt(self):
        self.capture.screenshot.side_effect = system_prompt
        self.attack.battlefield_ready = Mock(return_value=True)
        with patch('coc_bot.vision.battle_menu.army_confirmation_button', return_value=(20, 100)) as army:
            self.assertFalse(self.attack.wait_for_battle(timeout=5))
            self.assertFalse(self.attack.wait_for_battle(timeout=0))
            army.assert_not_called()
        self.attack.battlefield_ready.assert_not_called()
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_shortfall_only_closes_on_two_fresh_bright_matching_screens_in_matchmaking(self):
        from coc_bot.attack.search_gold import gold_shortfall_close
        first = shortfall_prompt()
        shaded = (first * .4).astype(np.uint8)
        self.assertIsNone(gold_shortfall_close(shaded))
        self.attack._save_matchmaking_frame = Mock()
        for second in (first, shaded, system_prompt(), unknown_popup()):
            self.capture.screenshot.side_effect = [first, second]
            self.assertFalse(self.attack.wait_for_battle(timeout=10))
            self.input.tap.assert_not_called()
        self.capture.screenshot.side_effect = [first, first.copy()]
        self.assertFalse(self.attack.wait_for_battle(timeout=10))
        self.input.tap.assert_called_once_with(*gold_shortfall_close(first), jitter=0)
        self.input.back.assert_not_called()

    def test_conflicting_buttons_block_chat_battle_and_announcement_even_over_a_bright_x(self):
        remove = cv2.imread(str(FIXTURES / 'progression/remove-troops.png'))
        stacked = cosmetics()
        stacked[237:807, 467:1382] = remove[237:807, 467:1382]
        for frame in (remove, stacked, cv2.imread(str(FIXTURES / 'layouts/discard-confirm.png'))):
            with self.subTest(control=foreground(frame)):
                self.assertEqual(foreground(frame).kind, 'confirmation')
                self.assertIsNone(foreground(frame).point)
                self.assertIsNone(review_proposal(frame))
                for mode in BotMode:
                    self.assertEqual(self.chat.classifier._classify(frame, mode), ScreenType.POPUP)
                self.capture.screenshot.side_effect = frame.copy
                self.chat.recover_blocked_chat = Mock(return_value=True)
                self.assertFalse(self.chat.ensure_clan_chat())
                self.chat.recover_blocked_chat.assert_not_called()
                self.assertFalse(self.attack.return_home_from_attack())
                self.assertIsNone(_return_notice(frame))
        self.input.tap.assert_not_called()
        self.input.back.assert_not_called()

    def test_known_free_skip_confirmation_cannot_change_to_troop_removal(self):
        free = cv2.imread(str(FIXTURES / 'accounts/skip-chest-confirm.png'))
        self.capture.screenshot.return_value = cv2.imread(str(FIXTURES / 'progression/remove-troops.png'))
        self.assertFalse(recover_home_overlay(self.chat, free))
        self.input.tap.assert_not_called()
        self.capture.screenshot.return_value = free.copy()
        self.assertTrue(recover_home_overlay(self.chat, free))
        self.input.tap.assert_called_once_with(1128, 676, jitter=0)

    def test_loading_or_a_different_notice_cannot_rearm_a_previous_x(self):
        one, two = cosmetics(), pick_rewards()
        self.capture.screenshot.side_effect = [one, one.copy(), np.zeros_like(one), two, two.copy(), one.copy()]
        self.chat.classifier.is_global_chat = Mock(return_value=False)
        self.chat.classify = Mock(return_value=ScreenType.LOADING)
        self.chat._sleep = Mock(return_value=False)
        self.assertFalse(self.chat.ensure_clan_chat(timeout=10))
        self.assertTrue(self.chat.popup_review_required)
        self.assertEqual(self.input.tap.call_count, 2)
        self.assertEqual(self.capture.screenshot.call_count, 6)
        self.input.back.assert_not_called()

    def test_donation_loop_pauses_instead_of_reopening_persistent_popup(self):
        frame = cosmetics()
        self.capture.screenshot.side_effect = frame.copy
        self.chat._sleep = Mock(return_value=False)
        self.chat.classifier.is_global_chat = Mock(return_value=False)
        bot = SimpleNamespace(navigator=self.chat, set_mode=Mock(), should_stop=lambda: False,
                              _has_donate_request=Mock(), _unknown_streak=0)
        with self.assertRaisesRegex(ActionNeedsReview, 'popup'):
            DonationBot._ensure_chat_open(bot, frame)
        self.input.tap.assert_called_once_with(1586, 120, jitter=0)
        self.input.back.assert_not_called()
        bot._has_donate_request.assert_not_called()

    @patch('coc_bot.bot.interrupted_sleep', return_value=False)
    @patch.object(ScreenClassifier, 'wait_for_donation_panel', return_value=True)
    def test_donate_tap_requires_the_same_visible_request_after_a_popup(self, panel, _sleep):
        pending = SimpleNamespace(card_header='requester', signature='old')
        moved = SimpleNamespace(card_header='requester', signature='new')
        different = SimpleNamespace(card_header='other', signature='other')
        bot = SimpleNamespace(config=self.config, matcher=self.chat.matcher, capture=self.capture,
                              should_stop=lambda: False, _stop_requested=False, chat_monitor=Mock(),
                              _set_state=Mock(), _should_handle_request=lambda request: True)
        bot._pending_request = pending
        self.capture.screenshot.return_value = unknown_popup()
        DonationBot._do_open_donation(bot)
        bot.chat_monitor.find_donate_request.assert_not_called()
        self.assertIsNone(bot._pending_request)
        self.capture.screenshot.return_value = np.zeros((724, 1280, 3), np.uint8)
        for card in (None, different):
            bot._pending_request = pending
            bot.chat_monitor.find_donate_request.return_value = card
            DonationBot._do_open_donation(bot)
            self.assertIsNone(bot._pending_request)
        bot.chat_monitor.open_donation.assert_not_called()
        panel.assert_not_called()
        bot._pending_request = pending
        bot.chat_monitor.find_donate_request.return_value = moved
        DonationBot._do_open_donation(bot)
        bot.chat_monitor.open_donation.assert_called_once_with(moved)
        self.assertIs(bot._pending_request, moved)
        bot._set_state.assert_called_with('donate')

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

    def test_verified_optional_update_dismisses_once_using_back_not_a_stored_tap(self):
        offer = update_offer()
        self.assertTrue(notices.optional_update_visible(offer))
        self.capture.screenshot.return_value = offer.copy()
        self.chat.classifier.find_reload_game_button = Mock(return_value=None)
        self.config.tap_points = {'dismiss_popup': (930, 660)}
        self.assertTrue(recover_home_overlay(self.chat, offer))
        self.assertFalse(self.chat._dismiss_popup(offer))
        self.assertFalse(self.chat._dismiss_popup(unknown_popup()))
        self.input.back.assert_called_once()
        self.input.tap.assert_not_called()

    def test_update_wording_button_and_home_are_required_on_both_frames(self):
        offer = update_offer()
        for y0, y1, x0, x1 in ((270, 371, 600, 1220), (440, 520, 525, 1325),
                               (582, 755, 730, 1150), (810, 1048, 1600, 1853)):
            bad = offer.copy()
            bad[y0:y1, x0:x1] = 0
            self.assertFalse(notices.optional_update_visible(bad))
            self.capture.screenshot.return_value = bad
            self.assertFalse(recover_optional_update(self.chat, offer))
        self.capture.screenshot.return_value = offer
        self.chat.stop_check = lambda: True
        self.assertFalse(recover_optional_update(self.chat, offer))
        self.input.back.assert_not_called()
        self.input.tap.assert_not_called()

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
    def test_account_popup_cannot_restart_from_a_repeated_capture(self, _sleep):
        nav = AccountNavigator(self.session)
        nav.allow_popup_restart = True
        popup = unknown_popup()
        self.capture.screenshot.return_value = popup
        with self.assertRaises(PopupBlocked):
            nav.recover_home_popup(popup)
        self.session.app.force_stop.assert_not_called()
        self.session.app.launch.assert_not_called()

    @patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False)
    def test_switch_stops_when_blocked_village_fails_the_second_safety_check(self, _sleep):
        nav = AccountNavigator(self.session)
        nav.allow_popup_restart = True
        popup = unknown_popup()
        self.capture.screenshot.side_effect = popup.copy
        with patch('coc_bot.progression.home.stalled_home_popup', return_value=False):
            with self.assertRaisesRegex(PopupBlocked, 'battle state changed'):
                nav.recover_home_popup(popup)
        self.session.app.force_stop.assert_not_called()
        self.session.app.launch.assert_not_called()
        self.input.tap.assert_not_called()

    @patch('coc_bot.accounts.navigation.interrupted_sleep', return_value=False)
    def test_switch_requires_unchanged_intent_and_clear_actions_and_restarts_once(self, _sleep):
        popup = unknown_popup()
        nav = AccountNavigator(self.session)
        store = Mock()
        nav.switch_profiles = (store, ('a', 'b'))
        nav.switch_restart_safe = Mock(return_value=False)
        self.capture.screenshot.side_effect = popup.copy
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
