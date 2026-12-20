"""Separate foreground identification from permission to use a control.

Only known notices carry a target. The generic X search is for the offline
review queue and is deliberately not part of the navigation decision.
"""
from dataclasses import dataclass
from typing import Literal
import weakref

import cv2
import numpy as np

from coc_bot.vision.auxiliary import bright_close_icon
from coc_bot.vision.connection_dialog import connection_retry_button
from coc_bot.vision.idle_dialog import IdleDialogDetector
from coc_bot.vision.notices import (
    _reference, dimmed_home_popup, free_reward_skip_confirm_button, home_announcement, optional_update_visible,
    required_update_visible,
)


@dataclass(frozen=True)
class Foreground:
    kind: Literal['clear', 'reload', 'connection', 'update', 'required_update', 'confirmation', 'announcement', 'uncertain']
    name: str = ''
    point: tuple[int, int] | None = None

    @property
    def blocked(self):
        return self.kind != 'clear'


CLEAR = Foreground('clear')
UNCERTAIN = Foreground('uncertain')


def _landscape(frame):
    return (isinstance(frame, np.ndarray) and frame.ndim == 3 and frame.shape[2] == 3
            and frame.shape[0] > 0 and 1.5 <= frame.shape[1] / frame.shape[0] <= 2.1)


def announcement_panel(frame, *, inset=False):
    """Look for all four long borders around a large, inset event card.

    Work at half size. Never accept a rectangle on its own as a dismissal.
    """
    if not _landscape(frame):
        return None
    gray = cv2.cvtColor(cv2.resize(frame, (926, 524), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 45, 105)
    cols = (edges[104:420] > 0).mean(0)
    rows = (edges[:, 185:741] > 0).mean(1)
    # Select within the expected border bands. A stronger edge in the
    # artwork must not hide a valid panel boundary.
    bands = ((90, 115), (22, 47), (812, 837), (450, 495)) if inset else (
        (70, 133), (14, 55), (793, 856), (445, 510))
    sides = []
    # A lab sheet or profile screen can have short edges inside the bands.
    # The two sides and header should be almost continuous. Captions and
    # shadows can interrupt more of the bottom border.
    minimum = (.85, .85, .85, .50) if inset else (.50,) * 4
    for values, (start, end), threshold in zip((cols, rows, cols, rows), bands, minimum):
        index = start + int(values[start:end].argmax())
        if values[index] <= threshold:
            return None
        sides.append(index)
    return tuple(sides)


def _panel_sample(frame):
    return cv2.resize(frame, (185, 105), interpolation=cv2.INTER_AREA)


def prompt_layout(frame, sample=None):
    """Recognize obstructing controls. Colors cannot authorize a choice."""
    if sample is None:
        if not _landscape(frame):
            return None
        sample = _panel_sample(frame)
    hsv = cv2.cvtColor(sample, cv2.COLOR_BGR2HSV)
    # A system permission sheet can cover a dimmed village. Leave the
    # decision to the user, including when Android shows a key fingerprint.
    if cv2.inRange(hsv[40:55, 48:137], (0, 0, 15), (180, 75, 69)).mean() > .65 * 255:
        h, w = frame.shape[:2]
        actions = frame[round(h*.48):round(h*.63), round(w*.595):round(w*.81)]
        if actions.size:
            cyan = cv2.inRange(cv2.cvtColor(actions, cv2.COLOR_BGR2HSV), (75, 60, 170), (110, 255, 255))
            if cv2.countNonZero(cyan) > 12:
                return 'system'
    # A centered green action and smaller red X are used by gem top-ups.
    # Only the specialized shortfall handler can identify a safe dismissal.
    if (cv2.inRange(hsv[40:55, 51:134], (0, 0, 196), (180, 44, 255)).mean() > .60 * 255
            and cv2.inRange(hsv[60:73, 76:109], (28, 69, 160), (78, 255, 255)).mean() > .30 * 255
            and bright_close_icon(sample[27:37, 126:135], white_min=.02, red_min=.10)):
        return 'single_action'
    # Removing troops, ending a battle, deleting a layout and skipping
    # animations all share a two-button modal.
    if (cv2.inRange(hsv[27:58, 50:135], (0, 0, 196), (180, 44, 255)).mean() > .70 * 255
            and cv2.inRange(hsv[60:75, 55:90], (3, 72, 165), (26, 255, 255)).mean() > .35 * 255
            and cv2.inRange(hsv[60:75, 96:130], (28, 69, 160), (78, 255, 255)).mean() > .35 * 255):
        return 'choice'
    return None


def _covered_card(frame, sample=None):
    # The background dims on both sides of an announcement. One or both
    # Battle/Build controls may be hidden or use new artwork.
    if sample is None:
        sample = _panel_sample(frame)
    if max(sample[:, :13].mean(), sample[:, -13:].mean()) > 88:
        return False
    # Settings, the army drawer, lab confirmations and donation panels can
    # also have four edges. Only the inset announcement layout blocks here.
    return announcement_panel(frame, inset=True) is not None


def foreground(frame, classifier=None) -> Foreground:
    """Share the decision within one observation, never across captures."""
    if not _landscape(frame):
        return CLEAR
    cached = getattr(classifier, '_foreground_cache', None)
    if isinstance(cached, tuple) and cached and cached[0]() is frame:
        return cached[1]
    result = _inspect(frame, classifier)
    if isinstance(cached, tuple):
        classifier._foreground_cache = weakref.ref(frame), result
    return result


def _inspect(frame, classifier):
    """First refusal goes to Android. Never return coordinates from beneath it."""
    if required_update_visible(frame):
        return Foreground('required_update')
    idle = (classifier.find_reload_game_button(frame) if classifier is not None
            else IdleDialogDetector().detect(frame))
    if isinstance(idle, tuple) and len(idle) == 2:
        return Foreground('reload', point=idle)
    h, w = frame.shape[:2]
    center = cv2.cvtColor(frame[h//3:h*64//100, w//5:w*4//5], cv2.COLOR_BGR2HSV)
    if cv2.inRange(center, (75, 60, 170), (110, 255, 255)).mean() > 255 * .0002:
        if retry := connection_retry_button(frame):
            return Foreground('connection', point=retry)
    shaded = dimmed_home_popup(frame)
    if shaded and optional_update_visible(frame):
        return Foreground('update')
    sample = _panel_sample(frame)
    prompt = prompt_layout(frame, sample)
    if prompt in ('system', 'single_action'):
        return Foreground('confirmation', prompt)
    if prompt == 'choice':
        if skip := free_reward_skip_confirm_button(frame):
            return Foreground('confirmation', 'free_reward_skip', skip)
        return Foreground('confirmation')
    corner = frame[h//23:h//5, w*4//5:w*93//100]
    # Skip the art templates when the entire search region lacks even a
    # fraction of the white lettering and red backing required in a real X.
    if corner.size and bright_close_icon(corner, white_min=.004, red_min=.01):
        if announcement := home_announcement(frame):
            return Foreground('announcement', *announcement)
    if _covered_card(frame, sample):
        return Foreground('uncertain', 'event_card')
    if shaded:
        return UNCERTAIN
    return CLEAR


def fresh_pair(capture, first, second):
    if (not _landscape(first) or not _landscape(second) or first.shape != second.shape
            or np.shares_memory(first, second)):
        return False
    # Missing provenance (e.g. a preview adapter) can never authorize input.
    check = getattr(capture, 'native_pair', None)
    return callable(check) and check(first, second) is True


def review_proposal(frame):
    """Suggest an X on a saved screenshot only. Reject competing matches."""
    panel = announcement_panel(frame)
    if (panel is None or prompt_layout(frame) or IdleDialogDetector().detect(frame)
            or connection_retry_button(frame) or optional_update_visible(frame) or required_update_visible(frame)):
        return None
    _, top, right, _ = panel
    image = cv2.resize(frame, (1853, 1048))
    x0, y0 = 2 * right - 160, 2 * top - 12
    crop = image[y0:2 * top + 164, x0:2 * right + 14]
    best = None
    for name in ('hammer_jam_close', 'black_friday_close', 'mass_mommas_close', 'gold_pass_offer_close'):
        ref = _reference(name)
        if ref is None:
            continue
        h, w = ref.shape[:2]
        scores = cv2.matchTemplate(crop, ref, cv2.TM_CCOEFF_NORMED)
        for y, x in zip(*np.where(scores >= .97)):
            if not bright_close_icon(crop[y:y+h, x:x+w]):
                continue
            cx, cy = x0 + x + w/2, y0 + y + h/2
            if not (30 <= 2*right-cx <= 108 and 28 <= cy-2*top <= 110):
                continue
            if best and max(abs(cx-best[1]), abs(cy-best[2])) > 8:
                return None
            best = max(best or (0, 0, 0), (float(scores[y, x]), float(cx), float(cy)))
    if best is not None:
        return [round(best[1]*frame.shape[1]/1853), round(best[2]*frame.shape[0]/1048)]
    return None
