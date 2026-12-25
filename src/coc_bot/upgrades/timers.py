"""Read-only estimates from the active Home rows. Never used to approve a payment."""
from functools import lru_cache
from pathlib import Path
import re
import time

import cv2
import numpy as np


@lru_cache(maxsize=1)
def _templates():
    # Timer glyphs are smaller than the balance font. Each reviewed sample
    # has a 16 x 16 mask and a width/height ratio in units of 1/128.
    path = Path(__file__).with_name('assets') / 'timer_glyphs.npz'
    with np.load(path, allow_pickle=False) as archive:
        return {key: archive[key].astype(np.float32) for key in archive.files}


def _duration(label):
    if not re.fullmatch(r'(?:[0-9]{1,2}[dhms]){1,3}', label):
        return None
    parts = re.findall(r'([0-9]+)([dhms])', label)
    if int(parts[0][0]) == 0 or ''.join(unit for _, unit in parts) not in 'dhms':
        return None
    total = 0
    for value, unit in parts:
        if int(value) >= {'d': 32, 'h': 24, 'm': 60, 's': 60}[unit]:
            return None
        total += int(value) * {'d': 86400, 'h': 3600, 'm': 60, 's': 1}[unit]
    return total


def _read_label(region, *, detail=False):
    mask = cv2.inRange(region, (0, 0, 195), (180, 80, 255))
    stats = cv2.connectedComponentsWithStats(mask)[2][1:]
    boxes = sorted((x, y, w, h) for x, y, w, h, area in stats if area >= 5)
    if not 2 <= len(boxes) <= (9 if detail else 6):
        return None
    right = mask.shape[1] - boxes[-1][0] - boxes[-1][2]
    if detail:
        if right < 2 or abs(boxes[0][0] - right) > 6:
            return None
    elif not 3 <= right <= 7:
        return None
    label = ''
    for x, y, w, h in boxes:
        if (x <= 0 or y < 2 or y+h >= mask.shape[0]-1
                or not (18 <= h <= 28 if detail else 10 <= h <= 15)):
            return None
        shape = cv2.resize(mask[y:y+h, x:x+w], (16, 16), interpolation=cv2.INTER_AREA).ravel()
        scores = []
        for char, samples in _templates().items():
            distance = np.abs(samples[:, :-1] - shape).mean(axis=1) / 255
            distance += .4 * np.abs(samples[:, -1] / 128 - w / h)
            scores.append((distance.min(), char))
        scores.sort()
        if scores[0][0] > .19 or scores[1][0] - scores[0][0] < .04:
            return None
        label += scores[0][1]
    return _duration(label)


def detail_estimates(frame):
    """Only called for a verified, named single-slot 'Upgrading' dialog."""
    if not isinstance(frame, np.ndarray) or frame.shape != (1048, 1853, 3):
        return []
    try:
        label = cv2.cvtColor(frame[911:957, 1463:1676], cv2.COLOR_BGR2HSV)
        seconds = _read_label(label, detail=True)
        return [time.time() + seconds] if seconds else []
    except (cv2.error, OSError, ValueError):
        return []


def menu_estimates(frame, availability):
    """Return absolute estimated finishes only for a complete set of active rows.

    Caller has already verified the Home tab and read its free/total counter.
    Suggested purchases also have clocks. Require an aligned progress bar,
    clock and legible duration for every occupied slot before reporting the next.
    """
    if not isinstance(frame, np.ndarray) or not availability or frame.shape != (1048, 1853, 3):
        return []
    free, total = availability
    if not 0 <= free < total <= 6:
        return []
    observed = time.time()
    ends = []
    try:
        for index in range(total - free):
            y = 106 + 57 * index
            row = cv2.cvtColor(frame[y-26:y+26, 1360:1841], cv2.COLOR_BGR2HSV)
            bar = cv2.inRange(row[:, :13], (35, 60, 65), (90, 255, 255))
            clock = cv2.inRange(row[11:41, -25:], (16, 125, 150), (35, 255, 255))
            if np.count_nonzero(bar.any(axis=1)) < 32 or np.count_nonzero(clock) < 75:
                return []
            seconds = _read_label(row[11:41, 341:454])
            if seconds is None:
                return []
            ends.append(observed + seconds)
    except (cv2.error, OSError, ValueError):
        # A missing timer asset must not interrupt the bot's normal work.
        return []
    return sorted(ends)
