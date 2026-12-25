import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch, call
from types import SimpleNamespace

import cv2
import numpy as np
from coc_bot.upgrades.policy import reason
from coc_bot.upgrades.vision import Candidate, UpgradeReader, detail_title, resource_amount, pet_name
from coc_bot.upgrades.runner import UpgradeRunner
from coc_bot.upgrades.digits import read_digits,bank


def config(path):
    return SimpleNamespace(data_dir=Path(path),upgrade_builders_reserved=1,
        upgrade_gold_reserve=1_000_000,upgrade_elixir_reserve=2_000_000,
        upgrade_dark_elixir_reserve=50_000,upgrade_excluded_names='')


class UpgradePolicyTests(unittest.TestCase):
    def test_pet_slot_reserves_identity_and_assignment(self):
        c=config('.')
        pet=Candidate('L.A.S.S.I',60_000,'dark_elixir',(10,10),False)
        self.assertIsNone(reason(c,'pets',pet,{'dark_elixir':259_011},(1,1)))
        for available in (None,(0,1),(2,5)):
            self.assertIsNotNone(reason(c,'pets',pet,{'dark_elixir':259_011},available))
        self.assertIsNotNone(reason(c,'pets',pet,{'dark_elixir':100_000},(1,1)))
        for name,currency,assignment in [('Unknown Pet','dark_elixir',False),
                                        ('L.A.S.S.I','gems',False),('L.A.S.S.I','dark_elixir',None),
                                        ('L.A.S.S.I','dark_elixir',True),('Pet House','dark_elixir',False)]:
            self.assertIsNotNone(reason(c,'pets',Candidate(name,60_000,currency,(1,1),assignment),
                                        {'dark_elixir':259_011},(1,1)))
        c.upgrade_pets_include_assigned=True
        self.assertIsNone(reason(c,'pets',Candidate('Frosty',200_000,'dark_elixir',(1,1),True),
                                 {'dark_elixir':259_011},(1,1)))
        c.upgrade_excluded_names='L.A.S.S.I'
        self.assertIsNotNone(reason(c,'pets',pet,{'dark_elixir':259_011},(1,1)))

    def test_protect_reserves_busy_slots_heroes_and_gems(self):
        c=config('.')
        bowler=Candidate('Bowler',360000,'dark_elixir',(10,10))
        self.assertIsNone(reason(c,'research',bowler,{'dark_elixir':450790},(1,1)))
        self.assertIsNotNone(reason(c,'research',bowler,{'dark_elixir':400000},(1,1)))
        self.assertIsNotNone(reason(c,'research',bowler,{'dark_elixir':450790},(0,1)))
        for name in ('Town Hall','Barbarian King','Barbarian Klng','Unknown Building','Wall'):
            self.assertIsNotNone(reason(c,'buildings',Candidate(name,1000,'gold',(1,1)),{'gold':30000000},(3,5)))
        self.assertIsNotNone(reason(c,'research',Candidate('Bowler',1,'gems',(1,1)),{'gems':403},(1,1)))
        self.assertIsNotNone(reason(c,'research',bowler,{'dark_elixir':None},(1,1)))
        c.upgrade_excluded_names='Bowler, Blacksmith'
        self.assertIsNotNone(reason(c,'research',bowler,{'dark_elixir':450790},(1,1)))

    def test_one_builder_is_reserved(self):
        item=Candidate("Builder's Hut",6000000,'gold',(1,1))
        c=config('.')
        self.assertIsNotNone(reason(c,'buildings',item,{'gold':30000000},(1,5)))
        self.assertIsNone(reason(c,'buildings',item,{'gold':30000000},(2,5)))

    def test_digits_reject_blank_and_unknown_shapes(self):
        self.assertEqual(set(k.split('_')[0] for k in bank()),set('0123456789')|{'slash'})
        frame=np.zeros((50,200,3),np.uint8)
        self.assertIsNone(read_digits(frame))
        cv2.rectangle(frame,(10,10),(80,40),(255,255,255),-1)
        self.assertIsNone(read_digits(frame))


class UpgradeImageTests(unittest.TestCase):
    """Only isolated game controls are stored, with no account or village data."""
    fixtures=Path(__file__).with_name('fixtures')/'upgrades'

    def test_long_running_title_includes_the_first_letter_and_last_digit(self):
        frame = cv2.imread(str(self.fixtures/'electro-dragon-running-controls.png'))
        reader = UpgradeReader()
        dragon = Candidate('Electro Dragon', 7_000_000, 'elixir', (0, 0))
        self.assertEqual(detail_title(frame).casefold(), 'upgrading electro dragon to level 3')
        with patch('coc_bot.upgrades.vision.detail_title', wraps=detail_title) as read:
            self.assertEqual(reader.purchase_response(frame, 'research', dragon, MagicMock()),
                             ('running', (1642, 79)))
            self.assertEqual(read.call_count, 1)
        self.assertFalse(reader.running_detail(frame, Candidate('Dragon', 1, 'elixir', (0, 0))))
        self.assertIsNone(reader.purchase_response(frame, 'research', dragon, MagicMock(), target_level=4))
        # Clip each end of the title separately, then hide the X or the timer.
        for box in [(175, 34, 500, 104), (1360, 34, 1598, 104),
                    (1600, 34, 1686, 119), (1462, 853, 1676, 965)]:
            x0, y0, x1, y1 = box
            covered = frame.copy()
            covered[y0:y1, x0:x1] = 0
            with self.subTest(box=box):
                self.assertIsNone(reader.purchase_response(covered, 'research', dragon, MagicMock()))

    def test_title_level_preserves_thin_digits_and_excludes_punctuation(self):
        for file, suffix in [('discounted-elixir-storage-confirmation.png', '11?'),
                             ('discounted-gold-mine-confirmation.png', '15?'),
                             ('poison-running-controls.png', '5')]:
            with self.subTest(file=file):
                title = detail_title(cv2.imread(str(self.fixtures/file)))
                self.assertTrue(title.casefold().endswith('to level ' + suffix), title)

    def test_title_can_reach_either_edge_of_the_bar_without_reading_the_close_button(self):
        frame = cv2.imread(str(self.fixtures/'electro-dragon-running-controls.png'))
        reader = UpgradeReader()
        dragon = Candidate('Electro Dragon', 7_000_000, 'elixir', (0, 0))
        # Keep the actual timer and red X in place. The lettering starts
        # within 25px of the left edge or ends within 25px of the right.
        for dx in (-264, 188):
            with self.subTest(dx=dx):
                shifted = frame.copy()
                shifted[37:100, 180:1597] = np.roll(frame[37:100, 180:1597], dx, axis=1)
                self.assertTrue(reader.running_detail(shifted, dragon, target_level=3))
        frame[37:100, 180:1597] = 0
        with patch('coc_bot.upgrades.vision.text') as ocr:
            self.assertEqual(detail_title(frame), '')
            self.assertIsNone(reader.detail_close(frame))
            ocr.assert_not_called()

    def test_poison_spell_payment_frame_requires_the_named_timer_and_close(self):
        frame = cv2.imread(str(self.fixtures/'poison-running-controls.png'))
        reader = UpgradeReader()
        poison = Candidate('Poison Spell',35000,'dark_elixir',(0,0))
        self.assertEqual(reader.purchase_response(frame,'research',poison,MagicMock()),
                         ('running',(1642,79)))
        resized = cv2.resize(frame, (1600, 905), interpolation=cv2.INTER_AREA)
        self.assertEqual(reader.purchase_response(resized, 'research', poison, MagicMock(), target_level=5),
                         ('running', (1418, 68)))
        self.assertIsNone(reader.purchase_response(resized, 'research', poison, MagicMock(), target_level=6))
        for name in ('Poison', 'Haste Spell', 'Poison Lizard'):
            self.assertFalse(reader.running_detail(frame,Candidate(name,35000,'dark_elixir',(0,0))))
        for left,top,right,bottom in ((.79,.82,.895,.865),(.865,.04,.907,.113),(.26,.035,.73,.095)):
            covered = frame.copy()
            h,w = covered.shape[:2]
            covered[round(top*h):round(bottom*h),round(left*w):round(right*w)] = 0
            self.assertFalse(reader.running_detail(covered,poison))

    def test_haste_timer_and_close_survive_doubled_heading_letter(self):
        frame = cv2.imread(str(self.fixtures/'haste-running-controls.png'))
        reader = UpgradeReader()
        candidate = Candidate('Haste Spell',17000,'dark_elixir',(0,0))
        self.assertEqual(reader.purchase_response(frame,'research',candidate,MagicMock()),
                         ('running', reader.detail_close(frame)))
        self.assertIsNotNone(reader.detail_close(frame))
        self.assertIsNone(reader.purchase_response(frame,'research',Candidate('Freeze Spell',1,'gold',(0,0)),MagicMock()))

    def test_discount_reads_payable_price_not_crossed_out_price(self):
        frame=cv2.imread(str(self.fixtures/'discounted-confirmation-controls.png'))
        reader=UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame,Candidate('Archer',1_500_000,'elixir',(1,1))))
        for name,price,resource in [('Archer',3_000_000,'elixir'),('Archer',150_000,'elixir'),
                                    ('Archer',1_500_000,'gold'),('Archer',1_500_000,'gems'),
                                    ('Giant',1_500_000,'elixir')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,price,resource,(1,1))))
        # Without the observed strike, green text cannot authorize an alternate read.
        altered=frame.copy();altered[944:955,1160:1445]=0
        self.assertIsNone(reader.confirmation(altered,Candidate('Archer',1_500_000,'elixir',(1,1))))

    def test_discounted_army_camp_ignores_pale_button_shading(self):
        frame=cv2.imread(str(self.fixtures/'discounted-army-camp-confirmation.png'))
        reader=UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame,Candidate('Army Camp',125_000,'elixir',(1,1))))
        for name,price,resource in [('Army Camp',250_000,'elixir'),('Army Camp',12_500,'elixir'),
                                    ('Army Camp',125_000,'gold'),('Army Camp',125_000,'gems'),
                                    ('Barracks',125_000,'elixir')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,price,resource,(1,1))))

    def test_discount_still_requires_two_nonconflicting_strict_price_reads(self):
        from coc_bot.upgrades.vision import confirmation_price
        frame=cv2.imread(str(self.fixtures/'discounted-army-camp-confirmation.png'))
        cell=frame[838:978,1155:1451]
        for readings in ([None,125_000,None,None,None,None],
                         [250_000,125_000,125_000,None,None,None], [None]*6):
            with patch('coc_bot.upgrades.vision.resource_amount',side_effect=readings):
                self.assertIsNone(confirmation_price(cell))

    def test_discounted_gold_mine_reads_only_the_payable_elixir_price(self):
        frame = cv2.imread(str(self.fixtures / 'discounted-gold-mine-confirmation.png'))
        reader = UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame, Candidate('Gold Mine', 600_000, 'elixir', (1, 1))))
        self.assertIsNone(reader.confirmation(frame, Candidate('Gold Mine', 1_200_000, 'elixir', (1, 1))))
        self.assertIsNone(reader.confirmation(frame, Candidate('Gold Mine', 600_000, 'gold', (1, 1))))

    def test_discounted_spring_trap_requires_matching_payable_price(self):
        frame=cv2.imread(str(self.fixtures/'discounted-spring-trap-confirmation.png'))
        reader=UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame,Candidate('Spring Trap',65_000,'gold',(1,1))))
        for name,price,resource in [('Spring Trap',130_000,'gold'),('Spring Trap',6_500,'gold'),
                                    ('Spring Trap',65_000,'elixir'),('Spring Trap',65_000,'gems'),
                                    ('Bomb',65_000,'gold')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,price,resource,(1,1))))

    def test_discounted_elixir_storage_requires_matching_payable_price(self):
        frame=cv2.imread(str(self.fixtures/'discounted-elixir-storage-confirmation.png'))
        reader=UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame,Candidate('Elixir Storage',250_000,'gold',(1,1))))
        for name,price,resource in [('Elixir Storage',500_000,'gold'),('Elixir Storage',25_000,'gold'),
                                    ('Elixir Storage',250_000,'elixir'),('Elixir Storage',250_000,'gems'),
                                    ('Gold Storage',250_000,'gold')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,price,resource,(1,1))))

    def test_clan_castle_heading_corrects_only_the_inspected_whole_name(self):
        frame=cv2.imread(str(self.fixtures/'discounted-clan-castle-confirmation.png'))
        reader=UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame,Candidate('Clan Castle',600_000,'elixir',(1,1))))
        for name,price,resource in [('Clan Castle',1_200_000,'elixir'),('Clan Castle',600_000,'gold'),
                                    ('Clan Castle',600_000,'gems'),('Army Camp',600_000,'elixir')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,price,resource,(1,1))))

    def pet_frame(self):
        frame=np.zeros((1048,1853,3),np.uint8)
        frame[:,1350:]=cv2.imread(str(self.fixtures/'pet-menu-panel.png'))
        return frame

    def test_pet_menu_recognizes_slot_and_unassigned_rows(self):
        reader=UpgradeReader();frame=self.pet_frame()
        self.assertEqual(reader.menu_kind(frame),'pets')
        self.assertEqual(reader.availability(frame,'pets'),(1,1))
        rows,_=reader.pet_candidates(frame);pets={p.name:p for p in rows}
        self.assertFalse(pets['L.A.S.S.I'].assigned)
        self.assertEqual(pets['L.A.S.S.I'].cost,60_000)
        self.assertTrue(pets['Frosty'].assigned)
        self.assertEqual(pets['Mighty Yak'].cost,40_000)
        self.assertEqual(pets['Poison Lizard'].cost,75_000)
        self.assertNotIn('Greedy Raven',pets)  # Locked; no resource price.
        self.assertIsNone(reader.menu_kind((frame.astype(float)*.60).astype(np.uint8)))

    def test_pet_counter_prices_and_confirmation_use_strict_font_reads(self):
        for name,expected in [('pet-dark-counter',259_011),('pet-elixir-counter',30_932_802),
                              ('pet-yak-price',40_000),('pet-lizard-price',75_000)]:
            self.assertEqual(resource_amount(cv2.imread(str(self.fixtures/(name+'.png')))),expected)
        frame=cv2.imread(str(self.fixtures/'pet-confirmation-controls.png'))
        reader=UpgradeReader()
        self.assertIsNotNone(reader.confirmation(frame,Candidate('L.A.S.S.I',60_000,'dark_elixir',(1,1),False)))
        for name,cost,currency in [('Frosty',60_000,'dark_elixir'),('L.A.S.S.I',6_000,'dark_elixir'),
                                   ('L.A.S.S.I',60_000,'gems')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,cost,currency,(1,1),False)))

    def test_new_pet_timer_and_busy_slot_are_recognized(self):
        frame=np.zeros((1048,1853,3),np.uint8)
        frame[:,1350:]=cv2.imread(str(self.fixtures/'pet-running-panel.png'))
        reader=UpgradeReader()
        self.assertEqual(reader.menu_kind(frame),'pets')
        self.assertEqual(reader.availability(frame,'pets'),(0,1))
        self.assertEqual(reader.active_names(frame,kind='pets'),['lassi'])
        self.assertEqual(reader.active_names(self.pet_frame(),kind='pets'),[])
        for value in ['L.A.S.5.]','L.A.5.5.1','L-A:S:S.1']:
            self.assertEqual(pet_name(value),'L.A.S.S.I')

    def test_pet_assignment_is_not_guessed_when_headings_are_missing(self):
        reader=UpgradeReader();frame=self.pet_frame()
        with patch.object(reader,'_headings',return_value=[]):
            rows,_=reader.pet_candidates(frame)
        self.assertTrue(rows)
        self.assertTrue(all(p.assigned is None for p in rows))
        reader.pet_candidates(frame) # Observe the real Unassigned heading.
        with patch.object(reader,'_headings',return_value=[]):
            rows,_=reader.pet_candidates(frame)
        pets={p.name:p for p in rows}
        self.assertFalse(pets['L.A.S.S.I'].assigned)
        self.assertIsNone(pets['Frosty'].assigned)

    def test_small_free_builder_counter(self):
        counter=cv2.imread(str(self.fixtures/'builder-four-counter.png'))
        self.assertEqual(read_digits(counter,fraction=True),'4/5')
        frame=np.zeros((1048,1853,3),np.uint8)
        frame[990:1029,1369:1460]=counter
        self.assertEqual(UpgradeReader().availability(frame,'buildings'),(4,5))

    def test_small_three_digit(self):
        image=cv2.imread(str(self.fixtures/'builder-three-digit.png'))
        self.assertEqual(read_digits(image),'3')
        counter=cv2.imread(str(self.fixtures/'builder-three-counter.png'))
        self.assertEqual(read_digits(counter,fraction=True),'3/5')

    def test_full_and_partly_empty_resource_bars(self):
        for name,expected in (('before-elixir',31_000_000),('partial-elixir',13_000_000),
                              ('research-dark_elixir',450_790)):
            with self.subTest(name=name):
                image=cv2.imread(str(self.fixtures/(name+'.png')))
                self.assertEqual(resource_amount(image),expected)
        with patch('coc_bot.upgrades.vision.amount',side_effect=[31_000_000,3_000_000]):
            self.assertIsNone(resource_amount(image))

    def test_eight_digit_confirmation_keeps_leading_digit(self):
        frame=cv2.imread(str(self.fixtures/'blacksmith-confirmation.png'))
        reader=UpgradeReader()
        candidate=Candidate('Blacksmith',18_000_000,'elixir',(1,1))
        result=reader.confirmation(frame,candidate)
        self.assertIsNotNone(result)
        self.assertEqual(result['cost'],18_000_000)
        self.assertEqual(result['point'],(1301,916))
        # A truncated price or different resource must never authorize a tap.
        self.assertIsNone(reader.confirmation(frame,Candidate('Blacksmith',8_000_000,'elixir',(1,1))))
        self.assertIsNone(reader.confirmation(frame,Candidate('Blacksmith',18_000_000,'gold',(1,1))))

    def test_shaded_building_confirmation_uses_strict_isolated_price(self):
        frame=cv2.imread(str(self.fixtures/'builder-hut-gold-confirmation.png'))
        reader=UpgradeReader()
        candidate=Candidate("Builder's Hut",7_000_000,'gold',(1,1))
        result=reader.confirmation(frame,candidate)
        self.assertIsNotNone(result)
        self.assertEqual(result['cost'],7_000_000)
        self.assertEqual(result['point'],(1301,916))
        for name,price,resource in [("Builder's Hut",700_000,'gold'),
                                    ("Builder's Hut",7_000_000,'gems'),
                                    ("Builder's Hut",7_000_000,'elixir'),
                                    ('Blacksmith',7_000_000,'gold')]:
            self.assertIsNone(reader.confirmation(frame,Candidate(name,price,resource,(1,1))))
        # A disagreeing raw price must never be replaced by the expected value.
        with patch('coc_bot.upgrades.vision.amount',side_effect=[700_000,7_000_000]):
            self.assertIsNone(reader.confirmation(frame,candidate))


class UpgradeRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runner=UpgradeRunner(config(self.temp.name),MagicMock(),MagicMock(),MagicMock())
        self.runner.close=MagicMock()
        self.runner.wait=MagicMock(return_value=False)
        self.runner.open_menu=MagicMock(return_value='frame')
        self.runner.reader=MagicMock()
        self.runner.reader.purchase_response.return_value = None
        self.runner.reader.menu_kind.return_value='research'
        self.runner.reader.detail_close.return_value=None
        self.runner.reader.running_detail.return_value=False
        self.runner.reader.confirmation.return_value={'point':(50,50),'name':'Bowler','cost':360000,'currency':'dark_elixir'}
        self.item={'name':'Bowler','cost':360000,'currency':'dark_elixir','point':(10,10),'skip':None}
        self.report={'kind':'research','availability':(1,1),'balances':{'dark_elixir':450790},
                     'recommendations':[self.item],'section_complete':True}
        self.runner.inspect=MagicMock(side_effect=lambda *args:dict(self.report))

    def save_pending(self, kind, name, free_before):
        pending={'kind':kind,'name':name,'free_before':free_before,
                 'active_before':0,'phase':'confirming'}
        self.runner.path.parent.mkdir(parents=True,exist_ok=True)
        self.runner.path.write_text(json.dumps({'pending':pending}))
        return pending

    def test_other_queue_can_spend_once_and_preserves_held_receipt(self):
        from coc_bot.accounts.store import write
        for kind, held_kind in [('research','buildings'), ('buildings','research')]:
            with self.subTest(kind=kind):
                r = self.runner
                held = dict(kind=held_kind, name='Held', at='old', phase='confirming')
                write(r.path, {'held_payment': held})
                self.report.update(kind=kind)
                r.reader.menu_kind.return_value = kind
                r.reader.active_names.return_value = []
                r.reader.purchase_response.return_value = ('menu', None)
                r.input.reset_mock()
                self.assertEqual(r.run(kind,execute=True)['status'], 'started')
                self.assertEqual(r.state()['held_payment'], held)
                self.assertEqual(r.state()['last_completed']['kind'], kind)
                self.assertEqual(r.run(held_kind,execute=True)['status'], 'needs_review')
                self.assertEqual([c.args for c in r.input.tap.call_args_list], [(10,10),(50,50)])

    def test_second_hold_and_rollback_safe_review_leave_first_hold_untouched(self):
        from coc_bot.accounts.store import write
        from coc_bot.upgrades.holds import park_payment
        b = dict(kind='buildings',name='Army Camp',free_before=2,active_before=0)
        lab = dict(kind='research',name='Bowler',free_before=1,active_before=0)
        state = park_payment({'held_payment':b, 'pending':lab},lab)
        self.assertEqual(state, {'held_payment':[b,lab]})
        self.assertIsNone(park_payment(state | {'pending':lab},lab))
        self.assertIsNone(park_payment({'held_payment':b, 'pending':b},lab))
        r = self.runner
        write(r.path, state)
        for kind in ('research','buildings'):
            self.assertEqual(r.run(kind,execute=True)['status'],'needs_review')
        r.open_menu.assert_not_called()
        r.reader.active_names.return_value = ['bowler']
        r.reader.availability.side_effect = [(0,1),(1,1),(0,1),(0,1)]
        self.assertEqual(r.run('research')['status'], 'needs_review')
        self.assertEqual(r.state(), state)
        self.assertEqual(r.run('research')['status'], 'recovered')
        self.assertEqual(r.state()['held_payment'], b)
        self.assertEqual(r.state()['last_completed']['name'], 'Bowler')
        self.assertNotIn('pending', r.state())
        r.input.tap.assert_not_called()

    def test_ambiguous_holds_block_both_queues_and_review_cannot_replace_pending(self):
        from coc_bot.accounts.store import write
        from coc_bot.progression.runner import ProgressionRunner
        r = self.runner
        lab = dict(kind='research',name='Bowler',free_before=1,active_before=0)
        for bad in (None, [], {}, dict(kind='unknown',name='item'), [lab,lab], [lab,None]):
            write(r.path, {'held_payment':bad})
            for runner in (r, ProgressionRunner(r.config,r.capture,r.input,r.nav)):
                for kind in ('research','buildings'):
                    self.assertEqual(runner.run(kind,execute=True)['status'], 'needs_review')
        state = {'held_payment':lab, 'pending':dict(kind='buildings',name='Army Camp')}
        write(r.path, state)
        self.assertEqual(r.run('research')['status'],'needs_review')
        self.assertEqual(r.state(),state)
        r.open_menu.assert_not_called()
        r.capture.screenshot.assert_not_called()
        r.input.tap.assert_not_called()

    def test_building_debit_needs_both_worker_and_exact_price_on_two_frames(self):
        r = self.runner
        r.reader.menu_kind.return_value = 'buildings'
        before = {'balances':{'gold':6900625},'availability':(1,5)}
        receipt = {'kind':'buildings','name':'Spring Trap','cost':1000000,'currency':'gold'}
        for worker, gold, confirmed in [
                ((1,5), [5900625]*2, False), ((0,5), [5900626]*2, False),
                ((0,5), [5900625,None], False), ((0,5), [5900625]*2, True)]:
            state = {'pending':dict(receipt)}
            r.reader.availability.return_value = worker
            r.reader.balances.side_effect = [{'gold':v} for v in gold]
            self.assertEqual(r._confirm_building_debit(state, 'menu', before), confirmed)
            self.assertEqual('pending' in state, not confirmed)
        r.input.tap.assert_not_called()

    def test_pending_research_is_reconciled_before_building_preview(self):
        self.save_pending('research','Bowler',1)
        self.runner.reader.active_names.return_value=['bowler']
        self.runner.reader.availability.return_value=(0,1)
        self.report.update(kind='buildings',recommendations=[])
        result=self.runner.run('buildings')
        self.assertEqual(result['status'],'nothing_eligible')
        self.assertEqual(self.runner.open_menu.call_args_list,[call('research'),call('buildings')])
        self.assertNotIn('pending',self.runner.state())
        self.assertEqual(self.runner.state()['last_completed']['name'],'Bowler')
        self.runner.input.tap.assert_not_called()

    def test_finished_research_requires_before_level_and_two_agreeing_reads(self):
        for previous, reads, expected in [(5, [6, 6], 'recovered'), (6, [7, 7], 'recovered'),
                                          (5, [6, 5], 'needs_review'),
                                          (None, [], 'needs_review')]:
            with self.subTest(previous=previous, reads=reads):
                pending = self.save_pending('research', 'Bowler', 1)
                pending.update(target_level=6, row_badge_before=previous)
                self.runner.path.write_text(json.dumps({'pending': pending}))
                self.runner.reader.active_names.return_value = []
                self.runner.reader.availability.return_value = (1, 1)
                self.runner._research_level = MagicMock(side_effect=reads)
                self.assertEqual(self.runner.run('research', execute=True)['status'], expected)
                self.assertEqual('pending' in self.runner.state(), expected != 'recovered')
                self.runner.input.tap.assert_not_called()

    def test_pending_pet_is_reconciled_on_pet_tab_before_buildings(self):
        self.save_pending('pets','L.A.S.S.I',1)
        self.runner.reader.active_names.return_value=['lassi']
        self.runner.reader.availability.return_value=(0,1)
        self.report.update(kind='buildings',recommendations=[])
        self.assertEqual(self.runner.run('buildings')['status'],'nothing_eligible')
        self.assertEqual(self.runner.open_menu.call_args_list,[call('pets'),call('buildings')])
        self.runner.reader.active_names.assert_called_once_with('frame',kind='pets')
        self.assertNotIn('pending',self.runner.state())
        self.runner.input.tap.assert_not_called()

    def test_unresolved_pet_outcome_blocks_other_upgrade_categories(self):
        pending=self.save_pending('pets','L.A.S.S.I',1)
        self.runner.reader.active_names.return_value=[]
        self.runner.reader.availability.return_value=(0,1)
        self.assertEqual(self.runner.run('research',execute=True)['status'],'needs_review')
        self.assertEqual(self.runner.state()['pending'],pending)
        self.runner.input.tap.assert_not_called()

    def test_unavailable_pet_tab_defers_only_after_verified_return_without_pending_payment(self):
        from coc_bot.upgrades.runner import UpgradeReturnUnverified
        self.runner.open_menu.side_effect = ValueError('Wrong Build tab')
        self.assertEqual(self.runner.run('pets', execute=True)['status'], 'blocked')
        self.runner.close.assert_called_once()
        self.runner.close.side_effect = UpgradeReturnUnverified('No Home')
        with self.assertRaises(UpgradeReturnUnverified):
            self.runner.run('pets', execute=True)
        self.runner.close.side_effect = None
        receipt = self.save_pending('pets', 'Diggy', 1)
        with self.assertRaisesRegex(ValueError, 'Wrong Build tab'):
            self.runner.run('pets', execute=True)
        self.assertEqual(self.runner.state()['pending'], receipt)
        self.runner.input.tap.assert_not_called()

    def test_unreadable_pet_slot_blocks_without_scrolling_or_selecting(self):
        self.report.update(kind='pets', availability=None)
        self.assertEqual(self.runner.run('pets', execute=True)['status'], 'blocked')
        self.runner.input.tap.assert_not_called()
        self.runner.input.swipe.assert_not_called()

    def test_pet_assignment_change_after_preview_blocks_spending(self):
        self.report.update(kind='pets')
        self.item.update(name='L.A.S.S.I',cost=60_000,assigned=False)
        changed=dict(self.report,recommendations=[dict(self.item,assigned=True)])
        self.runner.reader.menu_kind.return_value='pets'
        self.runner.inspect.side_effect=[dict(self.report),changed]
        self.assertEqual(self.runner.run('pets',execute=True)['status'],'changed')
        self.runner.input.tap.assert_not_called()

    def test_pending_building_is_reconciled_before_research_preview(self):
        self.save_pending('buildings','Blacksmith',4)
        self.runner.reader.active_names.return_value=['blacksmith']
        self.runner.reader.availability.return_value=(3,5)
        result=self.runner.run('research')
        self.assertEqual(result['status'],'ready')
        self.assertEqual(self.runner.open_menu.call_args_list,[call('buildings'),call('research')])
        self.assertNotIn('pending',self.runner.state())
        self.runner.input.tap.assert_not_called()

    def test_unresolved_other_category_blocks_spending_and_retains_intent(self):
        pending=self.save_pending('research','Bowler',1)
        self.runner.reader.active_names.return_value=[]
        self.runner.reader.availability.return_value=(0,1)
        result=self.runner.run('buildings',execute=True)
        self.assertEqual(result['status'],'needs_review')
        self.runner.open_menu.assert_called_once_with('research')
        self.runner.inspect.assert_not_called()
        self.runner.input.tap.assert_not_called()
        self.assertEqual(self.runner.state()['pending'],pending)

    def test_stop_after_reconciliation_does_not_start_a_new_upgrade(self):
        self.save_pending('research','Bowler',1)
        self.runner.reader.active_names.return_value=['bowler']
        self.runner.reader.availability.return_value=(0,1)
        self.runner.open_menu.side_effect=['frame',None]
        result=self.runner.run('buildings',execute=True)
        self.assertEqual(result['status'],'stopped')
        self.runner.inspect.assert_not_called()
        self.runner.input.tap.assert_not_called()

    def test_invalid_pending_category_blocks_without_navigation(self):
        pending=self.save_pending('unknown','Bowler',1)
        result=self.runner.run('buildings',execute=True)
        self.assertEqual(result['status'],'needs_review')
        self.runner.open_menu.assert_not_called()
        self.runner.input.tap.assert_not_called()
        self.assertEqual(self.runner.state()['pending'],pending)

    def test_preview_never_sends_spending_taps(self):
        report=self.runner.run('research')
        self.assertEqual(report['status'],'ready')
        self.runner.input.tap.assert_not_called()
        self.assertFalse(self.runner.path.exists())

    def test_changed_price_or_token_blocks_spending(self):
        self.assertEqual(self.runner.run('research',execute=True,expected='wrong')['status'],'changed')
        self.runner.input.tap.assert_not_called()

    def test_durable_intent_precedes_spending_and_no_duplicate_on_uncertainty(self):
        def tap(x,y,**kwargs):
            if (x,y)==(50,50):
                state=json.loads(self.runner.path.read_text())
                self.assertEqual(state['pending']['phase'],'confirming')
        self.runner.input.tap.side_effect=tap
        self.runner.reader.active_names.return_value=[]
        self.runner.reader.availability.return_value=(1,1)
        result=self.runner.run('research',execute=True)
        self.assertEqual(result['status'],'needs_review')
        calls=self.runner.input.tap.call_count
        self.assertEqual(self.runner.run('research',execute=True)['status'],'needs_review')
        self.assertEqual(self.runner.input.tap.call_count,calls)

    def test_matching_timer_and_busy_slot_confirm_research(self):
        self.runner.reader.active_names.side_effect=[[],['bowler']]
        self.runner.reader.availability.return_value=(0,1)
        result=self.runner.run('research',execute=True)
        self.assertEqual(result['status'],'started')
        self.assertNotIn('pending',self.runner.state())
        self.assertEqual(self.runner.state()['last_completed']['name'],'Bowler')

    def test_clean_menu_or_home_accepts_without_timer_or_balance_proof(self):
        for screen in ('menu','home'):
            self.runner.reader.purchase_response.return_value = (screen,None)
            self.assertEqual(self.runner.run('research',execute=True)['status'],'started')
            self.assertEqual(self.runner.state()['last_completed']['verified_by'],'purchase_closed_to_'+screen)
            self.assertNotIn('pending',self.runner.state())
        self.runner.reader.availability.assert_called_once()

    def test_shortfall_is_rejected_and_only_the_close_button_is_tapped(self):
        self.runner.reader.purchase_response.side_effect = [None, ('shortfall',(80,10)), ('shortfall',(80,10))]
        result = self.runner.run('research',execute=True)
        self.assertEqual(result['status'],'blocked')
        self.assertEqual(self.runner.state()['last_rejected']['phase'],'rejected')
        self.assertNotIn('last_completed', self.runner.state())
        self.assertEqual([c.args for c in self.runner.input.tap.call_args_list],[(10,10),(50,50),(80,10)])

    def test_late_popup_prevents_assuming_success_or_replaying_payment(self):
        self.runner.reader.purchase_response.side_effect = [('menu',None), None, None, None]
        self.assertEqual(self.runner.run('research',execute=True)['status'],'needs_review')
        self.assertIn('pending', self.runner.state())
        self.runner.reader.active_names.return_value = []
        self.runner.reader.availability.return_value = (1,1)
        self.assertEqual(self.runner.run('research',execute=True)['status'],'needs_review')
        self.assertEqual([c.args for c in self.runner.input.tap.call_args_list],[(10,10),(50,50)])

    def test_building_timer_is_verified_after_reopening_a_scrolled_list(self):
        self.item.update(name='Army Camp', cost=750_000, currency='elixir')
        self.report.update(kind='buildings', availability=(2, 3), balances={'elixir': 3_000_000})
        self.runner.reader.confirmation.return_value = {
            'point': (50, 50), 'name': 'Army Camp', 'cost': 750_000, 'currency': 'elixir',
        }
        scrolled_after = np.zeros((100, 100, 3), dtype=np.uint8)
        self.runner.open_menu.side_effect = ['selected page', 'reopened top']
        self.runner._building_selection_start = 'top before selection'
        self.runner.capture.screenshot.side_effect = ['selected page', 'detail', 'detail', *[scrolled_after]*4]
        self.runner.reader.menu_kind.return_value = 'buildings'
        self.runner.reader.active_names.side_effect = [['armycamp'], [], ['armycamp', 'armycamp']]
        self.runner.reader.availability.return_value = (1, 3)

        self.assertEqual(self.runner.run('buildings', execute=True)['status'], 'started')
        self.assertEqual(self.runner.reader.active_names.call_args_list[0], call('top before selection'))
        self.assertEqual(self.runner.reader.active_names.call_args_list[-1], call('reopened top'))
        self.assertEqual(self.runner.input.tap.call_args_list, [
            call(10, 10, jitter=0), call(50, 50, jitter=0), call(98, 3, jitter=0),
        ])
        self.assertEqual(self.runner.state()['last_completed']['active_before'], 1)
        self.assertNotIn('pending', self.runner.state())

    def test_mismatched_confirmation_never_spends(self):
        self.runner.reader.confirmation.return_value=None
        result=self.runner.run('research',execute=True)
        self.assertEqual(result['status'],'blocked')
        self.runner.input.tap.assert_called_once_with(10,10,jitter=0)

    def test_running_detail_is_closed_without_using_finish_now(self):
        self.runner.reader.running_detail.return_value=True
        self.runner.reader.detail_close.return_value=(80,10)
        self.runner.reader.active_names.side_effect=[[],['bowler']]
        self.runner.reader.availability.return_value=(0,1)
        result=self.runner.run('research',execute=True)
        self.assertEqual(result['status'],'started')
        points=[call.args for call in self.runner.input.tap.call_args_list]
        self.assertEqual(points,[(10,10),(50,50),(80,10)])

    def test_missing_close_point_keeps_the_receipt_and_never_repeats_payment(self):
        self.runner.reader.running_detail.return_value = True
        self.runner.reader.detail_close.return_value = None
        self.assertEqual(self.runner.run('research', execute=True)['status'], 'needs_review')
        self.assertIn('pending', self.runner.state())
        self.assertEqual([c.args for c in self.runner.input.tap.call_args_list], [(10,10), (50,50)])

    def test_electro_dragon_settles_on_two_screens_without_replaying_payment(self):
        frame = cv2.imread(str(UpgradeImageTests.fixtures/'electro-dragon-running-controls.png'))
        self.item.update(name='Electro Dragon', cost=7_000_000, currency='elixir')
        r = self.runner
        r.reader.confirmation.return_value = dict(point=(50,50), level_text='Upgrade Electro Dragon to Level 3?')
        r.reader.active_names.return_value = []
        r.reader.purchase_response = UpgradeReader().purchase_response
        r._research_level = MagicMock(return_value=3)
        r.capture.screenshot.side_effect = ['list', 'confirm', 'confirm', frame, frame.copy()]
        self.assertEqual(r.run('research', execute=True)['status'], 'started')
        self.assertEqual(r.capture.screenshot.call_count, 5)
        self.assertEqual([c.args for c in r.input.tap.call_args_list], [(10,10), (50,50), (1642,79)])
        self.assertNotIn('pending', r.state())
        self.assertEqual(r.state()['last_completed']['verified_by'], 'running_detail')
        self.assertEqual(r.state()['last_completed']['target_level'], 3)

    def test_pet_original_detail_can_be_closed_but_requires_busy_slot_and_name(self):
        self.report.update(kind='pets')
        self.item.update(name='L.A.S.S.I',cost=60_000,assigned=False)
        self.runner.reader.menu_kind.return_value='pets'
        self.runner.reader.detail_close.return_value=(80,10)
        self.runner.reader.active_names.side_effect=[[],['lassi']]
        self.runner.reader.availability.return_value=(0,1)
        self.assertEqual(self.runner.run('pets',execute=True)['status'],'started')
        self.assertEqual([c.args for c in self.runner.input.tap.call_args_list],[(10,10),(50,50),(80,10)])

    def test_corrupt_journal_blocks_further_spending(self):
        self.runner.path.parent.mkdir(parents=True)
        self.runner.path.write_text('')
        self.assertEqual(self.runner.run('research',execute=True)['status'],'needs_review')
        self.runner.input.tap.assert_not_called()

    def test_stop_before_navigation(self):
        self.runner.stop=lambda:True
        self.assertEqual(self.runner.run('research',execute=True)['status'],'stopped')
        self.runner.open_menu.assert_not_called()


class UpgradeSchedulingTests(unittest.TestCase):
    def test_automatic_pet_check_saves_only_the_correct_slots_timer_and_keeps_cursor(self):
        from coc_bot.accounts.store import read, write
        from coc_bot.progression.runner import ProgressionRunner
        bot = self.make_bot()
        bot.config.account_tag = '#PYLQG'
        bot.config.upgrade_pets_enabled = bot.config.progression_enabled = True
        bot._visit = MagicMock()
        bot._visit.load.return_value = {'started_at':99}
        path = bot.config.data_dir/'upgrades/maintenance.json'
        lab = {'at':52, 'status':'busy', 'estimated_ends':[12345]}
        write(path, {'account':bot.config.account_tag, 'categories':{'research':lab},
                     'visit':99, 'remaining':['buildings']})
        panel = np.zeros((1048,1853,3),np.uint8)
        panel[:,1350:] = cv2.imread(str(Path(__file__).parent/'fixtures/upgrades/pet-running-panel.png'))
        with patch('coc_bot.upgrades.timers.text', return_value='L.A.S.S.I'), \
             patch.object(ProgressionRunner,'open_menu',return_value=panel) as opened, \
             patch.object(ProgressionRunner,'close'), patch('time.time',return_value=501):
            self.assertTrue(bot._maybe_run_upgrades(only_kind='pets'))
            opened.assert_called_once_with('pets')
        saved = read(path)
        self.assertEqual(saved['remaining'], ['buildings'])
        self.assertEqual(saved['categories']['research'], lab)
        pets = saved['categories']['pets']
        self.assertEqual((pets['at'],pets['status'],pets['availability']), (501,'busy',[0,1]))
        self.assertEqual(pets['estimated_ends'], [501+71*3600])
        self.assertEqual(pets['upgrades'], [{'name':'L.A.S.S.I', 'estimated_end':501+71*3600}])
        bot.nav_input.tap.assert_not_called()
        with patch.object(ProgressionRunner, 'run', return_value={'status':'nothing_eligible','availability':(1,1)}):
            bot._maybe_run_upgrades(only_kind='pets')
        self.assertEqual(read(path)['categories']['pets']['estimated_ends'], [])
        self.assertEqual(read(path)['categories']['pets']['upgrades'], [])

    def test_uncertain_return_cannot_delay_other_queue_after_verified_handoff(self):
        from coc_bot.accounts.store import read
        from coc_bot.runtime.verification import UpgradeNeedsReview
        from coc_bot.upgrades.runner import UpgradeReturnUnverified
        bot = self.make_bot()
        receipt = dict(kind='research', name='Barbarian', phase='confirming')
        with patch('coc_bot.upgrades.runner.UpgradeRunner') as runner:
            runner.return_value.run.side_effect = UpgradeReturnUnverified('Return to Home unclear')
            runner.return_value.state.return_value = {'pending':receipt}
            with self.assertRaises(UpgradeNeedsReview) as error:
                bot._maybe_run_upgrades()
        self.assertEqual(error.exception.receipt, receipt)
        self.assertNotIn('navigation_retry_at', read(bot.config.data_dir/'upgrades/maintenance.json', {}))

    def test_held_queue_never_starves_other_queue_or_replays_from_visit_cursor(self):
        from coc_bot.accounts.store import write
        for held_kind, allowed in [('research','buildings'), ('buildings','research'),
                                   ('construction','research'), ('wall','research'), ('obstacle','research')]:
            with self.subTest(held_kind=held_kind):
                bot = self.make_bot()
                bot.config.upgrade_buildings_enabled = True
                bot._visit = MagicMock()
                bot._visit.load.return_value = {'started_at':99}
                data = bot.config.data_dir/'upgrades'
                write(data/'maintenance.json', {'visit':99,'remaining':['buildings','research']})
                write(data/'state.json', {'held_payment':dict(kind=held_kind,name='Held')})
                with patch('coc_bot.upgrades.runner.UpgradeRunner') as runner:
                    runner.return_value.run.return_value = {'status':'busy'}
                    self.assertTrue(bot._maybe_run_upgrades())
                    runner.return_value.run.assert_called_once_with(allowed,execute=True)

    def test_fill_builders_after_giving_lab_and_pets_a_turn(self):
        bot=self.make_bot();bot.config.upgrade_buildings_enabled=True;bot.config.upgrade_pets_enabled=True
        with patch('coc_bot.upgrades.runner.UpgradeRunner') as runner:
            runner.return_value.run.side_effect=[{'status':s} for s in ('started','started','started','started','nothing_eligible')]
            self.assertTrue(bot._maybe_run_upgrades())
            self.assertEqual([c.args[0] for c in runner.return_value.run.call_args_list],
                             ['buildings','research','pets','buildings','buildings'])

    def test_uncertain_upgrade_stops_remaining_categories(self):
        from coc_bot.runtime.verification import ActionNeedsReview
        bot=self.make_bot();bot.config.upgrade_buildings_enabled=True
        with patch('coc_bot.upgrades.runner.UpgradeRunner') as runner:
            runner.return_value.run.return_value={'status':'needs_review'}
            runner.return_value.state.return_value={'pending':{'kind':'buildings','phase':'confirming'}}
            with self.assertRaises(ActionNeedsReview):bot._maybe_run_upgrades()
            runner.return_value.run.assert_called_once_with('buildings',execute=True)

    def make_bot(self):
        from coc_bot.bot import DonationBot
        bot=object.__new__(DonationBot)
        bot.config=SimpleNamespace(dry_run=False,upgrade_buildings_enabled=False,
                                   upgrade_research_enabled=True,upgrade_interval_seconds=900)
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        bot.config.data_dir=Path(temp.name)
        bot._state='scan_chat'
        bot._stop_requested=False
        bot._next_upgrade_check=0
        bot.capture=MagicMock()
        bot.navigator=MagicMock()
        bot.nav_input=MagicMock()
        bot.game_state=MagicMock()
        bot.set_mode=MagicMock()
        bot._has_donate_request=MagicMock(return_value=False)
        return bot

    def test_no_upgrade_during_donation_practice_stop_or_disabled_mode(self):
        for scenario in ('donate','practice','stop','disabled'):
            bot=self.make_bot()
            if scenario=='donate': bot._state='donate'
            if scenario=='practice': bot.config.dry_run=True
            if scenario=='stop': bot._stop_requested=True
            if scenario=='disabled': bot.config.upgrade_research_enabled=False
            self.assertFalse(bot._maybe_run_upgrades(),scenario)
            bot.capture.screenshot.assert_not_called()

    def test_visible_request_takes_priority_and_checks_respect_interval(self):
        bot=self.make_bot()
        bot._has_donate_request.return_value=True
        self.assertFalse(bot._maybe_run_upgrades())
        self.assertEqual(bot._next_upgrade_check,0)
        bot._has_donate_request.return_value=False
        with patch('coc_bot.upgrades.runner.UpgradeRunner') as runner:
            runner.return_value.run.return_value={'status':'nothing_eligible'}
            self.assertTrue(bot._maybe_run_upgrades())
            runner.return_value.run.assert_called_once_with('research',execute=True)
            self.assertFalse(bot._maybe_run_upgrades())
            runner.assert_called_once()

    def test_pet_only_schedule_is_supported_and_can_be_disabled(self):
        bot=self.make_bot();bot.config.upgrade_research_enabled=False;bot.config.upgrade_pets_enabled=True
        with patch('coc_bot.upgrades.runner.UpgradeRunner') as runner:
            runner.return_value.run.return_value={'status':'nothing_eligible'}
            self.assertTrue(bot._maybe_run_upgrades())
            runner.return_value.run.assert_called_once_with('pets',execute=True)
        bot._next_upgrade_check=0;bot.config.upgrade_pets_enabled=False
        self.assertFalse(bot._maybe_run_upgrades())

    def test_scheduler_recovers_research_before_buildings_even_if_research_disabled(self):
        for research_enabled in (True,False):
            with self.subTest(research_enabled=research_enabled), tempfile.TemporaryDirectory() as folder:
                bot=self.make_bot()
                bot.config.data_dir=Path(folder)
                bot.config.upgrade_buildings_enabled=True
                bot.config.upgrade_research_enabled=research_enabled
                runner=UpgradeRunner(bot.config,bot.capture,bot.nav_input,bot.navigator,bot.should_stop)
                runner.open_menu=MagicMock(return_value='frame')
                runner.close=MagicMock()
                runner.reader=MagicMock()
                runner.reader.active_names.return_value=['bowler']
                runner.reader.availability.return_value=(0,1)
                runner.inspect=MagicMock(side_effect=lambda kind,frame:{
                    'kind':kind,'recommendations':[],'section_complete':True})
                runner.path.parent.mkdir(parents=True)
                runner.path.write_text(json.dumps({'pending':{'kind':'research','name':'Bowler',
                    'free_before':1,'active_before':0,'phase':'confirming'}}))
                with patch('coc_bot.upgrades.runner.UpgradeRunner',return_value=runner):
                    self.assertTrue(bot._maybe_run_upgrades())
                expected=[call('research'),call('buildings')]
                if research_enabled: expected.append(call('research'))
                self.assertEqual(runner.open_menu.call_args_list,expected)
                self.assertNotIn('pending',runner.state())
                self.assertEqual(runner.state()['last_completed']['name'],'Bowler')
                bot.nav_input.tap.assert_not_called()
