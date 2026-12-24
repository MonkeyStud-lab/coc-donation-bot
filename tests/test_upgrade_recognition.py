"""Home upgrade list variants and fail-closed single-wall checks."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np

from coc_bot.builder_base.progression import BuilderProgressionReader
from coc_bot.progression.reader import ProgressionReader, _row_title
from coc_bot.progression.runner import ProgressionRunner
from coc_bot.progression.walls import _lower_price, wall_panel


def screen():
    return np.zeros((1048,1853,3), np.uint8)


class ResearchTimerTests(TestCase):
    @patch('coc_bot.upgrades.vision.text')
    def test_thin_green_progress_bar_uses_the_whole_laboratory_line(self, read):
        reader = ProgressionReader()
        reader._headings = Mock(return_value=[('suggestedupgrades',142,158)])
        frame = screen()
        frame[84:129,1369:1372] = (0,190,0)
        read.side_effect = ['Barbarian 3H 59m', 'Barbarian 3h59M']
        self.assertEqual(reader.active_names(frame,'research'), ['barbarian'])
        for call in read.call_args_list:
            self.assertEqual(call.args[0].shape, (85,468))
        read.reset_mock()
        frame[84:129,1369:1372] = 0
        self.assertEqual(reader.active_names(frame,'research'), [])
        read.assert_not_called()

    @patch('coc_bot.upgrades.vision.text')
    def test_unverified_timers_cannot_rescue_a_misread_name(self, read):
        reader = ProgressionReader()
        reader._headings = Mock(return_value=[('suggestedupgrades',142,158)])
        frame = screen()
        frame[84:129,1369:1372] = (0,190,0)
        for other in ('Archer 3h 59m', 'Barbarian 3h 9m', 'Barbarian', 'Barbarian 300000'):
            read.side_effect = ['Barbarian 3h 59m', other, 'Barrbariagn']
            self.assertNotIn('barbarian', reader.active_names(frame,'research'))


class BuildingCardsTests(TestCase):
    def test_long_titles_keep_full_rows_without_including_clipped_edges(self):
        image = screen()
        for top in (92, 201, 284, 890):
            image[top:top+68,1482:1797] = (85,140,180)
            image[top+10:top+31,1482:1683] = 255  # 36% of the row still shows its background
        self.assertEqual(list(ProgressionReader()._card_bands(image, 'buildings')),
                         [(201,269,False,False), (284,352,False,False)])
        self.assertEqual(list(BuilderProgressionReader()._card_bands(image, 'buildings')), [])

    @patch('coc_bot.progression.reader.text')
    def test_faint_name_needs_agreeing_retries(self, read):
        title = np.full((34,278,3), 215, np.uint8)
        read.side_effect = ['', '', 'Hero Hall _', 'Hero Hall -']
        self.assertEqual(_row_title(title, None)[0], 'Hero Hall _')
        self.assertTrue(read.call_args_list[0].args[0].min() == 0)
        self.assertTrue(read.call_args_list[2].args[0].min() == 255)
        for other in ('', 'Town Hall'):
            read.side_effect = ['', '', 'Hero Hall', other]
            self.assertEqual(_row_title(title, None)[0], '')

    def test_tall_card_has_centered_price_and_no_guessed_level(self):
        image = screen()
        image[567:670,1436:1850] = (85,140,180)
        image[611:652,1575:1816] = (70,125,175)
        with patch('coc_bot.progression.reader.text', return_value='Town Hall'), \
             patch('coc_bot.progression.reader.resource_amount', return_value=25000) as price, \
             patch('coc_bot.progression.reader.currency', return_value='gold'):
            row, = ProgressionReader()._read_rows(image, 'buildings')
        self.assertTrue(np.all(price.call_args.args[0] == (70,125,175)))
        self.assertEqual((row['name'], row['cost'], row['point'][1]), ('Town Hall', 25000, 618))
        self.assertIsNone(row.get('target_level'))

    def test_blue_cards_require_new_text_and_are_separate_from_research(self):
        image = screen()
        image[201:269,1435:1810] = (203,144,37)
        reader = ProgressionReader()
        self.assertEqual(list(reader._card_bands(image, 'buildings')), [(201,269,True,False)])
        self.assertEqual(list(reader._card_bands(image, 'research')), [])
        with patch('coc_bot.progression.reader.text', side_effect=['Wall', 'New', 'FREE', 'Gold Storage', 'Level']), \
             patch('coc_bot.progression.reader.resource_amount', side_effect=[None,6000]), \
             patch('coc_bot.progression.reader.currency', side_effect=[None,'elixir']):
            wall, = reader._read_rows(image, 'buildings')
            ambiguous, = reader._read_rows(image, 'buildings')
        self.assertEqual((wall['new'], wall['currency'], wall['cost']), (True, 'free', 0))
        self.assertEqual((ambiguous['name'], ambiguous['cost'], ambiguous['currency']), ('', None, None))

    def test_unpriced_existing_hero_hall_does_not_hold_a_verified_storage_upgrade(self):
        with TemporaryDirectory() as folder:
            cfg = SimpleNamespace(data_dir=Path(folder), upgrade_builders_reserved=0, upgrade_excluded_names='',
                                  upgrade_gold_reserve=0, upgrade_elixir_reserve=0, upgrade_dark_elixir_reserve=0)
            runner = ProgressionRunner(cfg, Mock(), Mock(), Mock())
            runner.capture.screenshot.return_value = screen()
            runner.reader = Mock()
            runner.reader.filters_open.return_value = False
            runner.reader.menu_kind.return_value = None
            runner.reader.availability.return_value = (2,3)
            runner.open_menu = Mock()
            runner.close = Mock()
            storage = dict(name='Gold Storage', cost=6000, currency='elixir', new=False, point=(1400,160))
            hall = storage | dict(name='Hero Hall', cost=None)
            free = storage | dict(name='Wall', currency='free', cost=0, new=True)
            runner.inventory = dict(complete=True, unknown=True, rows=[hall,free,storage],
                                    unfiltered=True, busy=True, balances={'gold':10000,'elixir':10000})
            runner.scan = Mock(return_value=runner.inventory)
            self.assertEqual(runner.run('buildings')['selected'], storage)
            storage['red'] = True
            self.assertEqual(runner.run('buildings')['status'], 'waiting')
            hall['name'] = ''
            self.assertEqual(runner.run('buildings')['status'], 'blocked')
            runner.input.tap.assert_not_called()


class LowerWallTests(TestCase):
    def plate(self):
        plate = np.zeros((51,138,3), np.uint8)
        cv2.rectangle(plate, (0,12), (137,50), (240,240,240), 1)
        plate[41:,46:117] = 240
        plate[24:32,23:27] = 235  # Short glint to the left of the digits.
        for x in (62,77,95,112):
            plate[22:40,x:x+12] = 230
        return plate

    @patch('coc_bot.upgrades.digits.read_digits')
    def test_lower_plate_needs_all_digits_twice(self, digits):
        digits.side_effect = ['5000','5000', '5000','9000', '500']
        self.assertEqual(_lower_price(self.plate()), 5000)
        self.assertIsNone(_lower_price(self.plate()))
        self.assertIsNone(_lower_price(self.plate()))

    @patch('coc_bot.upgrades.digits.read_digits', return_value='5000')
    def test_red_or_extra_digit_cannot_be_dropped(self, digits):
        red = self.plate()
        red[22:40,62:74] = (0,0,255)
        self.assertIsNone(_lower_price(red))
        leading = self.plate()
        leading[22:40,46:50] = 245
        self.assertIsNone(_lower_price(leading))

    @patch('coc_bot.upgrades.digits.read_digits', return_value='500')
    def test_missing_final_or_middle_zero_cannot_shrink_the_price(self, digits):
        for x in (77,95,112):
            plate = self.plate()
            plate[22:40,x:x+12] = 0
            self.assertIsNone(_lower_price(plate))
        digits.assert_not_called()

    @patch('coc_bot.progression.walls.currency', return_value='gold')
    @patch('coc_bot.progression.walls.selected_title')
    @patch('coc_bot.progression.bulk_walls.controls')
    @patch('coc_bot.upgrades.digits.read_digits', return_value='5000')
    def test_lower_layout_requires_both_buttons_and_title(self, digits, controls, title, resource):
        image = screen()
        image[832:883,693:831] = self.plate()
        controls.side_effect = [[(773,964)],[(566,966)]] * 3 + [[(773,964)],[]]
        title.side_effect = ['', 'Wall (Level 2)', '', 'Gold Mine (Level 2)', '', 'Wall (Level 2)', '']
        result = wall_panel(image)
        self.assertEqual((result['level'], result['cost'], result['point']), (2,5000,(773,964)))
        self.assertIsNone(wall_panel(image))
        resource.return_value = 'gems'
        self.assertIsNone(wall_panel(image))
        self.assertIsNone(wall_panel(image))


class RedCardTests(TestCase):
    @patch('coc_bot.progression.reader.text')
    @patch('coc_bot.upgrades.digits.read_digits')
    def test_heavy_red_price_requires_agreement_with_thinner_glyphs(self, digits, text):
        from coc_bot.progression.reader import _card_price
        price = np.zeros((41,241,3), np.uint8)
        price[9:26,115:234] = (65,65,220)
        for label, expected in [('5500000', 5500000), ('500000', None)]:
            text.return_value = label
            with patch('coc_bot.progression.reader.resource_amount', return_value=None), \
                 patch('coc_bot.progression.reader.amount', return_value=None):
                digits.side_effect = [None, '5500000']
                self.assertEqual(_card_price(price, None), (expected, True))

    def test_red_after_reopening_list_invalidates_earlier_choice(self):
        with TemporaryDirectory() as folder:
            runner = ProgressionRunner(SimpleNamespace(data_dir=Path(folder)), Mock(), Mock(), Mock())
            runner.reader = Mock()
            wanted = dict(name='Hero Hall', cost=5500000, currency='elixir', new=False, point=(1594,526))
            runner.reader.rows.return_value = [wanted | {'red':True}]
            runner.target = wanted
            runner.eligibility = Mock(return_value=None)
            self.assertEqual(runner.inspect('buildings', screen())['recommendations'], [])
            runner.eligibility.assert_not_called()
            runner.input.tap.assert_not_called()


class LaboratoryStartTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runner = ProgressionRunner(SimpleNamespace(data_dir=Path(folder.name)), Mock(), Mock(), Mock())
        self.runner.wait = Mock(return_value=False)
        self.runner.clear_filters = Mock(side_effect=AssertionError("Building controls on Research"))
        self.runner.reader = Mock()
        self.runner.reader.menu_kind.return_value = 'research'
        self.runner.reader.availability.return_value = (1,1)
        self.runner.reader.unfiltered_top.return_value = False
        self.runner.reader.research_complete_label.return_value = False
        self.runner.reader.rows.return_value = []
        self.first = screen()
        self.second = screen()
        self.runner.capture.screenshot.return_value = self.second

    def test_omitted_suggestions_with_no_rows_defers_without_opening_filters(self):
        from coc_bot.progression.runner import ResearchUnavailable
        with self.assertRaisesRegex(ResearchUnavailable, 'No research rows'):
            self.runner.scan(self.first, 'research')
        self.assertEqual(self.runner.reader.rows.call_count, 2)
        self.runner.input.tap.assert_not_called()
        self.runner.input.swipe.assert_not_called()

    @patch('coc_bot.progression.reader.text')
    def test_completion_label_requires_the_whole_notice(self, read):
        reader = ProgressionReader()
        read.side_effect = ['All  UpgRades Complete', 'Upgrades Complete', 'Not All Upgrades Complete', '']
        self.assertTrue(reader.research_complete_label(self.first))
        for _ in range(3):
            self.assertFalse(reader.research_complete_label(self.first))

    def test_completed_lab_needs_two_empty_lists_and_two_notices(self):
        from coc_bot.progression.runner import ResearchUnavailable
        label = self.runner.reader.research_complete_label
        label.side_effect = [True, True, True, False]
        with self.assertRaisesRegex(ResearchUnavailable, 'all upgrades complete'):
            self.runner.scan(self.first, 'research')
        self.assertIs(label.call_args_list[0].args[0], self.first)
        self.assertIs(label.call_args_list[1].args[0], self.second)
        with self.assertRaisesRegex(ResearchUnavailable, 'No research rows'):
            self.runner.scan(self.first, 'research')
        self.runner.reader.rows.return_value = [dict(name='Goblin', cost=45000)]
        with self.assertRaisesRegex(ValueError, 'heading is unverified'):
            self.runner.scan(self.first, 'research')
        self.assertEqual(label.call_count, 4)
        self.runner.input.tap.assert_not_called()
        self.runner.input.swipe.assert_not_called()

    def test_still_loading_research_returns_fresh_verified_frame(self):
        self.runner.reader.unfiltered_top.side_effect = [False, True]
        self.assertIs(self.runner._home_research_start(self.first), self.second)
        self.runner.input.tap.assert_not_called()

    def test_changed_tab_or_missing_heading_with_prices_remain_blocked(self):
        self.runner.reader.menu_kind.side_effect = ['research', 'buildings']
        with self.assertRaisesRegex(ValueError, 'tab changed'):
            self.runner.scan(self.first, 'research')
        self.runner.reader.menu_kind.side_effect = None
        self.runner.reader.rows.return_value = [dict(name='Goblin', cost=45000)]
        with self.assertRaisesRegex(ValueError, 'heading is unverified'):
            self.runner.scan(self.first, 'research')
        self.runner.input.tap.assert_not_called()
