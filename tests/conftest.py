"""Shared test fixtures — an in-memory OTel tracer to inspect emitted spans."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from darkhunt_telemetry.guard import reset_config

#: What the masking rule of ``_Verify.mask`` finds, and what stands there instead.
CARD = "4111 1111 1111 1111"
MARKER = "[CREDIT_CARD]"


class _Mem:
    def __init__(self):
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.tracer = self.provider.get_tracer("test")

    def spans(self):
        return list(self.exporter.get_finished_spans())

    def by_name(self, name):
        return [s for s in self.spans() if s.name == name]


@pytest.fixture
def mem():
    m = _Mem()
    yield m
    m.provider.shutdown()


class _Verify:
    """A /verify stand-in: records each request and answers from ``rules``,
    a ``{(stage, tool): response}`` map (ALLOW when absent). A response may be a
    function of the request's body."""

    def __init__(self):
        self.requests: list = []
        self.rules: dict = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append(
                    {"path": self.path, "headers": dict(self.headers), "body": body}
                )
                answer = stub.rules.get(
                    (body["stage"], (body.get("tool") or {}).get("name", "")), {"decision": "ALLOW"}
                )
                if callable(answer):
                    answer = answer(body)
                payload = json.dumps({"stage": body["stage"], "failed": False, **answer}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def deny(self, stage, tool, rule="No sending outside the care team"):
        self.rules[(stage, tool)] = {
            "decision": "DENY",
            "matchedRules": [{"ruleId": "r-1", "ruleName": rule, "action": "DENY"}],
        }

    def require_approval(self, stage, tool, also_denied=False):
        """Denied by a rule that asks for approval, and by an outright deny too
        when ``also_denied``."""
        matched = [
            {
                "ruleId": "r-3",
                "ruleName": "Refunds need approval",
                "action": "DENY",
                "requiresApproval": True,
            }
        ]
        if also_denied:
            matched.append({"ruleId": "r-1", "ruleName": "No refunds", "action": "DENY"})
        self.rules[(stage, tool)] = {"decision": "DENY", "matchedRules": matched}

    def approved(self, stage, tool):
        """Allowed because an approval let the call past a rule that asks for one."""
        self.rules[(stage, tool)] = {
            "decision": "ALLOW",
            "matchedRules": [{"ruleId": "r-4", "ruleName": "Maria approved", "action": "ALLOW"}],
            "exceptedRules": [
                {
                    "ruleId": "r-3",
                    "ruleName": "Refunds need approval",
                    "exceptionRuleId": "r-4",
                    "exceptionRuleName": "Maria approved",
                    "expiresAt": "2026-12-06T18:00:00Z",
                }
            ],
        }

    def mask(self, stage, tool, rule="Mask card numbers"):
        """A rule that masks ``CARD``, as the guardrail manager answers it: with the
        masked content for a caller that uses it, DENY for any other, and nothing
        without a card."""
        key = {"TOOL_CALL": "arguments", "TOOL_RESULT": "result"}.get(stage, "messages")

        def answer(body):
            text = json.dumps(body["messages"] if key == "messages" else body["tool"][key])
            found = text.count(CARD)
            if not found:
                return {"decision": "ALLOW"}
            decision = "ALLOW" if body.get("acceptsMasked") is True else "DENY"
            matched = [{"ruleId": "r-5", "ruleName": rule, "action": decision, "masks": True}]
            if decision == "DENY":
                return {"decision": decision, "matchedRules": matched}
            masked = {
                key: json.loads(text.replace(CARD, MARKER)),
                "findings": {"credit_card": found},
            }
            return {"decision": decision, "matchedRules": matched, "masked": masked}

        self.rules[(stage, tool)] = answer

    def stages(self):
        return [
            (r["body"]["stage"], (r["body"].get("tool") or {}).get("name", ""))
            for r in self.requests
        ]


@pytest.fixture
def verify():
    v = _Verify()
    yield v
    v.server.shutdown()
    reset_config()
