from pathlib import Path
import shutil
from unittest import TestCase, skipUnless
from unittest.mock import patch

import cv2
import numpy as np

from coc_bot.upgrades.timers import _duration, detail_estimates, menu_estimates, menu_status


def frame(name):
    image = cv2.imread(str(Path(__file__).parent / 'fixtures' / (name + '.png')))
    canvas = np.zeros((1048, 1853, 3), np.uint8)
    canvas[:image.shape[0], -image.shape[1]:] = image
    return canvas


class TimerTests(TestCase):
    @skipUnless(shutil.which('tesseract'), 'needs OCR')
    def test_actual_construction_laboratory_and_pet_names_stay_on_their_rows(self):
        for path, kind, slots, names in [
                ('upgrades/builders-active-rows', 'buildings', (2,5), ['Gold Mine', 'Clan Castle', 'Army Camp']),
                ('upgrades/goblin-builder-counter', 'buildings', (3,5), ['Dark Barracks', 'Gold Storage']),
                ('requests/upgrade-multiple-builders', 'buildings', (4,5), ["Builder's Hut"]),
                ('progression/running-upgrade', 'buildings', (1,2), ['Army Camp']),
                ('upgrades/lab-active-row', 'research', (0,1), ['Giant']),
                ('upgrades/goblin-research-counter', 'research', (0,1), ['Electro Dragon']),
                ('upgrades/pet-running-panel', 'pets', (0,1), ['L.A.S.S.I'])]:
            with self.subTest(path=path):
                status = menu_status(frame(path), slots, kind)
                self.assertEqual([item['name'] for item in status['upgrades']], names)
                self.assertEqual([item['estimated_end'] for item in status['upgrades']], status['estimated_ends'])

    @patch('coc_bot.upgrades.timers.time.time', return_value=100)
    def test_preserves_duplicates_and_partial_rows_without_shifting_timers(self, _):
        image = frame('upgrades/builders-active-rows')
        image[149:177,1701:1814] = 0
        with patch('coc_bot.upgrades.timers.text', side_effect=['Gold Mine','Unknown','Gold Mine']):
            status = menu_status(image, (2,5), 'buildings')
        self.assertEqual(status['upgrades'], [
            {'name':'Gold Mine', 'estimated_end':100+4*3600+59*60},
            {'name':None, 'estimated_end':None},
            {'name':'Gold Mine', 'estimated_end':100+89*3600}])
        self.assertEqual(status['estimated_ends'], [])

    def test_readable_name_without_time_and_missing_ocr_are_independent(self):
        image = frame('upgrades/builders-active-rows')
        with patch('coc_bot.upgrades.timers.text', side_effect=FileNotFoundError) as ocr:
            status = menu_status(image, (2,5), 'buildings')
        ocr.assert_called_once()
        self.assertEqual(len(status['estimated_ends']), 3)
        self.assertTrue(all(item['name'] is None for item in status['upgrades']))
        with patch('coc_bot.upgrades.timers.text', return_value='Gold Mine') as ocr:
            image[95:120,1701:1814] = 0
            self.assertEqual(menu_status(image, (1,2), 'buildings')['upgrades'],
                             [{'name':'Gold Mine', 'estimated_end':None}])
            self.assertIsNone(menu_status(image, (0,1), 'research')['upgrades'][0]['name'])
            ocr.reset_mock()
            self.assertEqual(menu_status(image, (1,2), 'buildings', lambda:True)['upgrades'], [])
            offered = frame('upgrades/pet-menu-panel')
            self.assertEqual(menu_status(offered, (1,1), 'pets')['upgrades'], [])
            self.assertFalse(any(r['name'] for r in menu_status(offered, (0,1), 'pets')['upgrades']))
            ocr.assert_not_called()

    def test_real_active_rows_and_next_builder(self):
        for path, slots, durations in [
                ('upgrades/pet-running-panel', (0, 1), [2*86400+23*3600]),
                ('upgrades/lab-active-row', (0, 1), [3*3600+52*60]),
                ('upgrades/builders-active-rows', (2, 5), [4*3600+59*60, 77*3600, 89*3600]),
                ('progression/running-upgrade', (1, 2), [197]),
                ('requests/upgrade-multiple-builders', (4, 5), [3*86400])]:
            with self.subTest(path=path), patch('coc_bot.upgrades.timers.time.time', return_value=123):
                self.assertEqual(menu_estimates(frame(path), slots), [123+d for d in durations])

    def test_suggested_prices_partial_rows_and_unverified_counters_have_no_estimate(self):
        for path in ('upgrades/pet-menu-panel', 'requests/research-idle', 'requests/research-running'):
            self.assertEqual(menu_estimates(frame(path), (0, 1)), [])
        active = frame('upgrades/builders-active-rows')
        for slots in (None, (5, 5), (0, 5)):
            self.assertEqual(menu_estimates(active, slots), [])
        for x1, x2 in ((1350, 1375), (1700, 1815), (1815, 1845)):
            hidden = active.copy()
            hidden[140:186,x1:x2] = 0
            self.assertEqual(menu_estimates(hidden, (2, 5)), [])
        with patch('coc_bot.upgrades.timers._templates', side_effect=OSError):
            self.assertEqual(menu_estimates(active, (2, 5)), [])

    def test_named_running_dialog_timers(self):
        for path, seconds in [
                ('upgrades/archer-running-controls', 59*60+54),
                ('upgrades/poison-running-controls', 3*86400-60),
                ('upgrades/electro-dragon-running-controls', 4*86400+12*3600-60),
                ('requests/research-running', 86400-120)]:
            with self.subTest(path=path), patch('coc_bot.upgrades.timers.time.time', return_value=100):
                self.assertEqual(detail_estimates(frame(path)), [100+seconds])
        self.assertEqual(detail_estimates(frame('upgrades/haste-running-controls')), [])

    def test_never_guess_incomplete_or_conflicting_units(self):
        for value in ('2d2', '2h24h', '2h60m', '4d24h', '0s', '99d', '2d1m', '25', '2m5h', '2d3g'):
            self.assertIsNone(_duration(value), value)
        self.assertEqual(_duration('30s'), 30)
        self.assertEqual(_duration('2m0s'), 120)
