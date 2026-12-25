from pathlib import Path
from datetime import datetime, timezone
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from contextlib import nullcontext

from coc_bot.accounts.store import AccountStore, write
from coc_bot.accounts.rotation import AccountFleet, RotationStore, daytime_donation_watch
from coc_bot.control.lifecycle import RunOptions
from coc_bot.bot import DonationBot


class TaskRotationTests(TestCase):
    def setUp(self):
        temp=TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.store=AccountStore(temp.name)
        self.accounts=[dict(id=c*32,tag=tag,nickname=c,original=i==0,
                           roles=['donating','farming'] if i==0 else ['farming','upgrading'])
                       for i,(c,tag) in enumerate(zip('abc',('#PYLQG','#YQGRJPC2L','#PQLYCG')))]
        write(self.store.path,dict(version=1,active=self.accounts[0]['id'],pending=None,accounts=self.accounts))
        self.rotation=RotationStore(self.store)
        self.rotation.configure(enabled=True,primary_id=self.accounts[0]['id'],task_driven=True,
                                watch_seconds=900,visit_seconds=180,interval_seconds=1800)
        self.now=1000

    def fleet(self,index=0):
        fleet=AccountFleet(self.store,RunOptions(),clock=lambda:self.now)
        fleet._clan_checked=True;fleet._chat_due=False
        fleet.current=SimpleNamespace(config=SimpleNamespace(data_dir=self.store.profile(self.accounts[index])/'data'),
            tracker=SimpleNamespace(state=SimpleNamespace(last_completed_attack_id=None)),
            _visit=SimpleNamespace(complete=lambda:False,order=lambda:('farm',)),
            _visit_chat_pending=False,_farm_chat_check_due=False,capture=Mock())
        return fleet

    def test_donor_yields_without_chat_quota_and_secondary_goes_directly_to_next(self):
        fleet=self.fleet()
        self.assertTrue(fleet._checkpoint(self.accounts[0],800))
        self.assertEqual(fleet._next,self.accounts[1]['id'])
        self.assertEqual(fleet._watch.seconds,0)
        self.rotation.complete(self.accounts[0]['id'],1000,200,suspended=True)
        fleet=self.fleet(1)
        self.assertTrue(fleet._checkpoint(self.accounts[1],800))
        self.assertEqual(fleet._next,self.accounts[2]['id'])
        self.rotation.complete(self.accounts[1]['id'],1001,200,suspended=True)
        self.rotation.complete(self.accounts[2]['id'],1002,200,suspended=True)
        self.assertEqual(self.rotation.next_account(1003,current_id=self.accounts[2]['id'])['id'],self.accounts[0]['id'])

    def test_donation_watch_uses_chicago_boundaries_and_daylight_saving_time(self):
        self.rotation.configure(enabled=True, primary_id=self.accounts[0]['id'],
                                daytime_donation_watch=True)
        state = self.rotation.load()
        for utc_time, expected in (
            ('2026-11-11T12:59:59', False), ('2026-11-11T13:00:00', True),
            ('2026-11-12T03:59:59', True), ('2026-11-12T04:00:00', False),
            ('2026-07-01T11:59:59', False), ('2026-07-01T12:00:00', True),
        ):
            now = datetime.fromisoformat(utc_time).replace(tzinfo=timezone.utc).timestamp()
            self.assertEqual(daytime_donation_watch(state, now), expected)

    def test_overdue_lab_check_runs_before_attack_handoff_and_respects_navigation_backoff(self):
        self.rotation.configure(enabled=True, primary_id=self.accounts[0]['id'],
                                attack_target_per_hour=3)
        account = self.accounts[1]
        self.rotation.record_farming(account['id'], self.now, completed=True)
        fleet = self.fleet(1)
        fleet.current.config.upgrade_research_enabled = True
        self.assertFalse(fleet._checkpoint(account, self.now - 200))
        write(fleet.current.config.data_dir / 'upgrades/maintenance.json',
              {'navigation_retry_at': self.now + 900})
        self.assertTrue(fleet._checkpoint(account, self.now - 200))

    def test_paced_handoff_allows_a_due_obstacle_check_even_with_an_expired_visit(self):
        self.rotation.configure(enabled=True, primary_id=self.accounts[0]['id'], attack_target_per_hour=3)
        for index, village in ((0, 'home'), (1, 'builder')):
            fleet = self.fleet(index)
            account = self.accounts[index]
            self.rotation.record_farming(account['id'], self.now, completed=True)
            fleet.current._scheduled_obstacle = Mock(side_effect=[village, None])
            self.assertFalse(fleet._checkpoint(account, self.now - 200))
            self.assertTrue(fleet._checkpoint(account, self.now - 200))

    def test_pets_get_an_independent_turn_on_donor_and_farming_profiles(self):
        self.rotation.configure(enabled=True, primary_id=self.accounts[0]['id'],
                                attack_target_per_hour=3)
        for index in (0, 1):
            with self.subTest(index=index):
                account = self.accounts[index]
                self.rotation.record_farming(account['id'], self.now, completed=True)
                fleet = self.fleet(index)
                cfg = fleet.current.config
                cfg.upgrade_pets_enabled = cfg.upgrade_research_enabled = True
                cfg.upgrade_buildings_enabled = True
                path = cfg.data_dir / 'upgrades/maintenance.json'
                saved = {'remaining': ['buildings'], 'categories': {
                    'buildings': {'at': self.now}, 'research': {'at': self.now},
                    'pets': {'at': self.now - 1800}}}
                write(path, saved)
                self.assertEqual(fleet._scheduled_upgrade(), 'pets')
                self.assertFalse(fleet._checkpoint(account, self.now - 200))
                write(path, saved | {'navigation_retry_at': self.now + 1})
                self.assertIsNone(fleet._scheduled_upgrade())
                write(path, saved)
                cfg.dry_run = True
                self.assertIsNone(fleet._scheduled_upgrade())
                cfg.dry_run = False
                cfg.upgrade_pets_enabled = False
                self.assertIsNone(fleet._scheduled_upgrade())
                cfg.upgrade_pets_enabled = True
                saved['categories']['pets']['at'] += 1
                write(path, saved)
                self.assertTrue(fleet._checkpoint(account, self.now - 200))

    def test_pet_turn_precedes_paced_farm_without_advancing_paused_checklist(self):
        bot = DonationBot.__new__(DonationBot)
        bot._stop_requested = bot._farm_requested = bot._visit_chat_pending = False
        bot._state = 'scan_chat'
        bot._fleet_task_driven = bot._visit_request_checked = True
        bot._visit = Mock()
        bot._fleet_work_order = lambda: ('farm',)
        bot._fleet_farm_due = lambda: True
        bot._fleet_scheduled_upgrade = Mock(return_value='pets')
        bot.config = SimpleNamespace(data_dir=Path(self.store.root)/'empty', donation_enabled=True)
        bot.should_stop = bot._settings_stop_ready = lambda: False
        bot._check_watchdog = bot._maybe_anti_idle = Mock()
        bot.tracker = Mock()
        bot.capture = bot.nav_input = bot.navigator = Mock()
        bot._maybe_run_upgrades = Mock(return_value=True)
        bot._maybe_run_farm = Mock()
        bot._fleet_donation_watch = lambda: True
        bot._daytime_donor_tick = Mock()
        bot._loop_tick()
        bot._daytime_donor_tick.assert_called_once()
        bot._fleet_scheduled_upgrade.assert_not_called()
        bot._fleet_donation_watch = lambda: False
        bot._loop_tick()
        bot._maybe_run_upgrades.assert_called_once_with(only_kind='pets')
        bot._visit.finish_step.assert_not_called()
        bot._maybe_run_farm.assert_not_called()
        self.assertTrue(bot._visit_chat_pending)

    def test_daytime_handoff_goes_to_donor_and_waits_for_pending_upgrade(self):
        self.rotation.configure(enabled=True, primary_id=self.accounts[0]['id'],
                                daytime_donation_watch=True)
        self.now = datetime(2026, 11, 11, 18, tzinfo=timezone.utc).timestamp()
        donor = self.fleet()
        self.assertFalse(donor._checkpoint(self.accounts[0], self.now - 500))
        visitor = self.fleet(1)
        pending = visitor.current.config.data_dir / 'upgrades/state.json'
        write(pending, {'pending': {'cost': 100}})
        self.assertFalse(visitor._checkpoint(self.accounts[1], self.now - 500))
        pending.unlink()
        self.assertTrue(visitor._checkpoint(self.accounts[1], self.now - 500))
        self.assertEqual(visitor._next, self.accounts[0]['id'])

    def test_owned_run_does_not_gate_donor_work_or_return_between_other_accounts(self):
        visited=[];fleet=None
        def factory(options):
            account=self.store.account();visited.append(account['id'])
            bot=SimpleNamespace(config=SimpleNamespace(data_dir=self.store.profile(account)/'data',adb_device='test'),
                tracker=SimpleNamespace(state=SimpleNamespace(last_completed_attack_id=None)),
                capture=Mock(),nav_input=Mock(),navigator=Mock(),_visit_chat_pending=False)
            def run():
                self.assertTrue(bot._fleet_task_driven)
                self.now+=200
                self.assertTrue(bot._fleet_work_order())  # No chat credit was earned.
                if len(visited)==4:fleet.cancel.set();return
                self.assertTrue(bot._fleet_should_yield())
            bot.run_owned=run
            return bot
        fleet=AccountFleet(self.store,RunOptions(),factory=factory,clock=lambda:self.now)
        fleet._check_chat_before_switch=Mock(return_value=True)
        with patch('coc_bot.control.diagnostics.DebugSession',return_value=SimpleNamespace(config=SimpleNamespace(adb_device='test'))),\
             patch('coc_bot.accounts.startup.recognize_loaded',return_value=None),\
             patch('coc_bot.runtime.device_lease.DeviceLease',side_effect=lambda _:nullcontext()) as lease,\
             patch('coc_bot.accounts.navigation.AccountNavigator') as nav:
            nav.return_value.switch.side_effect=lambda account:{'tag':account['tag']}
            fleet.run()
        self.assertEqual(visited,[a['id'] for a in self.accounts]+[self.accounts[0]['id']])
        self.assertEqual(lease.call_count,1)

    def test_chat_after_attack_and_upgrade_runs_before_more_work(self):
        for attack in (False,True):
            fleet=self.fleet(1);fleet._chat_due=not attack
            fleet.current._farm_chat_check_due=attack
            fleet._check_chat_before_switch=Mock(return_value=True)
            self.assertFalse(fleet._checkpoint(self.accounts[1],999))
            fleet._check_chat_before_switch.assert_called_once_with(self.accounts[1])
            self.assertFalse(fleet._chat_due)
            self.assertFalse(fleet.current._farm_chat_check_due)

    def test_pending_battle_payment_and_placement_prevent_handoff_and_chat(self):
        for path,value in (('upgrades/state.json',{'pending':{'cost':123}}),
                           ('layouts/state.json',{'pending':{'held':True}}),
                           ('layouts/state.json',{'last_survey':{'payment':{'cost':1}}})):
            fleet=self.fleet();fleet._chat_due=True;fleet._check_chat_before_switch=Mock()
            target=fleet.current.config.data_dir/path;write(target,value)
            self.assertFalse(fleet._checkpoint(self.accounts[0],0))
            fleet._check_chat_before_switch.assert_not_called();target.unlink()
        for module in ('coc_bot.attack.recovery.pending','coc_bot.builder_base.runner.pending'):
            fleet=self.fleet();fleet._check_chat_before_switch=Mock();fleet._chat_due=True
            with patch(module,return_value=True):self.assertFalse(fleet._checkpoint(self.accounts[0],0))
            fleet._check_chat_before_switch.assert_not_called()

    def test_donation_detour_returns_after_one_pass_without_waiting_for_request_to_disappear(self):
        state=self.rotation.load();state['donation_detour']={'donor':self.accounts[0]['id'],
            'resume':self.accounts[1]['id'],'source':self.accounts[1]['id'],'phase':'donating'}
        write(self.rotation.path,state)
        fleet=self.fleet();fleet.current._visit_chat_pending=True
        self.assertFalse(fleet._checkpoint(self.accounts[0],999))
        fleet.current._visit_chat_pending=False
        self.assertTrue(fleet._checkpoint(self.accounts[0],999))
        self.assertEqual(fleet._next,self.accounts[1]['id'])
        fleet.current.capture.screenshot.assert_not_called()

    def castle_send(self):
        donor, source = self.accounts[:2]
        for account in (donor, source):
            write(self.store.profile(account)/'data/clan/state.json',
                  {'account': account['tag'], 'tag': '#8Y298U8', 'checked_at': self.now - 30})
        path = self.store.profile(source)/'data/reinforcements/state.json'
        receipt = dict(status='sent', account_tag=source['tag'], troop_before=0, troop_total=25,
                       send_started_at=self.now - 5)
        write(path, receipt)
        return path, receipt

    def test_own_request_preempts_next_attack_once_without_a_chat_button(self):
        donor, source = self.accounts[:2]
        _, receipt = self.castle_send()
        state = self.rotation.load()
        state['last_donation_detour_at'] = self.now - 20
        write(self.rotation.path, state)
        fleet = self.fleet(1)
        fleet._chat_due = True
        fleet._check_chat_before_switch = Mock()
        self.assertTrue(fleet._checkpoint(source, self.now - 10))
        self.assertEqual(fleet._next, donor['id'])
        self.assertTrue(fleet._visit_suspended)
        fleet._check_chat_before_switch.assert_not_called()
        self.assertEqual(self.rotation.load()['donation_detour']['clan'], '#8Y298U8')
        self.rotation.complete(source['id'], self.now, 10, suspended=True)
        fleet = self.fleet()
        fleet.current._visit_chat_pending = True
        self.assertFalse(fleet._checkpoint(donor, self.now))
        fleet.current._visit_chat_pending = False
        self.assertTrue(fleet._checkpoint(donor, self.now))
        self.assertEqual(fleet._next, source['id'])
        fleet = self.fleet(1)
        fleet.current.farmer = Mock()
        with patch('coc_bot.donation.reinforcements.verify_received') as verify:
            self.assertFalse(fleet._checkpoint(source, self.now))
            self.assertFalse(fleet._checkpoint(source, self.now))
            verify.assert_called_once()
            self.assertEqual(verify.call_args.args[1], receipt['send_started_at'])
        self.assertNotIn('donation_detour', self.rotation.load())

    def test_castle_detour_requires_fresh_proof_and_idle_same_clan(self):
        donor, source = self.accounts[:2]
        path, receipt = self.castle_send()
        fleet = self.fleet(1)
        for changes in (dict(status='send_pending'), dict(status='send_unconfirmed'),
                        dict(account_tag=donor['tag']), dict(troop_before=5), dict(troop_total=0),
                        dict(send_started_at=self.now+1), dict(send_started_at=self.now-180)):
            write(path, receipt | changes)
            self.assertFalse(fleet._checkpoint(source, self.now))
        write(path, receipt)
        with patch('coc_bot.attack.recovery.pending',return_value=True):
            self.assertFalse(fleet._checkpoint(source, self.now))
        write(self.store.profile(donor)/'data/clan/state.json',
              {'account': donor['tag'], 'tag': '#PQLYCG', 'checked_at': self.now})
        self.assertFalse(fleet._checkpoint(source, self.now))
        self.assertNotIn('donation_detour', self.rotation.load())

    def test_mode_change_clears_old_scheduling_delay_only_and_old_clients_preserve_mode(self):
        state=self.rotation.load();state['task_driven']=False
        state['visits']={self.accounts[1]['id']:{'next_visit_at':9000,'last_checked_at':700}}
        write(self.rotation.path,state)
        path=self.store.profile(self.accounts[1])/'data/visits/state.json'
        write(path,{'step':2,'deferred':{'farm':{'retry_at':7000}}})
        before=path.read_bytes()
        self.rotation.configure(enabled=True,primary_id=self.accounts[0]['id'],task_driven=True)
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(self.rotation.load()['visits'][self.accounts[1]['id']]['next_visit_at'],0)
        self.rotation.configure(enabled=True,primary_id=self.accounts[0]['id'])
        self.assertTrue(self.rotation.load()['task_driven'])

    def test_suspended_work_is_due_next_turn_and_completed_work_keeps_own_recheck(self):
        self.rotation.complete(self.accounts[1]['id'],1000,300,suspended=True)
        self.assertEqual(self.rotation.load()['visits'][self.accounts[1]['id']]['next_visit_at'],1000)
        write(self.store.profile(self.accounts[1])/'data/visits/state.json',{'next_check_at':1300})
        self.rotation.complete(self.accounts[1]['id'],1000,300)
        self.assertEqual(self.rotation.load()['visits'][self.accounts[1]['id']]['next_visit_at'],1300)
        self.assertNotIn('next_watch_seconds',self.rotation.load())

    def test_no_due_task_does_not_trigger_permanent_donor_chat_scan(self):
        bot=DonationBot.__new__(DonationBot)
        bot._stop_requested=False;bot._farm_requested=False;bot._state='scan_chat'
        bot._fleet_task_driven=True;bot._fleet_work_order=lambda:()
        bot.config=SimpleNamespace(data_dir=Path(self.store.root)/'empty',donation_enabled=True)
        bot.should_stop=lambda:False;bot._settings_stop_ready=lambda:False
        bot._check_watchdog=Mock();bot._maybe_anti_idle=Mock();bot.tracker=Mock()
        bot.capture=Mock();bot.nav_input=Mock();bot.navigator=Mock();bot._chat_tick=Mock()
        with patch('coc_bot.upgrades.runner.UpgradeRunner.state',return_value={}),\
             patch('coc_bot.bot.interrupted_sleep',return_value=False):bot._loop_tick()
        bot._chat_tick.assert_not_called()

    def test_overdue_building_check_gets_a_turn_before_attack_handoff(self):
        self.rotation.configure(enabled=True, primary_id=self.accounts[0]['id'],
                                attack_target_per_hour=3)
        account = self.accounts[1]
        self.rotation.record_farming(account['id'], self.now, completed=True)
        fleet = self.fleet(1)
        fleet.current.config.upgrade_buildings_enabled = True
        fleet.current.config.upgrade_builders_reserved = 0
        self.assertFalse(fleet._checkpoint(account, self.now - 200))
        write(fleet.current.config.data_dir / 'upgrades/maintenance.json',
              {'categories': {'buildings': {'at': self.now, 'status': 'started', 'availability': [3, 4]}}})
        self.assertTrue(fleet._checkpoint(account, self.now - 200))
        fleet.current._fleet_building_checks = 1
        self.assertFalse(fleet._checkpoint(account, self.now - 200))
        fleet.current._fleet_building_checks = 3
        self.assertTrue(fleet._checkpoint(account, self.now - 200))

    def test_own_request_detour_tries_one_jump_and_a_fresh_scan(self):
        bot = DonationBot.__new__(DonationBot)
        bot._stop_requested = bot._farm_requested = False
        bot._state = 'scan_chat'
        bot._visit = Mock()
        bot._fleet_task_driven = bot._visit_chat_pending = True
        bot._castle_chat_scans = 3
        bot.config = SimpleNamespace(data_dir=Path(self.store.root)/'empty', donation_enabled=True,
                                     scan_interval_ms=(0,0))
        bot.should_stop = bot._settings_stop_ready = lambda: False
        bot._check_watchdog = bot._maybe_anti_idle = Mock()
        bot.tracker = Mock()
        bot._do_scan_chat = Mock(side_effect=lambda **kw: setattr(bot, '_state', 'scroll_chat'))
        bot._do_scroll_chat = Mock(side_effect=lambda **kw: setattr(bot, '_state', 'scan_chat'))
        for pending in (True, True, False):
            bot._loop_tick()
            self.assertEqual(bot._visit_chat_pending, pending)
        self.assertEqual(bot._do_scan_chat.call_count, 2)
        bot._do_scroll_chat.assert_called_once()
        bot._castle_chat_scans = 3
        bot._visit_chat_pending = True
        bot._state = 'scan_chat'
        bot._do_scan_chat.side_effect = lambda **kw: setattr(bot, '_state', 'open_donation')
        bot._loop_tick()
        self.assertEqual(bot._castle_chat_scans, 0)
        self.assertTrue(bot._visit_chat_pending)

    def test_finished_donation_pass_does_not_hold_work_for_repeated_requests(self):
        bot=DonationBot.__new__(DonationBot)
        bot._stop_requested=False;bot._farm_requested=False;bot._state='donate'
        bot._fleet_task_driven=True;bot._visit=Mock();bot._visit_chat_pending=True
        bot.config=SimpleNamespace(data_dir=Path(self.store.root)/'empty',donation_enabled=True)
        bot.should_stop=lambda:False;bot._settings_stop_ready=lambda:False
        bot._check_watchdog=Mock();bot._maybe_anti_idle=Mock();bot.tracker=Mock()
        bot._do_donate=Mock(side_effect=lambda:setattr(bot,'_state','scan_chat'))
        bot._loop_tick()
        bot._do_donate.assert_called_once();self.assertFalse(bot._visit_chat_pending)

    def test_visit_checks_castle_before_maintenance_without_advancing_checklist(self):
        self._check_castle_first('upgrades')

    def test_paced_farming_visit_checks_castle_before_army_edits(self):
        self._check_castle_first('farm')

    def _check_castle_first(self, task):
        bot = DonationBot.__new__(DonationBot)
        bot._stop_requested = False
        bot._farm_requested = False
        bot._state = 'scan_chat'
        bot._fleet_task_driven = True
        bot._visit = Mock()
        bot._visit.deferred.return_value = None
        bot._fleet_work_order = lambda: (task,)
        bot._fleet_farm_due = lambda: task == 'farm'
        bot.config = SimpleNamespace(data_dir=Path(self.store.root) / 'empty', donation_enabled=False,
                                     scan_interval_ms=(0, 0))
        bot.should_stop = lambda: False
        bot._settings_stop_ready = lambda: False
        bot._check_watchdog = Mock()
        bot._maybe_anti_idle = Mock()
        bot.tracker = Mock()
        bot.capture = Mock()
        bot.nav_input = Mock()
        bot.navigator = Mock()
        bot._maybe_request_reinforcements = Mock(return_value=True)
        work = Mock(return_value=True)
        setattr(bot, '_maybe_run_' + task, work)
        with patch('coc_bot.upgrades.runner.UpgradeRunner.state', return_value={}):
            bot._loop_tick()
            bot._maybe_request_reinforcements.assert_called_once()
            work.assert_not_called()
            bot._visit.finish_step.assert_not_called()
            bot._loop_tick()
            bot._maybe_request_reinforcements.assert_called_once()
            work.assert_called_once()
