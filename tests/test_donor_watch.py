import unittest
from pathlib import Path
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch

from coc_bot.accounts.watch import DonorWatch
from coc_bot.bot import DonationBot


class DonorWatchTests(unittest.TestCase):
    def test_maintenance_does_not_complete_chat_window(self):
        now=[0]
        watch=DonorWatch(lambda:now[0])
        now[0]=300  # A Builder Base visit, without any chat.
        self.assertFalse(watch.ready(300))
        self.assertFalse(watch.funded())
        now[0]=600;watch.credit(300)
        self.assertFalse(watch.ready(300))  # Still below the two-to-one ratio.
        now[0]=900;watch.credit(300)
        self.assertTrue(watch.ready(300))

    def test_travel_and_other_accounts_are_repaid_before_more_maintenance(self):
        now=[0];watch=DonorWatch(lambda:now[0])
        now[0]=300;watch.credit(300)
        now[0]=500;watch.begin_visit()  # Travel and another account's checklist.
        self.assertFalse(watch.funded())
        self.assertFalse(watch.ready(300))  # Earlier chat cannot finish this visit.
        now[0]=600;watch.credit(100)
        self.assertTrue(watch.funded())
        self.assertFalse(watch.ready(300))
        now[0]=800;watch.credit(200)
        self.assertTrue(watch.ready(300))

    def test_invalid_credit_and_new_session_cannot_inherit_watch_time(self):
        now=[0];watch=DonorWatch(lambda:now[0])
        for invalid in (-1,True,float('nan'),float('inf'),'300'):
            watch.credit(invalid)
        self.assertEqual(watch.seconds,0)
        now[0]=10;watch.credit(100)
        self.assertEqual(watch.seconds,10)
        self.assertFalse(DonorWatch(lambda:now[0]).ready(300))

    def test_only_verified_chat_ticks_earn_time(self):
        for verified in (True,False):
            bot=DonationBot.__new__(DonationBot)
            bot._state='scan_chat';bot._stop_requested=False
            bot.should_stop=lambda:False
            bot.config=SimpleNamespace(scan_interval_ms=(0,0))
            bot._do_scan_chat=Mock(return_value=verified)
            bot._fleet_chat_seconds=Mock();bot.tracker=Mock()
            with patch('coc_bot.bot.time.monotonic',side_effect=[10,13]),\
                 patch('coc_bot.bot.interrupted_sleep',return_value=False):
                bot._chat_tick()
            if verified:bot._fleet_chat_seconds.assert_called_once_with(3)
            else:bot._fleet_chat_seconds.assert_not_called()

    def test_failed_or_interrupted_chat_does_not_earn_time(self):
        bot=DonationBot.__new__(DonationBot)
        bot._state='scan_chat';bot._stop_requested=False
        bot.should_stop=lambda:True
        bot.config=SimpleNamespace(scan_interval_ms=(0,0))
        bot._do_scan_chat=Mock(return_value=True)
        bot._fleet_chat_seconds=Mock();bot.tracker=Mock()
        with patch('coc_bot.bot.interrupted_sleep',return_value=True):bot._chat_tick()
        bot._fleet_chat_seconds.assert_not_called()
        bot._do_scan_chat.side_effect=ValueError('unverified')
        with self.assertRaises(ValueError):bot._chat_tick()
        bot._fleet_chat_seconds.assert_not_called()


class DaytimeIdleAttackTests(unittest.TestCase):
    def setUp(self):
        self.bot = bot = DonationBot.__new__(DonationBot)
        bot._daytime_quiet_since = None
        bot._state = 'scan_chat'
        bot._stop_requested = False
        bot.config = SimpleNamespace(scan_interval_ms=(0,0))
        bot.capture = Mock()
        bot.navigator = Mock()
        bot.chat_monitor = Mock()
        bot.chat_monitor.find_donate_request.return_value = None
        bot.navigator.seek_donation_requests_step.return_value = 'none'
        bot.tracker = Mock()
        bot._set_state = lambda state: setattr(bot, '_state', state)
        bot._maybe_save_debug = Mock()
        bot._ensure_chat_open = Mock(return_value=True)
        bot._should_handle_request = Mock(return_value=True)
        bot._fleet_donation_watch = Mock(return_value=True)
        bot.should_stop = Mock(return_value=False)
        bot._maybe_run_farm = Mock()
        self.now = 0
        patches = ExitStack()
        self.addCleanup(patches.close)
        patches.enter_context(patch('coc_bot.bot.time.monotonic', side_effect=lambda:self.now))
        patches.enter_context(patch('coc_bot.bot.interrupted_sleep', return_value=False))
        from coc_bot.donation.chat_check import peek_requests
        self.real_peek = peek_requests
        self.peek = patches.enter_context(patch('coc_bot.donation.chat_check.peek_requests', return_value=None))

    def tick(self, seconds):
        self.now = seconds
        self.bot._daytime_donor_tick()

    def test_one_attack_after_ten_minutes_then_fresh_wait(self):
        self.tick(0)
        self.tick(599)
        self.bot._maybe_run_farm.assert_not_called()
        self.tick(600)
        self.tick(800)
        self.tick(1399)
        self.bot._maybe_run_farm.assert_called_once_with(daytime_idle=True)
        self.tick(1400)
        self.assertEqual(self.bot._maybe_run_farm.call_count, 2)

    def test_last_check_prioritizes_new_request(self):
        self.tick(0)
        self.peek.return_value = object()
        self.tick(600)
        self.assertEqual(self.bot._state, 'open_donation')
        self.assertIs(self.bot._pending_request, self.peek.return_value)
        self.assertIsNone(self.bot._daytime_quiet_since)
        self.bot._maybe_run_farm.assert_not_called()

    def test_unknown_chat_and_request_found_after_jump_reset_clock(self):
        self.tick(0)
        self.bot.navigator.seek_donation_requests_step.return_value = 'jump'
        self.bot.chat_monitor.find_donate_request.side_effect = [None, object()]
        self.tick(600)
        self.assertEqual(self.bot._state, 'open_donation')
        self.assertIsNone(self.bot._daytime_quiet_since)
        self.bot._state = 'scan_chat'
        self.bot.chat_monitor.find_donate_request.side_effect = None
        self.tick(700)
        self.bot.navigator.classifier._clan_chat_anchor_visible.return_value = False
        self.tick(1300)
        self.assertIsNone(self.bot._daytime_quiet_since)
        self.peek.assert_not_called()
        self.bot._maybe_run_farm.assert_not_called()

    def test_mid_window_request_cancels_timer(self):
        self.tick(0)
        self.bot.chat_monitor.find_donate_request.return_value = object()
        self.tick(580)
        self.assertEqual(self.bot._state, 'open_donation')
        self.assertIsNone(self.bot._daytime_quiet_since)
        self.peek.assert_not_called()
        self.bot._maybe_run_farm.assert_not_called()

    def test_quiet_time_cannot_override_farm_safeguards(self):
        bot = self.bot
        for enabled, calibrated, dry, retry in ((False, True, False, 0),
                (True, False, False, 0), (True, True, True, 0), (True, True, False, 60)):
            bot.config = SimpleNamespace(farm_enabled=enabled, farm_calibrated=calibrated, dry_run=dry)
            bot._farm_fail_cooldown_until = retry
            self.assertFalse(DonationBot._maybe_run_farm(bot, daytime_idle=True))

    def test_empty_jump_destination_does_not_prevent_idle_attack(self):
        self.tick(0)
        self.bot.navigator.seek_donation_requests_step.return_value = 'jump'
        self.tick(600)
        self.bot._maybe_run_farm.assert_called_once_with(daytime_idle=True)

    def test_real_king_war_chat_at_daytime_farm_boundary(self):
        import cv2
        from coc_bot.config import load_config
        from coc_bot.donation.chat_monitor import ChatMonitor
        from coc_bot.donation.navigator import Navigator
        # Restore the production peek for this replay. Only time and device I/O
        # are simulated. Both images came from King War's retained chat frames.
        self.peek.side_effect = self.real_peek
        root = Path(__file__).parent/'fixtures/requests'
        quiet, request = [cv2.imread(str(root/f'donor-chat-{name}.png')) for name in ('quiet','request')]
        bot = self.bot
        bot.config = load_config()
        bot.config.templates_dir = root
        bot.config.templates = {'clan_chat':'clan_chat.png', 'donate_button':'donate_button.png'}
        bot.config.rois = {'chat_requests':[.247706422,.153625954,.109012412,.69942748]}
        bot.config.scan_interval_ms = (0,0)
        inputs = Mock()
        inputs.client.stop_check = lambda:False
        bot.navigator = Navigator(bot.config,bot.capture,inputs)
        bot.chat_monitor = ChatMonitor(bot.config,bot.capture,inputs)
        bot.capture.screenshot.return_value = quiet
        self.tick(0)
        self.tick(599)
        bot._maybe_run_farm.assert_not_called()
        self.tick(600)
        bot._maybe_run_farm.assert_called_once_with(daytime_idle=True)
        self.tick(601)
        # A request arrives between the ordinary two-frame scan and final peek.
        bot._state = 'scan_chat'
        bot.capture.screenshot.side_effect = [quiet,quiet,request]
        self.tick(1201)
        self.assertEqual(bot._state,'open_donation')
        self.assertEqual(bot._maybe_run_farm.call_count,1)
        inputs.tap.assert_not_called()
