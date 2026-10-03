"""Vision parser tool.

Single responsibility: turn a PNG screen buffer into a clean, ID-addressable
JSON array::

    [{"id": 0, "label": "File", "bbox": [x_min, y_min, x_max, y_max]}, ...]

where every ``bbox`` is normalized to ``0.0–1.0`` of the screenshot.

Backends
--------
``omniparser``
    Talks to a locally hosted Microsoft OmniParser server
    (``omnitool/omniparserserver/omniparserserver.py`` in the OmniParser repo),
    which exposes ``POST /parse/`` taking ``{"base64_image": str}`` and returning
    ``{"parsed_content_list": [{"type", "bbox", "interactivity", "content"}, ...]}``
    with ratio-normalized xyxy boxes.

``mock``
    Deterministic, offline layout derived from the frame geometry. Used for
    wiring tests and ``--dry-run`` sessions without a GPU.
"""

from __future__ import annotations

import base64
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Iterable

import requests

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")
_MAX_LABEL_CHARS = 96
_MIN_BOX_SIDE = 0.002  # normalized; discards zero-area / speck detections
_DUPLICATE_IOU = 0.85
_ROW_BUCKET = 0.015  # normalized vertical tolerance when ordering elements


class VisionParserError(RuntimeError):
    """Raised when the vision backend is unreachable or returns garbage."""


@dataclass(frozen=True)
class _Candidate:
    label: str
    bbox: tuple[float, float, float, float]


# ---------------------------------------------------------------------------
# Normalization helpers (shared by all backends)
# ---------------------------------------------------------------------------
def _clean_label(raw: Any, fallback: str) -> str:
    text = _WHITESPACE_RE.sub(" ", str(raw or "")).strip()
    if not text:
        return fallback
    if len(text) > _MAX_LABEL_CHARS:
        text = text[: _MAX_LABEL_CHARS - 1].rstrip() + "…"
    return text


def _normalize_bbox(
    raw: Any, width: int, height: int
) -> tuple[float, float, float, float] | None:
    """Coerce a backend bbox into normalized ``(x_min, y_min, x_max, y_max)``.

    Accepts normalized ratios or raw pixel xyxy (auto-detected when any value
    exceeds 1.0). Returns ``None`` for malformed or degenerate boxes.
    """
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except (TypeError, ValueError):
        return None

    if max(x0, y0, x1, y1) > 1.0 + 1e-6:  # pixel space -> normalize
        x0, x1 = x0 / width, x1 / width
        y0, y1 = y0 / height, y1 / height

    x_min, x_max = sorted((x0, x1))
    y_min, y_max = sorted((y0, y1))
    x_min, y_min = max(0.0, x_min), max(0.0, y_min)
    x_max, y_max = min(1.0, x_max), min(1.0, y_max)

    if (x_max - x_min) < _MIN_BOX_SIDE or (y_max - y_min) < _MIN_BOX_SIDE:
        return None
    return (x_min, y_min, x_max, y_max)


def _iou(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter == 0.0:
        return 0.0
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return inter / (area_a + area_b - inter)


def _finalize(candidates: Iterable[_Candidate], max_elements: int) -> list[dict]:
    """Dedupe, sort in reading order, cap, and assign contiguous integer IDs."""
    ordered = sorted(
        candidates,
        key=lambda c: (
            round(((c.bbox[1] + c.bbox[3]) / 2.0) / _ROW_BUCKET),
            c.bbox[0],
        ),
    )

    kept: list[_Candidate] = []
    for cand in ordered:
        if any(
            _iou(cand.bbox, k.bbox) >= _DUPLICATE_IOU
            and cand.label.casefold() == k.label.casefold()
            for k in kept
        ):
            continue
        kept.append(cand)

    if len(kept) > max_elements:
        logger.warning(
            "Vision parser produced %d elements; truncating to %d.",
            len(kept),
            max_elements,
        )
        kept = kept[:max_elements]

    return [
        {
            "id": idx,
            "label": cand.label,
            "bbox": [round(v, 4) for v in cand.bbox],
        }
        for idx, cand in enumerate(kept)
    ]


# ---------------------------------------------------------------------------
# Backend interface
# ---------------------------------------------------------------------------
class VisionParser(ABC):
    """Abstract vision parser: PNG bytes in, normalized element JSON out."""

    def __init__(self, max_elements: int = 150) -> None:
        if max_elements < 1:
            raise ValueError("max_elements must be >= 1")
        self._max_elements = max_elements

    def parse(self, png_bytes: bytes, width: int, height: int) -> list[dict]:
        if not png_bytes:
            raise VisionParserError("Empty image buffer passed to vision parser.")
        if width <= 0 or height <= 0:
            raise VisionParserError(f"Invalid frame size {width}x{height}.")
        candidates = self._detect(png_bytes, width, height)
        elements = _finalize(candidates, self._max_elements)
        logger.info("Vision parser: %d UI elements.", len(elements))
        return elements

    @abstractmethod
    def _detect(self, png_bytes: bytes, width: int, height: int) -> list[_Candidate]:
        """Return raw candidates; normalization/ID assignment happens in parse()."""


class OmniParserHTTPBackend(VisionParser):
    """Client for a locally hosted OmniParser v2 FastAPI server."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        timeout_seconds: float = 60.0,
        max_elements: int = 150,
        include_non_interactive_text: bool = True,
    ) -> None:
        super().__init__(max_elements=max_elements)
        self._parse_url = base_url.rstrip("/") + "/parse/"
        self._probe_url = base_url.rstrip("/") + "/probe/"
        self._timeout = timeout_seconds
        self._include_text = include_non_interactive_text
        self._session = requests.Session()

    def probe(self) -> bool:
        try:
            resp = self._session.get(self._probe_url, timeout=5)
            return resp.ok
        except requests.RequestException:
            return False

    def _detect(self, png_bytes: bytes, width: int, height: int) -> list[_Candidate]:
        payload = {"base64_image": base64.b64encode(png_bytes).decode("ascii")}
        try:
            resp = self._session.post(self._parse_url, json=payload, timeout=self._timeout)
        except requests.RequestException as exc:
            raise VisionParserError(
                f"OmniParser unreachable at {self._parse_url}: {exc}"
            ) from exc

        if resp.status_code != 200:
            raise VisionParserError(
                f"OmniParser HTTP {resp.status_code}: {resp.text[:300]}"
            )

        try:
            body = resp.json()
        except ValueError as exc:
            raise VisionParserError("OmniParser returned non-JSON body.") from exc

        items = body.get("parsed_content_list")
        if not isinstance(items, list):
            raise VisionParserError(
                "OmniParser response missing 'parsed_content_list' array."
            )
        if "latency" in body:
            logger.debug("OmniParser latency: %.2fs", float(body["latency"]))

        candidates: list[_Candidate] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type", "")).lower()
            interactive = bool(item.get("interactivity", kind == "icon"))
            if not interactive and not self._include_text and kind != "icon":
                continue
            bbox = _normalize_bbox(item.get("bbox"), width, height)
            if bbox is None:
                continue
            fallback = "unlabeled icon" if kind == "icon" else "unlabeled text"
            candidates.append(_Candidate(_clean_label(item.get("content"), fallback), bbox))
        return candidates


class MockVisionBackend(VisionParser):
    """Deterministic offline backend for wiring tests (no model required).

    Emits a stable desktop-like layout scaled to the real frame aspect ratio so
    the full capture → parse → select → click pipeline can be exercised.
    """

    _LAYOUT: tuple[tuple[str, tuple[float, float, float, float]], ...] = (
        ("Start menu button", (0.000, 0.955, 0.030, 1.000)),
        ("Taskbar search box", (0.035, 0.955, 0.180, 1.000)),
        ("Taskbar clock", (0.930, 0.955, 1.000, 1.000)),
        ("Active window title bar", (0.100, 0.050, 0.900, 0.085)),
        ("Window minimize button", (0.900, 0.050, 0.930, 0.085)),
        ("Window maximize button", (0.930, 0.050, 0.960, 0.085)),
        ("Window close button", (0.960, 0.050, 0.995, 0.085)),
        ("File menu", (0.100, 0.090, 0.130, 0.115)),
        ("Edit menu", (0.132, 0.090, 0.162, 0.115)),
        ("Main content area", (0.100, 0.120, 0.995, 0.940)),
    )

    def _detect(self, png_bytes: bytes, width: int, height: int) -> list[_Candidate]:
        out: list[_Candidate] = []
        for label, box in self._LAYOUT:
            norm = _normalize_bbox(list(box), width, height)
            if norm is not None:
                out.append(_Candidate(f"{label} (mock)", norm))
        return out


def build_vision_parser(
    backend: str,
    *,
    omniparser_url: str = "http://127.0.0.1:8000",
    timeout_seconds: float = 60.0,
    max_elements: int = 150,
) -> VisionParser:
    key = backend.strip().lower()
    if key == "omniparser":
        parser = OmniParserHTTPBackend(
            base_url=omniparser_url,
            timeout_seconds=timeout_seconds,
            max_elements=max_elements,
        )
        if not parser.probe():
            logger.warning(
                "OmniParser probe at %s failed; parse calls will error until it is up.",
                omniparser_url,
            )
        return parser
    if key == "mock":
        return MockVisionBackend(max_elements=max_elements)
    raise ValueError(f"Unknown VISION_BACKEND '{backend}'. Use 'omniparser' or 'mock'.")
