"""Exercise the offline archive without a device or the user's profiles."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import cv2
import numpy as np

from coc_bot.vision import popup_review as review
from coc_bot.vision import recorder
from coc_bot.vision.collection import CollectionOptions, SmartFrameRecorder, read_catalog

ASSETS = Path(__file__).parent / 'fixtures/accounts'


class ReviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / 'collection'
        self.options = CollectionOptions(reserve_free_bytes=0)
        self.frame = cv2.imread(str(ASSETS / 'hammer-jam.png'))
        self.frame[636:950, 300:1560] = 35

    def record(self, *samples, **limits):
        worker = SmartFrameRecorder(self.root, data_dir=self.root.parent,
                                    options=replace(self.options, **limits))
        try:
            for image, reason in samples:
                worker.on_frame(image)
                if reason:
                    worker.note_popup(image, reason)
        finally:
            worker.close()
            worker._worker.join(8)
        self.assertFalse(worker._worker.is_alive())
        self.assertFalse(worker._stats['errors'])
        return worker

    def test_group_across_sessions_keep_original_pixels_and_label(self):
        with patch.object(review, 'popup_risk', return_value='payment') as ocr:
            self.record((self.frame, 'unfamiliar'))
            first, = review.entries(self.root)
            ident = first['id']
            image = review.image_bytes(self.root, ident)
            self.assertEqual(hashlib.sha256(image).hexdigest(), ident)
            self.assertEqual(first['suggestion'], [1594, 114])
            self.assertEqual(first['risk'], 'payment')
            self.assertIsNone(first['label'])
            self.assertNotIn('file', first)
            label = review.save_label(self.root, ident, decision='close', x=1594, y=114, revision=0)
            # A small animation in the village does not create a second case.
            later = self.frame.copy()
            later[:7,:7] = 0
            self.record((later, 'persistent'), (later.copy(), 'unfamiliar'), daily_limit=1)
            self.assertEqual(ocr.call_count, 1)
        group, = review.entries(self.root)
        self.assertEqual(group['count'], 3)
        self.assertEqual(group['reason'], 'persistent')
        self.assertEqual(group['label'], label)
        self.assertEqual(review.image_bytes(self.root, ident), image)
        self.assertEqual(len(list(read_catalog(self.root))), 1)
        self.assertFalse(next(read_catalog(self.root))['labels_verified'])

    def test_limit_reserves_space_without_deleting_or_exceeding_the_cap(self):
        # First candidate would consume the final 1%. A popup of equal size fits.
        required = cv2.imencode('.png', self.frame)[1].nbytes + 32768
        worker = self.record((self.frame, None), (self.frame.copy(), 'unfamiliar'),
                             storage_bytes=required+4096)
        self.assertTrue(worker._reserved)
        self.assertEqual(worker._stats['saved'], 1)
        self.assertLessEqual(worker._used_bytes, worker.options.storage_bytes)
        self.assertIn('reserved', review.capacity_warning(self.root))
        first, = review.entries(self.root)
        contents = review.image_bytes(self.root, first['id'])
        self.record((np.zeros_like(self.frame), 'ambiguous'), storage_bytes=1024)
        self.assertIn('full', review.capacity_warning(self.root))
        self.assertEqual(review.image_bytes(self.root, first['id']), contents)
        self.assertEqual(len(list(read_catalog(self.root))), 1)

    @patch.object(review, 'popup_risk', return_value='uncertain')
    def test_change_to_x_or_price_always_gets_a_new_review(self, risk):
        hidden = self.frame.copy()
        hidden[70:158, 1535:1635] = 0
        changed_price = self.frame.copy()
        changed_price[852:879, 840:850] = 255
        self.record((self.frame, 'unfamiliar'), (hidden, 'ambiguous'))
        self.record((changed_price, 'unfamiliar'), (self.frame.copy(), 'persistent'))
        items = list(review.entries(self.root))
        self.assertEqual(sorted(item['count'] for item in items), [1, 1, 2])
        self.assertEqual(risk.call_count, 3)
        self.assertEqual(sum(item['suggestion'] is None for item in items), 1)

    @patch.object(review, 'popup_risk', return_value='uncertain')
    def test_large_ordinary_image_cannot_exhaust_smaller_popup_reserve(self, _risk):
        worker = self.record((self.frame, None), (np.zeros_like(self.frame), 'ambiguous'),
                             storage_bytes=256 * 1024)
        self.assertEqual(worker._stats['saved'], 1)
        self.assertTrue(worker._reserved)
        self.assertEqual(len(list(review.entries(self.root))), 1)

    @patch.object(review, 'popup_risk', return_value='unavailable')
    def test_malformed_metadata_cannot_break_the_rest_of_the_queue(self, _risk):
        self.record((self.frame, 'unfamiliar'), (np.zeros_like(self.frame), 'ambiguous'))
        first, other = list(review.entries(self.root))
        path = self.root / 'popup-review' / (first['id']+'.json')
        record = json.loads(path.read_text())
        for broken in ({'last_seen': 1}, {'first_seen': ''}, {'suggestion': [False, 0]},
                       {'width': 0}, {'count': -2}, {'suggestion': [1853, 1048]}):
            path.write_text(json.dumps(record | broken))
            self.assertEqual(list(review.entries(self.root)), [other])
        path.write_text(json.dumps(record))
        review.save_label(self.root, first['id'], decision='unsafe', x=None, y=None, revision=0)
        label = self.root/'popup-labels'/(first['id']+'.json')
        label.write_text(json.dumps(json.loads(label.read_text()) | {'revision': 'unknown'}))
        self.assertEqual(list(review.entries(self.root)), [other])

    def test_incident_limit_and_missing_proposal(self):
        worker = self.record((np.zeros_like(self.frame), 'ambiguous'),
                             (self.frame, 'unfamiliar'), incident_limit=1)
        entry, = review.entries(self.root)
        self.assertIsNone(entry['suggestion'])
        self.assertEqual(worker._stats['popup_quota_dropped'], 1)
        self.assertIn('limit', review.capacity_warning(self.root))

    def test_mismatched_source_and_screen_cannot_attach_to_the_next_capture(self):
        worker = SmartFrameRecorder(self.root, data_dir=self.root.parent, options=self.options)
        with patch.object(recorder, '_active', worker):
            recorder.on_frame(self.frame)
            recorder.note_popup(SimpleNamespace(data_dir=self.root), self.frame, 'persistent')
            recorder.note_popup(SimpleNamespace(data_dir=self.root.parent), self.frame.copy(), 'ambiguous')
            worker.close()
        worker._worker.join(8)
        self.assertEqual(list(review.entries(self.root)), [])

    @patch.object(review, 'popup_risk', return_value='payment')
    def test_small_shortfall_price_changes_do_not_merge(self, _risk):
        from test_home_popup_recovery import shortfall_prompt
        initial = shortfall_prompt()
        changed = initial.copy()
        changed[481:489, 966:970] = 30
        self.record((initial, 'ambiguous'), (changed, 'ambiguous'))
        self.assertEqual(len(list(review.entries(self.root))), 2)

    @patch.object(review, 'popup_risk', return_value='uncertain')
    def test_replay_compares_saved_labels_without_changing_the_archive(self, _risk):
        self.record((self.frame, 'unfamiliar'))
        item, = review.entries(self.root)
        ident = item['id']
        script = Path(__file__).resolve().parents[1] / 'scripts/verify_popup_review.py'
        def replay(code):
            files = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
            result = subprocess.run([sys.executable, '-B', str(script), str(self.root),
                                     '--withhold', 'hammer_jam_close'], capture_output=True, timeout=30)
            self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
            self.assertEqual(files, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})
            return json.loads(result.stdout)

        review.save_label(self.root, ident, decision='unsafe', x=None, y=None, revision=0)
        self.assertEqual(replay(1)['unsafe_proposal_ids'], [ident])
        review.save_label(self.root, ident, decision='close', x=1594, y=114, revision=1)
        result = replay(0)
        self.assertEqual(result['reviewed'], 1)
        self.assertEqual(result['missed_foreground'], 0)
        self.assertLess(result['max_error_px_at_1853_width'], 6)
        (self.root/'popup-labels'/(ident+'.json')).write_text('bad')
        self.assertEqual(replay(1)['unreadable_labels_or_images'], 1)

    def test_startup_collection_requires_opt_in_and_dimmed_village(self):
        config = SimpleNamespace(collection_enabled=False, data_dir=self.root.parent,
                                 collection_storage_gb=1, collection_daily_limit=30)
        with patch.object(recorder, '_active', None), patch.object(recorder, '_smart_options', None), \
                patch.object(review, 'popup_risk', return_value='unavailable'):
            recorder.note_popup(config, self.frame, 'unfamiliar')
            config.collection_enabled = True
            recorder.note_popup(config, np.zeros_like(self.frame), 'ambiguous')
            self.assertFalse(self.root.exists())
            recorder.note_popup(config, self.frame, 'unfamiliar')
        entry, = review.entries(self.root)
        self.assertEqual(entry['risk'], 'unavailable')

    def test_system_permissions_are_excluded_from_review(self):
        from test_home_popup_recovery import system_prompt
        config = SimpleNamespace(collection_enabled=True, data_dir=self.root.parent,
                                 collection_storage_gb=1, collection_daily_limit=30)
        with patch.object(recorder, '_active', None), patch.object(recorder, '_smart_options', None):
            recorder.note_popup(config, system_prompt(), 'ambiguous')
        self.assertFalse(self.root.exists())
        with patch.object(recorder, '_active') as active:
            active.data_dir = config.data_dir
            recorder.note_popup(config, system_prompt(), 'ambiguous')
            active.note_popup.assert_not_called()

    def test_image_swap_and_out_of_archive_paths_are_rejected(self):
        self.record((self.frame, 'unfamiliar'))
        item, = review.entries(self.root)
        ident = item['id']
        path = self.root / 'popup-review' / (ident+'.json')
        saved = json.loads(path.read_text())
        (self.root/saved['file']).write_bytes(b'not the archived screenshot')
        with self.assertRaises(review.ReviewConflict):
            review.save_label(self.root, ident, decision='unsafe', x=None, y=None, revision=0)
        self.assertFalse((self.root/'popup-labels').exists())
        path.write_text(json.dumps(saved | {'file':'../records.png'}))
        with self.assertRaises(ValueError):
            review.image_bytes(self.root, ident)
        self.assertEqual(list(review.entries(self.root)), [])

    def test_crop_only_and_unreadable_text_never_authorize_anything(self):
        def read(args, timeout):
            image = cv2.imread(args[1], cv2.IMREAD_GRAYSCALE)
            self.assertLess(image.shape[0], self.frame.shape[0] * .35)
            self.assertLess(image.shape[1], self.frame.shape[1] * .6)
            self.assertLessEqual(timeout, 1.5)
            return subprocess.CompletedProcess(args, 0, b'2.99')
        with patch.object(review.shutil, 'which', return_value='tesseract'):
            with patch.object(review, 'run_process', side_effect=read):
                self.assertEqual(review.popup_risk(self.frame), 'payment')
            with patch.object(review, 'run_process', side_effect=subprocess.TimeoutExpired('tesseract', 1)):
                self.assertEqual(review.popup_risk(self.frame), 'unavailable')
        with patch.object(review.shutil, 'which', return_value=None):
            self.assertEqual(review.popup_risk(self.frame), 'unavailable')
        for text in ('Buy', '$', '€3,00', 'Confirm purchase', '50 gems'):
            self.assertEqual(review.text_risk(text), 'payment')
        for text in ('Claim', 'Watch!', 'Confirm'):
            self.assertEqual(review.text_risk(text), 'action')
        for text in ('', 'X', 'Dismiss'):
            self.assertEqual(review.text_risk(text), 'uncertain')

    @unittest.skipUnless(shutil.which('tesseract'), 'Requires Tesseract')
    def test_real_gray_price_and_watch_are_flagged(self):
        self.assertEqual(review.popup_risk(cv2.imread(str(ASSETS/'gold-pass-offer.png'))), 'payment')
        self.assertEqual(review.popup_risk(cv2.imread(str(ASSETS/'hammer-jam.png'))), 'action')
