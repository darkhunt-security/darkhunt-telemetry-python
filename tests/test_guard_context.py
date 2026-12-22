"""What the caller says about the situation, sent with every guard check."""

from __future__ import annotations

import json
import warnings

import pytest

from darkhunt_telemetry import DarkhuntTelemetry, trace_token
from darkhunt_telemetry.guard import GuardConfig, check_output, configure_guard, guard
from darkhunt_telemetry.guard import decorator as guard_decorator
from darkhunt_telemetry.trace import Trace


def _configure(verify, **kw):
    kw.setdefault("mode", "enforce")
    kw.setdefault("fail", "open")
    return configure_guard(GuardConfig(url=verify.url, api_key="dh-test", **kw))


def _trace(mem, **kw):
    return Trace(
        mem.tracer, name="agent", tenant_id="t1", workspace_id="ws1", application_id="app1", **kw
    )


@guard
def lookup(name: str) -> str:
    return name


def _sent(verify):
    return [r["body"].get("context") for r in verify.requests]


def test_what_the_run_says_is_sent_with_every_check_and_not_recorded(mem, verify):
    _configure(verify)
    t = _trace(mem)
    with t.activate():
        lookup("a")
        t.update(context={"conversation": "channel", "ticket": 7, "urgent": False})
        lookup("a")
        check_output("a")
        t.update(context={})
        check_output("a")
    t.end()
    said = {"conversation": "channel", "ticket": 7, "urgent": False}
    assert _sent(verify) == [None, None, said, said, said, None]
    assert t.guard_context == {}
    assert "channel" not in json.dumps([dict(s.attributes) for s in mem.spans()], default=str)


def test_the_client_takes_it_for_a_run_and_for_a_share_of_one(verify):
    _configure(verify)
    dh = DarkhuntTelemetry(enabled=False, tenant_id="t1", workspace_id="ws1", application_id="app1")
    with dh.trace("agent", context={"conversation": "direct_message"}).activate():
        check_output("a")
    with dh.join_trace(
        trace_token("0123456789abcdef" * 2), context={"conversation": "channel"}
    ).activate():
        check_output("a")
    assert _sent(verify) == [{"conversation": "direct_message"}, {"conversation": "channel"}]


def test_the_configured_context_is_used_when_the_run_says_nothing(mem, verify):
    _configure(verify, context={"environment": "production"}, tenant_id="t1")
    check_output("no run")
    with _trace(mem).activate():
        check_output("a run that says nothing")
    with _trace(mem, context={"conversation": "channel"}).activate():
        check_output("a run's own replaces it whole")
    assert _sent(verify) == [
        {"environment": "production"},
        {"environment": "production"},
        {"conversation": "channel"},
    ]


@pytest.mark.parametrize(
    ("given", "sent"),
    [
        ({"1st": "x", "a b": "x", "": "x", 5: "x", "n" * 65: "x", "ok": "x"}, {"ok": "x"}),
        ({"a": "x" * 257, "b": "\U0001f511" * 129, "c": "\ud800", "ok": "x" * 256}, "ok"),
        ({"a": float("nan"), "b": object(), "c": [], "d": {"x": 1}, "ok": 1.5}, {"ok": 1.5}),
        ({"ok": ["a", object(), 1]}, {"ok": ["a", 1]}),
        ({"ok": list(range(25))}, {"ok": list(range(20))}),
        ({f"n{i}": i for i in range(25)}, {f"n{i}": i for i in range(20)}),
        ("channel", None),
    ],
)
def test_what_the_check_would_be_refused_for_is_left_out_with_a_warning(mem, verify, given, sent):
    _configure(verify)
    guard_decorator._warned.discard("context")
    with _trace(mem, context=given).activate():
        with pytest.warns(UserWarning, match="part of the context was not sent"):
            check_output("a")
    if sent == "ok":
        sent = {"ok": given["ok"]}
    assert _sent(verify) == [sent]


def test_what_is_within_the_limits_is_sent_without_a_warning(mem, verify):
    _configure(verify)
    guard_decorator._warned.discard("context")
    given = {"n" + "x" * 63: "\U0001f511" * 128, "a.b-c_1": ("x", 2, True), "unsaid": None}
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with _trace(mem, context=given).activate():
            check_output("a")
    assert not [w for w in caught if "context" in str(w.message)]
    assert _sent(verify) == [{"n" + "x" * 63: "\U0001f511" * 128, "a.b-c_1": ["x", 2, True]}]
