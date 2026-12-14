# relay_core

A small, model-agnostic server core for [Twilio Conversation Relay](https://www.twilio.com/docs/voice/conversationrelay).
It owns the transport (TwiML, WebSocket, signatures, reconnects, silence) so an app only writes a handler.
It never calls a model. `claude.py` is an optional helper for an append-only Claude conversation.

Owned by `awaab-line`. Other projects vendor it at a tag (see `VERSION`); change it here and re-sync.

## Use

```python
from relay_core import BaseHandler, RelaySettings, create_app


class Agent(BaseHandler):  # one instance per call
    async def on_setup(self, setup: dict): ...
    async def on_prompt(self, text: str):  # caller finished speaking (last=true only)
        await self.call.send_text("Thanks. ", last=False)
        await self.call.send_text("Logging that now.", last=True)

    async def on_interrupt(self, heard: str, duration_ms: int): ...
    async def on_dtmf(self, digit: str): ...
    async def on_silence(self): ...  # caller silent after the agent finished speaking
    async def on_error(self, description: str): ...
    async def on_close(self): ...


app = create_app(
    Agent, RelaySettings(relay_options={"voice": "en-GB-...", "welcome_greeting": "..."})
)
```

Handler to Twilio (`self.call`): `send_text(token, *, last, interruptible=True, preemptible=False)`,
`say(sentence)`, `set_voice(tts_language, tts_provider, voice)`, `language(...)`, `config(...)`,
`play(url)`, `send_digits(digits)`, `end(handoff: dict)`. `call.interrupted` is an `asyncio.Event`
set when the caller barges in; text sent after that in the same turn is dropped.

## Behaviour

| Concern | What the core does |
| --- | --- |
| Signatures | `X-Twilio-Signature` checked on `/twiml`, `/handoff` and the WebSocket handshake, against `PUBLIC_BASE_URL` (the URL Twilio called, not the one behind CloudFront). 403 or close 1008 on failure. |
| Origin | If `ORIGIN_VERIFY_SECRET` is set, every route except `/healthz` needs the `X-Origin-Verify` header CloudFront adds. |
| Turns | `on_prompt` and `on_dtmf` run one at a time per call, in order. |
| Interrupts | `on_interrupt` runs immediately; the rest of the current turn's speech is dropped. |
| Reconnect | `applicationReconnect="true"` by default. A `setup` with `connectionType=reconnect` re-attaches the same handler by `callSid`. A dropped socket closes the call after `reconnect_grace_s` (15 s) unless it reconnects. |
| Silence | After a `last=True` token the core waits for the estimated speech time plus `silence_timeout_s` (8 s), then calls `on_silence`. |
| Errors | A handler exception is logged and the caller hears `fallback_line`; the call carries on. 10 unparseable messages in a row close the socket. |
| Handoff | `end(handoff)` sends JSON `handoffData`; Twilio posts it to `/handoff`, whose handler returns the next TwiML (for example `<Dial>`). |

## Settings (environment)

`PUBLIC_BASE_URL` (for example `https://d123.cloudfront.net`), `TWILIO_AUTH_TOKEN` (from SSM),
`ORIGIN_VERIFY_SECRET` (from SSM, set by the Terraform module), `VALIDATE_TWILIO_SIGNATURES`
(default true; never false outside local tests).

## Limits

Call state lives in the task's memory, so a reconnect must reach the same task. With one task this
always holds. With more than one, move call state to a shared store before scaling out.

## Changes

### v0.1.4 (14 Dec 2026)

- `stream_turn(..., stop_after_tools=fn)`: checked after each tool round; when it returns True
  the turn ends without another model call (use it after an end-call tool so nothing is spoken
  after the goodbye).
- Text from a later tool round now starts with a space when the earlier round ended mid-line,
  so spoken text and transcripts no longer read "now.Thanks".

### v0.1.3 (14 Dec 2026)

- **Fix (Terraform module):** v0.1.1 reworded the ALB security group's `description`, which
  forces the SG to be replaced. On a deployed stack that fails (fixed name, live ALB attached).
  The original wording is restored, so upgrading from v0.1.0 plans no SG replacement. Skip
  v0.1.1 and v0.1.2 for an existing stack; go straight to v0.1.3.

### v0.1.2

- `RelayCall.schedule_turn(fn, *args)`: queue a turn for an event that arrives outside the
  WebSocket (an upload, a timer), serialised with prompts like any other turn.

### v0.1.1 (14 Dec 2026): fixes from Pretexter's first deploy

- **ALB ingress (Terraform module):** the rule `alb_from_vpc` (VPC CIDR) is replaced by
  `alb_from_cloudfront`, which uses the managed prefix list
  `com.amazonaws.global.cloudfront.origin-facing`. CloudFront VPC origins connect from that range,
  so the old rule gave 504s at the edge. `vpc_cidr` is now optional and unused.
  *Upgrading a stack that added its own prefix-list rule in the root:* move it into the module
  instead of deleting it, or the apply hits a duplicate-rule error:
  `moved { from = aws_vpc_security_group_ingress_rule.alb_from_cloudfront  to = module.service.aws_vpc_security_group_ingress_rule.alb_from_cloudfront }`
  (the module's copy must use the same prefix list, port 80, TCP).
- **Task policy (Terraform module):** new `attach_task_policy` bool drives the count, so a
  `task_role_policy_json` that references ARNs created in the same apply plans cleanly. Callers
  that pass a policy must now also set `attach_task_policy = true`; a precondition catches the
  opposite mistake.
- **Packaging:** consumers must ship `relay_core/VERSION` (and `VENDORED_FROM`) as package data,
  because `relay_core` reads it at import.
