"""Replay labeled chat rows with the same fast OCR reader as the donation worker."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import cv2

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "src"))
from coc_bot.donation.capacity_parser import RequestCapacityParser


def main():
    batch = Path(__file__).resolve().parent
    reader = RequestCapacityParser(SimpleNamespace(ocr_confidence_threshold=.5))
    if not reader._has_tesseract:
        raise SystemExit("Install Tesseract with English data, or run in the offline CasaOS image")
    for row in json.loads((batch / "donation-review.json").read_text()):
        if row["field"] != "chat_request":
            continue
        path = batch / row["image"]
        if hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]:
            raise ValueError("Changed row crop: " + row["image"])
        result = reader._read_row_fraction(cv2.imread(str(path)), kind="troop", fast=True)
        print(json.dumps({"source":row["source"], "context":row["context"],
                          "expected":row["text"], "fast_fraction": result}))


if __name__ == "__main__":
    main()
