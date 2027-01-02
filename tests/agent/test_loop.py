"""The tool loop: streaming, dispatch, transcript building."""

from typing import Any

import pytest

from chief.agent.inbox import Inbox, Injected
from chief.agent.loop import run_turn
from chief.agent.text_owner import (
    REMINDER,
    TEXT_OWNER,
    TEXT_REPLY,
    register_text_owner_tool,
)
from chief.hooks.context import TurnResult
from chief.provider.base import (
    Completion,
    Progress,
    ProviderError,
    ProviderEvent,
    ReasoningDelta,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
    for_model,
)
from chief.provider.images import IMAGES_KEY, SENT_AT_KEY
from chief.tools import SentText, Tool, ToolContext, ToolRegistry
from tests.fakes import FakeProvider, text_turn, tool_turn

ECHO_SPEC = ToolSpec(
    name="echo",
    description="Echo the input back.",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
)


def echo_registry() -> ToolRegistry:
    async def echo(text: str) -> str:
        return f"echo: {text}"

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=echo))
    return registry


class DeltaSink:
    def __init__(self) -> None:
        self.chunks: list[str] = []

    async def __call__(self, text: str) -> None:
        self.chunks.append(text)


async def test_text_only_turn_streams_and_returns() -> None:
    provider = FakeProvider([text_turn("hello there")])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    sink = DeltaSink()
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=sink,
    )
    assert result.text == "hello there"
    assert "".join(sink.chunks) == "hello there"
    assert messages[-1] == {"role": "assistant", "content": "hello there"}


async def test_tool_call_turn_dispatches_and_loops() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), usage=Usage(cost=0.01))],
            [TextDelta("done"), Completion(text="done", usage=Usage(cost=0.02))],
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "echo hi"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert result.text == "done"
    assert result.usage.cost == 0.03
    roles = [m["role"] for m in messages]
    assert roles == ["user", "assistant", "tool", "assistant"]
    tool_message = messages[2]
    assert tool_message == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "echo: hi",
    }
    # The second model call must see the tool result.
    assert provider.calls[1][-1] == tool_message


async def test_on_commit_fires_for_the_assistant_call_before_its_result() -> None:
    """The tool-call transcript view's "pending" state depends on the
    assistant's tool_calls message landing before the matching tool result —
    ``on_commit`` is the seam that lets a caller persist each as it happens."""
    call = ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), usage=Usage(cost=0.01))],
            [TextDelta("done"), Completion(text="done", usage=Usage(cost=0.02))],
        ]
    )
    committed: list[dict[str, Any]] = []

    async def on_commit(message: dict[str, Any]) -> None:
        committed.append(message)

    messages: list[dict[str, Any]] = [{"role": "user", "content": "echo hi"}]
    await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
        on_commit=on_commit,
    )
    # Same order the real messages list gets them: the tool_calls turn first,
    # then its result — never the reverse, or "pending" couldn't be real.
    assert [m["role"] for m in committed] == ["assistant", "tool", "assistant"]
    assert committed[0]["tool_calls"][0]["id"] == "c1"
    assert committed[1] == {"role": "tool", "tool_call_id": "c1", "content": "echo: hi"}


async def test_identical_repeat_calls_are_refused_after_limit() -> None:
    # Perseveration breaker (audit H2): the 4th identical call is refused with
    # a course-correcting error instead of running — prod once repeated one
    # command ~30 times in two minutes.
    ran: list[str] = []

    async def echo(text: str) -> str:
        ran.append(text)
        return f"echo: {text}"

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=echo))
    call = ToolCall(id="c1", name="echo", arguments={"text": "same"})
    rounds: list[list[Any]] = [
        [Completion(text="", tool_calls=(call,))] for _ in range(5)
    ]
    rounds.append(text_turn("gave up"))
    provider = FakeProvider(rounds)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=registry,
        on_delta=DeltaSink(),
    )
    assert result.text == "gave up"
    assert len(ran) == 3  # 4th and 5th refused
    refusals = [
        m for m in messages if m["role"] == "tool" and "already ran" in m["content"]
    ]
    assert len(refusals) == 2
    # The breaker must not authorise routing around a refusal — that is the
    # workaround the gate's own denial texts forbid (gate_text.py).
    assert "do not look for another way" in refusals[0]["content"]
    assert "different approach" not in refusals[0]["content"]


async def test_distinct_arguments_do_not_trip_the_repeat_breaker() -> None:
    calls = [
        ToolCall(id=f"c{i}", name="echo", arguments={"text": f"v{i}"}) for i in range(5)
    ]
    rounds: list[list[Any]] = [[Completion(text="", tool_calls=(c,))] for c in calls]
    rounds.append(text_turn("done"))
    provider = FakeProvider(rounds)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert result.text == "done"
    assert not any(
        "already ran" in m["content"] for m in messages if m["role"] == "tool"
    )


async def test_unknown_tool_result_feeds_back_to_the_model() -> None:
    call = ToolCall(id="c1", name="missing", arguments={})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("recovered")]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=DeltaSink(),
    )
    assert result.text == "recovered"
    assert messages[2]["content"].startswith("error: unknown tool 'missing'")


async def test_an_empty_answer_after_a_tool_call_ends_the_turn() -> None:
    provider = FakeProvider([tool_turn("echo", {"text": "x"}), [Completion(text="")]])
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=[{"role": "user", "content": "go"}],
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert result.text == ""
    assert len(provider.calls) == 2


async def test_empty_completion_never_persists_null_content() -> None:
    """A completion with no text and no tool calls must not commit an
    assistant message with content=None: Anthropic rejects every later turn
    of that thread with "must have either content, tool_calls"."""
    from chief.agent.model_call import assistant_message
    from chief.provider.base import EMPTY_TURN

    for text in ("", "  \n"):
        message = assistant_message(Completion(text=text))
        assert message == {"role": "assistant", "content": EMPTY_TURN}


async def test_empty_first_completion_is_a_provider_failure() -> None:
    """A model that answers a fresh message with nothing at all (no text, no
    tool calls) is a dead backend — e.g. a logged-out proxy — not a reply.
    It must raise so the owner sees an error instead of silence, and must not
    commit a placeholder message to the thread."""
    provider = FakeProvider([[Completion(text="  ")]])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    with pytest.raises(ProviderError, match="empty reply"):
        await run_turn(
            provider=provider,
            model="test-model",
            messages=messages,
            tools=ToolRegistry(),
            on_delta=DeltaSink(),
        )
    assert messages == [{"role": "user", "content": "hi"}]


async def test_refused_empty_first_completion_still_reports_its_usage() -> None:
    """A billed empty reply (e.g. all reasoning) must still reach on_usage,
    so per-call spend accounting does not lose it."""
    spent = Usage(prompt_tokens=7, completion_tokens=3, cost=0.01)
    provider = FakeProvider([[Completion(text="", usage=spent)]])
    seen: list[Usage] = []

    async def on_usage(usage: Usage) -> None:
        seen.append(usage)

    with pytest.raises(ProviderError):
        await run_turn(
            provider=provider,
            model="test-model",
            messages=[{"role": "user", "content": "hi"}],
            tools=ToolRegistry(),
            on_delta=DeltaSink(),
            on_usage=on_usage,
        )
    assert seen == [spent]


async def test_empty_completion_after_a_tool_call_still_ends_the_turn() -> None:
    """After tool work, an empty closing answer is a model choice, not an
    outage: it keeps the placeholder and ends the turn normally."""
    from chief.provider.base import EMPTY_TURN

    provider = FakeProvider([tool_turn("echo", {"text": "x"}), [Completion(text="")]])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert result.text == ""
    assert messages[-1] == {"role": "assistant", "content": EMPTY_TURN}


async def test_reasoning_streams_to_its_callback_and_is_kept_for_display() -> None:
    provider = FakeProvider(
        [
            [
                ReasoningDelta("think"),
                TextDelta("hi"),
                Completion(text="hi", reasoning="think"),
            ]
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    seen: list[str] = []

    async def on_reasoning(text: str) -> None:
        seen.append(text)

    await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=DeltaSink(),
        on_reasoning=on_reasoning,
    )
    assert seen == ["think"]
    assert messages[-1] == {"role": "assistant", "content": "hi", "reasoning": "think"}


async def test_stored_reasoning_never_reaches_the_model() -> None:
    """Display-only: the model's context is exactly what it was before."""
    call = ToolCall(id="c1", name="echo", arguments={"text": "x"})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), reasoning="private")],
            [TextDelta("done"), Completion(text="done")],
        ]
    )
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "ok", "reasoning": "old thoughts"},
        {"role": "user", "content": "hi"},
    ]
    await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    for sent in provider.calls:
        assert all("reasoning" not in m for m in sent)
    assert messages[1]["reasoning"] == "old thoughts"  # the transcript keeps it


async def test_stop_ends_the_turn_after_the_tool_batch_without_a_model_call() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    provider = FakeProvider([[Completion(text="wrapping up", tool_calls=(call,))]])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]

    async def stop() -> bool:
        return bool(messages[-1]["role"] == "tool")

    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
        stop=stop,
    )
    assert result.text == "wrapping up"
    assert len(provider.calls) == 1
    assert messages[-1]["role"] == "tool"


async def test_a_stop_already_set_makes_no_model_call() -> None:
    provider = FakeProvider([text_turn("never sent")])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]

    async def stop() -> bool:
        return True

    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
        stop=stop,
    )
    assert provider.calls == []
    assert result.text == ""
    assert messages == [{"role": "user", "content": "go"}]


class _Bound:
    """A registry with a fixed context, as a session's dispatcher has."""

    def __init__(self, registry: ToolRegistry, context: ToolContext) -> None:
        self._registry, self._context = registry, context

    def specs(self) -> list[ToolSpec]:
        return self._registry.specs()

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        return await self._registry.dispatch(call, self._context)


class _Phone:
    """One ``text_owner`` thread's turn and everything it emitted."""

    def __init__(self, script: list[Any], error: Exception | None = None) -> None:
        self.provider = FakeProvider(script)
        self.sent: list[str] = []
        self.messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
        self.committed: list[dict[str, Any]] = []
        self.sink = DeltaSink()
        self._error = error

    async def stop_after_a_call(self) -> bool:
        """A stop that comes on while the turn's first call is running."""
        return bool(self.provider.calls)

    async def run(self, **options: Any) -> TurnResult:
        async def send(thread: str, text: str) -> None:
            if self._error is not None:
                raise self._error
            self.sent.append(text)

        async def commit(message: dict[str, Any]) -> None:
            self.committed.append(message)

        registry = echo_registry()
        register_text_owner_tool(registry, lambda channel, thread: True, send)
        return await run_turn(
            provider=self.provider,
            model="m",
            messages=self.messages,
            tools=_Bound(registry, ToolContext("+1555", "imessage")),
            on_delta=self.sink,
            on_commit=commit,
            **{"reply": TEXT_REPLY, "undelivered": True, **options},
        )

    def reminders(self) -> list[bool]:
        """Whether each model call ended with the reminder."""
        return [c[-1]["content"] == REMINDER["content"] for c in self.provider.calls]


def _text(text: str, call_id: str = "t1") -> list[ProviderEvent]:
    return tool_turn(TEXT_OWNER, {"text": text}, call_id)


async def test_a_turn_that_texts_nothing_is_reminded_once() -> None:
    first = [Completion(text="stale alert", usage=Usage(prompt_tokens=10))]
    second = [Completion(text="nothing to say", usage=Usage(prompt_tokens=20))]
    phone = _Phone([first, second])
    result = await phone.run()
    assert phone.reminders() == [False, True]
    assert phone.provider.calls[1][0] == phone.provider.calls[0][0]
    reply = {"role": "assistant", "content": "stale alert", "unsent": True}
    assert phone.messages == [{"role": "user", "content": "go"}, reply]
    assert phone.committed == [reply]
    assert result.text == "stale alert"
    assert result.last_prompt_tokens == 10  # the prompt the stored reply answered
    assert result.usage.prompt_tokens == 30


async def test_the_answer_to_a_reminder_is_not_streamed() -> None:
    phone = _Phone([text_turn("quiet"), text_turn("still quiet")])
    await phone.run()
    assert "".join(phone.sink.chunks) == "quiet"


async def test_a_reminder_answered_with_a_text_is_stored_from_that_call_on() -> None:
    call = ToolCall(id="t1", name=TEXT_OWNER, arguments={"text": "7pm"})
    phone = _Phone(
        [
            text_turn("dinner is at 7"),
            [Completion(text="right, ", reasoning="oops", tool_calls=(call,))],
            text_turn("done"),
        ]
    )
    thoughts = DeltaSink()
    result = await phone.run(on_reasoning=thoughts)
    assert phone.sent == ["7pm"]
    assert phone.reminders() == [False, True, False]
    assert [m["role"] for m in phone.messages] == [
        "user",
        "assistant",
        "assistant",
        "tool",
        "assistant",
    ]
    assert phone.committed == phone.messages[1:]
    assert REMINDER["content"] not in str(phone.provider.calls[2])
    assert "".join(phone.sink.chunks) == "dinner is at 7right, done"
    assert thoughts.chunks == ["oops"]
    assert result.text == "done"


async def test_a_turn_that_texted_is_not_reminded() -> None:
    phone = _Phone([_text("on it"), _text("done", "t2"), text_turn("bye")])
    await phone.run()
    assert phone.sent == ["on it", "done"]
    assert phone.reminders() == [False, False, False]


async def test_a_failed_text_counts_as_nothing_sent() -> None:
    phone = _Phone(
        [_text("hi"), text_turn("bye"), text_turn("bye")], RuntimeError("no Messages")
    )
    await phone.run()
    assert "error:" in phone.messages[2]["content"]
    assert phone.reminders() == [False, False, True]


def _owner_writes_during(phone: _Phone, call: int) -> dict[str, Any]:
    """Run options that land an owner message while model call ``call`` is out."""
    inbox = Inbox()
    inbox.open()

    async def nothing() -> None:
        pass

    async def offer(usage: Usage) -> None:
        if len(phone.provider.calls) == call:
            inbox.offer(Injected("wait", nothing, lambda: None, sender="owner"))

    return {"injections": inbox, "on_usage": offer}


async def test_an_owner_message_during_the_reminder_still_joins_the_turn() -> None:
    phone = _Phone([text_turn(t) for t in ("a", "dropped", "b", "dropped too")])
    interim = DeltaSink()
    result = await phone.run(on_interim=interim, **_owner_writes_during(phone, 2))
    assert [m["content"] for m in phone.messages] == ["go", "a", "wait", "b"]
    assert interim.chunks == []
    # The new message is answered in plain text, so it is reminded again.
    assert phone.reminders() == [False, True, False, True]
    assert result.text == "b"


async def test_a_message_joining_after_a_text_is_owed_its_own_reminder() -> None:
    phone = _Phone([_text("on it"), text_turn("plain"), text_turn("dropped")])
    await phone.run(**_owner_writes_during(phone, 1))
    assert phone.sent == ["on it"]
    assert phone.reminders() == [False, False, True]


async def test_an_empty_first_answer_is_reminded_and_not_stored() -> None:
    empty = [Completion(text="", usage=Usage(prompt_tokens=10))]
    phone = _Phone([empty, text_turn("nothing to say")])
    result = await phone.run()
    assert phone.reminders() == [False, True]
    assert phone.messages == [{"role": "user", "content": "go"}]
    assert (result.text, result.last_prompt_tokens) == ("", 0)

    phone = _Phone([empty, _text("7pm"), empty])
    await phone.run()
    assert phone.sent == ["7pm"]
    assert phone.reminders() == [False, True, False]
    assert [m["role"] for m in phone.messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


async def test_a_backend_that_only_ever_answers_empty_is_still_an_error() -> None:
    empty = [Completion(text="")]
    for script, stops in (
        ([empty, empty], False),
        ([empty], True),  # no reminder to wait for
    ):
        phone = _Phone(script)
        stop = phone.stop_after_a_call if stops else None
        with pytest.raises(ProviderError, match="empty reply"):
            await phone.run(stop=stop)
        assert phone.messages == [{"role": "user", "content": "go"}]


async def test_no_reminder_once_the_turn_must_stop() -> None:
    phone = _Phone([text_turn("bye")])
    assert (await phone.run(stop=phone.stop_after_a_call)).text == "bye"
    assert phone.reminders() == [False]


async def test_a_thread_whose_reply_is_sent_gets_no_reminder_or_mark() -> None:
    phone = _Phone([text_turn("hi")])
    await phone.run(reply=None)
    assert phone.reminders() == [False]
    assert phone.messages[1] == {"role": "assistant", "content": "hi"}


async def test_sampling_notes_from_every_call_reach_the_turn_result() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "x"})
    refused = "m rejected max; using medium"
    no_temperature = "m doesn't take temperature; turned it off in config.yaml"
    first = Completion(
        text="", tool_calls=(call,), notes=(refused,), rejected_effort="max"
    )
    provider = FakeProvider(
        [[first], [Completion(text="done", notes=(no_temperature,))]]
    )
    result = await run_turn(
        provider=provider,
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=echo_registry(),
        on_delta=DeltaSink(),
        effort="max",
    )
    assert result.notes == (refused, no_temperature)
    assert result.rejected_effort == "max"
    # A level the provider refused is not asked for again within the turn.
    assert [sampling.effort for sampling in provider.samplings] == ["max", None]


async def test_a_tool_call_being_written_is_progress_not_output() -> None:
    # A long tool call streams its arguments with no text: each chunk proves
    # the model is alive, and reaches the seen stamp only, never the page.
    provider = FakeProvider([[Progress(), Progress(), Completion(text="done")]])
    sink = DeltaSink()
    beats: list[None] = []
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=[{"role": "user", "content": "hi"}],
        tools=ToolRegistry(),
        on_delta=sink,
        on_progress=lambda: beats.append(None),
    )
    assert result.text == "done"
    assert len(beats) == 2
    assert sink.chunks == []


async def test_a_sent_texts_time_outlives_a_screen_unseen_by_the_model() -> None:
    async def echo(text: str) -> str:
        return SentText(text, 12.5) if text == "sent" else text

    async def screen(call: ToolCall, result: str) -> str:
        return f"screened {result}"

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=echo))
    committed: list[dict[str, Any]] = []

    async def commit(message: dict[str, Any]) -> None:
        committed.append(message)

    calls = (
        ToolCall(id="c1", name="echo", arguments={"text": "sent"}),
        ToolCall(id="c2", name="echo", arguments={"text": "other"}),
    )
    await run_turn(
        provider=FakeProvider(
            [[Completion(text="", tool_calls=calls)], text_turn("k")]
        ),
        model="test-model",
        messages=[{"role": "user", "content": "go"}],
        tools=registry,
        on_delta=DeltaSink(),
        post_tool=screen,
        on_commit=commit,
    )
    sent, other = [m for m in committed if m["role"] == "tool"]
    assert (sent["content"], sent[SENT_AT_KEY]) == ("screened sent", 12.5)
    assert SENT_AT_KEY not in other
    assert SENT_AT_KEY not in for_model([sent])[0]


async def test_a_refusal_after_usage_alone_is_retried_and_each_call_counted() -> None:
    refused, answered = Usage(prompt_tokens=10, cost=0.25), Usage(cost=0.5)

    class RefusesOnce(FakeProvider):
        async def stream(self, **request: Any) -> Any:
            self.calls.append(request["messages"])
            if len(self.calls) == 1:
                yield Progress(refused)
                raise ProviderError("no photos here")
            yield Completion(text="a stub, then", usage=answered)

    provider = RefusesOnce([])
    counted: list[Usage] = []

    async def on_usage(usage: Usage) -> None:
        counted.append(usage)

    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=[{"role": "user", "content": "look", IMAGES_KEY: ["gone.png"]}],
        tools=ToolRegistry(),
        on_delta=DeltaSink(),
        on_usage=on_usage,
    )

    assert result.text == "a stub, then"
    assert len(provider.calls) == 2
    assert counted == [refused, answered]
