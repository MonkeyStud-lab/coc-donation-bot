"""Recognize the standard English chat controls without player-specific imagery."""
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np


@lru_cache(maxsize=12)
def reference(name):
    path = Path(__file__).with_name('assets') / f'native_{name}.png'
    return cv2.imread(str(path), cv2.IMREAD_COLOR) if path.is_file() else None


def supported_size(width, height):
    return 1280 <= width <= 2560 and abs(height - width * 1048 / 1853) <= height * .01


def same_size(config, frame):
    return (isinstance(frame, np.ndarray) and frame.dtype == np.uint8 and frame.ndim == 3
            and frame.shape == (config.frame_height, config.frame_width, 3)
            and supported_size(config.frame_width, config.frame_height))


def automatic(config):
    return getattr(config, 'automatic_donations', False) is True


def _locate(frame, name, x, y, margin=10):
    """Limit search to the control's own neighborhood and check color after matching."""
    if (not isinstance(frame, np.ndarray) or frame.dtype != np.uint8
            or frame.ndim != 3 or frame.shape[2] != 3):
        return None
    h, w = frame.shape[:2]
    if not supported_size(w, h):
        return None
    model = reference(name)
    if model is None:
        return None
    scale = w / 1853
    target = cv2.resize(model, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    th, tw = target.shape[:2]
    left, top = round(x * scale), round(y * h / 1048)
    dx = max(4, round(margin * scale))
    x0, y0 = max(0, left-dx), max(0, top-dx)
    area = frame[y0:top+th+dx, x0:left+tw+dx]
    if area.shape[0] < th or area.shape[1] < tw:
        return None
    values = cv2.matchTemplate(area, target, cv2.TM_CCOEFF_NORMED)
    _, score, _, (sx, sy) = cv2.minMaxLoc(values)
    actual = area[sy:sy+th, sx:sx+tw]
    if score < .90 or cv2.absdiff(actual, target).mean() > 12:
        return None
    return x0 + sx + tw//2, y0 + sy + th//2


def chat_tab(frame):
    # The English composer and pin distinguish clan chat from Chat Groups.
    if _locate(frame, 'chat_message', 41, 978) and _locate(frame, 'chat_pin', 572, 12):
        return _locate(frame, 'chat_arrow', 721, 405)
    return None


def home_bubble(frame):
    if _locate(frame, 'chat_build', 1650, 848):
        return _locate(frame, 'chat_bubble', 53, 472)
    return None


@lru_cache(maxsize=16)
def scaled_control(name, width, height):
    image = reference(name)
    if image is None or not supported_size(width, height):
        return None
    return cv2.resize(image, None, fx=width/1853, fy=width/1853, interpolation=cv2.INTER_AREA)


def possible_request(frame):
    """A weak or unreadable Donate button blocks a quiet result, never authorizes a tap."""
    h, w = frame.shape[:2]
    target = scaled_control('chat_donate', w, h)
    if target is None:
        return True
    # Look a little beyond the normal search bounds for recently scrolled cards.
    area = frame[round(.07*h):round(.925*h), :round(.38*w)]
    return cv2.minMaxLoc(cv2.matchTemplate(area, target, cv2.TM_CCOEFF_NORMED))[1] >= .80


def chat_areas(width, height, tab):
    """Crop the message list inside the drawer, excluding header and composer."""
    right = (tab[0] - round(55 * width / 1853)) / width
    return {'chat_panel': [0., .09, right, .82],
            'chat_requests': [.015, .09, right-.025, .82]}


def sender_strip(frame, button):
    """Find the sender line without flooding through adjacent chat bubbles.

    The capacity strip can change color after a contribution. The narrow
    gutter on the left stays dark from the sender down to that strip. A
    clipped or anonymized sender cannot establish a completed request.
    """
    h, w = frame.shape[:2]
    if not supported_size(w, h):
        return None
    scale = w / 1853
    cy = button.center[1]
    limit = max(round(.08*h), cy - round(430*scale))
    if not limit < cy < h:
        return None
    gutter = frame[limit:cy, round(40*scale):round(44*scale)].mean(axis=(1, 2))
    edge = np.flatnonzero(gutter > 55)
    if not edge.size:
        return None
    top = limit + int(edge[-1])
    if top < limit + round(5*scale) or cy - top < round(105*scale):
        return None
    left, right = round(62*scale), round(510*scale)
    if frame[top-round(4*scale):top, left:right].mean() < 55:
        return None
    return frame[top+round(6*scale):top+round(40*scale), left:right]


def selected_elixir(frame, layout):
    """Require both the depressed elixir button and the raised gem button.

    The entire control pair must agree with the verified price mode. A
    matching purple icon alone says nothing about which resource is active.
    """
    model = reference('donation_elixir_pair')
    if layout is None or model is None:
        return False
    h, w = frame.shape[:2]
    if (w, h) != (layout.width, layout.height) or not supported_size(w, h):
        return False
    target = cv2.resize(model, (round(477*w/1853), round(101*h/1048)), interpolation=cv2.INTER_AREA)
    cx, cy = layout.elixir_center
    dx, dy = round(17*w/1853), round(15*h/1048)
    x, y = cx-round(115*w/1853), cy-target.shape[0]//2
    th, tw = target.shape[:2]
    area = frame[max(0, y-dy):y+th+dy, max(0, x-dx):x+tw+dx]
    if area.shape[0] < th or area.shape[1] < tw:
        return False
    # Resizing the complete screen and resizing a crop round the icon edges
    # differently. Compare at the same bandwidth, then test both *raw* faces.
    smooth = cv2.GaussianBlur(target, (5, 5), .9)
    scores = cv2.matchTemplate(cv2.GaussianBlur(area, (5, 5), .9), smooth, cv2.TM_CCOEFF_NORMED)
    _, score, _, (sx, sy) = cv2.minMaxLoc(scores)
    if score < .98:
        return False
    actual = area[sy:sy+th, sx:sx+tw]
    delta = cv2.absdiff(cv2.GaussianBlur(actual, (5, 5), .9), smooth)
    # The active button is inset and darker at the top. Check both gradients
    # on plain button faces, independently of either icon or resampled edges.
    def strip(x, y):
        return float(actual[round(y*th):round((y+.09)*th),
                            round(x*tw):round((x+.04)*tw)].mean())
    left, right = strip(.055, .12), strip(.57, .12)
    return (right-left > 45 and strip(.055, .72)-left > 8 and right-strip(.57, .72) > 10
            and all(d.mean() <= 6 and np.percentile(d, 95) <= 28 for d in np.array_split(delta, 2, axis=1)))
