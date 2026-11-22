from __future__ import annotations

from enum import Enum
from pathlib import Path
from functools import lru_cache

import cv2
import numpy as np

from coc_bot.config import BotConfig
from coc_bot.donation.capacity_parser import RequestCapacity
from coc_bot.vision.matcher import MatchResult


class RequestKind(str, Enum):
    SPECIFIC = "specific"
    OPEN = "open"


class RequestParser:
    """Recognize specific and open donation requests in clan chat."""

    def __init__(self, config: BotConfig, *, debug: bool = False) -> None:
        self.config = config
        self.debug = debug

    def has_requested_icons_in_chat(self, frame: np.ndarray, donate_button: MatchResult) -> bool:
        """True when the chat bubble shows a row of requested unit/spell icons (Phase 1 specific)."""
        return self.classify(frame, donate_button, capacity=None) == RequestKind.SPECIFIC

    def classify(
        self,
        frame: np.ndarray,
        donate_button: MatchResult,
        capacity: RequestCapacity | None = None,
    ) -> RequestKind:
        """Recognize a specific request by its native caption."""
        # The current game explicitly labels chosen-unit requests "Requested:".
        # Color alone also matches Donate buttons and neighboring replay cards.
        if self.requested_caption(frame,donate_button):return RequestKind.SPECIFIC
        return RequestKind.OPEN

    @staticmethod
    @lru_cache(maxsize=1)
    def _caption_reference():
        return cv2.imread(str(Path(__file__).parents[1]/'vision/assets/donation_requested_caption.png'),cv2.IMREAD_GRAYSCALE)

    def requested_caption(self,frame,button):
        reference=self._caption_reference()
        if reference is None:return False
        h,w=frame.shape[:2];cy=button.center[1]
        region=frame[max(0,cy-round(h*.30)):max(0,cy-round(h*.07)),:button.x]
        target=cv2.resize(reference,None,fx=w/1853,fy=w/1853)
        rh,rw=target.shape[:2]
        if region.shape[0]<rh or region.shape[1]<rw:return False
        gray=cv2.cvtColor(region,cv2.COLOR_BGR2GRAY)
        return float(cv2.matchTemplate(gray,target,cv2.TM_CCOEFF_NORMED).max())>=.97
