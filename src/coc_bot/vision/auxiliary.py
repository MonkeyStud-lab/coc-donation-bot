"""Conservative recognition of pages that obstruct village navigation.

Only fixed navigation chrome is matched: no seasonal artwork, offers, balances,
or OCR. Page identity and permission to tap its close button are separate.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import weakref

import cv2
import numpy as np


@dataclass(frozen=True)
class AuxiliaryPage:
    screen: str
    close: tuple[int, int] | None


def bright_close_icon(button: np.ndarray, *, white_min=.08, red_min=.20) -> bool:
    """A high template score also matches an X behind a second dialog."""
    if button.size == 0:
        return False
    hue, saturation, value = cv2.split(cv2.cvtColor(button, cv2.COLOR_BGR2HSV))
    white = (saturation < 60) & (value > 210)
    red = ((hue < 12) | (hue > 170)) & (saturation > 120) & (value > 170)
    return float(white.mean()) > white_min and float(red.mean()) > red_min


@lru_cache(maxsize=16)
def _anchor(name: str) -> np.ndarray | None:
    path = Path(__file__).with_name("assets") / f"{name}.png"
    return cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)


class AuxiliaryPageDetector:
    """Match at a small reference size, then return original screenshot coords."""

    def __init__(self) -> None:
        self._frame: weakref.ReferenceType | None = None
        self._result: AuxiliaryPage | None = None

    @staticmethod
    def _find(
        gray: np.ndarray,
        name: str,
        bounds: tuple[int, int, int, int],
        threshold: float = 0.86,
    ) -> tuple[int, int, int, int] | None:
        template = _anchor(name)
        if template is None:
            return None
        x1, y1, x2, y2 = bounds
        crop = gray[y1:y2, x1:x2]
        th, tw = template.shape
        if crop.shape[0] < th or crop.shape[1] < tw:
            return None
        _, score, _, point = cv2.minMaxLoc(
            cv2.matchTemplate(crop, template, cv2.TM_CCOEFF_NORMED)
        )
        if score < threshold:
            return None
        return x1 + point[0], y1 + point[1], tw, th

    def detect(self, frame: np.ndarray) -> AuxiliaryPage | None:
        if self._frame is not None and self._frame() is frame:
            return self._result
        self._frame = weakref.ref(frame)
        self._result = self._detect(frame)
        return self._result

    @classmethod
    def current_pages(cls, gray: np.ndarray) -> set[str]:
        """Fixed current-menu anchors on a 960x540 grayscale observation."""
        pages = set()
        # Selection enlarges one tab icon; two of three unchanged categories
        # remain independent evidence regardless of which tab is selected.
        icons=(
            ('shop_shield_current', (350, 15, 445, 86)),
            ('shop_medal_current', (430, 15, 528, 86)),
            ('shop_resources_current', (270, 15, 365, 86)),
        )
        # The inspected five-tab early-Hall shop centers its whole category
        # group 80px farther right. Require two icons at the SAME translation.
        for offset in (0,80):
            if sum(cls._find(gray,name,(a+offset,b,c+offset,d)) is not None
                   for name,(a,b,c,d) in icons)>=2:
                pages.add('shop');break
        if all(cls._find(gray, name, bounds) is not None for name, bounds in (
            ('settings_title', (705, 25, 805, 65)),
            ('settings_music', (300, 150, 385, 198)),
            ('settings_sound', (545, 150, 700, 198)),
        )):
            pages.add('settings')
        return pages

    def _detect(self, frame: np.ndarray) -> AuxiliaryPage | None:
        h, w = frame.shape[:2]
        # These full-screen menus use landscape layouts. Do not stretch portrait
        # or ultrawide captures into a convincing match.
        if not 1.6 <= w / h <= 1.95:
            return None
        small = cv2.resize(frame, (960, 540), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        shop = sum(
            self._find(gray, name, bounds) is not None
            for name, bounds in (
                ("shop_build", (150, 10, 240, 83)),
                ("shop_army", (230, 10, 320, 83)),
                ("shop_treasure", (310, 10, 400, 83)),
            )
        ) >= 2
        # Current UI moved the categories and replaced the old Army tab.
        # Require independent fixed icons, never a seasonal offer or price card.
        current = self.current_pages(gray)
        shop = shop or 'shop' in current
        settings = 'settings' in current
        season = (
            self._find(gray, "pass_rewards", (390, 5, 520, 65)) is not None
            and self._find(gray, "pass_bank", (775, 5, 895, 65)) is not None
        )
        if sum((shop, season, settings)) > 1:
            # Conflicting page anchors never authorize a close target.
            return AuxiliaryPage('unknown', None)
        if not shop and not season and not settings:
            from coc_bot.upgrades.vision import UpgradeReader
            if UpgradeReader().menu_kind(frame) is not None:
                return AuxiliaryPage('build_menu',(round(w*.984),round(h*.032)))
            return None
        screen = 'settings' if settings else ('shop' if shop else 'clash_pass')
        button = self._find(gray, f"{'settings' if settings else ('pass' if season else 'shop')}_close",
                            (815, 10, 870, 72) if settings else (890, 5, 960, 83))
        close = None
        if button is not None:
            x, y, bw, bh = button
            if bright_close_icon(small[y:y + bh, x:x + bw]):
                close = (round((x + bw / 2) * w / 960), round((y + bh / 2) * h / 540))
        return AuxiliaryPage(screen, close)
