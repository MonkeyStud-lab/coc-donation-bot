from __future__ import annotations

import re
import time
import hashlib
import threading
from collections import OrderedDict
import shutil
import subprocess
import tempfile
from pathlib import Path

import cv2
import numpy as np
from loguru import logger
from coc_bot.runtime.processes import ProcessStopped, run_process


def _button_label_variants(roi_bgr: np.ndarray) -> list[np.ndarray]:
    """Preprocess white-on-green CoC pills for tesseract."""
    if len(roi_bgr.shape) == 3:
        gray = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2GRAY)
        hsv = cv2.cvtColor(roi_bgr, cv2.COLOR_BGR2HSV)
        # Keep bright button text; drop green fill.
        green = cv2.inRange(hsv, (35, 40, 40), (95, 255, 255))
        bright = cv2.inRange(gray, 170, 255)
        text_mask = cv2.bitwise_and(bright, cv2.bitwise_not(green))
        if float(text_mask.mean()) < 5:
            text_mask = bright
    else:
        gray = roi_bgr
        text_mask = cv2.inRange(gray, 170, 255)

    up_gray = cv2.resize(gray, None, fx=4.0, fy=4.0, interpolation=cv2.INTER_CUBIC)
    up_mask = cv2.resize(text_mask, None, fx=4.0, fy=4.0, interpolation=cv2.INTER_NEAREST)
    _, otsu = cv2.threshold(up_gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    # Dark text on white works best for tesseract.
    return [
        cv2.bitwise_not(up_mask),
        up_mask,
        cv2.bitwise_not(otsu),
        otsu,
    ]


_LABEL_CACHE = OrderedDict()
_LABEL_LOCK = threading.Lock()


def read_short_label(roi_bgr: np.ndarray, *, timeout_seconds=2.0, stop_check=None) -> str | None:
    """
    OCR a short UI label (e.g. green Donate / Trade button text).

    Returns compact lowercase a–z only, or None if tesseract is missing / fails.
    """
    if roi_bgr is None or roi_bgr.size == 0:
        return None
    if shutil.which("tesseract") is None:
        return None

    if stop_check and stop_check():
        return None
    key = (roi_bgr.shape, hashlib.sha256(roi_bgr.tobytes()).digest())
    with _LABEL_LOCK:
        cached = _LABEL_CACHE.get(key)
        if cached and time.monotonic() < cached[0]:
            _LABEL_CACHE.move_to_end(key)
            return cached[1]
    deadline = time.monotonic() + timeout_seconds
    texts: list[str] = []

    def remember(value):
        with _LABEL_LOCK:
            known = value and any(word in value for word in ("donat", "trade", "findamatch", "findmatch", "multiplayer", "build", "myarmy", "cookbook", "attack", "endbattle", "next", "elixir", "continue", "capitalgold", "raidmedals"))
            _LABEL_CACHE[key] = (time.monotonic() + (15 if known else 1), value)
            _LABEL_CACHE.move_to_end(key)
            while len(_LABEL_CACHE) > 256:
                _LABEL_CACHE.popitem(last=False)
        return value

    try:
        with tempfile.TemporaryDirectory() as tmp:
            for i, img in enumerate(_button_label_variants(roi_bgr)):
                path = Path(tmp) / f"label_{i}.png"
                cv2.imwrite(str(path), img)
                for psm in ("7", "8"):
                    remaining = deadline - time.monotonic()
                    if remaining <= .05:
                        return remember(texts[0] if texts else None)
                    proc = run_process(
                        [
                            "tesseract",
                            str(path),
                            "stdout",
                            "--psm",
                            psm,
                            "-l",
                            "eng",
                            "-c",
                            "tessedit_char_whitelist=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
                        ],
                        text=True,
                        timeout=remaining,
                        stop_check=stop_check,
                    )
                    raw = (proc.stdout or "").strip().lower()
                    compact = re.sub(r"[^a-z]", "", raw)
                    if compact:
                        texts.append(compact)
                        if any(word in compact for word in ("donat", "trade", "findamatch", "findmatch", "multiplayer", "build", "myarmy", "cookbook", "attack", "endbattle", "next", "elixir", "continue", "capitalgold", "raidmedals")):
                            return remember(compact)
    except (OSError, subprocess.TimeoutExpired, ProcessStopped) as exc:
        logger.debug("Button label OCR failed: {}", exc)
        return None

    if not texts:
        return None
    # Prefer a read that looks like a known chat button.
    for t in texts:
        if "donat" in t or "trade" in t:
            return t
    return remember(texts[0])


class QuantityOCR:
    """Extract digit quantities from badge regions using EasyOCR with fallback."""

    def __init__(self, confidence_threshold: float = 0.5) -> None:
        self.confidence_threshold = confidence_threshold
        self._reader = None
        self._reader_unavailable = False

    def _get_reader(self):
        if self._reader_unavailable:
            raise RuntimeError('Optional EasyOCR is unavailable; use Tesseract or install/preload the ocr extra')
        if self._reader is None:
            try:
                import easyocr
                # Network/model installation belongs to setup, not a device
                # worker where a download could prevent Stop for minutes.
                self._reader = easyocr.Reader(["en"], gpu=False, verbose=False,download_enabled=False)
            except (ImportError,RuntimeError,FileNotFoundError,OSError):
                self._reader_unavailable=True
                raise
            logger.info("EasyOCR model ready")
        return self._reader

    def _fraction_reader(self):
        if self._reader_unavailable:
            return None
        try:
            return self._get_reader()
        except Exception as exc:
            logger.debug("Optional fraction OCR unavailable: {}", exc)
            return None

    def read_quantity(self, badge_roi: np.ndarray) -> int | None:
        if badge_roi.size == 0:
            return None

        text = self._read_easyocr(badge_roi)
        if text is not None:
            return text

        return self._read_contour_fallback(badge_roi)

    def read_fraction(self, roi: np.ndarray) -> tuple[int, int] | None:
        """OCR a capacity fraction like '35/35' or '0/1'. Returns (current, total)."""
        if roi.size == 0:
            return None
        reader = self._fraction_reader()
        if reader is None:
            return None
        # Single-row crops: try a couple variants and return the first parse.
        min_conf = min(0.2, self.confidence_threshold)
        for prepared in self._fraction_variants(roi):
            try:
                results = reader.readtext(prepared, allowlist="0123456789/", detail=1)
                # Prefer individual hits, then joined text.
                scored: list[tuple[float, int, int]] = []
                for _bbox, text, conf in results:
                    if conf < min_conf:
                        continue
                    parsed = self._parse_fraction_text(text)
                    if parsed is not None:
                        scored.append((float(conf), parsed[0], parsed[1]))
                if scored:
                    scored.sort(reverse=True)
                    return scored[0][1], scored[0][2]
                joined = "".join(t for _b, t, c in results if c >= min_conf)
                parsed = self._parse_fraction_text(joined)
                if parsed is not None:
                    return parsed
                # Unrestricted pass — slash sometimes dropped from allowlist path.
                results2 = reader.readtext(prepared, detail=1)
                joined2 = " ".join(t for _b, t, c in results2 if c >= min_conf)
                parsed2 = self._parse_fraction_text(joined2)
                if parsed2 is not None:
                    return parsed2
            except Exception as exc:
                logger.debug("EasyOCR fraction failed: {}", exc)
        return None

    def read_fractions(self, roi: np.ndarray, max_count: int = 3) -> list[tuple[int, int]]:
        """OCR multiple N/M fractions ordered top → bottom."""
        if roi.size == 0:
            return []
        reader = self._fraction_reader()
        if reader is None:
            return []

        min_conf = min(0.2, self.confidence_threshold)
        candidates: list[tuple[float, int, int, float]] = []

        for prepared in self._fraction_variants(roi):
            try:
                results = reader.readtext(prepared, allowlist="0123456789/", detail=1)
                for bbox, text, conf in results:
                    if conf < min_conf:
                        continue
                    parsed = self._parse_fraction_text(text)
                    if parsed is None:
                        continue
                    y0 = float(bbox[0][1]) if bbox else 0.0
                    candidates.append((y0, parsed[0], parsed[1], float(conf)))
                joined = " ".join(t for _b, t, c in results if c >= min_conf)
                for match in re.finditer(r"(\d+)\s*/\s*(\d+)", joined):
                    candidates.append((999.0, int(match.group(1)), int(match.group(2)), 0.5))
                if len({(c, t) for _y, c, t, _cf in candidates}) >= max_count:
                    break
            except Exception as exc:
                logger.debug("EasyOCR fractions failed on variant: {}", exc)

        if not candidates:
            return []

        candidates.sort(key=lambda item: (item[0], -item[3]))
        unique: list[tuple[float, int, int]] = []
        for y0, cur, tot, _conf in candidates:
            if tot <= 0 or cur < 0 or cur > max(tot * 2, tot):
                continue
            if any(abs(y0 - uy) < 8 and ut == tot for uy, _uc, ut in unique):
                continue
            unique.append((y0, cur, tot))

        unique.sort(key=lambda item: item[0])
        return [(c, t) for _y, c, t in unique[:max_count]]

    def _fraction_variants(self, roi: np.ndarray) -> list[np.ndarray]:
        """A few preprocess variants — keep this small; EasyOCR is expensive."""
        if len(roi.shape) == 2 or (len(roi.shape) == 3 and roi.shape[2] == 1):
            # Already a prepared mask / gray crop from capacity_parser.
            if len(roi.shape) == 2:
                return [roi, cv2.bitwise_not(roi)]
            gray = roi[:, :, 0]
            return [gray, cv2.bitwise_not(gray)]

        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        color = roi
        up_color = cv2.resize(color, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        up_gray = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        _, bright = cv2.threshold(up_gray, 160, 255, cv2.THRESH_BINARY)
        return [up_color, bright, cv2.bitwise_not(bright)]

    @staticmethod
    def _parse_fraction_text(text: str) -> tuple[int, int] | None:
        cleaned = text.strip().replace(" ", "").replace("|", "/").replace("\\", "/")
        match = re.search(r"(\d+)\s*/\s*(\d+)", cleaned)
        if match:
            return int(match.group(1)), int(match.group(2))
        digits = re.sub(r"\D", "", cleaned)
        if digits.startswith("0") and 2 <= len(digits) <= 4:
            total = int(digits[1:])
            if 1 <= total <= 99:
                return 0, total
        return None

    def _read_easyocr(self, badge_roi: np.ndarray) -> int | None:
        try:
            reader = self._get_reader()
            gray = cv2.cvtColor(badge_roi, cv2.COLOR_BGR2GRAY) if len(badge_roi.shape) == 3 else badge_roi
            up = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            _, binary = cv2.threshold(up, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            results = reader.readtext(binary, allowlist="0123456789", detail=1)
            for _bbox, text, conf in results:
                digits = re.sub(r"\D", "", text)
                if digits and conf >= self.confidence_threshold:
                    return int(digits)
        except Exception as exc:
            logger.debug("EasyOCR failed: {}", exc)
        return None

    def _read_contour_fallback(self, badge_roi: np.ndarray) -> int | None:
        gray = cv2.cvtColor(badge_roi, cv2.COLOR_BGR2GRAY) if len(badge_roi.shape) == 3 else badge_roi
        up = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        _, binary = cv2.threshold(up, 180, 255, cv2.THRESH_BINARY)
        white_ratio = float(np.mean(binary == 255))
        if white_ratio < 0.05:
            return None
        if white_ratio > 0.35:
            return 2
        return 1
