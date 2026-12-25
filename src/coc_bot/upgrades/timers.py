"""Read-only estimates from the active Home rows. Never used to approve a payment."""
from functools import lru_cache
from pathlib import Path
import re
import subprocess
import time

import cv2
import numpy as np
import yaml

from coc_bot.game_data import load_units
from coc_bot.upgrades.policy import BUILDING_NAMES
from coc_bot.upgrades.vision import compact, pet_name, text


# Display vocabulary only. None of these additions change spending eligibility.
_BUILDINGS = BUILDING_NAMES | {compact(name): name for name in (
    'Town Hall', 'Clan Castle', 'Laboratory', 'Barracks', 'Dark Barracks', 'Spell Factory',
    'Dark Spell Factory', 'Workshop', 'Hero Hall', 'Pet House', 'Barbarian King', 'Archer Queen',
    'Grand Warden', 'Royal Champion', 'Minion Prince', 'Dragon Duke', 'Wall',
)}


@lru_cache(maxsize=1)
def _research_names():
    names = {compact(unit.name): unit.name for unit in load_units().values()}
    names.update({compact(name): name for name in (
        'Log Launcher', 'Thrower', 'Druid', 'Apprentice Warden', 'Invisibility Spell',
        'Recall Spell', 'Overgrowth Spell', 'Revive Spell', 'Bat Spell', 'Skeleton Spell',
    )})
    return names


def _row_name(row, kind, stop):
    # Preserve the original row index even when one title cannot be read.
    # Mask the name only, outside the clock and duration columns.
    mask = cv2.inRange(row[6:44, 8:338], (0, 0, 210), (180, 75, 255))
    if not mask.any() or mask[:, (0, -1)].any():
        return None
    letters = cv2.copyMakeBorder(255-mask, 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
    label = text(letters, stop=stop).strip()
    if kind == 'pets':
        return pet_name(label)
    if not re.fullmatch(r"[a-zA-Z .’'\-]+", label):
        return None
    key = compact(label)
    if kind == 'research':
        return _research_names().get(key)
    # The joined t/l in Castle also occurs in the confirmation title.
    return _BUILDINGS.get('clancastle' if key == 'clancastile' else key)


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


def menu_status(frame, availability, kind=None, stop=None):
    """Read each name and finish together, never zip names with sorted times.

    Caller has already verified the Home tab and read its free/total counter.
    Suggested purchases also have clocks. Require an aligned progress bar,
    clock and legible duration for every occupied slot before reporting the next.
    """
    empty = {'upgrades': [], 'estimated_ends': []}
    if not isinstance(frame, np.ndarray) or not availability or frame.shape != (1048, 1853, 3):
        return empty
    free, total = availability
    if not 0 <= free < total <= 6:
        return empty
    observed = time.time()
    items = []
    for index in range(total - free):
        if stop and stop():
            return empty
        item = {'name': None, 'estimated_end': None}
        items.append(item)
        try:
            y = 106 + 57 * index
            row = cv2.cvtColor(frame[y-26:y+26, 1360:1841], cv2.COLOR_BGR2HSV)
            bar = cv2.inRange(row[:, :13], (35, 60, 65), (90, 255, 255))
            clock = cv2.inRange(row[11:41, -25:], (16, 125, 150), (35, 255, 255))
            if np.count_nonzero(bar.any(axis=1)) < 32 or np.count_nonzero(clock) < 75:
                continue
        except cv2.error:
            continue
        try:
            seconds = _read_label(row[11:41, 341:454])
            if seconds:
                item['estimated_end'] = observed + seconds
        except (cv2.error, OSError, ValueError):
            pass  # The title is still useful without a readable timer.
        if kind in ('buildings', 'research', 'pets'):
            try:
                item['name'] = _row_name(row, kind, stop)
            except (cv2.error, OSError, ValueError, subprocess.TimeoutExpired, yaml.YAMLError):
                kind = None  # Do not retry an unavailable OCR engine for every builder.
    ends = [item['estimated_end'] for item in items]
    return {'upgrades': items, 'estimated_ends': sorted(ends) if all(ends) else []}


def menu_estimates(frame, availability):
    return menu_status(frame, availability)['estimated_ends']
