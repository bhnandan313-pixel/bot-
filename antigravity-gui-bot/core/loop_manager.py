"""Stateful perception → decision → action loop.

Sequence (strict, per iteration)::

    capture screen
      -> pass PNG buffer to vision parser
      -> inject parsed UI JSON into the Antigravity agent conversation
      -> agent replies with ONE integer element ID
      -> execute click via PyAutoGUI
      -> time.sleep(1.0) for OS animations to settle
      -> repeat

Blocking work (mss, HTTP to OmniParser, PyAutoGUI, time.sleep) is pushed to
worker threads with ``asyncio.to_thread`` so the Antigravity SDK's async
transport is never starved while we wait on the OS.
"""

from __future__ import annotations

import asyncio
import enum
import json
import logging
import re
import time
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from google.antigravity import Agent, LocalAgentConfig

from tools.os_executor import ClickResult, ExecutionError, OSExecutor
from tools.screen_capture import ScreenCaptureError, ScreenCapturer, ScreenFrame, visual_change_ratio
from tools.vision_parser import VisionParser, VisionParserError

logger = logging.getLogger(__name__)

SETTLE_SECONDS = 1.0
DONE_ID = -1
ABORT_ID = -2

_STRICT_INT_RE = re.compile(r"^-?[0-9]+$")
_SCREEN_CHANGE_THRESHOLD = 0.004  # >0.4% of thumbnail pixels changed
_LOOP_TRAP_REPEATS = 3
_MAX_CONSECUTIVE_EMPTY_PARSES = 5
_MAX_CONSECUTIVE_PROTOCOL_FAILURES = 2
_HISTORY_WINDOW = 10


class LoopOutcome(enum.Enum):
    COMPLETED = "completed"            # agent replied -1
    ABORTED_BY_AGENT = "aborted_by_agent"  # agent replied -2
    ABORTED_BY_USER = "aborted_by_user"    # PyAutoGUI FAILSAFE / Ctrl+C
    MAX_STEPS = "max_steps"
    PROTOCOL_FAILURE = "protocol_failure"  # agent kept violating the contract
    PERCEPTION_FAILURE = "perception_failure"


class AgentProtocolError(RuntimeError):
    """The agent repeatedly failed to return a single valid integer ID."""


@dataclass
class LoopConfig:
    goal: str
    system_prompt_path: Path
    max_steps: int = 40
    max_turns_per_session: int = 12
    max_invalid_replies: int = 3
    agent_timeout_seconds: float = 90.0
    api_key: Optional[str] = None
    debug_dir: Optional[Path] = None


@dataclass
class StepRecord:
    step: int
    element_id: int
    label: str
    logical_xy: tuple[int, int]
    screen_changed: Optional[bool] = None  # filled in on the NEXT capture

    def to_history_line(self) -> str:
        changed = "unknown" if self.screen_changed is None else str(self.screen_changed).lower()
        return (
            f"step {self.step}: clicked id={self.element_id} "
            f"label={json.dumps(self.label, ensure_ascii=False)} screen_changed: {changed}"
        )


# ---------------------------------------------------------------------------
# Antigravity conversation session wrapper
# ---------------------------------------------------------------------------
class _AgentSession:
    """Owns one ``google.antigravity.Agent`` conversation and its lifecycle."""

    def __init__(self, config: LocalAgentConfig, timeout_seconds: float) -> None:
        self._config = config
        self._timeout = timeout_seconds
        self._stack = AsyncExitStack()
        self._agent: Optional[Agent] = None
        self.turns = 0

    async def open(self) -> None:
        self._agent = await self._stack.enter_async_context(Agent(self._config))
        self.turns = 0
        logger.info("Antigravity session opened.")

    async def ask(self, message: str) -> str:
        if self._agent is None:
            raise RuntimeError("Session not opened.")
        response = await asyncio.wait_for(self._agent.chat(message), timeout=self._timeout)
        text = await asyncio.wait_for(response.text(), timeout=self._timeout)
        self.turns += 1
        return text if isinstance(text, str) else str(text)

    async def close(self) -> None:
        try:
            await self._stack.aclose()
        finally:
            self._agent = None
            logger.info("Antigravity session closed after %d turn(s).", self.turns)


# ---------------------------------------------------------------------------
# Loop manager
# ---------------------------------------------------------------------------
@dataclass
class _LoopState:
    step: int = 0
    history: list[StepRecord] = field(default_factory=list)
    prev_frame: Optional[ScreenFrame] = None
    empty_parses: int = 0
    protocol_failures: int = 0


class LoopManager:
    def __init__(
        self,
        config: LoopConfig,
        capturer: ScreenCapturer,
        parser: VisionParser,
        executor: OSExecutor,
    ) -> None:
        self._cfg = config
        self._capturer = capturer
        self._parser = parser
        self._executor = executor
        self._system_prompt = self._load_system_prompt(config.system_prompt_path)
        self._session: Optional[_AgentSession] = None

    # ------------------------------------------------------------- lifecycle
    @staticmethod
    def _load_system_prompt(path: Path) -> str:
        if not path.is_file():
            raise FileNotFoundError(f"System prompt not found: {path}")
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError(f"System prompt is empty: {path}")
        return text

    def _agent_config(self) -> LocalAgentConfig:
        kwargs: dict = {"system_instructions": self._system_prompt}
        if self._cfg.api_key:
            kwargs["api_key"] = self._cfg.api_key
        # No CapabilitiesConfig is passed: the agent stays in the SDK's default
        # read-only mode. It must select IDs, never act on the machine itself.
        return LocalAgentConfig(**kwargs)

    async def _rotate_session(self) -> None:
        """Start a fresh conversation to bound context growth.

        Each turn injects a full UI JSON dump; without rotation the context
        grows unbounded. Continuity is preserved because every state message
        carries the GOAL and a rolling HISTORY window.
        """
        if self._session is not None:
            await self._session.close()
        self._session = _AgentSession(self._agent_config(), self._cfg.agent_timeout_seconds)
        await self._session.open()

    # ------------------------------------------------------------ main loop
    async def run(self) -> LoopOutcome:
        state = _LoopState()
        try:
            await self._rotate_session()

            while True:
                if state.step >= self._cfg.max_steps:
                    logger.warning("Reached max_steps=%d.", self._cfg.max_steps)
                    return LoopOutcome.MAX_STEPS

                assert self._session is not None
                if self._session.turns >= self._cfg.max_turns_per_session:
                    logger.info("Rotating Antigravity session (turn budget reached).")
                    await self._rotate_session()

                state.step += 1
                logger.info("---- step %d/%d ----", state.step, self._cfg.max_steps)

                # 1) Capture screen ---------------------------------------
                try:
                    frame = await asyncio.to_thread(self._capturer.capture)
                except ScreenCaptureError as exc:
                    logger.error("Capture failed: %s", exc)
                    return LoopOutcome.PERCEPTION_FAILURE

                self._annotate_previous_step(state, frame)

                # 2) Vision parse -----------------------------------------
                try:
                    elements = await asyncio.to_thread(
                        self._parser.parse, frame.png_bytes, frame.width, frame.height
                    )
                except VisionParserError as exc:
                    logger.error("Vision parser failed: %s", exc)
                    elements = []

                self._dump_debug(state.step, frame, elements)

                if not elements:
                    state.empty_parses += 1
                    if state.empty_parses >= _MAX_CONSECUTIVE_EMPTY_PARSES:
                        logger.error("No UI elements for %d consecutive frames.", state.empty_parses)
                        return LoopOutcome.PERCEPTION_FAILURE
                    state.step -= 1  # an empty perception doesn't consume a step
                    await asyncio.to_thread(time.sleep, SETTLE_SECONDS)
                    continue
                state.empty_parses = 0

                # 3) Inject UI JSON into agent context; 4) get element ID ---
                by_id = {int(e["id"]): e for e in elements}
                message = self._build_state_message(state, elements)
                try:
                    chosen = await self._request_element_id(message, by_id)
                    state.protocol_failures = 0
                except Exception as exc:  # protocol, timeout, or SDK transport (e.g. 503)
                    state.protocol_failures += 1
                    logger.error(
                        "Agent failure (%d): %s: %s",
                        state.protocol_failures,
                        type(exc).__name__,
                        str(exc)[:300],
                    )
                    if state.protocol_failures >= _MAX_CONSECUTIVE_PROTOCOL_FAILURES:
                        return LoopOutcome.PROTOCOL_FAILURE
                    await asyncio.sleep(5.0)  # back off before reconnecting
                    await self._rotate_session()
                    state.step -= 1
                    continue

                if chosen == DONE_ID:
                    logger.info("Agent reports GOAL achieved.")
                    return LoopOutcome.COMPLETED
                if chosen == ABORT_ID:
                    logger.warning("Agent reports GOAL unreachable; aborting.")
                    return LoopOutcome.ABORTED_BY_AGENT

                # 5) Execute click; 6) sleep 1.0s for OS animations ---------
                element = by_id[chosen]
                try:
                    result = await asyncio.to_thread(
                        self._click_and_settle, element, frame.width, frame.height
                    )
                except ExecutionError as exc:
                    logger.error("Execution rejected for id=%d: %s", chosen, exc)
                    state.prev_frame = frame
                    continue

                state.history.append(
                    StepRecord(
                        step=state.step,
                        element_id=result.element_id,
                        label=result.label,
                        logical_xy=(result.logical_x, result.logical_y),
                    )
                )
                state.prev_frame = frame
                # 7) Repeat.

        except Exception as exc:
            # pyautogui.FailSafeException is the human kill switch.
            if type(exc).__name__ == "FailSafeException":
                logger.warning("PyAutoGUI FAILSAFE triggered by user; stopping.")
                return LoopOutcome.ABORTED_BY_USER
            raise
        except (KeyboardInterrupt, asyncio.CancelledError):
            logger.warning("Interrupted by user.")
            return LoopOutcome.ABORTED_BY_USER
        finally:
            if self._session is not None:
                await self._session.close()
                self._session = None

    # ------------------------------------------------------------ actions
    def _click_and_settle(self, element: dict, width: int, height: int) -> ClickResult:
        """Runs in a worker thread: physical click, then wait for animations."""
        result = self._executor.click_element(element, width, height)
        time.sleep(SETTLE_SECONDS)
        return result

    # ------------------------------------------------------------ agent I/O
    async def _request_element_id(self, message: str, by_id: dict[int, dict]) -> int:
        assert self._session is not None
        valid_ids = sorted(by_id)
        prompt = message

        for attempt in range(1, self._cfg.max_invalid_replies + 1):
            reply = await self._session.ask(prompt)
            candidate = reply.strip()
            logger.debug("Agent raw reply (attempt %d): %r", attempt, reply)

            if _STRICT_INT_RE.fullmatch(candidate):
                value = int(candidate)
                if value in (DONE_ID, ABORT_ID) or value in by_id:
                    if value >= 0:
                        logger.info("Agent selected id=%d '%s'", value, by_id[value]["label"])
                    return value
                violation = f"id {value} does not exist in the current UI_STATE"
            else:
                violation = f"reply was not a bare integer: {candidate[:80]!r}"

            logger.warning("Protocol violation (attempt %d): %s", attempt, violation)
            prompt = (
                "PROTOCOL VIOLATION: "
                f"{violation}. No action was taken.\n"
                f"Valid replies: one of {valid_ids}, or -1 (goal done), or -2 (abort).\n"
                "Reply with exactly one integer and nothing else."
            )

        raise AgentProtocolError(
            f"No valid integer ID after {self._cfg.max_invalid_replies} attempt(s)."
        )

    def _build_state_message(self, state: _LoopState, elements: list[dict]) -> str:
        recent = state.history[-_HISTORY_WINDOW:]
        history_block = "\n".join(r.to_history_line() for r in recent) or "(no actions yet)"

        warnings: list[str] = []
        if len(recent) >= _LOOP_TRAP_REPEATS:
            tail = recent[-_LOOP_TRAP_REPEATS:]
            same_label = len({r.label.casefold() for r in tail}) == 1
            no_change = all(r.screen_changed is False for r in tail)
            if same_label and no_change:
                warnings.append(
                    f"LOOP TRAP: '{tail[-1].label}' clicked {_LOOP_TRAP_REPEATS}x with no "
                    "screen change. Choose a different element or reply -2."
                )
        if recent and recent[-1].screen_changed is False:
            warnings.append("Last click produced no visible change.")
        warnings_block = "\n".join(f"- {w}" for w in warnings) or "(none)"

        ui_json = json.dumps(elements, ensure_ascii=False, separators=(",", ":"))

        return (
            f"STEP: {state.step}/{self._cfg.max_steps}\n"
            f"GOAL: {self._cfg.goal}\n"
            f"HISTORY:\n{history_block}\n"
            f"WARNINGS:\n{warnings_block}\n"
            f"UI_STATE:\n{ui_json}\n"
            "Reply with exactly one integer."
        )

    # ------------------------------------------------------------ feedback
    @staticmethod
    def _annotate_previous_step(state: _LoopState, frame: ScreenFrame) -> None:
        if state.prev_frame is None or not state.history:
            return
        last = state.history[-1]
        if last.screen_changed is not None:
            return
        ratio = visual_change_ratio(state.prev_frame, frame)
        last.screen_changed = ratio >= _SCREEN_CHANGE_THRESHOLD
        logger.info("Screen change after step %d: %.2f%%", last.step, ratio * 100)

    def _dump_debug(self, step: int, frame: ScreenFrame, elements: list[dict]) -> None:
        if self._cfg.debug_dir is None:
            return
        try:
            base = self._cfg.debug_dir / f"step_{step:03d}"
            frame.save(base.with_suffix(".png"))
            base.with_suffix(".json").write_text(
                json.dumps(elements, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            logger.warning("Debug dump failed: %s", exc)
