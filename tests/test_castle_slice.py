from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call

import cv2
import numpy as np

from coc_bot.accounts.store import read, write
from coc_bot.donation.castle_slice import _editor, _selection, fill_free_castle, slice_control
from coc_bot.donation.reinforcements import available_button, castle_contents, request_if_empty


class CastleSliceTests(TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).parent/'fixtures/requests'
        cls.normal = cv2.imread(str(root/'army-empty.png'))
        cls.army = cls.normal.copy()
        cls.army[720:979, 765:1836] = cv2.imread(str(root/'slice-row.png'))
        cls.drawer = np.zeros_like(cls.army)
        cls.drawer[282:1014, :1840] = cv2.imread(str(root/'slice-troops.png'))
        cls.counters = np.vsplit(cv2.imread(str(root/'slice-counts.png')), 6)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = SimpleNamespace(data_dir=Path(tmp.name), account_tag='#ABC', account_town_hall=18, dry_run=False)
        self.s = SimpleNamespace(config=cfg, client=SimpleNamespace(stop_check=lambda: False),
                                 input=Mock(), capture=Mock(), _sleep=Mock())
        self.path = cfg.data_dir/'reinforcements/state.json'

    def test_live_free_controls_separate_from_requests_and_ordinary_picker(self):
        self.assertEqual(castle_contents(self.army), (('troop',0,55),('spell',3,4),('siege',2,2)))
        self.assertIsNone(available_button(self.army))
        self.assertIsNotNone(available_button(self.normal))
        control = slice_control(self.army)
        self.assertEqual((control.charges, control.point), ((12,12), (1283,886)))
        self.assertEqual(_editor(self.drawer, (12,12), 55, None)[0], 0)
        self.assertIsNone(_editor(self.drawer, (11,12), 55, None))
        self.assertIsNone(_editor(self.drawer, (12,12), 25, None))
        self.assertIsNone(slice_control(self.normal))
        self.assertIsNone(slice_control(self.drawer))
        for x in (1473, 1529, 1653):
            broken = self.army.copy()
            broken[797:878,x:x+47] = 0
            self.assertIsNone(slice_control(broken))
        self.assertIsNone(slice_control(cv2.convertScaleAbs(self.army, alpha=.55)))
        occupied = self.army.copy()
        occupied[816:956, 1254:1394] = self.army[816:956, 1104:1244]
        self.assertIsNone(slice_control(occupied))
        self.assertIsNone(_editor(self.army, (12,12), 55, None))

    def test_portraits_and_housing_are_required(self):
        for unit, center in [('electro_dragon',(1223,735)), ('dragon',(866,738)), ('balloon',(500,921))]:
            self.assertEqual(_selection(self.drawer, unit), center)
            frame = self.drawer.copy()
            x,y = center
            frame[y+25:y+62,x-29:x+29] = 0
            self.assertIsNone(_selection(frame, unit))

    def test_unchanged_count_blocks_second_selection_and_never_sends(self):
        self.s.capture.screenshot.side_effect = [self.army]+[self.drawer]*6+[self.army]*3
        request_if_empty(self.s, open_army_frame=self.army)
        self.assertEqual(self.s.input.tap.call_args_list, [
            call(1283,886,jitter=0), call(1223,735,jitter=0)])
        self.s.input.back.assert_called_once_with()
        saved = read(self.path, {})
        self.assertEqual(saved['status'], 'slice_unavailable')
        self.assertNotIn('send_started_at', saved)
        self.assertFalse(request_if_empty(self.s, open_army_frame=self.army))

    def test_free_fill_replays_native_counts_and_leaves_the_scrolling_row_alone(self):
        frames = [self.army]
        for count in self.counters[:4]:
            drawer = self.drawer.copy()
            drawer[306:349,804:1292] = count
            frames.extend((drawer, drawer.copy()))
        filled = self.army.copy()
        filled[754:797,804:1292] = self.counters[-1]
        self.s.capture.screenshot.side_effect = frames + [filled,filled.copy(),filled.copy()]
        request_if_empty(self.s, open_army_frame=self.army)
        self.assertEqual(self.s.input.method_calls, [
            call.tap(1283,886,jitter=0), call.tap(1223,735,jitter=0),
            call.tap(866,738,jitter=0), call.tap(500,921,jitter=0), call.back()])
        self.assertEqual(read(self.path, {})['status'], 'slice_filled')
        self.assertNotIn('send_started_at', read(self.path, {}))

    def test_unconfirmed_send_is_never_replayed_or_replaced_with_slice(self):
        old = dict(account_tag='#ABC', status='send_unconfirmed', troop_total=55, next_check_at=1)
        write(self.path, old)
        self.s.capture.screenshot.return_value = self.army
        request_if_empty(self.s, open_army_frame=self.army)
        self.s.input.tap.assert_not_called()
        self.assertEqual(read(self.path, {})['status'], 'send_unconfirmed')

    def test_disagreeing_controls_do_not_open_a_picker_or_request(self):
        changed = self.army.copy()
        changed[797:878,1473:1520] = 0
        self.s.capture.screenshot.return_value = changed
        request_if_empty(self.s, open_army_frame=self.army)
        self.s.input.tap.assert_not_called()

    def test_unknown_layout_gets_no_follow_up_action(self):
        self.s.capture.screenshot.return_value = self.normal
        self.assertEqual(fill_free_castle(self.s, slice_control(self.army), 55), 'slice_unavailable')
        self.s.input.tap.assert_called_once_with(1283,886,jitter=0)
        self.s.input.back.assert_not_called()
