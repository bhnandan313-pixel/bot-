"""Entry point for the local Antigravity GUI agent.

Usage::

    python main.py --goal "Open Notepad and click the File menu"
    python main.py --goal "..." --backend mock --dry-run

Kill switch: slam the mouse into any screen corner (PyAutoGUI FAILSAFE),
or press Ctrl+C in the terminal.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

load_dotenv(PROJECT_ROOT / ".env")

from core.loop_manager import LoopConfig, LoopManager, LoopOutcome  # noqa: E402
from tools.os_executor import OSExecutor  # noqa: E402
from tools.screen_capture import ScreenCapturer  # noqa: E402
from tools.vision_parser import build_vision_parser  # noqa: E402

_EXIT_CODES = {
    LoopOutcome.COMPLETED: 0,
    LoopOutcome.ABORTED_BY_AGENT: 2,
    LoopOutcome.ABORTED_BY_USER: 130,
    LoopOutcome.MAX_STEPS: 3,
    LoopOutcome.PROTOCOL_FAILURE: 4,
    LoopOutcome.PERCEPTION_FAILURE: 5,
}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"Environment variable {name} must be an integer, got {raw!r}.")


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        raise SystemExit(f"Environment variable {name} must be a number, got {raw!r}.")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Local visual GUI agent (Antigravity SDK + OmniParser + PyAutoGUI).")
    p.add_argument("--goal", required=True, help="Natural-language objective for the agent.")
    p.add_argument("--max-steps", type=int, default=_env_int("MAX_STEPS", 40))
    p.add_argument("--backend", default=os.getenv("VISION_BACKEND", "omniparser"), choices=["omniparser", "mock"])
    p.add_argument("--dry-run", action="store_true", default=_env_bool("DRY_RUN"))
    p.add_argument("--monitor", type=int, default=_env_int("MONITOR_INDEX", 1))
    p.add_argument("--start-delay", type=float, default=_env_float("START_DELAY_SECONDS", 3.0))
    p.add_argument("--debug-dir", default=os.getenv("DEBUG_DIR", "").strip() or None)
    p.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))
    return p.parse_args()


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )


def countdown(seconds: float) -> None:
    if seconds <= 0:
        return
    log = logging.getLogger("main")
    log.info("Starting in %.0fs — focus the target window. Corner-slam the mouse to abort.", seconds)
    end = time.monotonic() + seconds
    while (remaining := end - time.monotonic()) > 0:
        time.sleep(min(1.0, remaining))


def main() -> int:
    args = parse_args()
    configure_logging(args.log_level)
    log = logging.getLogger("main")

    api_key = os.getenv("GEMINI_API_KEY", "").strip() or None
    if api_key and api_key.startswith("your_"):
        api_key = None
    if api_key is None and not _env_bool("GOOGLE_GENAI_USE_VERTEXAI"):
        log.warning("GEMINI_API_KEY is not set; the Antigravity SDK will rely on ambient credentials.")

    capturer = ScreenCapturer(monitor_index=args.monitor)
    parser = build_vision_parser(
        args.backend,
        omniparser_url=os.getenv("OMNIPARSER_URL", "http://127.0.0.1:8000"),
        timeout_seconds=_env_float("OMNIPARSER_TIMEOUT_SECONDS", 60.0),
        max_elements=_env_int("VISION_MAX_ELEMENTS", 150),
    )
    executor = OSExecutor(dry_run=args.dry_run)

    config = LoopConfig(
        goal=args.goal,
        system_prompt_path=PROJECT_ROOT / "prompts" / "system_prompt.md",
        max_steps=args.max_steps,
        max_turns_per_session=_env_int("MAX_TURNS_PER_SESSION", 12),
        max_invalid_replies=_env_int("MAX_INVALID_REPLIES", 3),
        agent_timeout_seconds=_env_float("AGENT_TIMEOUT_SECONDS", 90.0),
        api_key=api_key,
        debug_dir=Path(args.debug_dir).resolve() if args.debug_dir else None,
    )

    log.info(
        "Goal=%r backend=%s dry_run=%s max_steps=%d",
        config.goal,
        args.backend,
        args.dry_run,
        config.max_steps,
    )

    manager = LoopManager(config, capturer, parser, executor)

    try:
        countdown(args.start_delay)
        outcome = asyncio.run(manager.run())
    except KeyboardInterrupt:
        outcome = LoopOutcome.ABORTED_BY_USER

    log.info("Finished: %s", outcome.value)
    return _EXIT_CODES[outcome]


if __name__ == "__main__":
    sys.exit(main())
