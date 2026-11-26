"""Fit private, field-specific Clash digit references and score independent sessions."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from coc_bot.progression.preparation import _capacity_area
from coc_bot.progression.reader import balance_amount
from coc_bot.upgrades.digits import glyphs, read_digits


def load_lines(manifest):
    rows = json.loads(manifest.read_text(encoding="utf-8"))
    splits, seen = {}, set()
    for row in rows:
        field, label, session, split = (row[k] for k in ("field", "text", "session", "split"))
        if field not in ("balance", "capacity", "loot") or split not in ("train", "test"):
            raise ValueError("Unknown field or split")
        if not session or splits.setdefault(session, split) != split:
            raise ValueError("Recording session crosses splits or is missing")
        pattern = r"[0-9]{1,3}/[0-9]{1,3}" if field == "capacity" else r"[0-9]{1,9}"
        if label is not None and (not isinstance(label, str) or not re.fullmatch(pattern, label)):
            raise ValueError("Invalid field transcription")
        if row["review"] != "visual" or not row["source"]:
            raise ValueError("Missing visual review or source")
        path = (manifest.parent / row["image"]).resolve()
        if not path.is_relative_to(manifest.parent.resolve()):
            raise ValueError("Crop outside dataset")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != row["sha256"] or digest in seen:
            raise ValueError("Edited or repeated crop: " + row["image"])
        seen.add(digest)
        row["pixels"] = cv2.imread(str(path))
        if row["pixels"] is None:
            raise ValueError("Unreadable crop: " + row["image"])
    if set(splits.values()) != {"train", "test"}:
        raise ValueError("Provide separate training and test sessions")
    strings = {(r["field"], r["text"]) for r in rows if r["split"] == "train" and r["text"]}
    if any((r["field"], r["text"]) in strings for r in rows if r["split"] == "test"):
        raise ValueError("Repeated field value across splits; exclude duplicate readings")
    return rows


def foreground(image, threshold):
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 0, threshold), (180, 85, 255))
    return cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR)


def fit(rows):
    banks = defaultdict(dict)
    skipped = []
    for row in rows:
        if row["split"] != "train" or row["text"] is None:
            continue
        acquired = False
        for threshold in (225, 240):
            parts = glyphs(foreground(row["pixels"], threshold))
            if len(parts) != len(row["text"]):
                continue
            for char, (shape, aspect) in zip(row["text"], parts):
                packed = np.append(shape.ravel(), aspect).astype(np.float32)
                key = ("slash" if char == "/" else char) + "_study_" + hashlib.sha256(packed.tobytes()).hexdigest()[:16]
                banks[row["field"]][key] = packed
            acquired = True
        if not acquired:
            skipped.append(row["image"])
    return banks, skipped


def baseline(image, field):
    if field == "balance":
        value = balance_amount(image)
        return None if value is None else str(value)
    if field == "capacity":
        pair = _capacity_area(image)
        return None if pair is None else f"{pair[0]}/{pair[1]}"
    return read_digits(image)


def augmented(image, field, existing, templates):
    if existing is not None:
        return existing
    readings = [read_digits(foreground(image, t), fraction=field == "capacity",
                            extra_templates=templates) for t in (225, 240)]
    value = readings[0]
    if value is None or value != readings[1]:
        return None
    if field == "capacity":
        if not re.fullmatch(r"[0-9]{1,3}/[0-9]{1,3}", value):
            return None
        used, total = map(int, value.split("/"))
        if not 0 <= used <= total <= 352 or total == 0:
            return None
    elif not re.fullmatch(r"[0-9]{1,9}", value):
        return None
    return value


def outcome(expected, predicted):
    if expected is None:
        return "empty_rejected" if predicted is None else "false_read"
    if predicted is None:
        return "unreadable"
    return "exact" if predicted == expected else "wrong"


def train(manifest, output):
    rows = load_lines(manifest)
    banks, skipped = fit(rows)
    if not banks:
        raise ValueError("No training lines segmented successfully")
    scores, examples = defaultdict(Counter), []
    for row in rows:
        if row["split"] == "test":
            field, image = row["field"], row["pixels"]
            before = baseline(image, field)
            masked = augmented(image, field, before, {})
            after = augmented(image, field, before, banks.get(field))
            examples.append({k:row[k] for k in ("image", "session", "field", "text")} |
                            {"baseline":before, "mask_only":masked, "candidate":after})
            for name, value in (("baseline", before), ("mask_only", masked), ("candidate", after)):
                scores[field + "/" + name][outcome(row["text"], value)] += 1
    report = {"manifest_sha256":hashlib.sha256(manifest.read_bytes()).hexdigest(),
              "training_lines":sum(r["split"] == "train" for r in rows),
              "skipped_training_lines":skipped, "template_counts":{k:len(v) for k,v in banks.items()},
              "scores":scores, "examples":examples}
    output.mkdir(parents=True, exist_ok=False)
    for field, bank in banks.items():
        np.savez_compressed(output / (field + ".npz"), **bank)
    (output / "evaluation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output", type=Path, help="New directory for candidate banks and evaluation")
    args = parser.parse_args()
    print(json.dumps(train(args.manifest, args.output)["scores"], indent=2))
