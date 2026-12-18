from __future__ import annotations

import tempfile
import time
import weakref
from collections import deque
from pathlib import Path

import cv2
import numpy as np
from loguru import logger

from coc_bot.adb.client import AdbClient, AdbError, AdbStopped
from coc_bot.adb.capture_coordinator import publish_frame, serialized_capture
from coc_bot.vision import recorder


def _fix_png_line_endings(png_bytes: bytes) -> bytes:
    """ADB on some Waydroid builds injects CRLF into PNG data, breaking decode."""
    if png_bytes.startswith(b"\x89PNG") and b"\r\n" in png_bytes[:16]:
        return png_bytes.replace(b"\r\n", b"\n")
    if png_bytes.startswith(b"\x89PNG\r\r\n"):
        return png_bytes.replace(b"\r\r\n", b"\n")
    return png_bytes


def _decode_png(png_bytes: bytes) -> np.ndarray | None:
    for data in (png_bytes, _fix_png_line_endings(png_bytes)):
        arr = np.frombuffer(data, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is not None:
            return frame
    return None


def _decode_raw_screencap(raw: bytes) -> np.ndarray | None:
    """Decode uncompressed screencap (adb exec-out screencap, no -p flag)."""
    if len(raw) < 12:
        return None
    width, height, _fmt = np.frombuffer(raw[:12], dtype=np.uint32)
    w, h = int(width), int(height)
    if w <= 0 or h <= 0 or w > 10000 or h > 10000:
        return None
    expected = w * h * 4
    pixels = raw[12 : 12 + expected]
    if len(pixels) < expected:
        return None
    rgba = np.frombuffer(pixels, dtype=np.uint8).reshape(h, w, 4)
    return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)


class ScreenCapture:
    """Capture frames from Android via ADB screencap."""

    def __init__(self, client: AdbClient, max_retries: int = 3) -> None:
        self.client = client
        self.max_retries = max_retries
        self._deadline = None
        self._last_size: tuple[int, int] | None = None
        # InputControllers kept in sync so taps match screencap pixels.
        self._inputs: list = []
        # Prefer the last method that worked (Waydroid often breaks exec-out).
        self._preferred_method: str | None = None
        # Never count a copied Live preview, an older frame or a crop as
        # independent confirmation. Identical pixels from two screencaps are OK.
        self._native_frames = deque(maxlen=2)

    def native_pair(self, first, second) -> bool:
        pair = tuple(self._native_frames)
        return (len(pair) == 2 and pair[0]() is first and pair[1]() is second
                and first is not second and first.shape == second.shape
                and not np.shares_memory(first, second))

    def bind_input(self, input_ctrl) -> None:
        """Link an InputController so its tap coords track screencap resolution."""
        if input_ctrl not in self._inputs:
            self._inputs.append(input_ctrl)
        if self._last_size is not None:
            input_ctrl.set_frame_size(*self._last_size)

    @property
    def last_size(self) -> tuple[int, int] | None:
        return self._last_size

    def _budget(self, maximum=12.0):
        if self.client.stop_check and self.client.stop_check():
            raise AdbStopped("Stop requested during screenshot")
        left = (self._deadline - time.monotonic()) if self._deadline else maximum
        if left <= .05:
            raise AdbError("Screenshot time budget exhausted")
        return min(maximum, left)

    def _capture_png_exec_out(self) -> np.ndarray | None:
        png_bytes = self.client.run_exec_out(["screencap", "-p"], timeout=self._budget(3.0))
        return _decode_png(png_bytes)

    def _capture_raw_exec_out(self) -> np.ndarray | None:
        raw = self.client.run_exec_out(["screencap"], timeout=self._budget(3.0))
        return _decode_raw_screencap(raw)

    def _capture_via_pull(self) -> np.ndarray | None:
        remote = "/sdcard/coc_bot_screen.png"
        self.client.run_shell(f"screencap -p {remote}", timeout=self._budget(3.0))
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            local = tmp.name
        try:
            self.client.run(["pull", remote, local], timeout=self._budget())
            data = Path(local).read_bytes()
            frame = _decode_png(data)
            if frame is None:
                frame = cv2.imread(local, cv2.IMREAD_COLOR)
            return frame
        finally:
            Path(local).unlink(missing_ok=True)
            try:
                self.client.run_shell(f"rm -f {remote}", timeout=self._budget(1.0), check=False)
            except AdbError:
                # The next capture overwrites this fixed file; cleanup is optional.
                pass

    @serialized_capture
    def screenshot(self, timeout_seconds: float = 12.0) -> np.ndarray:
        methods = [
            ("exec-out png", self._capture_png_exec_out),
            ("exec-out raw", self._capture_raw_exec_out),
            ("pull png", self._capture_via_pull),
        ]
        if self._preferred_method:
            methods.sort(key=lambda m: 0 if m[0] == self._preferred_method else 1)

        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 1):
            for method_name, method in methods:
                try:
                    frame = method()
                    if frame is None:
                        logger.debug("Screencap {} returned no frame", method_name)
                        continue
                    h, w = frame.shape[:2]
                    self._last_size = (w, h)
                    for inp in self._inputs:
                        inp.set_frame_size(w, h)
                    if self._preferred_method != method_name:
                        logger.info("Screencap OK via {} ({}x{})", method_name, w, h)
                        self._preferred_method = method_name
                    self._native_frames.append(weakref.ref(frame))
                    publish_frame(self.client.device, frame)
                    recorder.on_frame(frame)  # no-op unless --record
                    return frame
                except AdbStopped:
                    raise
                except (AdbError, cv2.error, ValueError) as exc:
                    last_error = exc
                    logger.debug("Screencap {} failed: {}", method_name, exc)

            logger.warning("Screencap attempt {}/{} failed on all methods", attempt, self.max_retries)
            if attempt < self.max_retries:
                self._budget()  # Do not start unbounded reconnect loops from capture.

        recorder.note_event("capture_failed", attempts=self.max_retries)
        raise AdbError(f"Screencap failed after {self.max_retries} attempts") from last_error

    def save_debug(self, frame: np.ndarray, path: str) -> None:
        cv2.imwrite(path, frame)

    @serialized_capture
    def observe(self, timeout_seconds: float = 3.0, stop_check=None) -> np.ndarray | None:
        """Best-effort farm observation with one total ADB budget and no retries.

        Use from the capture owner's thread only. A failed observation must not
        start reconnects or delay the normal battle timeout by multiple retries.
        """
        deadline = self._deadline or (time.monotonic() + timeout_seconds)
        remote = "/sdcard/coc_bot_observe.png"

        def budget():
            if stop_check and stop_check():
                raise TimeoutError("Observation stopped")
            remaining = deadline - time.monotonic()
            if remaining < .1:
                raise TimeoutError("Observation budget exhausted")
            return remaining

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as handle:
            local = Path(handle.name)
        try:
            self.client.run_shell(f"screencap -p {remote}", timeout=budget())
            self.client.run(["pull", remote, str(local)], timeout=budget())
            budget()
            frame = _decode_png(local.read_bytes())
            if frame is not None:
                h, w = frame.shape[:2]
                self._last_size = (w, h)
                for inp in self._inputs:
                    inp.set_frame_size(w, h)
                self._native_frames.append(weakref.ref(frame))
                publish_frame(self.client.device, frame)
                recorder.on_frame(frame)
            return frame
        except (AdbError, TimeoutError, OSError, cv2.error, ValueError) as exc:
            logger.debug("Battle observation skipped: {}", exc)
            return None
        finally:
            local.unlink(missing_ok=True)
            # The next sample overwrites this one fixed remote file if cleanup
            # cannot complete in the same deadline. No unbounded remote buildup.
            left = deadline - time.monotonic()
            if left > .1 and not (stop_check and stop_check()):
                try:
                    self.client.run_shell(f"rm -f {remote}", timeout=left, check=False)
                except (AdbError, OSError):
                    pass
