"""Offline stand-ins for the Anthropic client (no network, no key)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any


class Block(SimpleNamespace):
    def model_dump(self, **_: Any) -> dict[str, Any]:
        return {k: v for k, v in vars(self).items() if v is not None}


def text(t: str) -> Block:
    return Block(type="text", text=t)


def tool(name: str, inp: dict[str, Any], id_: str) -> Block:
    return Block(type="tool_use", id=id_, name=name, input=inp)


class FakeStream:
    def __init__(self, blocks: list[Block], stop: str) -> None:
        self.blocks, self.stop = blocks, stop

    async def __aenter__(self) -> FakeStream:
        return self

    async def __aexit__(self, *exc: Any) -> bool:
        return False

    @property
    async def text_stream(self) -> Any:
        for b in self.blocks:
            if b.type == "text":
                yield b.text

    async def get_final_message(self) -> SimpleNamespace:
        return SimpleNamespace(content=self.blocks, stop_reason=self.stop)


def round_(*blocks: Block) -> FakeStream:
    """One model round: tool_use if any block is a tool call, else end_turn."""
    stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return FakeStream(list(blocks), stop)


class FakeAgentClient:
    """Streams scripted rounds through client.beta.messages.stream, recording requests."""

    def __init__(self, rounds: list[FakeStream]) -> None:
        self.rounds = list(rounds)
        self.requests: list[dict[str, Any]] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **req: Any) -> FakeStream:
        self.requests.append(req)
        return self.rounds.pop(0)


class FakeTenantClient:
    """Replies with scripted tenant lines through client.messages.create."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = list(lines)
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(content=[text(self.lines.pop(0))])
