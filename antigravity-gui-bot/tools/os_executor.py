"""OS executor tool.

Single responsibility: convert a normalized bounding box into a physical cursor
action. This module never captures the screen and never talks to a model.

High-DPI coordinate pipeline
----------------------------
Screenshots (mss) are in RAW device pixels. PyAutoGUI operates in the OS's
LOGICAL coordinate space. On a 4K panel at 200% scaling (or a Retina Mac) the
screenshot is 3840 px wide while PyAutoGUI reports 1920. Clicking raw pixel
coordinates there would land at 2x the intended position.

Given a normalized bbox ``[x_min, y_min, x_max, y_max]``::

    cx_norm      = (x_min + x_max) / 2
    cy_norm      = (y_min + y_max) / 2
    raw_x        = cx_norm * screenshot_width
    raw_y        = cy_norm * screenshot_height
    scale_factor = screenshot_width / pyautogui_logical_width
    logical_x    = raw_x / scale_factor
    logical_y    = raw_y / scale_factor

The scale factor is recomputed on every click because DPI awareness and display
settings can change at runtime (mss itself flips the process to per-monitor DPI
awareness on Windows, which changes what ``pyautogui.size()`` reports).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Sequence

import pyautogui

logger = logging.getLogger(__name__)

_SCALE_MISMATCH_TOLERANCE = 0.01  # 1% divergence between X and Y scale


class ExecutionError(RuntimeError):
    """Raised when a click target cannot be resolved safely."""


@dataclass(frozen=True)
class ClickResult:
    element_id: int
    label: str
    raw_x: float
    raw_y: float
    logical_x: int
    logical_y: int
    scale_factor: float
    dry_run: bool


class OSExecutor:
    def __init__(self, dry_run: bool = False, move_duration: float = 0.15) -> None:
        self._dry_run = dry_run
        self._move_duration = max(0.0, move_duration)
        # Slamming the mouse into any screen corner raises FailSafeException:
        # the human kill switch. Never disable this.
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.05

    # ------------------------------------------------------------------ math
    @staticmethod
    def compute_scale_factor(screenshot_width: int, screenshot_height: int) -> float:
        logical_width, logical_height = pyautogui.size()
        if logical_width <= 0 or logical_height <= 0:
            raise ExecutionError(f"PyAutoGUI reported invalid size {logical_width}x{logical_height}.")

        scale_factor = screenshot_width / logical_width

        scale_y = screenshot_height / logical_height
        if abs(scale_y - scale_factor) / scale_factor > _SCALE_MISMATCH_TOLERANCE:
            logger.warning(
                "Non-uniform DPI scale (x=%.4f, y=%.4f). Screenshot monitor and "
                "PyAutoGUI primary display may differ.",
                scale_factor,
                scale_y,
            )
        return scale_factor

    @staticmethod
    def _validate_bbox(bbox: Sequence[float]) -> tuple[float, float, float, float]:
        if len(bbox) != 4:
            raise ExecutionError(f"bbox must have 4 values, got {len(bbox)}.")
        x_min, y_min, x_max, y_max = (float(v) for v in bbox)
        for v in (x_min, y_min, x_max, y_max):
            if not 0.0 <= v <= 1.0:
                raise ExecutionError(f"bbox {list(bbox)} is not normalized to 0..1.")
        if x_max <= x_min or y_max <= y_min:
            raise ExecutionError(f"bbox {list(bbox)} has non-positive area.")
        return x_min, y_min, x_max, y_max

    def bbox_to_logical_point(
        self,
        bbox: Sequence[float],
        screenshot_width: int,
        screenshot_height: int,
    ) -> tuple[float, float, int, int, float]:
        """Return ``(raw_x, raw_y, logical_x, logical_y, scale_factor)``."""
        x_min, y_min, x_max, y_max = self._validate_bbox(bbox)

        # 1) Centroid in normalized space.
        cx_norm = (x_min + x_max) / 2.0
        cy_norm = (y_min + y_max) / 2.0

        # 2) Map to RAW screenshot pixels.
        raw_x = cx_norm * screenshot_width
        raw_y = cy_norm * screenshot_height

        # 3) Divide by the DPI scale factor to reach PyAutoGUI logical space.
        scale_factor = self.compute_scale_factor(screenshot_width, screenshot_height)
        logical_x_f = raw_x / scale_factor
        logical_y_f = raw_y / scale_factor

        # 4) Clamp inside the logical screen, keeping 1px off every edge so a
        #    target hugging a corner can't accidentally trip the FAILSAFE.
        logical_w, logical_h = pyautogui.size()
        logical_x = int(round(min(max(logical_x_f, 1), logical_w - 2)))
        logical_y = int(round(min(max(logical_y_f, 1), logical_h - 2)))

        return raw_x, raw_y, logical_x, logical_y, scale_factor

    # ---------------------------------------------------------------- action
    def click_element(
        self,
        element: dict,
        screenshot_width: int,
        screenshot_height: int,
    ) -> ClickResult:
        try:
            element_id = int(element["id"])
            label = str(element.get("label", ""))
            bbox = element["bbox"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ExecutionError(f"Malformed element {element!r}") from exc

        raw_x, raw_y, lx, ly, scale = self.bbox_to_logical_point(
            bbox, screenshot_width, screenshot_height
        )

        result = ClickResult(
            element_id=element_id,
            label=label,
            raw_x=raw_x,
            raw_y=raw_y,
            logical_x=lx,
            logical_y=ly,
            scale_factor=scale,
            dry_run=self._dry_run,
        )

        logger.info(
            "%sClick id=%d '%s' raw=(%.1f, %.1f) scale=%.3f -> logical=(%d, %d)",
            "[DRY-RUN] " if self._dry_run else "",
            element_id,
            label,
            raw_x,
            raw_y,
            scale,
            lx,
            ly,
        )

        if not self._dry_run:
            pyautogui.moveTo(lx, ly, duration=self._move_duration)
            pyautogui.click(x=lx, y=ly)

        return result
