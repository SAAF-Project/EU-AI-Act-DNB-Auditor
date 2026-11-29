"""Exercise the installed SDK and its structured-output parser with no network."""

import json

import anthropic
import httpx2
import pytest

from auditor import __main__ as cli
from auditor.llm import ClaudeLLM, LLMError
from auditor.models import Assessment, Classification
from test_auditor import SAMPLE


SYNTHETIC_MODEL = "claude-local-fixture"


def response(text='{"assessments":[]}', stop_reason="end_turn", **changes):
    return {
        "id": "msg_local",
        "type": "message",
        "role": "assistant",
        "model": SYNTHETIC_MODEL,
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 7},
        **changes,
    }


@pytest.fixture
def native_client(monkeypatch):
    original = anthropic.Anthropic
    clients = []

    def install(handler):
        def construct(**kwargs):
            client = original(
                api_key="fixture-key",
                base_url="https://auditor-sdk.invalid",
                max_retries=0,
                http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
                **kwargs,
            )
            clients.append(client)
            return client

        monkeypatch.setattr(anthropic, "Anthropic", construct)

    yield install
    for client in clients:
        client.close()


def send(payload, status=200):
    return lambda request: httpx2.Response(status, headers={"request-id": "req_local"}, json=payload)


def test_native_structured_response_round_trip(native_client):
    def handler(request):
        assert request.method == "POST" and request.url.path == "/v1/messages"
        assert "server-side-fallback-2026-07-01" in request.headers["anthropic-beta"]
        body = json.loads(request.content)
        assert body["fallbacks"] == "default"
        assert body["model"] == SYNTHETIC_MODEL and body["max_tokens"] == 16000
        assert body["messages"] == [{"role": "user", "content": "local user"}]
        assert body["output_config"]["effort"] == "high"
        assert "assessments" in body["output_config"]["format"]["schema"]["properties"]
        return send(response())(request)

    native_client(handler)
    output, meta = ClaudeLLM(model=SYNTHETIC_MODEL).call("local system", "local user", Assessment)
    assert isinstance(output, Assessment) and output.assessments == []
    assert (meta.model, meta.request_id, meta.stop_reason) == (SYNTHETIC_MODEL, "req_local", "end_turn")
    assert (meta.input_tokens, meta.output_tokens) == (11, 7)


@pytest.mark.parametrize(("payload", "message"), [
    (response(stop_reason="refusal"), "refusal"),
    (response(stop_reason="max_tokens"), "max_tokens"),
    (response(stop_reason="pause_turn"), "did not complete"),
    (response(stop_reason=None), "did not complete"),
    (response(text="{"), "expected schema"),
    (response(text='{"assessments":[]} stale'), "expected schema"),
    (response(text='{"invented":[],"assessments":[]}'), "expected schema"),
    (response(text='{"assessments":[],"assessments":[]}'), "unique fields"),
    (response(text='{"assessments":[{"criterion_id":"A","status":"passed"}]}'), "expected schema"),
    (response(content=[]), "expected schema"),
    (response(content=[{"type": "text", "text": '{"assessments":[]}'}] * 2), "expected schema"),
    (response(usage=None), "expected schema"),
])
def test_native_malformed_or_unfinished_response_fails_closed(native_client, payload, message):
    native_client(send(payload))
    with pytest.raises(LLMError, match=message):
        ClaudeLLM(model=SYNTHETIC_MODEL).call("local system", "local user", Assessment)


@pytest.mark.parametrize(("status", "message"), [(401, "Authentication"), (429, "Rate limited"), (503, "API error 503")])
def test_native_http_failure_hides_provider_body(native_client, status, message):
    sample = "private body marker"
    native_client(send({"type": "error", "error": {"type": "sample_error", "message": sample}}, status))
    with pytest.raises(LLMError, match=message) as caught:
        ClaudeLLM().call("local system", "local user", Assessment)
    assert sample not in str(caught.value)


def test_native_model_schema_rejects_coercion():
    from test_auditor import _cls

    classification = _cls().model_dump()
    classification["fria_required"] = "yes"
    with pytest.raises(ValueError):
        Classification.model_validate(classification)


def test_native_invalid_response_cli_writes_failed_trail_only(native_client, monkeypatch, tmp_path, capsys):
    native_client(send(response(text='{"input":"private payload marker"}')))
    monkeypatch.setenv("AUDITOR_TRAIL_KEY", "local-fixture-key-0123456789")
    out = tmp_path / "out"
    assert cli.main(["run", str(SAMPLE), "--out", str(out)]) == 1
    assert sorted(p.name for p in out.iterdir()) == ["trail.jsonl"]
    trail = out / "trail.jsonl"
    assert "private payload marker" not in trail.read_text()
    assert "private payload marker" not in capsys.readouterr().err
    assert cli.main(["verify-trail", str(trail)]) == 0
    assert "closed with status 'failed'" in capsys.readouterr().out
