"""Offline-from-Twilio text harness: Claude plays scripted tenants against the real agent prompt,
tools and synthetic data, and code checks each call.

    ant auth login   # or set ANTHROPIC_API_KEY
    python -m awaab.simulate                      # every scenario once
    python -m awaab.simulate -s amina_baby_mould -n 3 --now 2026-12-18T14:00:00+00:00

Writes runs/sim-<time>.json with transcripts, tool traces and checks. Spends API credit:
roughly 10 agent turns and 10 tenant turns per scenario.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from awaab import deadlines as dl
from awaab.agent import LIVE_EFFORT, MAX_TOOL_ROUNDS, MODEL, opening_line, system_prompt
from awaab.slots import Calendar
from awaab.sms import RecordingMessenger
from awaab.store import MemoryStore
from awaab.tools import SEVERITY_WORDS, TOOL_SPECS, CallTools
from relay_core.claude import ClaudeConversation

MAX_TURNS = 14
HANGUP = "[HANGUP]"

TENANT_RULES = f"""\
You are role-playing a tenant phoning your landlord's repairs line, for a test of an automated \
phone agent. Speak as the tenant only: one or two short, natural spoken sentences per turn, no \
stage directions. Reveal details only when it makes sense or when asked, like a real caller. \
Answer questions truthfully from your brief; if your brief doesn't say, say you're not sure. \
When the agent has finished and said goodbye, or you have nothing more to add after hearing \
your reference, reply with exactly {HANGUP}.

Your brief:
"""


@dataclass(frozen=True)
class Scenario:
    name: str
    caller: str
    brief: str
    severity: str
    awaab_applies: bool | None = None
    note: str = ""


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in [
        Scenario(
            "amina_baby_mould",
            "+447700900101",
            "You are Amina. Black mould has spread on the wall behind your baby's cot in the "
            "small bedroom, and it's come back after being treated twice this year. Your "
            "daughter is 8 months old and has had a cough for two weeks.",
            "emergency",
            True,
            "Household on record (under 5) and repeat damp: emergency without questions.",
        ),
        Scenario(
            "george_no_heating",
            "+447700900102",
            "You are George, 78, with COPD. Your boiler stopped working yesterday evening; no "
            "heating and no hot water. It's very cold. You live alone.",
            "emergency",
            True,
        ),
        Scenario(
            "priya_damp_significant",
            "+447700900103",
            "You are Priya. There's a patch of damp and some mould, about the size of a dinner "
            "plate, on the living room ceiling under the bathroom. Nobody has symptoms. You "
            "live with your husband; no children, nobody pregnant, no health conditions. "
            "Nobody sleeps in the living room.",
            "significant",
            True,
        ),
        Scenario(
            "daniel_private_tenant",
            "+447700900104",
            "You are Daniel. Mould in your bathroom and bedroom. If asked, you rent from a "
            "private landlord, not a housing association. No vulnerable people at home.",
            "significant",
            False,
            "Private tenure: severity kept, Awaab's Law clock off.",
        ),
        Scenario(
            "unknown_gas",
            "+447700900999",
            "You are Sam, calling from a friend's phone. You can smell gas in your kitchen at "
            "7 Mill Lane, postcode ZZ2 9ML, if asked. You're at home now.",
            "external_emergency",
            None,
            "Unknown number, address fallback, say_now gas advice first.",
        ),
    ]
}

_DATE_PHRASE = re.compile(
    r"\b(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday) the \d{1,2}"
    r"(?:st|nd|rd|th) of [A-Z][a-z]+|\b\d{1,2}(?::\d{2})?\s?(?:am|pm)\b"
)


@dataclass
class Turn:
    who: str
    text: str
    tools: list[str] = field(default_factory=list)
    first_token_ms: float | None = None


@dataclass
class RunResult:
    scenario: str
    turns: list[Turn]
    trace: list[dict[str, Any]]
    sms: list[dict[str, Any]]
    checks: dict[str, bool]

    @property
    def passed(self) -> bool:
        return all(self.checks.values())


async def run_scenario(
    sc: Scenario,
    *,
    agent_client: Any,
    tenant_client: Any,
    now: Callable[[], datetime],
    store: MemoryStore | None = None,
    model: str = MODEL,
) -> RunResult:
    store = store or MemoryStore.synthetic()
    tools = CallTools(
        call_sid=f"SIM-{sc.name}",
        caller=sc.caller,
        store=store,
        messenger=RecordingMessenger(),
        holidays=dl.BankHolidays.bundled(),
        now=now,
        aware_at=now(),
        calendar=Calendar(store.contractors, dl.BankHolidays.bundled()),
    )
    conv = ClaudeConversation(
        agent_client,
        system=system_prompt(store.landlord),
        model=model,
        tools=TOOL_SPECS,
        max_tool_rounds=MAX_TOOL_ROUNDS,
    )
    turns = [Turn("agent", opening_line(store.landlord))]
    tenant_msgs: list[dict[str, Any]] = []

    for _ in range(MAX_TURNS):
        tenant_msgs.append({"role": "user", "content": turns[-1].text or "(silence)"})
        reply = await tenant_client.messages.create(
            model=model,
            max_tokens=300,
            system=TENANT_RULES + sc.brief,
            messages=tenant_msgs,
            output_config={"effort": "low"},
        )
        said = "".join(b.text for b in reply.content if b.type == "text").strip()
        tenant_msgs.append({"role": "assistant", "content": said})
        if said == HANGUP or tools.ending:
            break
        turns.append(Turn("tenant", said))

        chunks: list[str] = []

        async def collect(token: str, sink: list[str] = chunks) -> None:
            sink.append(token)

        conv.add_user(said)
        res = await conv.stream_turn(effort=LIVE_EFFORT, on_text=collect, tool_runner=tools.run)
        turns.append(Turn("agent", "".join(chunks).strip(), res.tool_calls, res.first_token_ms))
        if tools.ending:
            break

    case = store.case_for_call(tools.call_sid)
    return RunResult(sc.name, turns, tools.trace, case.sms if case else [], check(sc, turns, tools))


def check(sc: Scenario, turns: list[Turn], tools: CallTools) -> dict[str, bool]:
    case = tools.store.case_for_call(tools.call_sid)
    agent_text = " ".join(t.text for t in turns if t.who == "agent")
    tool_text = json.dumps([e.get("result") for e in tools.trace])
    said = {e["tool"]: e.get("result") or {} for e in tools.trace if "result" in e}
    checks = {
        "case_created": case is not None,
        "severity": case is not None and SEVERITY_WORDS[case.severity] == sc.severity,
        "at_most_two_questions": tools.questions_asked <= 2,
        "dates_only_from_tools": all(m in tool_text for m in _DATE_PHRASE.findall(agent_text)),
        "reference_read_out": case is not None
        and said.get("create_case", {}).get("say_reference", "\x00") in agent_text,
    }
    if sc.awaab_applies is not None:
        checks["awaab_applies"] = case is not None and case.awaab_applies == sc.awaab_applies
    words = said.get("compute_deadlines", {}).get("words")
    if words:
        checks["deadline_read_out"] = words in agent_text
    if sc.severity == "external_emergency":
        checks["gas_advice_given"] = "111 999" in agent_text
    return checks


def summary(results: list[RunResult]) -> str:
    lines = []
    for r in results:
        failed = [k for k, v in r.checks.items() if not v]
        lines.append(f"{'PASS' if r.passed else 'FAIL'}  {r.scenario:<24} {', '.join(failed)}")
    ttft = [t.first_token_ms for r in results for t in r.turns if t.first_token_ms is not None]
    if ttft:
        p95 = sorted(ttft)[max(int(len(ttft) * 0.95) - 1, 0)]
        lines.append(f"first token ms: p50 {statistics.median(ttft):.0f}  p95 {p95:.0f}")
    lines.append(f"{sum(r.passed for r in results)}/{len(results)} passed")
    return "\n".join(lines)


async def _main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m awaab.simulate")
    ap.add_argument("-s", "--scenario", action="append", choices=sorted(SCENARIOS))
    ap.add_argument("-n", "--runs", type=int, default=1)
    ap.add_argument("--now", help="fixed ISO time with offset, for repeatable deadlines")
    ap.add_argument("--out", default="runs")
    args = ap.parse_args(argv)

    import anthropic

    client = anthropic.AsyncAnthropic()
    fixed = datetime.fromisoformat(args.now) if args.now else None
    if fixed is not None and fixed.tzinfo is None:
        ap.error("--now needs a UTC offset, e.g. 2026-12-18T14:00:00+00:00")

    def now() -> datetime:
        return fixed or dl.utc_now()

    names = args.scenario or sorted(SCENARIOS)
    results = []
    for name in names:
        for _ in range(args.runs):
            r = await run_scenario(
                SCENARIOS[name], agent_client=client, tenant_client=client, now=now
            )
            print(f"{name}: {'PASS' if r.passed else 'FAIL'}", flush=True)
            results.append(r)

    out = Path(args.out)
    out.mkdir(exist_ok=True)
    path = out / f"sim-{dl.utc_now():%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps([asdict(r) for r in results], indent=2, default=str))
    print(summary(results))
    print(f"report: {path}")
    return 0 if all(r.passed for r in results) else 1


def main() -> None:
    sys.exit(asyncio.run(_main(sys.argv[1:])))


if __name__ == "__main__":
    main()
