from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import train_reviewed_ocr as study


class OcrStudyTests(unittest.TestCase):
    manifest = ROOT / "experiments/ocr/nov26/lines.json"

    def test_training_replays_the_held_out_loot_crop(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "fit"
            result = study.train(self.manifest, out)
            trial = next(r for r in result["examples"] if r["text"] == "783298")
            self.assertIsNone(trial["baseline"])
            self.assertIsNone(trial["mask_only"])
            self.assertEqual(trial["candidate"], trial["text"])
            self.assertEqual(result["scores"]["balance/candidate"]["empty_rejected"], 3)
            with np.load(out / "loot.npz", allow_pickle=False) as data:
                templates = dict(data)
            image = study.cv2.imread(str(self.manifest.parent / trial["image"]))
            self.assertEqual(study.augmented(image, "loot", None, templates), trial["text"])

    def check_invalid(self, modify, error):
        rows = json.loads(self.manifest.read_text())
        modify(rows)
        with patch.object(Path, "read_text", return_value=json.dumps(rows)):
            with self.assertRaisesRegex(ValueError, error):
                study.load_lines(self.manifest)

    def test_same_session_cannot_train_and_score(self):
        self.check_invalid(lambda rows: rows[1].update(split="test"), "session crosses")

    def test_modified_crop_cannot_train(self):
        self.check_invalid(lambda rows: rows[0].update(sha256="0" * 64), "Edited or repeated")

    def test_same_field_value_cannot_leak_across_sessions(self):
        def change(rows):
            held = next(row for row in rows if row["split"] == "test" and row["field"] == "balance")
            held["text"] = rows[0]["text"]
        self.check_invalid(change, "Repeated field value")
