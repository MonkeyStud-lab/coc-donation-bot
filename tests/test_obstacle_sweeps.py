"""Night visits, obstacle recognition, and exactly-once removal receipts."""
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from coc_bot.accounts.store import read, write
from coc_bot.bot import DonationBot
from coc_bot.builder_base.runner import BuilderBaseRunner, pending, state_path
from coc_bot.builder_base.verification import deferred
from coc_bot.config import load_config
from coc_bot.progression.obstacle_vision import (
    Target, action_point, cleared, permitted_name, references, selection_visible, targets,
)
from coc_bot.progression.obstacles import Sweep, begin, due, finish, overnight, record_path
from coc_bot.progression.space import SpaceMaker, obstacle
from coc_bot.runtime.game_state import GameState, GameStateMachine
from coc_bot.runtime.verification import UpgradeNeedsReview, fingerprint
from coc_bot.upgrades.runner import UpgradeRunner


def instant(month, hour, minute):
    return datetime(2026, month, 12, hour, minute, tzinfo=timezone.utc).timestamp()


NIGHT = instant(12, 5, 0)  # 11 PM Chicago time
FIXTURES = Path(__file__).parent/'fixtures'
TREE = Target('home_kumquat', (820, 320), (46, 48), .99)
OFFER = {'name':'Kumquat Tree', 'currency':'elixir', 'cost':888, 'point':(927, 823)}


def frame(path):
    return cv2.imread(str(FIXTURES/path))


class NightCase(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cfg = replace(load_config(), data_dir=Path(temp.name), dry_run=False,
                           account_tag='#PYLQG', account_town_hall=12,
                           account_roles=('upgrading','builder_base','donating'),
                           progression_clear_obstacles=True, progression_clear_seasonal_obstacles=True,
                           upgrade_buildings_enabled=True, builder_base_upgrades_enabled=True,
                           upgrade_elixir_reserve=100, builder_base_elixir_reserve=700,
                           layouts_enabled=False, donation_enabled=True)
        self.clock = patch('coc_bot.progression.obstacles.time.time', return_value=NIGHT)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.capture = Mock()
        self.capture.native_pair.return_value = True
        self.capture.screenshot.side_effect = lambda: np.zeros((90, 160, 3), np.uint8)
        self.runner = UpgradeRunner(self.cfg, self.capture, Mock(), Mock())
        self.runner.wait = Mock(return_value=False)


class ScheduleTests(NightCase):
    def test_respects_daylight_saving_and_donation_duty_with_return_margin(self):
        for month, offset in ((12, 6), (6, 5)):
            for hour, minute, allowed in ((21,59,False),(22,0,True),(6,54,True),(6,55,False),(7,0,False)):
                with self.subTest(month=month, hour=hour, minute=minute):
                    self.assertEqual(overnight(instant(month,(hour+offset)%24,minute)),allowed)
        self.assertIsNone(due(self.cfg, instant(12, 15, 30)))

    def test_independent_cooldowns_alternate_and_survive_interruption(self):
        self.assertEqual(due(self.cfg, NIGHT),'home')
        self.assertIsNone(begin(self.cfg,'builder'))
        home = begin(self.cfg,'home')
        self.assertEqual(due(self.cfg, NIGHT),'builder')
        finish(self.cfg, home, {'status':'removed','name':'Tree'})
        self.assertEqual(due(self.cfg, NIGHT+950),'builder')
        bb = begin(self.cfg,'builder')
        self.assertIsNone(due(self.cfg,NIGHT+800))
        self.assertEqual(due(self.cfg,NIGHT+900),'home')
        self.assertEqual(read(record_path(self.cfg,'builder')),bb)
        self.now.return_value += 901
        next_turn = begin(self.cfg,'home')
        finish(self.cfg,next_turn,{'status':'not_found'})
        self.assertEqual(read(record_path(self.cfg,'home'))['last_removed']['name'],'Tree')

    def test_permissions_are_per_profile_and_per_village(self):
        for change in (dict(progression_clear_obstacles=False),dict(dry_run=True),
                       dict(account_tag=None),dict(account_roles=('donating',)),
                       dict(upgrade_buildings_enabled=False,builder_base_upgrades_enabled=False)):
            self.assertIsNone(due(replace(self.cfg,**change),NIGHT))
        for hall in (None,3,5):
            cfg = replace(self.cfg, account_town_hall=hall)
            self.assertEqual(due(cfg,NIGHT),'home')
            self.assertIsNone(due(replace(cfg,upgrade_buildings_enabled=False), NIGHT))
        self.assertEqual(due(replace(self.cfg, account_town_hall=6, account_roles=('builder_base',)), NIGHT),'builder')
        write(record_path(self.cfg,'home'),{'account':'#OTHER'})
        write(record_path(self.cfg,'builder'),{'cursor':None})
        self.assertIsNone(due(self.cfg,NIGHT))
        record_path(self.cfg,'home').write_text('{')
        self.assertIsNone(due(self.cfg,NIGHT))

    def test_active_work_or_payment_blocks_both_routes(self):
        for name, data in (
                ('upgrades/state.json',{'pending':{}}),
                ('builder_base/upgrades.json',{'pending':{'kind':'obstacle'}}),
                ('builder_base/visit.json',{'phase':'battle'}),
                ('builder_base/setup.json',{'pending_payment':True}),
                ('layouts/state.json',{'pending':{'held':True}}),
                ('layouts/state.json',{'draft':{'placement':{'held':True}}}),
                ('layouts/state.json',{'draft':{'payment':{'cost':14}}}),
                ('layouts/state.json',{'last_survey':{'payment':{'cost':14}}}),
                ('attack-planner/attack-pending.json',{}),
                ('attack-planner/camera-pending.json',{}),
                ('reinforcements/state.json',{'status':'send_unconfirmed'}),
                ('reinforcements/state.json',{'status':'send_pending'})):
            with self.subTest(name=name):
                path = self.cfg.data_dir/name
                write(path,data)
                self.assertIsNone(begin(self.cfg,'home'))
                self.assertIsNone(begin(self.cfg,'builder'))
                path.unlink()

    def test_held_building_receipt_and_incomplete_setup_are_respected(self):
        write(self.runner.path,{'held_payment':{'kind':'construction','name':'Bomb'}})
        self.assertEqual(due(self.cfg,NIGHT),'builder')
        setup = self.cfg.data_dir/'builder_base/setup.json'
        for state in ({'phase':'first_sail_requested'},{'phase':'complete','pending_payment':True},
                      {'phase':'complete','account':'#OTHER'}):
            write(setup,state)
            self.assertIsNone(due(self.cfg,NIGHT))

    def bot(self):
        bot = DonationBot.__new__(DonationBot)
        bot.config = self.cfg
        bot._stop_requested = bot._farm_requested = bot._visit_chat_pending = False
        bot._state = 'scan_chat'
        bot._visit = Mock()
        bot._visit.deferred.return_value = None
        bot._fleet_should_yield = lambda: False
        bot._fleet_task_driven = bot._visit_request_checked = True
        bot._fleet_work_order = lambda: ('farm',)
        bot._fleet_farm_due_soon = lambda: True
        bot._check_watchdog = bot._maybe_anti_idle = Mock()
        bot.tracker = bot.nav_input = bot.navigator = Mock()
        bot.game_state = GameStateMachine(GameState.CLAN_CHAT)
        bot.capture = self.capture
        bot._has_donate_request = Mock(return_value=False)
        bot.set_mode = Mock()
        bot._clear_obstacle = Mock(return_value={'status':'not_found'})
        return bot

    def test_paced_fleet_runs_one_turn_rechecks_chat_and_preserves_checklist(self):
        bot = self.bot()
        bot._loop_tick()
        bot._clear_obstacle.assert_called_once()
        self.assertEqual(bot._clear_obstacle.call_args.args[0],'home')
        self.assertTrue(bot._visit_chat_pending)
        bot._visit.finish_step.assert_not_called()
        self.assertEqual(read(record_path(self.cfg,'home'))['status'],'not_found')
        self.assertIsNone(bot._scheduled_obstacle())
        self.assertEqual(bot._state,'scan_chat')
        self.assertEqual(bot.game_state.state,GameState.CLAN_CHAT)
        bot.navigator.ensure_clan_chat.assert_called_once()
        self.assertEqual(self.bot()._scheduled_obstacle(),'builder')

    def test_no_daytime_work_donation_interruption_or_farm_displacement(self):
        bot = self.bot()
        bot._fleet_donation_watch = lambda: True
        bot._daytime_donor_tick = Mock()
        bot._loop_tick()
        bot._daytime_donor_tick.assert_called_once()
        bot._fleet_donation_watch = lambda: False
        bot._fleet_farm_due = lambda: True
        bot._maybe_run_farm = Mock(return_value=False)
        bot._loop_tick()
        bot._maybe_run_farm.assert_called_once()
        bot._visit_chat_pending = False
        bot._fleet_farm_due = lambda: False
        bot._fleet_scheduled_upgrade = lambda: 'research'
        bot._maybe_run_upgrades = Mock(return_value=True)
        bot._loop_tick()
        bot._maybe_run_upgrades.assert_called_once_with(only_kind='research')
        bot._visit_chat_pending = False
        bot._fleet_scheduled_upgrade = lambda: None
        bot._has_donate_request.return_value = True
        bot._loop_tick()
        bot._clear_obstacle.assert_not_called()
        self.assertFalse(record_path(self.cfg,'home').exists())
        self.assertTrue(bot._visit_chat_pending)

    def test_uncertain_home_action_uses_fleet_payment_review(self):
        bot = self.bot()
        def uncertain(village,turn):
            write(self.runner.path,{'pending':{'kind':'obstacle','name':'Bush','phase':'confirming'}})
            return {'status':'needs_review'}
        bot._clear_obstacle.side_effect = uncertain
        with self.assertRaises(UpgradeNeedsReview):
            bot._loop_tick()
        bot.navigator.ensure_clan_chat.assert_not_called()
        self.assertIsNone(due(self.cfg,NIGHT+3600))


class ScreenTests(TestCase):
    def test_allowlist_rejects_partial_labels_unknown_art_and_wrong_families(self):
        for label in ('Tree','Trunk','Gem Box','Large Root','Grove','Mushroom'):
            self.assertIsNotNone(permitted_name(label))
        for label in ('Clashmas Tree','Kumquat Tree','14TH ANNIVERSARY Cake','Curious Stump'):
            self.assertIsNone(permitted_name(label))
            self.assertIsNotNone(permitted_name(label,True))
        for name in ('Barbarian Statue','Old Barbarian Statue','Gem Mine','Clan Castle','Tree (Level 2)',
                     'Stash','Shovel of Obstacles','Kumquat Tree?', '1I4TH ANNIVERSARY Cake','Bush - 1'):
            self.assertIsNone(permitted_name(name,True))
        self.assertTrue(TREE.accepts('Kumquat Tree',True))
        self.assertFalse(TREE.accepts('Kumquat Tree',False))
        self.assertFalse(TREE.accepts('Clashmas Tree',True))
        self.assertFalse(replace(TREE,key='home_unknown').accepts('Kumquat Tree',True))

    def test_actual_builder_areas_and_no_cross_village_references(self):
        for area, key in ((1,'builder_log'),(2,'builder_root1')):
            image = frame(f'builder_base/resources-area{area}.png')
            found = targets(image,builder=True,seasonal=False)
            self.assertIn(key, {t.key for t in found})
            self.assertTrue(all(t.key.startswith('builder_') for t in found))
        self.assertFalse(targets(np.zeros((1048,1853,3),np.uint8),builder=False,seasonal=True))

    def test_artwork_is_a_proposal_only_and_seasonal_candidates_are_opt_in(self):
        image = np.zeros((524,926,3),np.uint8)
        for name, x in (('home_kumquat',320),('home_gembox',520),('home_gembox',45)):
            sprite = references()[name]
            h,w = sprite.shape[:2]
            image[230:230+h,x:x+w] = sprite
        found = targets(image,builder=False,seasonal=True)
        self.assertEqual(found[0].key,'home_gembox')
        self.assertTrue(all(hit.point[0] >= 114 for hit in found))
        self.assertIn('home_kumquat',{t.key for t in found})
        self.assertNotIn('home_kumquat',{t.key for t in targets(image,builder=False,seasonal=False)})
        self.assertIsNone(action_point(image))

    def test_native_remove_shifts_for_shovel_but_duplicate_or_red_is_rejected(self):
        image = frame('progression/seasonal-remove.png')
        self.assertTrue(selection_visible(image))
        x,y = action_point(image)
        shifted = image.copy()
        shifted[:,x-304:x+98] = 0
        shifted[:,x-303:x-107] = image[:,x-98:x+98]
        self.assertEqual(action_point(shifted),(x-205,y))
        both = image.copy()
        both[:,x-303:x-107] = image[:,x-98:x+98]
        self.assertIsNone(action_point(both))
        with patch('coc_bot.progression.space.home_build_control_visible',return_value=True), \
             patch('coc_bot.progression.space.selected_title',return_value='Kumquat Tree'), \
             patch('coc_bot.progression.space.resource_amount',return_value=888):
            self.assertEqual(obstacle(shifted,allow_seasonal=True,target=TREE)['point'],(x-205,y-48))
            self.assertIsNone(obstacle(both,allow_seasonal=True,target=TREE))
            for rows, color in ((slice(y-116,y-98),(0,0,255)),(slice(y-78,y-42),(0,255,0))):
                blocked = image.copy()
                blocked[rows,x-16:x+16] = color
                self.assertIsNone(obstacle(blocked,allow_seasonal=True,target=TREE))

    def test_disappearance_requires_changed_ground_stationary_camera_and_no_selection(self):
        before = frame('builder_base/resources-area1.png')
        target = next(t for t in targets(before,builder=True,seasonal=True) if t.key=='builder_log')
        self.assertFalse(cleared(before,before.copy(),target))
        after = before.copy()
        target.patch(after)[:] = 0
        self.assertFalse(cleared(before,after,target))
        target.patch(after)[:] = (18,100,70)
        self.assertTrue(cleared(before,after,target))
        self.assertFalse(cleared(before,np.roll(after,16,axis=0),target))
        self.assertFalse(cleared(before,after[::2,::2],target))
        after[669:923,610:1240] = frame('progression/seasonal-remove.png')[669:923,610:1240]
        self.assertFalse(cleared(before,after,target))


class PaymentTests(NightCase):
    def setUp(self):
        super().setUp()
        self.sweep = Sweep(self.runner,Mock())
        self.sweep.turn = begin(self.cfg,'home')

    def pay(self, balances, gems, *, offers=None, permitted=None):
        with patch('coc_bot.progression.space.obstacle',side_effect=offers or [OFFER]*3), \
             patch('coc_bot.progression.space.balance_amount',side_effect=balances), \
             patch('coc_bot.progression.space.home_gems',side_effect=gems), \
             patch('coc_bot.progression.space.action_point',return_value=None):
            return SpaceMaker(self.runner).selected(target=TREE,guard=lambda _:True,
                                                   can_pay=permitted or self.sweep.authorized)

    def test_two_exact_debit_receipts_keep_upgrade_history_and_disallow_a_duplicate(self):
        write(self.runner.path,{'last_completed':{'name':'Cannon'}})
        def check_intent(*args,**kw):
            intent = self.runner.state()['pending']
            self.assertEqual((intent['account'],intent['village'],intent['balance_before']),
                             (self.cfg.account_tag,'home',1500))
            self.assertTrue(intent['operation'])
        self.runner.input.tap.side_effect = check_intent
        result = self.pay([1500,1500,1490,612,612],[91,91,91,91,91])
        self.assertEqual(result['spent'],888)
        state = self.runner.state()
        self.assertNotIn('pending',state)
        self.assertEqual(state['last_completed']['name'],'Cannon')
        self.assertEqual(state['last_obstacle']['balance_after'],612)
        self.runner.input.tap.assert_called_once_with(927,823,jitter=0)
        finish(self.cfg,self.sweep.turn,{'status':'started'})
        self.assertFalse(self.sweep.authorized())

    def test_changed_offer_balance_reserve_no_consent_or_duplicate_frame_cannot_charge(self):
        for balances, gems, offers in (
                ([987,987],[12,12],None),([1500,1510],[12,12],None),([1500,1500],[12,11],None),
                ([1500,1500],[None,None],None),([],[],[OFFER,None]),
                ([1500,1500],[12,12],[OFFER,OFFER,OFFER|{'cost':777}])):
            self.assertIn(self.pay(balances,gems,offers=offers)['status'],('changed','waiting'))
        self.assertEqual(self.pay([1500]*2,[12]*2,permitted=lambda:False)['status'],'changed')
        self.capture.native_pair.return_value = False
        self.assertEqual(self.pay([],[])['status'],'changed')
        self.runner.input.tap.assert_not_called()
        self.assertNotIn('pending',self.runner.state())

    def test_ambiguous_receipt_preserves_pending_intent_and_never_retries(self):
        for balances, gems in (([1500]*7,[91]*7),([1500,1500,612],[91,91,90]),
                               ([1500,1500,612,1500,612,1500,612],[91]*7)):
            write(self.runner.path,{})
            self.runner.input.tap.reset_mock()
            self.assertEqual(self.pay(balances,gems)['status'],'needs_review')
            self.assertIn('pending',self.runner.state())
            self.assertIsNone(due(self.cfg,NIGHT+7200))
            self.assertFalse(self.sweep.authorized())
            self.assertEqual(self.pay([1500]*2,[91]*2,permitted=lambda:True)['status'],'needs_review')
            self.runner.input.tap.assert_called_once()

    def test_overnight_window_live_camera_and_turn_ownership_rechecked(self):
        self.assertTrue(self.sweep.authorized())
        self.now.return_value = instant(12,13,0)
        self.assertFalse(self.sweep.authorized())
        self.now.return_value = NIGHT
        self.cfg.progression_clear_seasonal_obstacles = False
        self.assertFalse(self.sweep.authorized())
        self.cfg.progression_clear_seasonal_obstacles = True
        write(record_path(self.cfg,'home'),self.sweep.turn|{'account':'#OTHER'})
        self.assertFalse(self.sweep.authorized())
        self.assertEqual(self.sweep.run(self.sweep.turn)['status'],'deferred')
        finish(self.cfg,self.sweep.turn,{'status':'deferred'})
        self.assertEqual(read(record_path(self.cfg,'home'))['account'],'#OTHER')
        self.capture.screenshot.assert_not_called()

    def test_no_sweep_with_held_placement_or_foreground_popup(self):
        from coc_bot.vision.screens import ScreenClassifier
        from coc_bot.builder_base.progression import BuilderProgressionRunner
        runner = BuilderProgressionRunner(self.cfg,self.capture,Mock(),Mock(classifier=ScreenClassifier(self.cfg)))
        sweep = Sweep(runner,Mock(),builder=True)
        for name in ('starter-camp-preview','wall-bright-preview','starter-camp-scaled-preview'):
            self.assertFalse(sweep.idle(frame(f'builder_base/{name}.png')))
        runner.input.tap.assert_not_called()

    def test_a_paid_start_alone_is_not_removal(self):
        self.sweep.idle = self.sweep.village = lambda _:True
        self.sweep.candidates = lambda _:[TREE]
        self.runner.wait.side_effect = [False,False,False,True]
        with patch('coc_bot.progression.obstacles.same_camera',return_value=True), \
             patch('coc_bot.progression.obstacles.cleared',side_effect=[True,False]), \
             patch.object(SpaceMaker,'selected',return_value={'status':'making_room','spent':888}):
            result = self.sweep.inspect(self.capture.screenshot(), TREE)
        self.assertEqual(result['status'],'started')
        self.runner.input.tap.assert_called_once_with(*TREE.point,jitter=0)

    def test_map_gesture_requires_two_fresh_idle_captures(self):
        self.sweep.client.wm_size.return_value = (160,90)
        self.sweep.idle = Mock(side_effect=[True,False])
        self.sweep.candidates = lambda _:[]
        with patch('coc_bot.adb.multitouch.Multitouch') as touch:
            self.assertEqual(self.sweep.run(self.sweep.turn)['status'],'deferred')
            touch.assert_not_called()
        self.runner.input.swipe.assert_not_called()
        self.runner.input.tap.assert_not_called()


class BoatTests(NightCase):
    def setUp(self):
        super().setUp()
        self.cfg.upgrade_buildings_enabled = False
        self.turn = begin(self.cfg,'builder')
        self.saved = {'last_finished_at':NIGHT-2200,'next_visit_at':NIGHT+10}
        write(state_path(self.cfg),self.saved)
        self.runner = BuilderBaseRunner(self.cfg,self.capture,Mock(),Mock(),Mock())
        self.runner.wait = Mock()
        self.runner.home_village = lambda _: True
        self.runner.reader.daily_reward_close = self.runner.reader.reward_button = lambda _: None
        self.runner.reader.home = lambda _:False
        self.runner.nav.ensure_clan_chat.return_value = True
        self.payment = {'kind':'obstacle','phase':'confirming','operation':'example-id',
                        'name':'Root','account':self.cfg.account_tag,'village':'builder'}
        self.path = self.cfg.data_dir/'builder_base/upgrades.json'

    def test_own_boat_journal_allows_only_its_sweep_and_preserves_regular_visit_timer(self):
        def exercise(sweep, turn):
            sweep.turn = turn
            self.assertTrue(sweep.authorized())
            self.assertIsNone(due(self.cfg,NIGHT))
            self.assertEqual(sweep.r.path,self.path)
            self.assertEqual(read(state_path(self.cfg))['phase'],'checking_obstacles')
            sweep.turn = turn|{'at':1}
            self.assertFalse(sweep.authorized())
            return {'status':'not_found'}
        with patch.object(Sweep,'run',autospec=True,side_effect=exercise), \
             patch.object(self.runner,'boat') as boat, \
             patch('coc_bot.builder_base.onboarding.BuilderOnboarding.prepare') as setup:
            self.assertEqual(self.runner.run_obstacles(self.turn)['status'],'not_found')
            boat.assert_called_once_with(returning=False,allow_setup=False)
            setup.assert_not_called()
        saved = read(state_path(self.cfg))
        for key in self.saved:
            self.assertEqual(saved[key],self.saved[key])
        self.assertNotIn('phase',saved)
        self.assertNotIn('obstacles_only',saved)
        self.runner.input.tap.assert_not_called()

    def test_builder_resource_reserve_is_independent_and_uses_the_builder_ledger(self):
        from coc_bot.builder_base.progression import BuilderProgressionRunner
        r = BuilderProgressionRunner(self.cfg,self.capture,Mock(),Mock())
        r.wait = lambda _:False
        self.runner.record['obstacles_only'] = self.turn
        self.runner.phase('checking_obstacles')
        sweep = Sweep(r,Mock(),builder=True)
        sweep.turn = self.turn
        def check():
            return SpaceMaker(r).selected(target=replace(TREE,key='builder_root1'),builder=r.reader,
                                          guard=lambda _:True,can_pay=sweep.authorized)
        with patch('coc_bot.progression.space.obstacle',return_value=OFFER|{'name':'Root'}), \
             patch('coc_bot.builder_base.resources.ResourceReader.balances') as amounts, \
             patch('coc_bot.progression.space.action_point',return_value=None):
            amounts.return_value = {'elixir':1500,'gems':41}
            self.assertEqual(check()['status'],'waiting')
            r.input.tap.assert_not_called()
            amounts.side_effect = [{'elixir':v,'gems':41} for v in (1600,1600,712,712)]
            self.assertEqual(check()['status'],'making_room')
            r.input.tap.assert_called_once()
        self.assertEqual(read(self.path)['last_obstacle']['village'],'builder')
        self.assertFalse((self.cfg.data_dir/'upgrades/state.json').exists())

    def test_simulated_builder_trunk_from_detection_through_disappearance(self):
        # No native Builder removal sequence is needed to run this test. Use
        # the saved Builder map, Builder Elixir icon and real Trunk action strip.
        from coc_bot.builder_base.progression import BuilderProgressionRunner
        from coc_bot.vision.screens import ScreenClassifier
        area = frame('builder_base/resources-area1.png')
        tile = frame('progression/ordinary-obstacle.png')
        target = targets(area,builder=True,seasonal=True)[0]
        self.assertEqual(target.key,'builder_log')
        selected = area.copy()
        selected[655:918,530:1320] = tile[655:918,530:1320]
        selected[795:844,902:952] = cv2.resize(area[99:154,1779:1832],(50,49))
        gone = area.copy()
        target.patch(gone)[:] = (40,80,60)
        self.capture.screenshot.side_effect = [f.copy() for f in [area]*2+[selected]*3+[area]*3+[gone]*2]
        self.runner.record['obstacles_only'] = self.turn
        self.runner.phase('checking_obstacles')
        r = BuilderProgressionRunner(self.cfg,self.capture,Mock(),Mock(classifier=ScreenClassifier(self.cfg)))
        r.wait = lambda _:False
        client = Mock()
        client.wm_size.return_value = (1853,1048)
        amounts = [{'elixir':v,'gems':698} for v in (2171359,2171359,2170359,2170359)]
        with patch('coc_bot.builder_base.resources.ResourceReader.balances', side_effect=amounts), \
             patch('coc_bot.progression.space.selected_title',return_value='Trunk'), \
             patch('coc_bot.progression.space.resource_amount',return_value=1000):
            result = Sweep(r,client,builder=True).run(self.turn)
        self.assertEqual(result['status'],'removed')
        self.assertEqual(result['spent'],1000)
        self.assertEqual(result['currency'],'elixir')
        self.assertEqual([call.args for call in r.input.tap.call_args_list],[target.point,(927,823)])
        self.assertEqual(read(self.path)['last_obstacle']['balance_after'],2170359)
        self.assertFalse((self.cfg.data_dir/'upgrades/state.json').exists())

    def test_recovery_cannot_repeat_removal_or_launch_construction(self):
        self.runner.reader.home = lambda _:True
        write(self.path,{'pending':self.payment})
        with patch.object(self.runner,'pause_upgrades',return_value={'status':'deferred'}) as pause, \
             patch('coc_bot.builder_base.progression.BuilderProgressionRunner.run') as retry:
            self.assertEqual(self.runner.recover()['status'],'deferred')
            pause.assert_called_once()
            retry.assert_not_called()
        self.runner.input.tap.assert_not_called()
        self.assertTrue(pending(self.cfg))

    def test_stale_turn_or_active_payment_cannot_start_a_boat_trip(self):
        with patch.object(self.runner,'enter') as enter:
            self.assertEqual(self.runner.run_obstacles(self.turn|{'account':'#OTHER'})['status'],'deferred')
            self.now.return_value = NIGHT + 1800
            self.assertEqual(self.runner.run_obstacles(self.turn)['status'],'deferred')
            self.now.return_value = NIGHT
            write(self.cfg.data_dir/'upgrades/state.json',{'pending':{'name':'Bomb'}})
            self.assertEqual(self.runner.run_obstacles(self.turn)['status'],'deferred')
            enter.assert_not_called()

    def test_interruption_after_return_verifies_owner_without_sailing_or_paying_again(self):
        write(self.path,{'pending':self.payment})
        self.runner.record.update(phase='returning_to_home_village',obstacles_only=self.turn)
        write(state_path(self.cfg),self.runner.record)
        with patch('coc_bot.accounts.navigation.verify_session') as verify, \
             patch.object(self.runner,'boat') as boat, patch.object(self.runner,'evidence'):
            result = self.runner.recover()
        verify.assert_called_once()
        boat.assert_not_called()
        self.assertEqual(result['status'],'deferred')
        self.assertTrue(deferred(self.cfg))
        self.assertEqual(read(self.path)['pending'],self.payment)
        self.assertFalse(pending(self.cfg))
        self.assertEqual(read(state_path(self.cfg))['next_visit_at'], self.saved['next_visit_at'])
        self.runner.input.tap.assert_not_called()

    def test_wrong_owner_or_missing_home_proof_keeps_the_builder_receipt_blocking(self):
        marker = {'account':self.cfg.account_tag,'home_verified_at':NIGHT,'fingerprint':fingerprint(self.payment)}
        for payment in (self.payment|{'account':'#OTHER'},self.payment|{'village':'home'},self.payment|{'operation':''}):
            write(self.path,{'pending':payment,'deferred_receipt':marker|{'fingerprint':fingerprint(payment)}})
            self.assertFalse(deferred(self.cfg))
            with self.assertRaises(ValueError):
                self.runner.recover()
        self.runner.input.tap.assert_not_called()
        write(self.path,{'pending':self.payment})
        self.assertTrue(pending(self.cfg))
        write(self.path,{'pending':self.payment,'deferred_receipt':marker})
        self.assertTrue(deferred(self.cfg))
        self.assertFalse(pending(self.cfg))
        self.assertIsNone(due(self.cfg,NIGHT+9000))
