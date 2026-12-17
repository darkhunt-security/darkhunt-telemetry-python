"""``model_provider`` on a generation: who served the model, sent as
``gen_ai.provider.name``, which the backend shows and prices by."""

from __future__ import annotations

from darkhunt_telemetry.trace import Trace

PROVIDER = "gen_ai.provider.name"


def _trace(mem) -> Trace:
    return Trace(
        mem.tracer, tenant_id="t", workspace_id="w", application_id="a", assessment_run_id="run-1"
    )


def _attributes(mem):
    (span,) = mem.by_name("answer")
    return span.attributes


def test_sent_when_given_at_the_start(mem):
    _trace(mem).generation("answer", model="claude-opus-5", model_provider="anthropic").end()
    attrs = _attributes(mem)
    assert attrs[PROVIDER] == "anthropic"
    assert attrs["gen_ai.request.model"] == "claude-opus-5"


def test_sent_when_given_to_an_active_generation(mem):
    with _trace(mem).start_active_generation("answer", model_provider="gcp.vertex_ai"):
        pass
    assert _attributes(mem)[PROVIDER] == "gcp.vertex_ai"


def test_sent_when_given_to_update(mem):
    _trace(mem).generation("answer").update(model_provider="aws.bedrock").end()
    assert _attributes(mem)[PROVIDER] == "aws.bedrock"


def test_sent_when_given_to_end_and_replaces_an_earlier_one(mem):
    generation = _trace(mem).generation("answer", model_provider="openai")
    generation.end(model="gpt-5", model_provider="azure.ai.openai")
    assert _attributes(mem)[PROVIDER] == "azure.ai.openai"


def test_survives_an_update_and_an_end_that_do_not_name_it(mem):
    generation = _trace(mem).generation("answer", model_provider="anthropic")
    generation.update(model="claude-opus-5").end(usage={"input_tokens": 1})
    assert _attributes(mem)[PROVIDER] == "anthropic"


def test_absent_when_not_given(mem):
    _trace(mem).generation("answer", model="claude-opus-5").update().end(model="gpt-5")
    assert PROVIDER not in _attributes(mem)


def test_absent_when_given_empty(mem):
    _trace(mem).generation("answer", model_provider="").end(model_provider="")
    assert PROVIDER not in _attributes(mem)
