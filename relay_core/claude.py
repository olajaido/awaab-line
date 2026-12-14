"""Optional helper: an append-only Claude conversation for a voice call.

Handlers may ignore this and call their own model. Rules it enforces:
- History is append-only. Past assistant turns (with their thinking blocks) are never edited.
- An interrupted reply is kept as a new text-only assistant turn of what was generated before the
  caller cut in; what the caller actually heard goes in a mid-conversation system note.
- Model and effort are per call; nothing here assumes a particular model.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("relay_core.claude")

FALLBACK_BETA = "server-side-fallback-2026-07-01"
DEFAULT_MODEL = "claude-opus-5-5"

ToolRunner = Callable[[str, dict[str, Any]], Awaitable[Any]]
TextSink = Callable[[str], Awaitable[None]]


@dataclass
class TurnResult:
    text: str
    stop_reason: str | None
    interrupted: bool
    tool_calls: list[str] = field(default_factory=list)
    first_token_ms: float | None = None
    total_ms: float = 0.0


class ClaudeConversation:
    def __init__(
        self,
        client: Any,
        *,
        system: str,
        model: str = DEFAULT_MODEL,
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int = 4096,
        server_fallbacks: bool = True,
        max_tool_rounds: int = 4,
    ) -> None:
        self.client = client
        self.system = system
        self.model = model
        self.tools = tools or []
        self.max_tokens = max_tokens
        self.server_fallbacks = server_fallbacks
        self.max_tool_rounds = max_tool_rounds
        self.messages: list[dict[str, Any]] = []
        self._pending_notes: list[str] = []

    # ---- history ---------------------------------------------------------------------------

    def add_user(self, text: str) -> None:
        self._append_user_content([{"type": "text", "text": text}])

    def append_system_note(self, text: str) -> None:
        """Operator note as a mid-conversation system message.

        The API requires it to follow a user message and be last or followed by an assistant
        turn, so it is placed now if the history ends with a user turn, else on the next one.
        """
        if self._tail_is_open_user():
            self.messages.append({"role": "system", "content": text})
        else:
            self._pending_notes.append(text)

    def note_interruption(self, heard: str) -> None:
        heard = heard.strip()
        note = (
            f'The caller interrupted you. They only heard: "{heard}"'
            if heard
            else "The caller interrupted you before hearing any of your last reply."
        )
        self.append_system_note(note + " Respond to what they said next.")

    def _tail_is_open_user(self) -> bool:
        for msg in reversed(self.messages):
            if msg["role"] == "system":
                continue
            return msg["role"] == "user"
        return False

    def _append_user_content(self, blocks: list[dict[str, Any]]) -> None:
        # A user turn that never got a completed reply may be extended (no thinking is bound to
        # it yet); otherwise start a new user turn.
        if self._tail_is_open_user():
            idx = max(i for i, m in enumerate(self.messages) if m["role"] == "user")
            content = self.messages[idx]["content"]
            if isinstance(content, str):
                content = [{"type": "text", "text": content}]
            self.messages[idx]["content"] = [*content, *blocks]
        else:
            self.messages.append({"role": "user", "content": blocks})
        for note in self._pending_notes:
            self.messages.append({"role": "system", "content": note})
        self._pending_notes.clear()

    # ---- one spoken turn -------------------------------------------------------------------

    async def stream_turn(
        self,
        *,
        effort: str,
        on_text: TextSink,
        tool_runner: ToolRunner | None = None,
        interrupted: asyncio.Event | None = None,
        model: str | None = None,
        stop_after_tools: Callable[[], bool] | None = None,
    ) -> TurnResult:
        """Stream one spoken turn, running tool rounds until the model stops.

        `stop_after_tools` is checked after each tool round; when it returns True the turn ends
        without another model call (for example after an end_call tool, so nothing is said after
        the goodbye).
        """
        start = time.perf_counter()
        first: float | None = None
        spoken: list[str] = []
        tool_names: list[str] = []
        stop_reason: str | None = None

        for _ in range(self.max_tool_rounds + 1):
            partial: list[str] = []
            cut = False
            async with self.client.beta.messages.stream(**self._request(effort, model)) as stream:
                async for chunk in stream.text_stream:
                    if interrupted is not None and interrupted.is_set():
                        cut = True
                        break
                    if first is None:
                        first = (time.perf_counter() - start) * 1000
                    if not partial and _needs_space(spoken, chunk):
                        # A new tool round continues the same utterance: keep a word gap.
                        chunk = " " + chunk
                    partial.append(chunk)
                    await on_text(chunk)
                final = None if cut else await stream.get_final_message()

            spoken.extend(partial)
            if final is None:
                text = "".join(partial).strip()
                if text:
                    self.messages.append(
                        {"role": "assistant", "content": [{"type": "text", "text": text}]}
                    )
                return TurnResult(
                    "".join(spoken),
                    "interrupted",
                    True,
                    tool_names,
                    first,
                    (time.perf_counter() - start) * 1000,
                )

            stop_reason = final.stop_reason
            self.messages.append(
                {
                    "role": "assistant",
                    "content": [
                        b.model_dump(mode="json", exclude_none=True) for b in final.content
                    ],
                }
            )
            tool_uses = [b for b in final.content if b.type == "tool_use"]
            if stop_reason != "tool_use" or not tool_uses:
                break
            results = await self._run_tools(tool_uses, tool_runner)
            tool_names.extend(b.name for b in tool_uses)
            self._append_user_content(results)
            if stop_after_tools is not None and stop_after_tools():
                break
            if interrupted is not None and interrupted.is_set():
                return TurnResult(
                    "".join(spoken),
                    "interrupted",
                    True,
                    tool_names,
                    first,
                    (time.perf_counter() - start) * 1000,
                )
        else:
            log.warning("tool round limit reached")

        return TurnResult(
            "".join(spoken),
            stop_reason,
            False,
            tool_names,
            first,
            (time.perf_counter() - start) * 1000,
        )

    def _request(self, effort: str, model: str | None) -> dict[str, Any]:
        req: dict[str, Any] = {
            "model": model or self.model,
            "max_tokens": self.max_tokens,
            "system": [
                {"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}
            ],
            "messages": self.messages,
            "output_config": {"effort": effort},
        }
        if self.tools:
            req["tools"] = self.tools
        if self.server_fallbacks:
            req["betas"] = [FALLBACK_BETA]
            req["fallbacks"] = "default"
        return req

    async def _run_tools(
        self, tool_uses: list[Any], runner: ToolRunner | None
    ) -> list[dict[str, Any]]:
        async def one(block: Any) -> dict[str, Any]:
            if runner is None:
                return _tool_error(block.id, "No tools are available.")
            try:
                out = await runner(block.name, dict(block.input or {}))
            except Exception as exc:  # noqa: BLE001 - errors go back to the model as text
                log.warning("tool %s failed: %s", block.name, exc)
                return _tool_error(
                    block.id,
                    f"The {block.name} tool failed. Tell the caller "
                    "there was a problem and offer to pass them to a person.",
                )
            content = out if isinstance(out, str) else json.dumps(out, default=str)
            return {"type": "tool_result", "tool_use_id": block.id, "content": content}

        return list(await asyncio.gather(*(one(b) for b in tool_uses)))


def _tool_error(tool_use_id: str, message: str) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": message, "is_error": True}


def _needs_space(spoken: list[str], chunk: str) -> bool:
    """True when text from an earlier round would run straight into this chunk."""
    if not spoken or not chunk or chunk[0].isspace():
        return False
    prev = "".join(spoken)
    return bool(prev) and not prev[-1].isspace()
