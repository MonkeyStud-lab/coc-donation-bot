from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import cv2
import numpy as np

from coc_bot.upgrades.timers import _duration, detail_estimates, menu_estimates


def frame(name):
    image = cv2.imread(str(Path(__file__).parent / 'fixtures' / (name + '.png')))
    canvas = np.zeros((1048, 1853, 3), np.uint8)
    canvas[:image.shape[0], -image.shape[1]:] = image
    return canvas


class TimerTests(TestCase):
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
