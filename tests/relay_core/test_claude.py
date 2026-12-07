"""ClaudeConversation against a fake streaming client (offline)."""

import asyncio
from types import SimpleNamespace

from relay_core.claude import ClaudeConversation


class Block(SimpleNamespace):
    def model_dump(self, **_):
        return {k: v for k, v in vars(self).items() if v is not None}


def text_block(t):
    return Block(type="text", text=t)


def tool_block(name, inp, id_="toolu_1"):
    return Block(type="tool_use", id=id_, name=name, input=inp)


class FakeStream:
    def __init__(self, chunks, final, on_chunk=None):
        self.chunks, self.final, self.on_chunk = chunks, final, on_chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @property
    async def text_stream(self):
        for i, c in enumerate(self.chunks):
            if self.on_chunk:
                self.on_chunk(i)
            yield c

    async def get_final_message(self):
        return self.final


class FakeClient:
    def __init__(self, scripted):
        self.scripted = list(scripted)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **req):
        self.requests.append({**req, "messages": [dict(m) for m in req["messages"]]})
        return self.scripted.pop(0)


def assert_system_placement_valid(messages):
    for i, m in enumerate(messages):
        if m["role"] != "system":
            continue
        assert i > 0, "system cannot be first"
        prev = next(x for x in reversed(messages[:i]) if x["role"] != "system")
        assert prev["role"] == "user"
        nxt = next((x for x in messages[i + 1 :] if x["role"] != "system"), None)
        assert nxt is None or nxt["role"] == "assistant"


def run(coro):
    return asyncio.run(coro)


def final(blocks, stop="end_turn"):
    return SimpleNamespace(content=blocks, stop_reason=stop)


def test_plain_turn_streams_and_keeps_all_blocks():
    thinking = Block(type="thinking", thinking="", signature="sig")
    client = FakeClient(
        [FakeStream(["Hello ", "there"], final([thinking, text_block("Hello there")]))]
    )
    conv = ClaudeConversation(client, system="sys", model="claude-sonnet-5-5")
    spoken = []

    async def sink(t):
        spoken.append(t)

    conv.add_user("hi")
    res = run(conv.stream_turn(effort="low", on_text=sink))
    assert spoken == ["Hello ", "there"] and not res.interrupted
    assert conv.messages[-1]["content"][0] == {
        "type": "thinking",
        "thinking": "",
        "signature": "sig",
    }
    req = client.requests[0]
    assert req["model"] == "claude-sonnet-5-5"
    assert req["output_config"] == {"effort": "low"}
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req["fallbacks"] == "default"


def test_tool_loop_runs_tools_and_appends_results():
    client = FakeClient(
        [
            FakeStream(
                ["One moment. "],
                final(
                    [text_block("One moment. "), tool_block("create_case", {"category": "damp"})],
                    stop="tool_use",
                ),
            ),
            FakeStream(
                ["Your reference is AWL-1."], final([text_block("Your reference is AWL-1.")])
            ),
        ]
    )
    conv = ClaudeConversation(client, system="s", tools=[{"name": "create_case"}])
    calls = []

    async def runner(name, inp):
        calls.append((name, inp))
        return {"reference": "AWL-1"}

    async def sink(_):
        return None

    conv.add_user("mould")
    res = run(conv.stream_turn(effort="low", on_text=sink, tool_runner=runner))
    assert calls == [("create_case", {"category": "damp"})]
    assert res.tool_calls == ["create_case"] and res.text.endswith("AWL-1.")
    roles = [m["role"] for m in conv.messages]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert conv.messages[2]["content"][0]["tool_use_id"] == "toolu_1"
    assert '"AWL-1"' in conv.messages[2]["content"][0]["content"]


def test_tool_failure_returns_error_result_not_exception():
    client = FakeClient(
        [
            FakeStream([], final([tool_block("send_case_sms", {})], stop="tool_use")),
            FakeStream(["Sorry."], final([text_block("Sorry.")])),
        ]
    )
    conv = ClaudeConversation(client, system="s")

    async def runner(name, inp):
        raise TimeoutError("twilio down")

    async def sink(_):
        return None

    conv.add_user("text me")
    run(conv.stream_turn(effort="low", on_text=sink, tool_runner=runner))
    result = conv.messages[2]["content"][0]
    assert result["is_error"] is True and "offer to pass them to a person" in result["content"]


def test_interruption_is_append_only_and_note_is_placed_validly():
    interrupted = asyncio.Event()
    first = FakeStream(
        ["Your landlord ", "must inspect ", "by Monday."],
        final([text_block("unused")]),
        on_chunk=lambda i: interrupted.set() if i == 2 else None,
    )
    second = FakeStream(["Of course."], final([text_block("Of course.")]))
    client = FakeClient([first, second])
    conv = ClaudeConversation(client, system="s")

    async def sink(_):
        return None

    conv.add_user("what happens now")
    res = run(conv.stream_turn(effort="low", on_text=sink, interrupted=interrupted))
    assert res.interrupted
    snapshot = [dict(m) for m in conv.messages]
    assert snapshot[-1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "Your landlord must inspect"}],
    }

    conv.note_interruption("Your landlord")
    conv.add_user("sorry, can you text me that")
    assert conv.messages[:2] == snapshot  # nothing before was edited
    assert [m["role"] for m in conv.messages] == ["user", "assistant", "user", "system"]
    assert_system_placement_valid(conv.messages)
    interrupted.clear()
    run(conv.stream_turn(effort="low", on_text=sink, interrupted=interrupted))
    assert_system_placement_valid(client.requests[1]["messages"])


def test_interrupt_before_any_text_merges_into_open_user_turn():
    interrupted = asyncio.Event()
    interrupted.set()
    client = FakeClient([FakeStream(["x"], final([text_block("x")]))])
    conv = ClaudeConversation(client, system="s")

    async def sink(_):
        return None

    conv.add_user("hello")
    run(conv.stream_turn(effort="low", on_text=sink, interrupted=interrupted))
    conv.note_interruption("")
    conv.add_user("actually it's the boiler")
    assert [m["role"] for m in conv.messages] == ["user", "system"]
    assert [b["text"] for b in conv.messages[0]["content"]] == ["hello", "actually it's the boiler"]
    assert_system_placement_valid(conv.messages)
