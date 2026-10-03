"""Screen capture tool.

Single responsibility: grab raw pixels from the physical display and turn them
into in-memory image buffers (PIL image + PNG bytes). No parsing, no clicking.

Notes on threading
------------------
``mss`` binds OS handles (device contexts on Windows, X display on Linux) to the
thread that created the instance. Because the control loop runs blocking I/O via
``asyncio.to_thread`` (which may hop between worker threads), a fresh ``mss``
instance is opened per capture. The cost is a few milliseconds and eliminates a
whole class of cross-thread handle bugs.
"""

from __future__ import annotations

import io
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import mss
from PIL import Image, ImageChops, ImageGrab

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScreenFrame:
    """An immutable snapshot of one monitor, in RAW (physical) pixels."""

    image: Image.Image
    png_bytes: bytes
    width: int
    height: int
    monitor_left: int
    monitor_top: int
    captured_at: float

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.png_bytes)


class ScreenCaptureError(RuntimeError):
    """Raised when the display cannot be captured."""


class ScreenCapturer:
    """Captures a single monitor into a :class:`ScreenFrame`.

    ``monitor_index`` follows ``mss`` conventions: ``0`` is the virtual bounding
    box of all monitors, ``1`` is the primary monitor. PyAutoGUI only addresses
    the primary monitor reliably, so ``1`` is the correct default.
    """

    def __init__(self, monitor_index: int = 1, png_compress_level: int = 1) -> None:
        if monitor_index < 0:
            raise ValueError("monitor_index must be >= 0")
        if not 0 <= png_compress_level <= 9:
            raise ValueError("png_compress_level must be within 0..9")
        self._monitor_index = monitor_index
        self._png_compress_level = png_compress_level

    def _grab_mss(self) -> tuple[Image.Image, int, int]:
        with mss.mss() as sct:
            monitors = sct.monitors
            if self._monitor_index >= len(monitors):
                raise ScreenCaptureError(
                    f"Monitor index {self._monitor_index} out of range; "
                    f"{len(monitors) - 1} physical monitor(s) detected."
                )
            monitor = monitors[self._monitor_index]
            raw = sct.grab(monitor)
        # mss returns BGRA; decode straight into RGB without an intermediate copy.
        image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        return image, int(monitor["left"]), int(monitor["top"])

    def _grab_pillow(self) -> tuple[Image.Image, int, int]:
        if self._monitor_index != 1:
            raise ScreenCaptureError("Pillow fallback only supports the primary monitor.")
        return ImageGrab.grab(all_screens=False).convert("RGB"), 0, 0

    def capture(self) -> ScreenFrame:
        try:
            image, left, top = self._grab_mss()
        except ScreenCaptureError:
            raise
        except Exception as mss_exc:  # mss raises ScreenShotError and OS errors
            logger.warning("mss grab failed (%s); trying Pillow ImageGrab.", mss_exc)
            try:
                image, left, top = self._grab_pillow()
            except Exception as pil_exc:
                raise ScreenCaptureError(
                    f"Screen grab failed (mss: {mss_exc}; pillow: {pil_exc}). "
                    "Is the process attached to an unlocked interactive desktop?"
                ) from pil_exc

        buffer = io.BytesIO()
        image.save(buffer, format="PNG", compress_level=self._png_compress_level)
        png_bytes = buffer.getvalue()

        frame = ScreenFrame(
            image=image,
            png_bytes=png_bytes,
            width=image.width,
            height=image.height,
            monitor_left=left,
            monitor_top=top,
            captured_at=time.time(),
        )
        logger.debug(
            "Captured monitor %d: %dx%d raw px, %.1f KiB PNG",
            self._monitor_index,
            frame.width,
            frame.height,
            len(png_bytes) / 1024,
        )
        return frame


def visual_change_ratio(
    before: ScreenFrame,
    after: ScreenFrame,
    thumb_size: tuple[int, int] = (192, 108),
    pixel_threshold: int = 18,
) -> float:
    """Return the fraction (0.0–1.0) of thumbnail pixels that changed.

    Both frames are downsampled to grayscale thumbnails so that cursor blink,
    sub-pixel font AA and compression noise don't register as change.
    """
    a = before.image.convert("L").resize(thumb_size, Image.Resampling.BILINEAR)
    b = after.image.convert("L").resize(thumb_size, Image.Resampling.BILINEAR)
    histogram = ImageChops.difference(a, b).histogram()
    changed = sum(histogram[pixel_threshold:])
    return changed / float(thumb_size[0] * thumb_size[1])
