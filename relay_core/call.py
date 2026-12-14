"""One live call: the handler contract and the per-call connection object.

The core never calls a model. A handler (one instance per call) receives events and talks back
through `RelayCall`. Turns are serialised per call so conversation history stays consistent.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable

from . import protocol

log = logging.getLogger("relay_core.call")

Sender = Callable[[dict[str, Any]], Awaitable[None]]

# Rough speaking rate used to start the silence timer once TTS should have finished.
_CHARS_PER_SECOND = 14.0


@runtime_checkable
class Handler(Protocol):
    async def on_setup(self, setup: dict[str, Any]) -> None: ...
    async def on_prompt(self, text: str) -> None: ...
    async def on_interrupt(self, heard: str, duration_ms: int) -> None: ...
    async def on_dtmf(self, digit: str) -> None: ...
    async def on_silence(self) -> None: ...
    async def on_error(self, description: str) -> None: ...
    async def on_close(self) -> None: ...


class BaseHandler:
    """No-op defaults so a handler only implements what it needs."""

    def __init__(self, call: RelayCall) -> None:
        self.call = call

    async def on_setup(self, setup: dict[str, Any]) -> None:
        return None

    async def on_prompt(self, text: str) -> None:
        return None

    async def on_interrupt(self, heard: str, duration_ms: int) -> None:
        return None

    async def on_dtmf(self, digit: str) -> None:
        return None

    async def on_silence(self) -> None:
        return None

    async def on_error(self, description: str) -> None:
        log.warning("relay error: %s", description)

    async def on_close(self) -> None:
        return None


HandlerFactory = Callable[["RelayCall"], Handler]


class RelayCall:
    def __init__(
        self,
        call_sid: str,
        sender: Sender,
        *,
        silence_timeout_s: float | None = 8.0,
        fallback_line: str = "Sorry, I had a problem there. Could you say that again?",
    ) -> None:
        self.call_sid = call_sid
        self.setup: protocol.Setup | None = None
        self.handler: Handler | None = None
        self.interrupted = asyncio.Event()
        self.ended = False
        self._sender: Sender | None = sender
        self._silence_timeout_s = silence_timeout_s
        self._fallback_line = fallback_line
        self._turn_lock = asyncio.Lock()
        self._silence_task: asyncio.Task[None] | None = None
        self._spoken_chars = 0
        self._tasks: set[asyncio.Task[None]] = set()

    # ---- handler -> Twilio ---------------------------------------------------------------

    async def send_text(
        self,
        token: str,
        *,
        last: bool,
        interruptible: bool = True,
        preemptible: bool = False,
        lang: str | None = None,
    ) -> None:
        """Speak a token. Tokens sent after the caller interrupted this turn are dropped."""
        if self.interrupted.is_set():
            return
        self._cancel_silence()
        self._spoken_chars += len(token)
        await self._send(
            protocol.text(
                token, last=last, interruptible=interruptible, preemptible=preemptible, lang=lang
            )
        )
        if last:
            delay = self._spoken_chars / _CHARS_PER_SECOND
            self._spoken_chars = 0
            self._start_silence(delay)

    async def say(self, sentence: str, **kwargs: Any) -> None:
        await self.send_text(sentence, last=True, **kwargs)

    async def set_voice(self, tts_language: str, tts_provider: str, voice: str) -> None:
        await self._send(
            protocol.set_voice(tts_language=tts_language, tts_provider=tts_provider, voice=voice)
        )

    async def language(self, **kwargs: Any) -> None:
        await self._send(protocol.language(**kwargs))

    async def config(self, **kwargs: Any) -> None:
        await self._send(protocol.config(**kwargs))

    async def play(self, source: str, **kwargs: Any) -> None:
        await self._send(protocol.play(source, **kwargs))

    async def send_digits(self, digits: str) -> None:
        await self._send(protocol.send_digits(digits))

    async def end(self, handoff: dict[str, Any] | None = None) -> None:
        """Hand call control back to Twilio; the <Connect action> URL receives `handoff`."""
        self._cancel_silence()
        self.ended = True
        await self._send(protocol.end(handoff))

    # ---- Twilio -> handler ---------------------------------------------------------------

    def attach(self, sender: Sender) -> None:
        """Use a new WebSocket after an application reconnect."""
        self._sender = sender

    def detach(self) -> None:
        self._sender = None

    async def dispatch(self, msg: Any) -> None:
        handler = self.handler
        if handler is None:
            return
        if isinstance(msg, protocol.Prompt):
            if not msg.last:
                return
            self._cancel_silence()
            self._spawn(self._turn(handler.on_prompt, msg.voice_prompt))
        elif isinstance(msg, protocol.Interrupt):
            self.interrupted.set()
            self._cancel_silence()
            self._spoken_chars = 0
            await self._guard(
                handler.on_interrupt, msg.utterance_until_interrupt, msg.duration_until_interrupt_ms
            )
        elif isinstance(msg, protocol.Dtmf):
            self._cancel_silence()
            self._spawn(self._turn(handler.on_dtmf, msg.digit))
        elif isinstance(msg, protocol.Error):
            await self._guard(handler.on_error, msg.description)
        else:
            log.debug("ignored message type %s", msg.type)

    async def close(self) -> None:
        self._cancel_silence()
        for task in list(self._tasks):
            task.cancel()
        if self.handler is not None:
            await self._guard(self.handler.on_close)

    async def wait_idle(self) -> None:
        """Wait for queued turns to finish (used by tests and graceful shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ---- internals -----------------------------------------------------------------------

    async def _send(self, message: dict[str, Any]) -> None:
        if self._sender is None:
            log.info("dropped outbound %s: socket detached", message.get("type"))
            return
        try:
            await self._sender(message)
        except Exception:  # noqa: BLE001 - a dead socket must not kill the handler
            log.warning("send failed for %s", message.get("type"), exc_info=True)

    def schedule_turn(self, fn: Callable[..., Awaitable[None]], *args: Any) -> None:
        """Run a handler coroutine as its own turn, queued behind any turn in progress.

        For events that arrive outside the WebSocket (a photo upload, a timer) and need the
        agent to speak. Same guarantees as on_prompt: one turn at a time, fallback line on error.
        """
        if not self.ended:
            self._spawn(self._turn(fn, *args))

    def _spawn(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _turn(self, fn: Callable[..., Awaitable[None]], *args: Any) -> None:
        async with self._turn_lock:
            self.interrupted.clear()
            self._spoken_chars = 0
            await self._guard(fn, *args, speak_fallback=True)

    async def _guard(
        self, fn: Callable[..., Awaitable[None]], *args: Any, speak_fallback: bool = False
    ) -> None:
        try:
            await fn(*args)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("handler %s failed", getattr(fn, "__name__", fn))
            if speak_fallback and not self.ended:
                self.interrupted.clear()
                await self.send_text(self._fallback_line, last=True)

    def _start_silence(self, speech_seconds: float) -> None:
        if self._silence_timeout_s is None or self.ended:
            return
        self._cancel_silence()
        wait = speech_seconds + self._silence_timeout_s
        self._silence_task = asyncio.ensure_future(self._silence_after(wait))

    async def _silence_after(self, wait: float) -> None:
        await asyncio.sleep(wait)
        self._silence_task = None
        if self.handler is not None and not self.ended:
            await self._turn(self.handler.on_silence)

    def _cancel_silence(self) -> None:
        task, self._silence_task = self._silence_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
