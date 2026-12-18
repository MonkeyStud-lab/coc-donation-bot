import unittest
from unittest.mock import MagicMock, patch
import cv2
import numpy as np
from coc_bot.vision.battle_menu import direct_match_button, army_confirmation_button, battlefield_ready, reward_continue_button
from coc_bot.attack.navigator import AttackNavigator
from coc_bot.config import load_config
from coc_bot.vision.screens import ScreenClassifier, ScreenType, BotMode


class UpdatedMenuTests(unittest.TestCase):
    def test_early_finish_requires_native_star_and_active_end_battle_label(self):
        from coc_bot.attack.star_finish import star_template, starred_end_button

        frame = self.frame()
        star = star_template()
        frame[762:811,1550:1600] = np.repeat(star[:,:,None], 3, axis=2)
        with patch('coc_bot.attack.star_finish.active_battle_ready', return_value=True), \
                patch('coc_bot.attack.star_finish._white_label', return_value='endbattle'):
            self.assertEqual(starred_end_button(frame), (139, 781))
            self.assertIsNone(starred_end_button(self.frame()))
        with patch('coc_bot.attack.star_finish.active_battle_ready', return_value=True), \
                patch('coc_bot.attack.star_finish._white_label', return_value='surrender'):
            self.assertIsNone(starred_end_button(frame))

    def test_active_timer_accepts_the_native_outline_ocr_variant(self):
        from coc_bot.vision.battle_menu import active_battle_ready
        with patch('coc_bot.vision.battle_menu._white_label', side_effect=['batbleendsin','overalldamage']):
            self.assertTrue(active_battle_ready(self.frame()))

    def test_star_finish_confirmation_requires_all_native_controls(self):
        from coc_bot.attack.star_finish import _reference, finish_confirmation

        frame = self.frame()
        cv2.rectangle(frame, (600, 610), (835, 720), (0, 140, 255), -1)
        cv2.rectangle(frame, (1000, 610), (1240, 720), (0, 220, 30), -1)
        for name, x, y in (('title', 745, 294), ('cancel', 632, 646), ('okay', 1055, 648)):
            anchor = _reference('star_end_' + name)
            height, width = anchor.shape[:2]
            frame[y:y+height, x:x+width] = anchor
        self.assertEqual(finish_confirmation(frame), (1124, 674))
        frame[294:354, 745:1112] = 0
        self.assertIsNone(finish_confirmation(frame))

    def test_early_finish_never_taps_an_unverified_confirmation_twice(self):
        from coc_bot.attack.star_finish import finish_star_battle

        nav = self.navigator()
        nav.capture.observe.return_value = self.frame()
        nav.battle_completion = MagicMock()
        nav.battle_completion.detect.return_value = None
        nav._save_battle_end_frame = MagicMock()
        with patch('coc_bot.attack.star_finish.AttackCheckpoint') as checkpoint, \
                patch('coc_bot.attack.star_finish.finish_confirmation', return_value=None):
            checkpoint.return_value.load.return_value = {'phase':'deployment_finished',
                'deployment_possible':True, 'journal':'verified.jsonl'}
            finish_star_battle(nav, self.frame(), (139, 781))
        nav.input.tap.assert_called_once_with(139, 781, jitter=0)

    def frame(self, scale=1):
        frame = np.zeros((int(1048*scale), int(1853*scale), 3), np.uint8)
        cv2.rectangle(frame, (int(108*scale),int(711*scale)),
                      (int(527*scale),int(843*scale)), (0,170,255), -1)
        return frame

    def test_requires_multiplayer_and_find_match_not_color_alone(self):
        for labels in ((None,None), ('singleplayer','findamatch'), ('multiplayer','jointournament')):
            with patch('coc_bot.vision.battle_menu.read_short_label', side_effect=labels):
                self.assertIsNone(direct_match_button(self.frame()))
        with patch('coc_bot.vision.battle_menu.read_short_label', side_effect=['multiplayer','findamatch']):
            self.assertEqual(direct_match_button(self.frame()), (318,775))

    def test_button_coordinates_scale_with_frame(self):
        with patch('coc_bot.vision.battle_menu.read_short_label', side_effect=['multiplayer','findamatch']):
            x,y = direct_match_button(self.frame(.5))
        self.assertLess(abs(x-159),2)
        self.assertLess(abs(y-388),2)

    def test_retained_match_menu_never_falls_back_to_a_calibrated_tap(self):
        nav = self.navigator()
        nav.classifier.find_direct_match_button = MagicMock(return_value=None)
        nav._tap_named = MagicMock()
        self.assertFalse(nav.start_unranked_battle(require_direct=True))
        nav._tap_named.assert_not_called()
        nav.input.tap.assert_not_called()
        nav.classifier.find_direct_match_button.return_value = (318, 775)
        self.assertTrue(nav.start_unranked_battle(require_direct=True))
        nav.input.tap.assert_called_once_with(318, 775, jitter=0)

    def test_army_close_retains_verified_menu_or_checks_home(self):
        from coc_bot.progression.preparation import ArmyPreparation

        prep = ArmyPreparation.__new__(ArmyPreparation)
        prep.stop = None
        prep.s = MagicMock()
        prep.tap = MagicMock()
        prep.frame = MagicMock(return_value=self.frame())
        with patch('coc_bot.progression.preparation.read_info', return_value=None), \
             patch('coc_bot.progression.preparation.picker_editor_visible', return_value=False), \
             patch('coc_bot.progression.preparation.army_editor_close_button', return_value=None), \
             patch('coc_bot.progression.preparation.direct_match_button', return_value=(318, 775)) as match, \
             patch('coc_bot.progression.home.ensure_home', return_value=True) as home:
            self.assertTrue(prep.close(keep_match_menu=True))
            prep.tap.assert_not_called()
            home.assert_not_called()
            match.return_value = None
            self.assertIsNone(prep.close(keep_match_menu=True))
            home.assert_called_once()

    def test_army_close_rechecks_the_editor_after_castle_request(self):
        from coc_bot.progression.preparation import ArmyPreparation

        prep = ArmyPreparation.__new__(ArmyPreparation)
        prep.stop = None
        prep.s = MagicMock()
        prep.s.config.account_tag = '#ABC'
        prep.tap = MagicMock()
        prep.frame = MagicMock(side_effect=[self.frame(), self.frame()])
        with patch('coc_bot.progression.preparation.read_info', return_value=None), \
             patch('coc_bot.progression.preparation.picker_editor_visible', return_value=False), \
             patch('coc_bot.progression.preparation.army_editor_close_button',
                   side_effect=[(1792, 95), None]), \
             patch('coc_bot.donation.reinforcements.eligible', return_value=True), \
             patch('coc_bot.donation.reinforcements.request_if_empty', return_value=True) as request:
            with self.assertRaisesRegex(ValueError, 'My Army close control changed'):
                prep.close(keep_match_menu=True, check_castle=True)
        request.assert_called_once()
        prep.tap.assert_not_called()

    def navigator(self, direct=False):
        config = load_config()
        config.farm_direct_search = direct
        nav = AttackNavigator(config, MagicMock(), MagicMock())
        nav.capture.screenshot.return_value=self.frame()
        nav._sleep=MagicMock(return_value=False)
        nav._tap_named=MagicMock(return_value=True)
        return nav

    def test_direct_search_taps_once_even_with_stale_second_point(self):
        nav=self.navigator()
        nav.config.tap_points['find_match']=[1645,930]
        nav.classifier.find_direct_match_button=MagicMock(return_value=(318,775))
        self.assertTrue(nav.start_unranked_battle())
        nav.input.tap.assert_called_once_with(318,775,jitter=0)
        nav._tap_named.assert_not_called()
        nav.capture.screenshot.assert_called_once()

    def test_chat_anchor_is_closed_before_accepting_a_false_attack_chip(self):
        nav=self.navigator()
        nav.donation_nav=MagicMock()
        nav.classifier.find_reload_game_button=MagicMock(return_value=None)
        nav.classifier.auxiliary_page=MagicMock(return_value=None)
        nav.classifier._clan_chat_anchor_visible=MagicMock(side_effect=[True,False])
        nav.attack_button_visible=MagicMock(return_value=True)
        self.assertTrue(nav.leave_chat_for_home(timeout=2))
        nav.donation_nav.close_clan_chat.assert_called_once()

    def test_attack_candidates_are_blocked_when_confirmed_chat_does_not_close(self):
        nav=self.navigator()
        nav.donation_nav=MagicMock()
        nav.classifier._clan_chat_anchor_visible=MagicMock(return_value=True)
        self.assertFalse(nav.open_attack_menu())
        nav.donation_nav.close_clan_chat.assert_called_once()
        nav.input.tap.assert_not_called()

    def test_calibrated_direct_flow_still_skips_second_tap_when_ocr_is_unavailable(self):
        nav=self.navigator(True)
        nav.config.tap_points['find_match']=[1645,930]
        nav.classifier.find_direct_match_button=MagicMock(return_value=None)
        self.assertTrue(nav.start_unranked_battle())
        self.assertEqual([c.args[0] for c in nav._tap_named.call_args_list], ['unranked_battle'])

    def test_legacy_two_step_flow_remains_available(self):
        nav=self.navigator()
        nav.config.tap_points['find_match']=[1645,930]
        nav.classifier.find_direct_match_button=MagicMock(return_value=None)
        self.assertTrue(nav.start_unranked_battle())
        self.assertEqual([c.args[0] for c in nav._tap_named.call_args_list], ['unranked_battle','find_match'])

    def test_stop_before_search_never_taps(self):
        nav=self.navigator(True)
        nav.stop_check=lambda:True
        self.assertFalse(nav.start_unranked_battle())
        nav.input.tap.assert_not_called()
        nav._tap_named.assert_not_called()

    def test_strong_menu_anchors_win_over_battle_heuristics(self):
        classifier=ScreenClassifier(load_config())
        with patch.object(classifier,'find_reload_game_button',return_value=None), \
                patch.object(classifier,'auxiliary_page',return_value=None), \
                patch.object(classifier,'_template_visible',return_value=False), \
                patch.object(classifier,'find_direct_match_button',return_value=(318,775)):
            for mode in (BotMode.HOME,BotMode.ATTACK,BotMode.ANY):
                self.assertEqual(classifier.classify(self.frame(),mode),ScreenType.ATTACK_MENU)

    def test_donation_panel_is_not_an_attack_menu_even_with_green_buttons(self):
        nav=self.navigator()
        nav.classifier.find_direct_match_button=MagicMock(return_value=None)
        nav.classifier.is_donation_panel=MagicMock(return_value=True)
        self.assertFalse(nav._attack_menu_open(self.frame(),had_attack_chip=True))

    def test_chat_is_not_an_attack_menu_when_legacy_heuristic_is_loose(self):
        nav=self.navigator()
        nav.classifier.find_direct_match_button=MagicMock(return_value=None)
        nav.classifier.is_donation_panel=MagicMock(return_value=False)
        nav.classifier.classify=MagicMock(return_value=ScreenType.CLAN_CHAT)
        self.assertFalse(nav._attack_menu_open(self.frame(),had_attack_chip=True))

    def test_visible_build_control_vetoes_false_live_replay(self):
        classifier=ScreenClassifier(load_config())
        with patch.object(classifier,'live_replay_watch_armed',return_value=True), \
                patch('coc_bot.vision.battle_menu.home_build_control_visible',return_value=True):
            self.assertFalse(classifier.looks_like_live_replay(self.frame()))

    def test_verified_multiplayer_menu_is_never_a_surrender_dialog(self):
        classifier=ScreenClassifier(load_config())
        with patch.object(classifier,'find_direct_match_button',return_value=(318,775)):
            self.assertFalse(classifier.looks_like_surrender_dialog(self.frame()))

    def test_army_confirmation_requires_headers_and_attack_not_green_alone(self):
        frame=self.frame()
        cv2.rectangle(frame,(1450,900),(1810,980),(40,220,100),-1)
        with patch('coc_bot.vision.battle_menu._white_label',side_effect=['myarmy','cookbook','attack']):
            self.assertEqual(army_confirmation_button(frame),(1638,932))
        for labels in (['home',''], ['myarmy','other',''], ['myarmy','cookbook','save']):
            with patch('coc_bot.vision.battle_menu._white_label',side_effect=labels):
                self.assertIsNone(army_confirmation_button(frame))

    def test_deploy_gate_requires_both_scout_labels(self):
        for labels in (['attack'], ['endbattle','save','','',''], ['endbattle','','','',''], ['endbattle','next'], ['surrender','','battleendsin']):
            with patch('coc_bot.vision.battle_menu._white_label',side_effect=labels):
                self.assertEqual(battlefield_ready(self.frame()),labels in (['endbattle','next'],['surrender','','battleendsin']))

    def test_countdown_title_retry_excludes_adjacent_defender_labels(self):
        with patch('coc_bot.vision.battle_menu._white_label',
                   side_effect=['endbattie','','babtleendsin','battleendsiin']):
            self.assertTrue(battlefield_ready(self.frame()))

    def test_observed_bold_font_errors_still_require_two_battle_labels(self):
        from coc_bot.vision.battle_menu import active_battle_ready
        with patch('coc_bot.vision.battle_menu._white_label',
                   side_effect=['surreender','','battleendsin']):
            self.assertTrue(battlefield_ready(self.frame()))
        with patch('coc_bot.vision.battle_menu._white_label',
                   side_effect=['battleendsin','qveralldamage']):
            self.assertTrue(active_battle_ready(self.frame()))
        with patch('coc_bot.vision.battle_menu._white_label',
                   side_effect=['surreender','','','','']):
            self.assertFalse(battlefield_ready(self.frame()))

    def test_end_battle_and_damage_are_independent_active_battle_anchors(self):
        with patch('coc_bot.vision.battle_menu._white_label',
                   side_effect=['endbattie','','unreadable','unreadable','overalldamage']):
            self.assertTrue(battlefield_ready(self.frame()))
        with patch('coc_bot.vision.battle_menu._white_label',return_value='overalldamage'):
            self.assertFalse(battlefield_ready(self.frame()))

    def test_army_confirmation_is_tapped_before_accepting_opponent(self):
        nav=self.navigator(True)
        nav.classify=MagicMock(return_value=ScreenType.HOME)
        nav.battlefield_ready=MagicMock(return_value=True)
        with patch('coc_bot.vision.battle_menu.army_confirmation_button',side_effect=[(1638,932),None]), \
             patch.object(nav.classifier,'find_reload_game_button',return_value=None):
            self.assertTrue(nav.wait_for_battle(timeout=5))
        nav.input.tap.assert_called_once_with(1638,932,jitter=0)
        nav.battlefield_ready.assert_called_once()

    def test_weak_battle_classification_cannot_authorize_deployment(self):
        nav=self.navigator(True)
        nav.classify=MagicMock(return_value=ScreenType.BATTLE)
        nav.classifier._looks_like_battle=MagicMock(return_value=True)
        nav.battlefield_ready=MagicMock(return_value=False)
        with patch.object(nav.classifier,'find_reload_game_button',return_value=None):
            self.assertFalse(nav.wait_for_battle(timeout=0))
        nav.input.tap.assert_not_called()

    def test_verified_home_retries_matchmaking_only_once(self):
        nav = self.navigator(True)
        nav.classify = MagicMock(return_value=ScreenType.HOME)
        nav.battlefield_ready = MagicMock(return_value=False)
        nav._attack_chip_on_home = MagicMock(return_value=True)
        nav.open_attack_menu = MagicMock(return_value=True)
        nav.start_unranked_battle = MagicMock(return_value=True)
        nav._save_matchmaking_frame = MagicMock()
        with patch('coc_bot.vision.battle_menu.army_confirmation_button', return_value=None), \
                patch('coc_bot.vision.battle_menu.home_build_control_visible', return_value=True), \
                patch.object(nav.classifier, 'find_reload_game_button', return_value=None):
            self.assertFalse(nav.wait_for_battle(timeout=30))
        nav.open_attack_menu.assert_called_once_with()
        nav.start_unranked_battle.assert_called_once_with()
        nav.input.tap.assert_not_called()

    def test_home_classification_without_build_control_does_not_restart_search(self):
        nav = self.navigator(True)
        nav.classify = MagicMock(return_value=ScreenType.HOME)
        nav.battlefield_ready = MagicMock(side_effect=[False, False, True])
        nav._attack_chip_on_home = MagicMock(return_value=True)
        nav.open_attack_menu = MagicMock()
        nav.classifier._looks_like_battle_results = MagicMock(return_value=False)
        with patch('coc_bot.vision.battle_menu.army_confirmation_button', return_value=None), \
                patch('coc_bot.vision.battle_menu.home_build_control_visible', return_value=False), \
                patch.object(nav.classifier, 'find_reload_game_button', return_value=None):
            self.assertTrue(nav.wait_for_battle(timeout=30))
        nav.open_attack_menu.assert_not_called()

    def test_matchmaking_gold_shortfall_closes_offer_before_verified_free_collection(self):
        for collected in (True, False):
            with self.subTest(collected=collected):
                nav = self.navigator(True)
                nav.classify = MagicMock(side_effect=[ScreenType.POPUP, ScreenType.BATTLE])
                nav.capture.screenshot.side_effect = self.frame
                nav.capture.native_pair.return_value = True
                nav.battlefield_ready = MagicMock(side_effect=[False, True])
                nav.open_attack_menu = MagicMock(return_value=True)
                nav.start_unranked_battle = MagicMock(return_value=True)
                nav._save_matchmaking_frame = MagicMock()
                close = (1306, 320)
                with patch('coc_bot.vision.battle_menu.army_confirmation_button', return_value=None), \
                        patch('coc_bot.attack.search_gold.gold_shortfall_close', return_value=close), \
                        patch('coc_bot.attack.search_gold.collect_search_gold', return_value=collected), \
                        patch.object(nav.classifier, 'find_reload_game_button', return_value=None):
                    self.assertEqual(nav.wait_for_battle(timeout=40), collected)
                nav.input.tap.assert_called_once_with(*close, jitter=0)
                self.assertEqual(nav.start_unranked_battle.call_count, int(collected))
                self.assertEqual(nav.match_failure_reason is None, collected)

    def test_free_gold_collection_requires_stable_home_balance_and_unchanged_gems(self):
        from coc_bot.attack.search_gold import collect_search_gold

        for gained, gem_balance, ready in ((5000, 1852, True), (5000, 1850, False), (1195, 1852, False)):
            with self.subTest(gained=gained, gems=gem_balance):
                nav = self.navigator()
                nav.config.account_town_hall = 16
                nav.classify = MagicMock(return_value=ScreenType.HOME)
                balances = [1195, 1852] * 2 + [gained, gem_balance] * 5
                with patch('coc_bot.attack.search_gold.home_build_control_visible', return_value=True), \
                        patch('coc_bot.attack.search_gold.balance_amount', side_effect=balances), \
                        patch('coc_bot.attack.search_gold.gold_bubble', return_value=(1637, 547)):
                    self.assertEqual(collect_search_gold(nav), ready)
                nav.input.tap.assert_called_once_with(1637, 547, jitter=0)

    def reward_frame(self):
        frame=self.frame()
        frame[:]=(40,90,150)
        cv2.rectangle(frame,(800,905),(1090,995),(40,220,100),-1)
        return frame

    def test_resource_rewards_require_known_title_and_continue(self):
        frame=self.reward_frame()
        for labels in (['shop'],['capitalgold','buy'],['capitalgold','continue'],
                       ['darkelixir','continue'],['ddrkelixir','continue'],['gold','continue'],['elixir','continue']):
            with patch('coc_bot.vision.battle_menu._white_label',side_effect=labels):
                target=reward_continue_button(frame)
                self.assertEqual(target is not None,len(labels)==2 and labels[1]=='continue')

    def test_continue_follows_raised_reward_button_with_overflow_notice(self):
        frame = self.reward_frame()
        frame[:] = (40,90,150)
        cv2.rectangle(frame,(810,879),(1073,962),(40,220,100),-1)
        def read(image, bounds, stop):
            if bounds[1] < .30:
                return 'darkelixir'
            return 'continue' if bounds[1]*1048 < 902 and bounds[3]*1048 > 934 else ''
        with patch('coc_bot.vision.battle_menu._white_label', side_effect=read):
            self.assertEqual(reward_continue_button(frame), (942,921))

    def test_snack_box_and_delivered_item_require_distinct_native_controls(self):
        from coc_bot.vision.notices import _reference, free_chest_tap_point, delivered_snack_button
        image = np.zeros((1048,1853,3), np.uint8)
        def put(name,x,y):
            ref = _reference(name)
            image[y:y+ref.shape[0],x:x+ref.shape[1]] = ref
        put('snack_pancakes',126,601)
        put('snack_spoon',1460,575)
        self.assertIsNone(free_chest_tap_point(image))
        put('snack_roll',1015,844)
        self.assertIsNotNone(free_chest_tap_point(image))
        image[:] = 0
        put('snack_continue',782,851)
        self.assertIsNone(delivered_snack_button(image))
        put('snack_delivered',595,774)
        self.assertEqual(delivered_snack_button(image), (909,894))
        self.assertIsNone(free_chest_tap_point(image))

    def test_delivered_item_is_independent_of_its_name_and_reward_theme(self):
        from pathlib import Path
        frame = np.zeros((1048,1853,3),np.uint8)
        strip = cv2.imread(str(Path(__file__).parent/'fixtures/progression/newera-delivered-item.png'))
        frame[785:982,590:1285] = strip
        for scale in (1., .75):
            image = cv2.resize(frame,None,fx=scale,fy=scale)
            with patch('coc_bot.vision.battle_menu._white_label', return_value='continue'):
                point = reward_continue_button(image)
                self.assertIsNotNone(point)
                self.assertAlmostEqual(point[0]/scale,942,delta=2)
        with patch('coc_bot.vision.battle_menu._white_label', return_value='buy'):
            self.assertIsNone(reward_continue_button(frame))
        frame[785:860] = 0
        with patch('coc_bot.vision.battle_menu._white_label', return_value='continue'):
            self.assertIsNone(reward_continue_button(frame))

    def test_resource_title_and_green_button_without_reward_backdrop_are_rejected(self):
        frame=self.frame()
        cv2.rectangle(frame,(800,905),(1090,995),(40,220,100),-1)
        with patch('coc_bot.vision.battle_menu._white_label',return_value='darkelixir') as ocr:
            self.assertIsNone(reward_continue_button(frame))
            ocr.assert_not_called()

    def test_each_reward_is_cleared_before_home_confirmation(self):
        nav=self.navigator()
        nav.donation_nav=MagicMock()
        nav.classifier._clan_chat_anchor_visible=MagicMock(return_value=True)
        with patch('coc_bot.vision.battle_menu.reward_continue_button',side_effect=[(941,945),(941,945),None]):
            self.assertEqual(nav._confirm_leave_via_clan_chat(timeout=5),'confirmed')
        self.assertEqual(nav.input.tap.call_count,2)
        nav.donation_nav._open_clan_chat.assert_not_called()

    def test_stop_during_reward_recognition_prevents_continue_tap(self):
        nav=self.navigator()
        nav.donation_nav=MagicMock()
        nav.stop_check=MagicMock(side_effect=[False,True])
        with patch('coc_bot.vision.battle_menu.reward_continue_button',return_value=(941,945)):
            self.assertEqual(nav._confirm_leave_via_clan_chat(timeout=5),'stopped')
        nav.input.tap.assert_not_called()
