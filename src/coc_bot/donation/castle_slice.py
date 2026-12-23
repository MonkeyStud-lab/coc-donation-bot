"""The free Clan Castle Slice editor is separate from both requests and the shop."""
from dataclasses import dataclass

import cv2
import numpy as np
from loguru import logger

from coc_bot.attack.army import check_stop
from coc_bot.donation.quality import COMPOSITIONS, HOUSING
from coc_bot.donation.reinforcements import castle_contents, center, match
from coc_bot.progression.preparation import _capacity_area, army_editor_close_button


@dataclass(frozen=True)
class Slice:
    charges: tuple[int, int]
    point: tuple[int, int]


def slice_control(frame, *, editing=False):
    """Recognize a free charge, the disabled request beside it and the castle row."""
    if not isinstance(frame, np.ndarray) or frame.shape != (1048, 1853, 3):
        return None
    # When editing, the game scrolls the castle above the troop picker and
    # dims both buttons. Neither a gray plus by itself nor a price qualifies.
    bounds = (.78, .32, .99, .43) if editing else (.78, .75, .99, .86)
    image = cv2.convertScaleAbs(frame, alpha=2) if editing else frame
    cake = match(image, 'slice', bounds)
    locked = match(image, 'disabled', bounds)
    if not cake or not locked:
        return None
    x, y, w, _ = cake
    if not (135 <= locked[0] - x <= 213 and 16 <= y - locked[1] <= 26):
        return None
    # The white fractions sit on a light gray button. Isolate just the
    # brightest strokes, then use the same slash and digit checks as My Army.
    region = image[y-4:y+39, x+w+3:locked[0]-34]
    mask = cv2.inRange(cv2.cvtColor(region, cv2.COLOR_BGR2GRAY), 238, 255)
    charges = _capacity_area(cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR))
    if not charges or charges[0] <= 0:
        return None
    # Entry only. The contents move when cards are added to the open drawer.
    px, py = locked[0]-370, y+68
    if not editing:
        # Extra spell or siege cards can cover the usual empty tile. Only
        # touch the brown castle background, never an existing unit.
        tile = frame[py-18:py+18, px-18:px+18]
        if (cv2.inRange(tile, (24, 35, 55), (82, 95, 132)).min() == 0
                or tile.std(axis=(0, 1)).max() > 12):
            return None
    return Slice(charges, (px, py))


def _editor(frame, charges, total, stop):
    check_stop(stop)
    control = slice_control(frame, editing=True)
    if not control or control.charges != charges:
        return None
    icon = match(frame, 'edit_troop', (.02, .265, .79, .36))
    if not icon:
        return None
    x, y, w, h = icon
    value = _capacity_area(frame[y:y+h, x+w:x+w+106], stop)
    if value and value[1] != total:
        return None
    # An unreadable count permits closing the proven drawer only.
    return value[0] if value else None, icon


def _selection(frame, unit):
    # Full color portrait and its housing cost must agree. Selecting from
    # the body of a card keeps the Info button out of the tap area.
    box = match(frame, unit, (.02, .59, .98, .96))
    return center(box) if box else None


def fill_free_castle(session, control, total):
    """Choose units only in the proven Slice drawer. Never buy or delete a unit."""
    plan = COMPOSITIONS.get(total)
    if not plan or sum(HOUSING[u] for u in plan) != total:
        return 'slice_no_plan'
    stop = session.client.stop_check

    def tap(point):
        check_stop(stop)
        session.input.tap(*point, jitter=0)
        session._sleep(.45)

    def pair():
        check_stop(stop)
        a = session.capture.screenshot()
        check_stop(stop)
        b = session.capture.screenshot()
        check_stop(stop)
        return a, b

    tap(control.point)
    expected = 0
    try:
        for unit in plan:
            frames = pair()
            readings = [_editor(f, control.charges, total, stop) for f in frames]
            if not readings[0] or readings[0] != readings[1] or readings[0][0] != expected:
                break
            point = _selection(frames[0], unit)
            if not point or point != _selection(frames[1], unit):
                break
            tap(point)
            expected += HOUSING[unit]
    finally:
        if not (stop and stop()):
            # The row scrolls as units are added. A tap in an originally
            # empty spot could now remove a unit. Only leave a proven drawer.
            views = [_editor(f, control.charges, total, stop) for f in pair()]
            if views[0] and views[0] == views[1]:
                check_stop(stop)
                session.input.back()
                session._sleep(.6)
    before, after = pair()
    if not all(army_editor_close_button(f, stop) for f in (before, after)):
        raise ValueError('My Army not verified after free Clan Castle selection')
    a, b = castle_contents(before, stop), castle_contents(after, stop)
    if not a or a != b or a[0][2] != total:
        return 'slice_unverified'
    used = a[0][1]
    logger.info('Clan Castle Slice: account={} verified troops={}/{} charges={}/{}',
                session.config.account_tag, used, total, *control.charges)
    if used == total:
        return 'slice_filled'
    return 'slice_partial' if used else 'slice_unavailable'
