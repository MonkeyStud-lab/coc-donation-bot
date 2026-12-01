from pathlib import Path
import shutil
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

import cv2

from coc_bot.config import load_config
from coc_bot.donation.executor import DonationExecutor
from coc_bot.donation.layout import DonationLayout, DonationLayoutSession
from coc_bot.upgrades.runner import UpgradeRunner, write_json
from coc_bot.vision.notices import black_friday_close_button, home_star_bonus_button


FIXTURES = Path(__file__).parent/'fixtures'


class ReviewRegressions(TestCase):
    @skipUnless(shutil.which('tesseract'), 'requires production OCR')
    def test_donation_counters_on_real_panel(self):
        frame = cv2.imread(str(FIXTURES/'requests/specific-request.png'))
        executor = DonationExecutor(load_config(),Mock(),Mock())
        executor.inventory_parser.layout_session = DonationLayoutSession(DonationLayout.detect(frame))
        self.assertEqual(executor._read_counter(frame,'donation_troop_bar'),(0,40))
        self.assertEqual(executor._read_counter(frame,'donation_spell_bar'),(0,3))

    def test_quality_accounting_requires_expected_capacity_increase(self):
        executor = DonationExecutor(load_config(),Mock(),Mock())
        executor._panel_visible = Mock(return_value=True)
        with patch('coc_bot.donation.resource_mode.elixir_is_selected',return_value=True), \
                patch('coc_bot.donation.executor.interrupted_sleep',return_value=False):
            for after, success in (((0,40),False),((20,50),False),((5,40),False),
                                   (None,False),((20,40),True)):
                executor._read_counter = Mock(return_value=after)
                self.assertEqual(executor._counter_advanced('donation_troop_bar',(0,40),20),success)

    def test_two_planned_balloons_on_unchanged_panel_send_only_one_tap(self):
        executor = DonationExecutor(load_config(),Mock(),Mock())
        slot = SimpleNamespace(category='troop',unit_id='balloon',quantity=2,center=(800,300))
        executor.inventory_parser.parse_bar_slots = Mock(return_value=[slot])
        executor._panel_visible = Mock(return_value=True)
        executor._quality_open, executor._quality_targets, executor._quality_spent = True, {'balloon':2}, 0
        executor._read_counter = Mock(return_value=(0,40))
        with patch('coc_bot.donation.resource_mode.elixir_is_selected',return_value=True), \
                patch('coc_bot.donation.executor.interrupted_sleep',return_value=False):
            self.assertTrue(executor._tap_colored_slots([slot]))
            self.assertFalse(executor._tap_colored_slots([slot]))
        executor.input.tap.assert_called_once()
        self.assertEqual((executor._quality_spent,executor._quality_targets),(0,{'balloon':2}))

    def test_changed_store_message_requires_dismiss_and_close(self):
        frame = cv2.resize(cv2.imread(str(FIXTURES/'accounts/black-friday-notice.jpg')),(1853,1048))
        frame[625:755,480:1370] = 0
        if shutil.which('tesseract'):
            self.assertIsNotNone(black_friday_close_button(frame))
        with patch('coc_bot.vision.ocr.read_short_label',return_value='visitstore'):
            self.assertIsNone(black_friday_close_button(frame))
        with patch('coc_bot.vision.ocr.read_short_label',return_value='dismiss'):
            self.assertIsNotNone(black_friday_close_button(frame))
            frame[55:180,1520:1650] = 0
            self.assertIsNone(black_friday_close_button(frame))

    def test_th2_claim_requires_treasury_message_and_button(self):
        frame = cv2.imread(str(FIXTURES/'accounts/claim-star-bonus.jpg'))
        self.assertIsNotNone(home_star_bonus_button(frame))
        frame[492:532,648:1200] = 0
        self.assertIsNone(home_star_bonus_button(frame))

    def test_held_payment_requires_two_readings_and_never_repurchases(self):
        cfg = load_config()
        with TemporaryDirectory() as folder:
            cfg.data_dir = Path(folder)
            runner = UpgradeRunner(cfg, Mock(), Mock(), Mock())
            runner.open_menu, runner.close, runner.wait = Mock(), Mock(), Mock(return_value=False)
            runner.reader = Mock()
            runner.reader.menu_kind.return_value = 'buildings'
            runner.reader.active_names.return_value = ['armycamp']
            state = {'held_payment':{'kind':'buildings','name':'Army Camp','active_before':0,'free_before':2}}
            write_json(runner.path,state)
            runner.reader.availability.side_effect = [(1,2),(2,2)]
            self.assertEqual(runner.run('buildings')['status'],'needs_review')
            self.assertEqual(runner.state(),state)
            runner.reader.availability.side_effect = [(1,2),(1,2)]
            self.assertEqual(runner.run('buildings')['status'],'recovered')
            self.assertEqual(runner.state()['last_completed']['name'],'Army Camp')
            self.assertNotIn('held_payment',runner.state())
            runner.input.tap.assert_not_called()
