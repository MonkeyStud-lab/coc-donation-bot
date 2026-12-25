from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock,patch
import cv2
import numpy as np
from coc_bot.vision.connection_dialog import connection_retry_button,recover_connection_error

ROOT=Path(__file__).parent/'fixtures/accounts'


class ConnectionDialogTests(TestCase):
    def compact_error(self):
        # December outage. The action and sheet match "Connection lost";
        # only the two generic text lines from the new dialog are needed.
        from coc_bot.vision.connection_dialog import _anchor
        frame=cv2.imread(str(ROOT/'connection-compact.png'))
        frame[416:490,550:1250]=(29,28,25)
        for y,name in ((420,'title'),(459,'message')):
            label=_anchor('compact_error_'+name)
            h,w=label.shape
            frame[y:y+h,551:551+w]=label[:,:,None]
        return frame

    def test_compact_connection_error_over_loading(self):
        from coc_bot.vision.popups import foreground
        for w,h in ((1853,1048),(1280,720),(1600,905),(1920,1080)):
            frame=cv2.resize(self.compact_error(),(w,h))
            view=foreground(frame)
            self.assertEqual(view.kind,'connection')
            self.assertEqual(view.point,(round(591*w/1853),round(548*h/1048)))

    def test_compact_error_needs_both_lines_and_one_unobstructed_action(self):
        image=self.compact_error()
        old=cv2.imread(str(ROOT/'connection-compact.png'))
        for y,b in ((420,450),(459,486)):
            changed=image.copy()
            changed[y:b]=old[y:b]
            self.assertIsNone(connection_retry_button(changed))
        for y,b,x,r in ((420,450,551,736),(459,486,551,1196),(534,562,551,631)):
            removed=image.copy()
            removed[y:b,x:r]=0
            self.assertIsNone(connection_retry_button(removed))
        image[534:562,1080:1160]=image[534:562,551:631]
        self.assertIsNone(connection_retry_button(image))

    def test_compact_connection_lost_dialog(self):
        frame=cv2.imread(str(ROOT/'connection-compact.png'))
        self.assertEqual(connection_retry_button(frame),(591,548))
        frame[534:562,551:631]=0
        self.assertIsNone(connection_retry_button(frame))

    def frame(self):return cv2.imread(str(ROOT/'connection-error.png'))

    def test_actual_native_error_and_scaled_frames(self):
        for size in ((1853,1048),(1280,724),(1600,905)):
            point=connection_retry_button(cv2.resize(self.frame(),size))
            self.assertIsNotNone(point)
            self.assertLess(abs(point[0]/size[0]-511/1853),.004)
            self.assertLess(abs(point[1]/size[1]-560/1048),.004)

    def test_each_required_label_and_foreground_action_are_mandatory(self):
        for x,y,w,h in ((468,416,208,31),(468,461,750,27),(469,548,84,25)):
            frame=self.frame();frame[y:y+h,x:x+w]=0
            self.assertIsNone(connection_retry_button(frame))
        self.assertIsNone(connection_retry_button((self.frame()*.4).astype(np.uint8)))
        self.assertIsNone(connection_retry_button(np.zeros((1048,1853,3),np.uint8)))
        for name in ('defense-results.png','welcome-after-defense.png','event-ended.png'):
            self.assertIsNone(connection_retry_button(cv2.imread(str(ROOT/name))),name)

    def nav(self):
        capture = Mock()
        capture.native_pair.return_value = True
        return SimpleNamespace(_stopping=Mock(return_value=False),capture=capture,input=Mock())

    def test_cached_or_preview_retry_is_rejected(self):
        nav, image = self.nav(), self.frame()
        nav.capture.screenshot.return_value = image
        self.assertFalse(recover_connection_error(nav, image))
        nav.capture.native_pair.return_value = False
        nav.capture.screenshot.return_value = image.copy()
        self.assertFalse(recover_connection_error(nav, image))
        nav.input.tap.assert_not_called()

    def test_retry_is_fresh_verified_bounded_and_cooldown_never_falls_through(self):
        nav=self.nav();nav.capture.screenshot.return_value=self.frame()
        with patch('time.monotonic',side_effect=[0,1,11,22,33,121]):
            for _ in range(6):self.assertTrue(recover_connection_error(nav,self.frame()))
        self.assertEqual(nav.input.tap.call_count,4)
        self.assertEqual(nav.capture.screenshot.call_count,4)
        self.assertTrue(all(call.kwargs=={'jitter':0} for call in nav.input.tap.call_args_list))

    def test_stop_or_changed_dialog_prevents_any_tap(self):
        nav=self.nav();nav._stopping.return_value=True
        self.assertFalse(recover_connection_error(nav,self.frame()));nav.input.tap.assert_not_called()
        nav._stopping.return_value=False
        nav.capture.screenshot.return_value=np.zeros_like(self.frame())
        self.assertFalse(recover_connection_error(nav,self.frame()));nav.input.tap.assert_not_called()
        nav.capture.screenshot.return_value=self.frame();nav._stopping.side_effect=[False,True]
        self.assertFalse(recover_connection_error(nav,self.frame()));nav.input.tap.assert_not_called()
