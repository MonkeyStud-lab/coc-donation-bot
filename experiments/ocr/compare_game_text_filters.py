"""Run from the repo root with the project installed and English Tesseract on PATH."""
import argparse
from collections import Counter
from pathlib import Path
import re

import cv2
import numpy as np

from coc_bot.accounts.navigation import read_tag
from coc_bot.upgrades.vision import Candidate, UpgradeReader, detail_title, detail_title_line, text


HEADINGS = {
    "upgrades/blacksmith-confirmation.png": "Upgrade Blacksmith to Level 10?",
    "upgrades/builder-hut-gold-confirmation.png": "Upgrade Builder's Hut to Level 5?",
    "upgrades/discounted-army-camp-confirmation.png": "Upgrade Army Camp to Level 5?",
    "upgrades/discounted-clan-castle-confirmation.png": "Upgrade Clan Castle to Level 4?",
    "upgrades/discounted-confirmation-controls.png": "Upgrade Archer to Level 9?",
    "upgrades/discounted-elixir-storage-confirmation.png": "Upgrade Elixir Storage to Level 11?",
    "upgrades/discounted-gold-mine-confirmation.png": "Upgrade Gold Mine to Level 15?",
    "upgrades/discounted-spring-trap-confirmation.png": "Upgrade Spring Trap to Level 2?",
    "upgrades/pet-confirmation-controls.png": "Upgrade L.A.S.S.I to Level 6?",
    "upgrades/haste-running-controls.png": "Upgrading Haste Spell to Level 3",
    "upgrades/poison-running-controls.png": "Upgrading Poison Spell to Level 5",
    "upgrades/archer-running-controls.png": "Upgrading Archer to Level 2",
    "upgrades/electro-dragon-running-controls.png": "Upgrading Electro Dragon to Level 3",
    "requests/research-running.png": "Upgrading Healing Spell to Level 5",
    "progression/barracks-confirmation.png": "Upgrade Barracks to Level 2?",
}
TAGS = {
    "tag-white.png": "#U8GL8RLYL", "tag-cyan.png": "#U8GL8RLYL",
    "tag-king-war-cyan.png": "#QVCPPP08R", "tag-newera-white.png": "#G9C0289PJ",
    "tag-varied-cyan.png": "#P9C02GJ89", "tag-varied-white.png": "#P9C02GJ89",
    "tag-th2-white.png": "#R2CLRG2VJ",
}


def filters(line):
    gray = cv2.cvtColor(line, cv2.COLOR_BGR2GRAY)
    otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    adaptive = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                     cv2.THRESH_BINARY_INV, 21, -6)
    hsv = cv2.cvtColor(line, cv2.COLOR_BGR2HSV)
    white = cv2.inRange(hsv, (0, 0, 200), (179, 60, 255))
    gold = cv2.inRange(hsv, (10, 70, 180), (45, 255, 255))
    ink = cv2.bitwise_or(white, gold)
    # text() supplies identical 3x scaling, single-line segmentation, and English data.
    for name, prepared in (("gray", line), ("otsu", otsu), ("adaptive", adaptive),
                           ("white_gold", cv2.bitwise_not(ink))):
        if name != "gray":
            prepared = cv2.copyMakeBorder(prepared, 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
        yield name, text(prepared)


def normalized(value):
    return re.sub(r"[^a-z0-9]", "", value.lower())


def fixture(root, name):
    image = cv2.imread(str(root / name))
    if image is None:
        raise ValueError(f"Missing fixture: {name}")
    return image


def main(root):
    scores = Counter()
    for path, expected in HEADINGS.items():
        frame = fixture(root, path)
        line = detail_title_line(frame)
        print(path)
        for method, actual in [*filters(line), ("production", detail_title(frame))]:
            scores[method] += normalized(actual) == normalized(expected)
            print(f"  {method}: {actual!r}")
    print("Headings (case, spacing and punctuation ignored; every letter and digit required):",
          dict(scores), "of", len(HEADINGS))
    tags = 0
    for name, expected in TAGS.items():
        actual = read_tag(fixture(root / "accounts", name), (0, 0, 1, 1), cyan="cyan" in name)
        tags += actual == expected
        print(name, "correct" if actual == expected else "wrong" if actual else "unreadable")
    print("Production tag reader:", tags, "of", len(TAGS))

    # Replay the actual decision separately from scoring OCR strings. A level
    # spelling error is a transcript error even when the bot can verify a timer.
    reader = UpgradeReader()
    subjects = ("Poison Spell", "Haste Spell", "Healing Spell", "Archer", "Electro Dragon", "Dragon")
    matches = Counter()
    for file, expected in HEADINGS.items():
        frame = fixture(root, file)
        for name in subjects:
            candidate = Candidate(name, 0, "dark_elixir", (0, 0))
            running = reader.running_detail(frame, candidate)
            wanted = expected.startswith(f"Upgrading {name} to Level ")
            if running != wanted:
                raise AssertionError(f"{file}: {name}, expected running={wanted}, got {running}")
            matches["matched" if wanted else "rejected"] += 1
    print("Running research dialogs:", dict(matches))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=Path("tests/fixtures"))
    main(parser.parse_args().fixtures)
