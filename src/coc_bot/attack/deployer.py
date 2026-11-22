from __future__ import annotations

from collections.abc import Callable

import numpy as np
from loguru import logger

from coc_bot.adb.input import InputController
from coc_bot.config import BotConfig
from coc_bot.stop import interrupted_sleep


class EdgeDeployer:
    """
    Deploy troops/heroes just outside the defending village.

    Matchmaking always centers the camera on the base. The battlefield size is
    fixed, so we pan toward the deploy side with a fixed number of swipes, then
    tap a fixed screen column (no scenery / red-line vision).
    """

    def __init__(self, config: BotConfig, input_ctrl: InputController) -> None:
        self.config = config
        self.input = input_ctrl
        self.stop_check: Callable[[], bool] | None = None

    def _stopping(self) -> bool:
        return bool(self.stop_check and self.stop_check())

    def _sleep(self, seconds: float) -> bool:
        return interrupted_sleep(seconds, self.stop_check)

    def _resolve_side(self, side: str | None) -> str:
        side = (side or self.config.farm_deploy_side).strip().lower()
        return side if side in ("left", "right") else "left"

    def pan_to_deploy_side(
        self,
        frame: np.ndarray,
        *,
        side: str | None = None,
        pan_swipes: float | None = None,
    ) -> None:
        """
        Pan from the centered matchmaking view toward the deploy edge.

        Finger drag pulls the map: swipe right reveals the left edge; swipe left
        reveals the right edge. Count may be fractional (e.g. 1.25 = one full
        swipe plus a quarter-length swipe).
        """
        h, w = frame.shape[:2]
        side = self._resolve_side(side)
        if pan_swipes is None:
            total = max(0.0, float(self.config.farm_pan_swipes))
        else:
            total = max(0.0, float(pan_swipes))
        if total <= 0:
            logger.info("Camera pan skipped (pan_swipes=0)")
            return

        # Horizontal drag across the middle of the playfield (avoid army bar / UI).
        y = int(h * 0.42)
        # Long swipe so each drag moves a useful chunk of the map.
        left_x = int(w * 0.28)
        right_x = int(w * 0.72)
        duration_ms = 280
        settle = 0.45

        if side == "left":
            # Finger moves right → map shifts right → left grass comes into view.
            x1, x2 = left_x, right_x
        else:
            x1, x2 = right_x, left_x

        full = int(total)
        frac = total - full
        logger.info(
            "Panning camera toward {} edge — {:.2f} swipe(s) ({},{}) -> ({},{})",
            side,
            total,
            x1,
            y,
            x2,
            y,
        )
        for i in range(full):
            if self._stopping():
                return
            self.input.swipe(x1, y, x2, y, duration_ms=duration_ms)
            if self._sleep(settle):
                return
            logger.debug("Pan swipe {}/{} done", i + 1, total)

        if frac >= 0.05:
            if self._stopping():
                return
            # Partial swipe: same start, shorter travel = less camera movement.
            x2_frac = int(round(x1 + (x2 - x1) * frac))
            dur = max(120, int(duration_ms * frac))
            self.input.swipe(x1, y, x2_frac, y, duration_ms=dur)
            if self._sleep(settle):
                return
            logger.debug("Pan fractional swipe {:.2f} done ({},{}) -> ({},{})", frac, x1, y, x2_frac, y)

    def deploy_points(self, frame: np.ndarray, side: str | None = None) -> list[tuple[int, int]]:
        """Vertical tap ladder on the visible deploy edge after panning."""
        h, w = frame.shape[:2]
        side = self._resolve_side(side)
        taps = max(8, int(self.config.farm_edrag_deploy_taps))

        # After panning, grass sits near that screen edge — keep taps on map, not UI.
        cx = int(w * 0.10) if side == "left" else int(w * 0.90)
        y0, y1 = int(h * 0.18), int(h * 0.68)

        logger.info(
            "Deploy ladder side={} x={} y={}-{} taps={}",
            side,
            cx,
            y0,
            y1,
            taps,
        )
        return [
            (cx, int(y0 + (y1 - y0) * i / max(1, taps - 1)))
            for i in range(taps)
        ]

    def _custom_sequence(self) -> dict:
        from coc_bot.config import normalize_farm_deploy_sequence

        return normalize_farm_deploy_sequence(self.config.farm_deploy_sequence)

    def _custom_sequence_taps(self) -> list[tuple[int, int]]:
        """Return programmed deploy taps, or empty if none saved."""
        seq = self._custom_sequence()
        return [(int(x), int(y)) for x, y in seq.get("taps") or []]

    def _dump_custom_sequence(
        self,
        frame: np.ndarray,
        taps: list[tuple[int, int]],
        *,
        tap_pause: float = 0.10,
    ) -> int:
        """Pan with stored sequence settings, then replay ordered taps."""
        seq = self._custom_sequence()
        side = self._resolve_side(str(seq.get("side") or "left"))
        pan = float(seq.get("pan_swipes", self.config.farm_pan_swipes))
        logger.info(
            "Custom farm deploy sequence — {} taps (side={}, pan_swipes={})",
            len(taps),
            side,
            pan,
        )
        self.pan_to_deploy_side(frame, side=side, pan_swipes=pan)
        if self._stopping():
            return 0
        jitter = max(0, min(40, int(self.config.farm_deploy_jitter_px)))
        # Sequence taps were recorded at calibration resolution; scale to the live
        # frame like AttackNavigator._scaled_point does, or a capture-size change
        # dumps the army onto the HUD.
        fh, fw = frame.shape[:2]
        cw = int(self.config.frame_width or 0)
        ch = int(self.config.frame_height or 0)
        if cw > 0 and ch > 0 and (cw != fw or ch != fh):
            logger.info(
                "Scaling deploy sequence from {}x{} calib → {}x{} frame", cw, ch, fw, fh
            )
            taps = [
                (int(round(x * fw / cw)), int(round(y * fh / ch))) for (x, y) in taps
            ]
        total = 0
        for i, (x, y) in enumerate(taps, start=1):
            if self._stopping():
                return total
            logger.info(
                "Sequence tap {}/{} at ({}, {}) jitter±{}",
                i,
                len(taps),
                x,
                y,
                jitter,
            )
            self.input.tap(x, y, jitter=jitter)
            total += 1
            if tap_pause > 0 and self._sleep(tap_pause):
                return total
        logger.info("Custom deploy sequence complete — {} taps", total)
        return total

    def dump_army_along_edge(
        self,
        frame: np.ndarray,
        *,
        side: str | None = None,
        tap_pause: float = 0.10,
    ) -> int:
        """
        Pan using the programmed sequence, then replay its ordered taps.

        Returns total sequence taps, or 0 if no sequence is programmed.
        Farm requires a programmed tap sequence (no built-in deploy recipe).
        """
        del side  # sequence stores its own deploy side
        custom = self._custom_sequence_taps()
        if not custom:
            logger.error(
                "No farm deploy sequence programmed — use Setup → Farm → Deploy tap sequence "
                "(or Tools → Farm: program deploy sequence)"
            )
            return 0
        return self._dump_custom_sequence(frame, custom, tap_pause=tap_pause)
