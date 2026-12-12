"""A run that several processes record: its token is made before any of them
begins (``trace_token``), each records its steps under it (``join_trace``), and
one records the trace itself, with it (``trace(token=...)``). What matters is that
every step ends up a child of the ONE trace span, whichever process sent what."""

from __future__ import annotations

import uuid

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from darkhunt_telemetry import DarkhuntTelemetry, current_observation, trace_token
from darkhunt_telemetry._ids import TokenIdGenerator
from darkhunt_telemetry.attributes import ATTR
from darkhunt_telemetry.span import HANDOFF_LINK_KIND, LINK_KIND_ATTR
from darkhunt_telemetry.temporal import trace_token as temporal_trace_token
from darkhunt_telemetry.trace import Trace

SEED = "3f2a9c1e-8f14-4e45-bce1-0a1b2c3d4e5f"
SEED_SPAN = "bce10a1b2c3d4e5f"
SEED_TRACE = f"3f2a9c1e8f144e45{SEED_SPAN}"
UPSTREAM_TRACE = "0af7651916cd43dd8448eb211c80319c"
UPSTREAM_SPAN = "b7ad6b7169203331"
UPSTREAM = f"00-{UPSTREAM_TRACE}-{UPSTREAM_SPAN}-01"
ROUTING = {"tenant_id": "t1", "workspace_id": "ws1", "application_id": "app1"}
ROUTING_ENV = ("DARKHUNT_TENANT_ID", "DARKHUNT_WORKSPACE_ID", "DARKHUNT_APPLICATION_ID")


class _Process:
    """One process: a tracer of this SDK's kind, and what it exported."""

    def __init__(self):
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider(id_generator=TokenIdGenerator())
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer("test")

    def spans(self):
        return list(self.exporter.get_finished_spans())

    def one(self, name):
        (span,) = [s for s in self.spans() if s.name == name]
        return span


@pytest.fixture
def process():
    made = []

    def make():
        made.append(_Process())
        return made[-1]

    yield make
    for one in made:
        one.provider.shutdown()


def _trace_id(span):
    return format(span.context.trace_id, "032x")


def _span_id(span):
    return format(span.context.span_id, "016x")


def _parent_id(span):
    return None if span.parent is None else format(span.parent.span_id, "016x")


# --- trace_token ---


def test_token_is_in_the_trace_of_the_upstream_it_answers_with_a_span_of_its_own():
    assert trace_token(SEED, UPSTREAM) == f"00-{UPSTREAM_TRACE}-{SEED_SPAN}-01"


def test_token_is_a_trace_of_its_own_without_an_upstream():
    assert trace_token(SEED) == f"00-{SEED_TRACE}-{SEED_SPAN}-01"


def test_same_seed_gives_the_same_token_however_it_is_written():
    assert trace_token(SEED.upper(), UPSTREAM) == trace_token(SEED, UPSTREAM)
    assert trace_token(SEED.replace("-", ""), UPSTREAM) == trace_token(SEED, UPSTREAM)
    assert trace_token(uuid.UUID(SEED), UPSTREAM) == trace_token(SEED, UPSTREAM)


def test_token_keeps_an_upstream_that_is_not_sampled_unsampled():
    unsampled = f"00-{UPSTREAM_TRACE}-{UPSTREAM_SPAN}-00"
    assert trace_token(SEED, unsampled) == f"00-{UPSTREAM_TRACE}-{SEED_SPAN}-00"


def test_token_is_a_trace_of_its_own_when_the_upstream_is_not_a_token():
    assert trace_token(SEED, "not-a-token") == trace_token(SEED)
    assert trace_token(SEED, "") == trace_token(SEED)


@pytest.mark.parametrize("seed", ["abc", "z" * 32, "0" * 32, "1" * 16 + "0" * 16])
def test_token_refuses_a_seed_that_is_not_32_hex_digits_or_is_all_zeros(seed):
    with pytest.raises(ValueError):
        trace_token(seed)


def test_token_is_the_same_function_from_the_temporal_package():
    assert temporal_trace_token is trace_token


# --- a trace opened with a token ---


def test_trace_has_the_ids_its_token_names_nested_under_the_upstream(process):
    p = process()
    token = trace_token(SEED, UPSTREAM)

    trace = Trace(p.tracer, name="run", token=token, handoff_from=[UPSTREAM], **ROUTING)
    assert trace.handoff_token() == token
    trace.end()

    run = p.one("run")
    assert _trace_id(run) == UPSTREAM_TRACE
    assert _span_id(run) == SEED_SPAN
    assert _parent_id(run) == UPSTREAM_SPAN
    assert run.links[0].attributes[LINK_KIND_ATTR] == HANDOFF_LINK_KIND


def test_trace_is_a_root_of_its_own_trace_when_the_token_names_no_upstream(process):
    p = process()

    Trace(p.tracer, name="run", token=trace_token(SEED), **ROUTING).end()

    run = p.one("run")
    assert _trace_id(run) == SEED_TRACE
    assert _span_id(run) == SEED_SPAN
    assert run.parent is None


def test_trace_stays_in_its_tokens_trace_when_the_upstream_is_in_another(process):
    p = process()

    Trace(p.tracer, name="run", token=trace_token(SEED), handoff_from=[UPSTREAM], **ROUTING).end()

    run = p.one("run")
    assert _trace_id(run) == SEED_TRACE
    assert run.parent is None
    assert len(run.links) == 1
    assert format(run.links[0].context.span_id, "016x") == UPSTREAM_SPAN


def test_trace_begins_when_it_is_said_to_have_begun(process):
    p = process()
    began, ended = 1_797_069_600.0, 1_797_069_780.0

    Trace(p.tracer, name="run", token=trace_token(SEED), start_time=began, **ROUTING).end(ended)

    run = p.one("run")
    assert run.start_time == int(began * 1_000_000_000)
    assert run.end_time == int(ended * 1_000_000_000)


def test_spans_opened_after_the_trace_have_ids_of_their_own(process):
    p = process()
    trace = Trace(p.tracer, name="run", token=trace_token(SEED), **ROUTING)
    trace.span("step").end()
    trace.end()

    assert _span_id(p.one("step")) != SEED_SPAN
    assert _parent_id(p.one("step")) == SEED_SPAN


def test_trace_refuses_a_token_that_is_not_one(process):
    with pytest.raises(ValueError):
        Trace(process().tracer, token="not-a-token", **ROUTING)


# --- join_trace ---


def test_join_records_steps_under_the_token_and_no_span_for_the_trace(process):
    p = process()
    token = trace_token(SEED, UPSTREAM)

    share = Trace.join(p.tracer, token, session_id="s1", user_id="u1", **ROUTING)
    assert share.handoff_token() == token
    share.generation("model call", model="m").end()
    share.span("reply", observation_type="tool", tool_name="reply").end()
    share.update(user_email="a@example.com")
    share.end()

    spans = p.spans()
    assert sorted(s.name for s in spans) == ["model call", "reply"]
    for span in spans:
        assert _trace_id(span) == UPSTREAM_TRACE
        assert _parent_id(span) == SEED_SPAN
        assert span.attributes[ATTR.SESSION_ID] == "s1"
        assert span.attributes[ATTR.TENANT_ID] == "t1"


def test_steps_of_two_processes_are_under_the_one_trace_a_third_records(process):
    a, b, closer = process(), process(), process()
    token = trace_token(SEED, UPSTREAM)
    run = {"name": "conversation", "session_id": "s1", **ROUTING}

    Trace.join(a.tracer, token, **run).generation("model call").end()
    Trace.join(b.tracer, token, **run).span("reply").end()
    Trace(closer.tracer, token=token, handoff_from=[UPSTREAM], **run).end()

    root = closer.one("conversation")
    assert len(closer.spans()) == 1
    for step in (a.one("model call"), b.one("reply")):
        assert _parent_id(step) == _span_id(root)
        assert _trace_id(step) == _trace_id(root)
        assert step.attributes[ATTR.TRACE_NAME] == "conversation"


def test_join_is_the_current_run_while_active_and_ends_nothing_as_a_with_block(process):
    p = process()
    with Trace.join(p.tracer, trace_token(SEED), session_id="s1", **ROUTING) as share:
        with share.activate():
            assert current_observation() is share
    assert p.spans() == []


def test_join_refuses_a_token_that_is_not_one(process):
    with pytest.raises(ValueError):
        Trace.join(process().tracer, "not-a-token", **ROUTING)


# --- the client ---


def test_client_joins_with_its_routing_defaults_and_requires_them(monkeypatch):
    for key in ROUTING_ENV:
        monkeypatch.delenv(key, raising=False)
    token = trace_token(SEED)

    dh = DarkhuntTelemetry(enabled=False, **ROUTING)
    share = dh.join_trace(token, session_id="s1")
    assert share.tenant_id == "t1"
    assert share.session_id == "s1"
    assert share.handoff_token() == token

    with pytest.raises(ValueError, match="tenant_id is required"):
        DarkhuntTelemetry(enabled=False).join_trace(token)


def test_client_opens_a_trace_with_the_token_it_was_given(monkeypatch):
    for key in ROUTING_ENV:
        monkeypatch.delenv(key, raising=False)
    token = trace_token(SEED, UPSTREAM)
    dh = DarkhuntTelemetry(internal=True, base_url="http://127.0.0.1:9", **ROUTING)
    try:
        trace = dh.trace(token=token, handoff_from=[UPSTREAM])
        assert trace.handoff_token() == token
        assert trace.span("step").handoff_token().split("-")[1] == UPSTREAM_TRACE
    finally:
        dh.shutdown()
