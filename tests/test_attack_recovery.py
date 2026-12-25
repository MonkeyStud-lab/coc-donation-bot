from pathlib import Path
from dataclasses import replace
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import json
import os
import subprocess
import sys
import time

import numpy as np
import cv2

from coc_bot.adb.client import AdbError, AdbStopped
from coc_bot.attack.recovery import (AttackCheckpoint, RecoveryRequired, atomic_json, recover_attack,
                                     finish_attack, accept_home_zoom_limit, accept_automatic_home_camera)
from coc_bot.runtime.tracker import RuntimeTracker
from coc_bot.config import load_config
from coc_bot.vision.screens import ScreenType


class CheckpointTests(TestCase):
    def test_startup_can_recover_own_search_before_identity_check(self):
        from coc_bot.attack.recovery import can_recover_returning_attack
        with TemporaryDirectory() as folder:
            cfg = replace(load_config(), data_dir=Path(folder), dry_run=False)
            checkpoint = AttackCheckpoint(cfg)
            checkpoint.begin('matchmaking')
            self.assertFalse(can_recover_returning_attack(cfg))
            self.assertTrue(can_recover_returning_attack(cfg, allow_search=True))
            checkpoint.update(entered_opponent=True)
            self.assertFalse(can_recover_returning_attack(cfg, allow_search=True))
            checkpoint.update(entered_opponent=False)
            atomic_json(cfg.data_dir/'reinforcements/state.json',{'status':'send_unconfirmed'})
            self.assertFalse(can_recover_returning_attack(cfg, allow_search=True))

    def test_abrupt_process_exit_preserves_intent(self):
        with TemporaryDirectory() as folder:
            code = """
import os,sys
from pathlib import Path
from types import SimpleNamespace
from coc_bot.attack.recovery import AttackCheckpoint
c=AttackCheckpoint(SimpleNamespace(data_dir=Path(sys.argv[1]),adb_device='test'))
c.begin('deploying');c.update(deployment_possible=True,unit_id='electro_dragon')
os._exit(17)
"""
            result = subprocess.run([sys.executable, '-c', code, folder], env=os.environ.copy(), capture_output=True)
            self.assertEqual(result.returncode, 17, result.stderr)
            state = AttackCheckpoint(SimpleNamespace(data_dir=Path(folder), adb_device='test')).load()
            self.assertTrue(state['deployment_possible'])
            self.assertEqual(state['unit_id'], 'electro_dragon')

    def test_failed_atomic_replace_leaves_previous_checkpoint(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'pending.json'
            atomic_json(path, {'phase':'opponent'})
            with patch('coc_bot.attack.recovery.os.replace', side_effect=OSError('disk full')):
                with self.assertRaises(OSError): atomic_json(path, {'phase':'deploying'})
            self.assertEqual(json.loads(path.read_text()), {'phase':'opponent'})
            self.assertEqual(list(Path(folder).glob('*.tmp')), [])

    def test_corrupt_or_foreign_checkpoint_fails_closed(self):
        with TemporaryDirectory() as folder:
            c = AttackCheckpoint(SimpleNamespace(data_dir=Path(folder), adb_device='test'))
            c.begin()
            value = c.load()
            for raw in ('', '[]', '{}', '{', json.dumps(value|{'device':'other'})):
                c.path.write_text(raw)
                with self.assertRaises(RecoveryRequired): c.load()
                self.assertTrue(c.path.exists())

    def test_completion_id_survives_repeated_recovery_and_tracker_restart(self):
        with TemporaryDirectory() as folder:
            config = replace(load_config(), data_dir=Path(folder))
            tracker = RuntimeTracker(config)
            tracker.mark_farm_success(attack_id='same-attack')
            first = tracker.state.last_farm_at
            tracker = RuntimeTracker(config)
            with patch('coc_bot.attack.recovery.atomic_json',side_effect=AssertionError('must not record twice')):
                tracker.mark_farm_success(attack_id='same-attack')
            self.assertEqual(first,tracker.state.last_farm_at)
            self.assertIsNone(tracker.state.next_farm_interval_seconds)

    def test_failed_completion_save_keeps_checkpoint_and_can_retry(self):
        with TemporaryDirectory() as folder:
            config = replace(load_config(), data_dir=Path(folder))
            checkpoint = AttackCheckpoint(config)
            checkpoint.begin('home_confirmed'); checkpoint.update(deployment_possible=True)
            tracker = RuntimeTracker(config)
            with patch('coc_bot.attack.recovery.atomic_json', side_effect=OSError('disk full')):
                with self.assertRaises(OSError): finish_attack(SimpleNamespace(config=config), tracker=tracker)
            self.assertTrue(checkpoint.path.exists())
            finish_attack(SimpleNamespace(config=config), tracker=tracker)
            self.assertFalse(checkpoint.path.exists())

    def test_entered_opponent_counts_even_if_mapping_failed_before_deployment(self):
        with TemporaryDirectory() as folder:
            config = replace(load_config(),data_dir=Path(folder))
            checkpoint = AttackCheckpoint(config)
            checkpoint.begin('home_confirmed');checkpoint.update(entered_opponent=True)
            tracker=Mock()
            finish_attack(SimpleNamespace(config=config),tracker=tracker)
            tracker.mark_farm_success.assert_called_once()

    def test_legacy_camera_guard_blocks_fixed_taps_without_navigation(self):
        from coc_bot.attack.farmer import AttackFarmer
        with TemporaryDirectory() as folder:
            config=replace(load_config(),data_dir=Path(folder),farm_engine='sequence')
            marker=config.data_dir/'attack-planner/camera-legacy-blocked.json'
            atomic_json(marker,{'device':config.adb_device})
            farmer=Mock();farmer.config=config
            result=AttackFarmer._run_one_attack(farmer)
            self.assertFalse(result.success)
            self.assertIn('saved sequence camera changed',result.reason)
            farmer.attack_nav.assert_not_called();farmer.input.tap.assert_not_called()


class RecoveryTests(TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.config = replace(load_config(), data_dir=Path(self.tmp.name), adb_device='test')
        self.checkpoint = AttackCheckpoint(self.config); self.checkpoint.begin('deploying')
        self.checkpoint.update(deployment_possible=True)
        self.frame = np.zeros((540,960,3),np.uint8)
        self.nav = Mock()
        self.nav.classifier._clan_chat_anchor_visible.return_value = False
        self.nav.classifier.find_direct_match_button.return_value = None
        self.nav.battle_completion.detect.return_value = None
        self.nav.donation_nav.ensure_clan_chat.return_value = True
        self.session = SimpleNamespace(config=self.config, client=SimpleNamespace(stop_check=lambda:False),
            attack_nav=self.nav, input=Mock(), capture=Mock(), _sleep=Mock())
        self.session.capture.screenshot.return_value = self.frame
        self.session.capture.native_pair.return_value = True
        self.clock = 0.
        def sleep(seconds): self.clock += seconds
        self.session._sleep.side_effect = sleep
        self.patches = [patch('coc_bot.attack.recovery.time.monotonic', side_effect=lambda:self.clock),
                        patch('coc_bot.attack.planned_farmer.restore_camera'),
                        patch('coc_bot.vision.battle_menu.home_build_control_visible', return_value=False),
                        patch('coc_bot.vision.battle_menu.battlefield_ready', return_value=False),
                        patch('coc_bot.vision.battle_menu.active_battle_ready', return_value=False),
                        patch('coc_bot.vision.battle_menu.army_confirmation_button', return_value=None),
                        patch('coc_bot.vision.battle_menu.reward_continue_button', return_value=None)]
        self.mocks = [p.start() for p in self.patches]
        for p in self.patches: self.addCleanup(p.stop)
        self.tracker = Mock()

    def test_home_restores_camera_then_requires_chat_anchor(self):
        self.mocks[2].return_value=True
        self.nav.classifier._clan_chat_anchor_visible.side_effect=[False,True]
        self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        self.mocks[1].assert_called_once_with(self.session)
        self.tracker.mark_farm_success.assert_called_once()
        self.assertFalse(self.checkpoint.path.exists())
        self.session.input.tap.assert_not_called(); self.session.input.back.assert_not_called()

    def test_exhausted_search_can_cancel_once_then_verify_home_without_farm_credit(self):
        self.checkpoint.update('matchmaking', deployment_possible=False, attempts=3)
        search = cv2.imread(str(Path(__file__).parent/'fixtures/accounts/searching-opponents.png'))
        self.session.capture.screenshot.side_effect = [search, search, search, self.frame, self.frame]
        self.mocks[2].return_value = True
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, True]
        self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        self.session.input.tap.assert_called_once_with(54, 401, jitter=0)
        self.tracker.mark_farm_success.assert_not_called()

    def test_search_return_requires_both_visible_anchors_on_fresh_frame(self):
        from coc_bot.vision.opponent_search import search_return_button
        search = cv2.imread(str(Path(__file__).parent/'fixtures/accounts/searching-opponents.png'))
        for rows in (slice(210, 280), slice(340, 450)):
            changed = search.copy()
            changed[rows] = 0
            self.assertIsNone(search_return_button(changed))
        self.assertIsNone(search_return_button((search*.4).astype(np.uint8)))
        self.checkpoint.update('matchmaking', deployment_possible=False, attempts=3)
        self.session.capture.screenshot.side_effect = [search, self.frame, self.frame]
        with self.assertRaises(RecoveryRequired):
            recover_attack(self.session, tracker=self.tracker)
        self.session.input.tap.assert_not_called()

    def test_pending_return_waits_for_earned_chest_before_confirming_home(self):
        self.checkpoint.update('returning_home')
        self.mocks[2].side_effect = [False, True]
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, False, True]
        with patch('coc_bot.progression.home.recover_free_chest', return_value=True) as chest:
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        chest.assert_called_once()
        self.tracker.mark_farm_success.assert_called_once()
        self.session.input.back.assert_not_called()

    def test_uncertain_home_confirmation_keeps_guard(self):
        self.mocks[2].return_value=True
        with self.assertRaisesRegex(RecoveryRequired,'anchor'): recover_attack(self.session,tracker=self.tracker)
        self.assertTrue(self.checkpoint.path.exists()); self.tracker.mark_farm_success.assert_not_called()

    def test_verified_reward_queue_can_outlast_four_minutes_after_aborted_attack(self):
        self.checkpoint.update('returning_home', deployment_possible=False,entered_opponent=True,
                               abort_end_taps=1,relaunch_attempted=True,attempts=3)
        self.session._sleep.side_effect = lambda _:setattr(self,'clock',self.clock+15)
        self.mocks[2].side_effect = lambda _:self.clock>=300
        self.nav.classifier._clan_chat_anchor_visible.side_effect = lambda _:self.clock>=300
        with patch('coc_bot.progression.home.recover_reward_summary',side_effect=lambda *_:self.clock%30==15), \
                patch('coc_bot.progression.home.recover_free_chest',return_value=True), \
                patch('coc_bot.accounts.navigation.verify_session') as identity, \
                patch('coc_bot.adb.app.AppController') as app:
            self.assertTrue(recover_attack(self.session,tracker=self.tracker))
        identity.assert_called_once()
        self.assertFalse(self.checkpoint.path.exists())
        self.tracker.mark_farm_success.assert_not_called()
        app.assert_not_called()

    def test_repeated_chest_taps_do_not_extend_stall_timeout(self):
        self.checkpoint.update('returning_home',relaunch_attempted=True,attempts=3)
        def sleep(seconds):
            if seconds == 30:
                self.assertEqual(self.clock,45)
                self.nav.classifier._clan_chat_anchor_visible.return_value = True
            self.clock += 15
        self.session._sleep.side_effect = sleep
        with patch('coc_bot.progression.home.recover_reward_summary',return_value=False), \
                patch('coc_bot.progression.home.recover_free_chest',return_value=True), \
                patch('coc_bot.accounts.navigation.verify_session') as identity, \
                patch('coc_bot.adb.app.AppController') as app:
            self.assertTrue(recover_attack(self.session,tracker=self.tracker))
        self.assertFalse(self.checkpoint.path.exists())
        self.assertEqual(self.clock,60)
        identity.assert_called_once()
        app.assert_not_called()

    def test_reward_backoff_honors_stop_and_other_pending_actions(self):
        from coc_bot.attack.recovery import _RewardQueueStalled
        self.checkpoint.update('returning_home',relaunch_attempted=True)
        for stopped in (True,False):
            with self.subTest(stopped=stopped):
                self.session.client.stop_check = lambda:stopped
                self.session._sleep.side_effect = lambda _:atomic_json(
                    self.config.data_dir/'upgrades/state.json',{'pending':{'kind':'buildings'}})
                with patch('coc_bot.attack.recovery._recover_attack',side_effect=_RewardQueueStalled) as attempt:
                    with self.assertRaises(AdbStopped if stopped else RecoveryRequired):
                        recover_attack(self.session)
                attempt.assert_called_once()
                self.session.input.tap.assert_not_called()
                self.assertTrue(self.checkpoint.path.exists())

    def test_battle_waits_then_two_results_observations_before_tap(self):
        self.mocks[3].side_effect = [True,False,False]
        self.nav.battle_completion.detect.side_effect = [None,(480,470),(480,470)]
        self.mocks[2].side_effect = [False,False,False,True]
        self.nav.classifier._clan_chat_anchor_visible.side_effect=[False,False,False,False,True]
        self.assertTrue(recover_attack(self.session,tracker=self.tracker))
        self.session.input.tap.assert_called_once_with(480,470,jitter=0)
        self.session.input.back.assert_not_called()
        self.assertGreaterEqual(self.clock,3.2)

    def test_live_battle_timeout_never_forces_return_or_replays_troops(self):
        self.mocks[3].return_value=True
        with self.assertRaises(RecoveryRequired): recover_attack(self.session,tracker=self.tracker)
        self.session.input.tap.assert_not_called(); self.session.input.back.assert_not_called()
        self.assertTrue(self.checkpoint.path.exists())

    def test_unknown_exhausts_bounded_budget_and_restart_sends_no_input(self):
        for _ in range(2):
            with self.assertRaises(RecoveryRequired): recover_attack(self.session,tracker=self.tracker)
        self.assertEqual(self.checkpoint.load()['attempts'],3)
        self.session.input.tap.assert_not_called(); self.session.input.back.assert_not_called()

    def stalled_results(self):
        self.checkpoint.update('returning_home', attempts=3)
        self.nav.classify.return_value = ScreenType.BATTLE_RESULTS
        self.nav.classifier.looks_like_results_side_silhouettes.return_value = True

    def test_stalled_results_relaunch_then_verify_account_before_completion(self):
        self.stalled_results()
        with patch('coc_bot.adb.app.AppController') as app, \
                patch('coc_bot.accounts.navigation.verify_session') as verify:
            def launch():
                self.assertTrue(self.checkpoint.load()['relaunch_attempted'])
                self.mocks[2].return_value = True
                self.session.capture.screenshot.side_effect = [AdbError('loading'), self.frame, self.frame, self.frame]
                self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, True]

            app.return_value.launch.side_effect = launch
            self.tracker.mark_farm_success.side_effect = lambda **_: verify.assert_called_once()
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        app.return_value.force_stop.assert_called_once()
        app.return_value.launch.assert_called_once()
        self.assertFalse(self.checkpoint.path.exists())
        self.session.input.tap.assert_not_called()
        self.session.input.back.assert_not_called()

    def test_unrecognized_reward_in_verified_hall_can_relaunch_once(self):
        self.checkpoint.update('returning_home', attempts=3, entered_opponent=True)
        self.nav.classify.return_value = ScreenType.UNKNOWN
        self.session.config = replace(self.config, game_load_timeout_seconds=2)
        def sleep(seconds):
            self.clock += seconds
            if seconds == 30:
                self.session.client.stop_check = lambda: True
        self.session._sleep.side_effect = sleep
        with patch('coc_bot.vision.notices.reward_reveal_visible', return_value=True), \
                patch('coc_bot.adb.app.AppController') as app:
            with self.assertRaises(AdbStopped):
                recover_attack(self.session, tracker=self.tracker)
        app.return_value.launch.assert_called_once()
        self.tracker.mark_farm_success.assert_not_called()

    def test_inactivity_reload_does_not_spend_exhausted_unknown_budget_while_loading(self):
        self.checkpoint.update('returning_home', attempts=3)
        self.session.capture.screenshot.side_effect = lambda: self.frame.copy()
        self.nav.classifier.find_reload_game_button.side_effect = [(200,300),(200,300),None,None,None]
        self.nav.donation_nav._dismiss_popup.return_value = True
        self.mocks[2].side_effect = [False,True]
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False,False,True]
        with patch('coc_bot.accounts.navigation.verify_session') as verify:
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        verify.assert_called_once()
        self.nav.donation_nav._dismiss_popup.assert_called_once()
        self.tracker.mark_farm_success.assert_called_once()

    def test_return_home_clears_store_and_defense_before_accepting_home(self):
        from coc_bot.attack.recovery import _return_notice
        from unittest.mock import call
        root = Path(__file__).parent / 'fixtures/accounts'
        store = cv2.imread(str(root / 'black-friday-notice.jpg'))
        defense = cv2.imread(str(root / 'welcome-after-defense.png'))
        close, okay = _return_notice(store), _return_notice(defense)
        self.assertEqual(close, (1096, 83))
        self.assertIsNotNone(okay)
        self.assertIsNone(_return_notice((store * .4).astype(np.uint8)))
        self.checkpoint.update('returning_home', attempts=3, reload_sent=True)
        self.session.capture.screenshot.side_effect = [store, store.copy(), defense, defense.copy(), self.frame, self.frame]
        self.mocks[2].return_value = True
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, True]
        with patch('coc_bot.accounts.navigation.verify_session') as verify:
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        self.assertEqual(self.session.input.tap.call_args_list,
                         [call(*close, jitter=0), call(*okay, jitter=0)])
        verify.assert_called_once()
        self.session.input.back.assert_not_called()
        self.assertFalse(self.checkpoint.path.exists())

    def test_expired_verified_deployment_handles_a_return_dialog_before_verifying_identity(self):
        from coc_bot.attack.recovery import can_recover_returning_attack, _return_notice
        first = time.time() - 3600
        journal = self.config.data_dir/'debug/attack-executions'/('e'*32+'.jsonl')
        journal.parent.mkdir(parents=True)
        events = [
            dict(event='started', at=first-8),
            dict(event='deployment_verified', at=first+5),
            dict(event='finished', at=first+6, success=True, uncertain_tap=False, verified_taps=1,
                 first_attempt_at=first, first_deploy_at=first),
        ]
        journal.write_text(''.join(json.dumps(e)+'\n' for e in events))
        self.checkpoint.update('deployment_finished', at=first-20, entered_opponent=True,
                               first_attempt_at=first, journal=journal.name)
        self.assertFalse(can_recover_returning_attack(replace(self.config, farm_battle_timeout_seconds=7200)))
        self.assertTrue(can_recover_returning_attack(self.config))
        defense = cv2.imread(str(Path(__file__).parent/'fixtures/accounts/welcome-after-defense.png'))
        self.session.capture.screenshot.side_effect = [defense, defense.copy(), self.frame, self.frame]
        self.mocks[2].return_value = True
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, True]
        def identity(*args):
            self.assertEqual(self.checkpoint.load()['phase'], 'deployment_finished')
            self.tracker.mark_farm_success.assert_not_called()
            self.session.input.tap.assert_called_once_with(*_return_notice(defense), jitter=0)
        with patch('coc_bot.accounts.navigation.verify_session', side_effect=identity) as verify:
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        verify.assert_called_once()
        self.nav.donation_nav.ensure_clan_chat.assert_called_once()
        self.tracker.mark_farm_success.assert_called_once()
        self.assertFalse(self.checkpoint.path.exists())

    def test_changing_store_notice_never_confirms_the_same_x_or_retries(self):
        from test_home_popup_recovery import cosmetics, pick_rewards
        one, two = cosmetics(), pick_rewards()
        self.checkpoint.update('returning_home')
        with patch('coc_bot.adb.app.AppController') as app:
            for other in (two, one):
                self.session.capture.screenshot.side_effect = [one, other]
                with self.assertRaisesRegex(RecoveryRequired, 'could not be verified'):
                    recover_attack(self.session, tracker=self.tracker)
            app.assert_not_called()
        self.assertNotIn('notice_taps', self.checkpoint.load())
        self.session.input.tap.assert_not_called()
        self.tracker.mark_farm_success.assert_not_called()

    def test_announcement_is_reserved_before_input_and_cannot_repeat_after_restart(self):
        from test_home_popup_recovery import cosmetics
        image = cosmetics()
        self.checkpoint.update('returning_home')
        self.session.capture.screenshot.side_effect = image.copy
        def reserved(*args, **kwargs):
            self.assertEqual(self.checkpoint.load()['closed_announcements'], ['complete_set'])
        self.session.input.tap.side_effect = reserved
        with patch('coc_bot.adb.app.AppController') as app:
            for _ in range(2):
                self.nav.donation_nav = Mock()  # A new worker loses its in-memory notice history.
                with self.assertRaisesRegex(RecoveryRequired, 'persisted'):
                    recover_attack(self.session, tracker=self.tracker)
            app.assert_not_called()
        self.session.input.tap.assert_called_once_with(1586, 120, jitter=0)
        self.assertEqual(self.checkpoint.load()['notice_taps'], 1)
        self.tracker.mark_farm_success.assert_not_called()

    def test_new_payment_during_verified_announcement_blocks_close(self):
        from test_home_popup_recovery import cosmetics
        image = cosmetics()
        self.checkpoint.update('returning_home')
        def captures():
            yield image
            atomic_json(self.config.data_dir/'upgrades/state.json', {'pending': {'phase': 'paying'}})
            yield image.copy()
        self.session.capture.screenshot.side_effect = captures()
        with self.assertRaisesRegex(RecoveryRequired, 'pending action'):
            recover_attack(self.session, tracker=self.tracker)
        self.assertNotIn('notice_taps', self.checkpoint.load())
        self.session.input.tap.assert_not_called()
        self.tracker.mark_farm_success.assert_not_called()

    def test_return_from_search_never_taps_through_a_new_popup(self):
        from test_home_popup_recovery import unknown_popup
        self.checkpoint.update('matchmaking', deployment_possible=False)
        popup = unknown_popup()
        self.session.capture.screenshot.side_effect = [self.frame, popup, popup.copy()]
        with patch('coc_bot.vision.opponent_search.search_return_button', return_value=(400, 340)):
            with self.assertRaises(RecoveryRequired):
                recover_attack(self.session, tracker=self.tracker)
        self.assertNotIn('search_cancel_sent', self.checkpoint.load())
        self.session.input.tap.assert_not_called()
        self.session.input.back.assert_not_called()

    def test_exhausted_store_notice_cannot_restart_from_a_repeated_capture(self):
        store = cv2.imread(str(Path(__file__).parent / 'fixtures/accounts/black-friday-notice.jpg'))
        self.checkpoint.update('returning_home', attempts=3, notice_taps=6)
        self.session.capture.screenshot.return_value = store
        with patch('coc_bot.adb.app.AppController') as app:
            with self.assertRaisesRegex(RecoveryRequired, 'independent screenshots'):
                recover_attack(self.session)
            app.assert_not_called()
        self.session.input.tap.assert_not_called()
        self.assertNotIn('relaunch_attempted', self.checkpoint.load())

    def test_stuck_store_notice_can_relaunch_only_once(self):
        store = cv2.imread(str(Path(__file__).parent / 'fixtures/accounts/black-friday-notice.jpg'))
        self.checkpoint.update('returning_home', attempts=3, notice_taps=6)
        self.session.capture.screenshot.side_effect = store.copy
        self.session.config = replace(self.config, game_load_timeout_seconds=1)
        with patch('coc_bot.adb.app.AppController') as app, \
                patch('coc_bot.progression.home.recover_home_overlay', return_value=True):
            for _ in range(2):
                with self.assertRaises(RecoveryRequired):
                    recover_attack(self.session)
        app.return_value.launch.assert_called_once()
        self.session.input.tap.assert_not_called()
        self.assertTrue(self.checkpoint.path.exists())

    def unknown_village_popup(self):
        frame = cv2.imread(str(Path(__file__).parent / 'fixtures/accounts/hammer-jam.png'))
        frame[636:950, 300:1560] = 35  # New artwork and buttons, same shaded village.
        self.nav.classifier.find_reload_game_button.return_value = None
        self.nav.classifier.looks_like_live_replay.return_value = False
        self.nav.classifier.looks_like_surrender_dialog.return_value = False
        self.checkpoint.update('returning_home', attempts=3, entered_opponent=True)
        self.session.capture.screenshot.side_effect = frame.copy
        self.session.config = replace(self.config, game_load_timeout_seconds=2)
        return frame

    def test_unknown_village_popup_reloads_before_home_even_with_exhausted_attempts(self):
        self.unknown_village_popup()
        self.mocks[2].return_value = True  # Build can show through the card.
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, True]
        journal = self.checkpoint.load()['id']
        with patch('coc_bot.adb.app.AppController') as app, \
                patch('coc_bot.accounts.navigation.verify_session') as verify, \
                patch('coc_bot.progression.home.recover_home_overlay', return_value=False):
            def launch():
                self.assertTrue(self.checkpoint.load()['relaunch_attempted'])
                self.session.capture.screenshot.side_effect = None
                self.session.capture.screenshot.return_value = self.frame
            app.return_value.launch.side_effect = launch
            self.tracker.mark_farm_success.side_effect = lambda **_: verify.assert_called_once()
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        app.return_value.force_stop.assert_called_once()
        app.return_value.launch.assert_called_once()
        self.tracker.mark_farm_success.assert_called_once_with(attack_id=journal)
        self.session.input.tap.assert_not_called()
        self.session.input.back.assert_not_called()
        self.assertFalse(self.checkpoint.path.exists())

    def test_persistent_unknown_popup_cannot_loop_or_complete_attack(self):
        self.unknown_village_popup()
        self.mocks[2].return_value = True
        with patch('coc_bot.adb.app.AppController') as app, \
                patch('coc_bot.progression.home.recover_home_overlay', return_value=False):
            for _ in range(2):
                with self.assertRaises(RecoveryRequired):
                    recover_attack(self.session, tracker=self.tracker)
        app.return_value.force_stop.assert_called_once()
        app.return_value.launch.assert_called_once()
        self.assertTrue(self.checkpoint.load()['relaunch_attempted'])
        self.tracker.mark_farm_success.assert_not_called()
        self.session.input.tap.assert_not_called()
        self.session.input.back.assert_not_called()

    def test_vanishing_popup_rechecks_home_without_restarting_or_tapping(self):
        popup = self.unknown_village_popup()
        self.session.capture.screenshot.side_effect = [popup, self.frame, self.frame, self.frame]
        self.mocks[2].return_value = True
        self.nav.classifier._clan_chat_anchor_visible.side_effect = [False, True]
        with patch('coc_bot.adb.app.AppController') as app, \
                patch('coc_bot.progression.home.recover_home_overlay', return_value=False):
            self.assertTrue(recover_attack(self.session, tracker=self.tracker))
        app.assert_not_called()
        self.session.input.tap.assert_not_called()

    def test_new_payment_or_stop_between_popup_observations_prevents_restart(self):
        popup = self.unknown_village_popup()
        for case in ('stop', 'payment'):
            with self.subTest(case=case), patch('coc_bot.adb.app.AppController') as app, \
                    patch('coc_bot.progression.home.recover_home_overlay', return_value=False):
                self.session.client.stop_check = Mock(return_value=False)
                def captures():
                    yield popup
                    if case == 'stop':
                        self.session.client.stop_check.return_value = True
                    else:
                        atomic_json(self.config.data_dir/'upgrades/state.json', {'pending': {'phase': 'paying'}})
                    yield popup.copy()
                self.session.capture.screenshot.side_effect = captures()
                with self.assertRaises(AdbStopped if case == 'stop' else RecoveryRequired):
                    recover_attack(self.session, tracker=self.tracker)
                app.assert_not_called()
                self.assertNotIn('relaunch_attempted', self.checkpoint.load())
                self.tracker.mark_farm_success.assert_not_called()

    def test_relaunch_timeout_preserves_receipt_and_does_not_retry(self):
        self.stalled_results()
        self.session.config = replace(self.config, game_load_timeout_seconds=2)
        with patch('coc_bot.adb.app.AppController') as app, \
                patch('coc_bot.progression.home.recover_home_overlay'):
            with self.assertRaisesRegex(RecoveryRequired, 'relaunched but Home'):
                recover_attack(self.session, tracker=self.tracker)
            with self.assertRaises(RecoveryRequired):
                recover_attack(self.session, tracker=self.tracker)
        app.return_value.force_stop.assert_called_once()
        self.assertEqual(self.checkpoint.load()['phase'], 'returning_home')
        self.tracker.mark_farm_success.assert_not_called()

    def test_relaunch_requires_results_on_fresh_frame(self):
        self.stalled_results()
        self.nav.classify.side_effect = [ScreenType.BATTLE_RESULTS, ScreenType.BATTLE]
        with patch('coc_bot.adb.app.AppController') as app, self.assertRaises(RecoveryRequired):
            recover_attack(self.session, tracker=self.tracker)
        app.assert_not_called()

    def test_pending_upgrade_blocks_relaunch(self):
        self.stalled_results()
        atomic_json(self.config.data_dir/'upgrades/state.json', {'pending': {'id': 'upgrade'}})
        with patch('coc_bot.adb.app.AppController') as app, self.assertRaises(RecoveryRequired):
            recover_attack(self.session, tracker=self.tracker)
        app.assert_not_called()

    def test_startup_recovers_returning_attack_before_starting_worker(self):
        from coc_bot.bot import DonationBot

        self.stalled_results()
        bot = Mock()
        bot.config = self.config
        bot.should_stop.return_value = False
        for phase in ('returning_home', 'matchmaking'):
            with self.subTest(phase=phase):
                self.checkpoint.update(phase, deployment_possible=phase=='returning_home', entered_opponent=False)
                bot.reset_mock()
                with patch('coc_bot.attack.planned_farmer.context', return_value=self.session), \
                        patch('coc_bot.attack.recovery.recover_attack') as recover, \
                        patch('coc_bot.vision.recorder.stop'):
                    recover.side_effect = lambda *args, **kwargs: bot._run_inner.assert_not_called()
                    DonationBot.run_owned(bot)
                recover.assert_called_once_with(self.session, tracker=bot.tracker, verify_account=True)
                bot._run_inner.assert_called_once()

    def test_generic_screen_labels_never_authorize_back(self):
        self.nav.classify.return_value='matchmaking'
        self.nav._attack_menu_open.return_value=True
        with self.assertRaises(RecoveryRequired): recover_attack(self.session,tracker=self.tracker)
        self.session.input.back.assert_not_called()

    def test_manual_home_after_exhausted_budget_can_finish(self):
        self.checkpoint.update(attempts=3)
        self.mocks[2].return_value=True
        self.nav.classifier._clan_chat_anchor_visible.side_effect=[False,True]
        self.assertTrue(recover_attack(self.session,tracker=self.tracker))

    def test_verified_army_page_can_cancel_without_attacking(self):
        self.mocks[5].side_effect=[(800,470),None]
        self.mocks[2].side_effect=[False,True]
        self.nav.classifier._clan_chat_anchor_visible.side_effect=[False,False,True]
        self.assertTrue(recover_attack(self.session,tracker=self.tracker))
        self.session.input.back.assert_called_once(); self.session.input.tap.assert_not_called()

    def test_stop_preserves_checkpoint_and_sends_no_cleanup_input(self):
        self.session.client.stop_check=lambda:True
        with self.assertRaises(AdbStopped): recover_attack(self.session,tracker=self.tracker)
        self.session.input.tap.assert_not_called(); self.session.input.back.assert_not_called()
        self.assertTrue(self.checkpoint.path.exists())

    def test_camera_restore_failure_preserves_checkpoint(self):
        self.mocks[2].return_value=True
        self.mocks[1].side_effect=ValueError('camera failed')
        with self.assertRaisesRegex(ValueError,'camera failed'): recover_attack(self.session,tracker=self.tracker)
        self.assertTrue(self.checkpoint.path.exists())

    def test_old_camera_marker_is_migrated_without_replaying_plan(self):
        self.checkpoint.path.unlink()
        atomic_json(self.checkpoint.path.with_name('camera-pending.json'),{'device':'test','at':0})
        self.mocks[2].return_value=True
        self.nav.classifier._clan_chat_anchor_visible.side_effect=[False,True]
        self.assertTrue(recover_attack(self.session,tracker=self.tracker))
        self.tracker.mark_farm_success.assert_called_once()

    def test_automatic_endpoint_fallback_is_not_available_to_legacy_sequences(self):
        self.mocks[2].return_value=True
        self.mocks[1].side_effect=ValueError('Camera restoration did not converge')
        self.session.config=replace(self.config,farm_engine='sequence')
        with patch('coc_bot.attack.recovery.accept_home_zoom_limit') as endpoint:
            with self.assertRaises(ValueError):recover_attack(self.session,tracker=self.tracker)
        endpoint.assert_not_called()

    def test_nearby_endpoint_preserves_reference_and_blocks_fixed_sequence(self):
        root=self.config.data_dir/'attack-planner'
        cv2.imwrite(str(root/'camera-before.png'),self.frame)
        atomic_json(root/'camera-pending.json',{'device':'test'})
        self.mocks[2].return_value=True
        with patch('coc_bot.attack.camera.compare_camera',side_effect=[
                {'verified':True,'scale':1.043},{'verified':True,'scale':1.0001},
                {'verified':True,'scale':1.043}]),patch('coc_bot.adb.multitouch.Multitouch') as touch:
            self.assertTrue(accept_home_zoom_limit(self.session))
        touch.return_value.__enter__.return_value.pinch.assert_called_once_with()
        self.assertTrue((root/'camera-legacy-blocked.json').exists())
        self.assertEqual((root/'camera-legacy-before.png').read_bytes(),(root/'camera-before.png').read_bytes())
        self.assertFalse((root/'camera-pending.json').exists())
        self.assertTrue(self.checkpoint.path.exists())

    def test_changing_zoom_or_large_difference_cannot_be_accepted_as_endpoint(self):
        root=self.config.data_dir/'attack-planner'
        cv2.imwrite(str(root/'camera-before.png'),self.frame)
        atomic_json(root/'camera-pending.json',{'device':'test'})
        self.mocks[2].return_value=True
        for readings in ([{'verified':True,'scale':1.15}],
                         [{'verified':True,'scale':1.043},{'verified':True,'scale':.9},
                          {'verified':True,'scale':.94}]):
            with patch('coc_bot.attack.camera.compare_camera',side_effect=readings), \
                    patch('coc_bot.adb.multitouch.Multitouch'):
                self.assertFalse(accept_home_zoom_limit(self.session))
        self.assertTrue((root/'camera-pending.json').exists())
        self.assertFalse((root/'camera-legacy-blocked.json').exists())

    def prepare_remap(self):
        self.session.config = replace(self.config, farm_engine='automatic')
        root = self.config.data_dir/'attack-planner'
        cv2.imwrite(str(root/'camera-before.png'), self.frame)
        atomic_json(root/'camera-pending.json', {'device':'test'})
        self.mocks[2].return_value = True
        return root

    def test_stable_automatic_camera_preserves_legacy_and_attack_guards(self):
        root = self.prepare_remap()
        with patch('coc_bot.attack.camera.compare_camera', return_value={
                'verified':True, 'transform':[[1,0,0],[0,1,0]]}):
            self.assertTrue(accept_automatic_home_camera(self.session))
        self.assertFalse((root/'camera-pending.json').exists())
        self.assertTrue((root/'camera-legacy-blocked.json').exists())
        self.assertEqual((root/'camera-legacy-before.png').read_bytes(), (root/'camera-before.png').read_bytes())
        self.assertTrue(self.checkpoint.path.exists())  # not yet confirmed chat
        self.tracker.mark_farm_success.assert_not_called()
        self.session.input.tap.assert_not_called()
        self.session.input.swipe.assert_not_called()

    def test_remap_rejects_moving_missing_foreign_and_nonautomatic_views(self):
        root = self.prepare_remap()
        for matrix in (None, [[1,0,30],[0,1,0]], [[1.02,0,0],[0,1.02,0]], [[float('nan'),0,0],[0,1,0]]):
            with patch('coc_bot.attack.camera.compare_camera', return_value={'verified':True,'transform':matrix}):
                self.assertFalse(accept_automatic_home_camera(self.session))
        self.mocks[2].return_value = False
        self.assertFalse(accept_automatic_home_camera(self.session))
        self.mocks[2].return_value = True
        atomic_json(root/'camera-pending.json', {'device':'other'})
        self.assertFalse(accept_automatic_home_camera(self.session))
        self.session.config = replace(self.config, farm_engine='sequence')
        self.assertFalse(accept_automatic_home_camera(self.session))
        self.assertTrue((root/'camera-pending.json').exists())
        self.assertFalse((root/'camera-legacy-blocked.json').exists())

    def test_stop_between_remap_observations_preserves_all_guards(self):
        root = self.prepare_remap()
        stopped = [False]
        self.session.client.stop_check = lambda:stopped[0]
        self.session._sleep.side_effect = lambda _: stopped.__setitem__(0, True)
        with self.assertRaises(AdbStopped): accept_automatic_home_camera(self.session)
        self.assertTrue((root/'camera-pending.json').exists())
        self.assertTrue(self.checkpoint.path.exists())

    def test_existing_legacy_reference_is_never_replaced(self):
        root = self.prepare_remap()
        cv2.imwrite(str(root/'camera-legacy-before.png'), self.frame+50)
        old = (root/'camera-legacy-before.png').read_bytes()
        atomic_json(root/'camera-legacy-blocked.json', {'device':'test','reason':'earlier reference'})
        with patch('coc_bot.attack.camera.compare_camera', return_value={
                'verified':True, 'transform':[[1,0,0],[0,1,0]]}):
            self.assertTrue(accept_automatic_home_camera(self.session))
        self.assertEqual((root/'camera-legacy-before.png').read_bytes(), old)
        self.assertEqual(json.loads((root/'camera-legacy-blocked.json').read_text())['reason'], 'earlier reference')

    def test_unmatched_restore_uses_fallback_but_explicit_legacy_restore_does_not(self):
        self.prepare_remap()
        # Use the real restore entry point, not setUp's orchestration mock.
        self.patches[1].stop()
        from coc_bot.attack.planned_farmer import restore_camera
        with patch('coc_bot.attack.planned_farmer.compare_camera',return_value={'verified':False}), \
                patch('coc_bot.attack.planned_farmer.compare_zoom',return_value={'verified_zoom':False}), \
                patch('coc_bot.attack.planned_farmer.compare_home_zoom',return_value={'verified_zoom':False}), \
                patch('coc_bot.adb.multitouch.Multitouch'), \
                patch('coc_bot.attack.recovery.accept_automatic_home_camera',return_value=True) as accept:
            self.assertTrue(restore_camera(self.session))
            accept.assert_called_once_with(self.session)
            accept.reset_mock()
            with self.assertRaisesRegex(ValueError,'Could not match'):
                restore_camera(self.session,legacy=True)
            accept.assert_not_called()
