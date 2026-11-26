"""Recognize the search caption and the village return control together."""
from functools import lru_cache
from pathlib import Path

import cv2


@lru_cache(maxsize=2)
def _template(name):
    return cv2.imread(str(Path(__file__).with_name('assets') / f'searching_{name}.png'),
                      cv2.IMREAD_GRAYSCALE)


def search_return_button(frame):
    h, w = frame.shape[:2]
    if not (1.5 <= w / h <= 2.1):
        return None
    small = cv2.resize(frame, (800, 450), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    for name, x, y, right, bottom in (('caption', 225, 210, 575, 280),
                                      ('return', 0, 340, 120, 450)):
        region = gray[y:bottom, x:right]
        template = _template(name)
        if template is None:
            return None
        _, score, _, (dx, dy) = cv2.minMaxLoc(cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED))
        if score < .93:
            return None
        th, tw = template.shape
        matched = region[dy:dy+th, dx:dx+tw]
        if cv2.absdiff(matched, template).mean() > 20:
            return None  # Reject a dimmed control behind a dialog.
    return round((x + dx + tw/2) * w/800), round((y + dy + th/2) * h/450)
