"""The client's ``id_generator`` option: the ids of its spans come from the caller's
generator, except the ids a trace's ``token`` already names. Read from the spans
themselves, so they hold only if the option reaches the tracer."""

from __future__ import annotations

import pytest
from opentelemetry.sdk.trace.id_generator import IdGenerator

from darkhunt_telemetry import DarkhuntTelemetry, trace_token
from darkhunt_telemetry.trace import Trace

SEED = "3f2a9c1e-8f14-4e45-bce1-0a1b2c3d4e5f"
SEED_IDS = ("3f2a9c1e8f144e45bce10a1b2c3d4e5f", "bce10a1b2c3d4e5f")
UPSTREAM_TRACE = "0af7651916cd43dd8448eb211c80319c"
UPSTREAM = f"00-{UPSTREAM_TRACE}-b7ad6b7169203331-01"
ROUTING = {"tenant_id": "t1", "workspace_id": "ws1", "application_id": "app1"}


class _Counting(IdGenerator):
    """Counts up behind a hex digit, so an id says which generator made it, and in
    what order."""

    def __init__(self, prefix):
        self._prefix = prefix
        self.spans = 0
        self.traces = 0

    def generate_span_id(self):
        self.spans += 1
        return int(_span(self._prefix, self.spans), 16)

    def generate_trace_id(self):
        self.traces += 1
        return int(_trace(self._prefix, self.traces), 16)


def _span(prefix, n):
    return prefix + str(n).zfill(15)


def _trace(prefix, n):
    return prefix + str(n).zfill(31)


def _ids(of):
    """The trace id and span id of a trace's or a span's own span."""
    _, trace_id, span_id, _ = of.handoff_token().split("-")
    return trace_id, span_id


@pytest.fixture
def client():
    made = []

    # The spans are never ended, so nothing is sent to the address.
    def make(id_generator=None, **options):
        dh = DarkhuntTelemetry(
            **ROUTING,
            internal=True,
            base_url="http://127.0.0.1:9",
            id_generator=id_generator,
            **options,
        )
        made.append(dh)
        return dh

    yield make
    for dh in made:
        dh.shutdown()


def test_makes_the_ids_of_the_trace_and_of_every_span_in_it(client):
    trace = client(_Counting("a")).trace()
    generation = trace.generation("model call")
    tool = generation.span("tool")

    assert _ids(trace) == (_trace("a", 1), _span("a", 1))
    assert _ids(generation) == (_trace("a", 1), _span("a", 2))
    assert _ids(tool) == (_trace("a", 1), _span("a", 3))


def test_ids_stay_random_when_it_is_not_given(client):
    dh = client()
    one, two = _ids(dh.trace()), _ids(dh.trace())
    assert one[0] != two[0]
    assert one[1] != two[1]


def test_a_token_names_the_trace_and_the_generator_the_steps_under_it(client):
    dh = client(_Counting("a"))
    trace = dh.trace(token=trace_token(SEED))
    step = trace.span("step")

    assert _ids(trace) == SEED_IDS
    assert _ids(step) == (SEED_IDS[0], _span("a", 1))
    assert _ids(dh.trace()) == (_trace("a", 1), _span("a", 2))


def test_a_token_nested_under_its_upstream_leaves_no_id_behind(client):
    # OpenTelemetry asks for no trace id then, so the token's is left over.
    dh = client(_Counting("a"))
    nested = dh.trace(token=trace_token(SEED, UPSTREAM), handoff_from=[UPSTREAM])

    assert _ids(nested) == (UPSTREAM_TRACE, SEED_IDS[1])
    assert _ids(dh.trace()) == (_trace("a", 1), _span("a", 1))


def test_makes_the_ids_of_the_steps_of_a_joined_trace(client):
    share = client(_Counting("a")).join_trace(trace_token(SEED))
    assert _ids(share.span("step")) == (SEED_IDS[0], _span("a", 1))


def test_belongs_to_its_own_client(client):
    a, b, plain = client(_Counting("a")), client(_Counting("b")), client()
    trace_a = a.trace()
    trace_b = b.trace(token=trace_token(SEED))

    assert _ids(trace_a.span("step")) == (_trace("a", 1), _span("a", 2))
    assert _ids(trace_b.span("step")) == (SEED_IDS[0], _span("b", 1))
    assert _ids(b.trace()) == (_trace("b", 1), _span("b", 2))
    assert _ids(plain.trace())[0][1:20] != "0" * 19


def test_is_not_used_by_a_tracer_the_client_did_not_build(client, mem):
    own = _Counting("a")
    client(own, enabled=False).trace().span("step")
    client(own)
    Trace(mem.tracer, **ROUTING).span("step")

    assert (own.traces, own.spans) == (0, 0)
