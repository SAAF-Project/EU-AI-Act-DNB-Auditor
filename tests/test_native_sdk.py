"""Exercise the installed SDK and its structured-output parser with no network."""

import json
from pathlib import Path

import anthropic
import httpx2
import pytest

from auditor import __main__ as cli
from auditor.guard import AuditTrail, verify_trail
from auditor.llm import ClaudeLLM, LLMError
from auditor.models import Assessment, Classification
from test_auditor import SAMPLE
from test_bounded_evidence import LocalModel, QUOTE, audit_folder, record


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



TRAIL_KEY = "local-fixture-key-0123456789"
TOOL_BLOCK = {"type": "tool_use", "id": "fixture", "name": "unsolicited_tool", "input": {}}
THINKING_BLOCK = {"type": "thinking", "thinking": "synthetic metadata", "signature": "fixture"}
FALLBACK_BLOCK = {
    "type": "fallback",
    "from": {"model": "claude-fixture-first"},
    "to": {"model": "claude-fixture-second"},
    "trigger": {"type": "refusal"},
}


@pytest.fixture
def native_audit(native_client, monkeypatch):
    monkeypatch.setenv("AUDITOR_TRAIL_KEY", TRAIL_KEY)

    def install(*, article="Fixture classification", assessment_metadata=()):
        classification = LocalModel(triggers=[{"article": article, "trigger_quote": QUOTE}]).classification
        assessment = Assessment(assessments=[record("AIA-ART4")])
        payloads = iter([
            response(classification.model_dump_json()),
            response(content=[*assessment_metadata, {"type": "text", "text": assessment.model_dump_json()}]),
        ])

        def handler(request):
            body = json.loads(request.content)
            assert "tools" not in body
            return send(next(payloads))(request)

        native_client(handler)

    return install


def assert_failed_package(out):
    assert sorted(p.name for p in out.iterdir()) == ["trail.jsonl"]
    trail = out / "trail.jsonl"
    ok, message = verify_trail(trail, TRAIL_KEY.encode())
    assert ok and "closed with status 'failed'" in message
    records = [json.loads(line)["record"] for line in trail.read_text().splitlines()]
    assert any(record["event"] == "run_failed" for record in records)
    assert any(record["event"] == "run_start" for record in records)


def assert_completed_package(out):
    assert sorted(p.name for p in out.iterdir()) == ["assessment.json", "findings.json", "report.md", "trail.jsonl"]
    report = (out / "report.md").read_text()
    head_line = next(line for line in report.splitlines() if "Audit trail head (HMAC" in line)
    head = head_line.split("`")[1]
    ok, message = verify_trail(out / "trail.jsonl", TRAIL_KEY.encode(), expected_head=head)
    assert ok and "closed with status 'completed'" in message
    return json.loads((out / "assessment.json").read_text())


@pytest.mark.parametrize("metadata", [(), (THINKING_BLOCK,), (FALLBACK_BLOCK,), ({"type": "redacted_thinking", "data": "opaque"},)])
def test_native_cli_valid_response_and_information_blocks_publish_draft(native_audit, audit_folder, tmp_path, metadata):
    native_audit(assessment_metadata=metadata)
    out = tmp_path / "completed"
    assert cli.main(["run", str(audit_folder), "--out", str(out)]) == 0
    result = assert_completed_package(out)
    assert result["verdict"] == "NO GAPS DETECTED - requires auditor review"
    assert result["classification"]["triggers"][0]["article"] == "Fixture classification"


def test_native_cli_unsolicited_tool_and_valid_text_fail_without_outputs(native_audit, audit_folder, tmp_path):
    native_audit(assessment_metadata=(TOOL_BLOCK,))
    out = tmp_path / "blocked"
    assert cli.main(["run", str(audit_folder), "--out", str(out)]) == 1
    assert_failed_package(out)


def test_native_cli_blank_article_remains_inconclusive(native_audit, audit_folder, tmp_path):
    native_audit(article="   ")
    out = tmp_path / "inconclusive"
    assert cli.main(["run", str(audit_folder), "--out", str(out)]) == 0
    result = assert_completed_package(out)
    assert result["verdict"] == "INCONCLUSIVE"
    assert result["classification"]["triggers"] == []
    assert any("article" in note for note in result["classification_notes"])


@pytest.mark.parametrize("failure_stage", ["render", "write", "publish", "trail-close"])
def test_native_cli_failed_publication_keeps_failed_trail_and_accepts_fresh_run(
    native_audit, audit_folder, tmp_path, monkeypatch, capsys, failure_stage,
):
    native_audit()
    out = tmp_path / "interrupted"
    original_write = Path.write_text
    original_replace = Path.replace
    original_trail_write = AuditTrail._write_entry

    def broken_render(_):
        raise OSError("report rendering fixture")

    def broken_write(path, *args, **kwargs):
        if path.name == "report.md":
            original_write(path, "partial synthetic report", encoding="utf-8")
            raise OSError("report write fixture")
        return original_write(path, *args, **kwargs)

    def broken_publish(path, target):
        if target.name == "report.md":
            raise OSError("report publication fixture")
        return original_replace(path, target)

    def broken_completion(trail, line, mac):
        entry = json.loads(line)["record"]
        if entry["event"] == "run_end" and entry["data"]["status"] == "completed":
            raise OSError("trail completion fixture")
        return original_trail_write(trail, line, mac)

    with monkeypatch.context() as broken:
        if failure_stage == "render":
            broken.setattr(cli, "render", broken_render)
        elif failure_stage == "write":
            broken.setattr(Path, "write_text", broken_write)
        elif failure_stage == "publish":
            broken.setattr(Path, "replace", broken_publish)
        else:
            broken.setattr(AuditTrail, "_write_entry", broken_completion)
        assert cli.main(["run", str(audit_folder), "--out", str(out)]) == 1
    assert "no verdict produced (OSError)" in capsys.readouterr().err
    assert_failed_package(out)
    with pytest.raises(SystemExit, match="not empty"):
        cli.main(["run", str(audit_folder), "--out", str(out)])
    assert_failed_package(out)

    native_audit()
    fresh = tmp_path / "fresh"
    assert cli.main(["run", str(audit_folder), "--out", str(fresh)]) == 0
    assert assert_completed_package(fresh)["verdict"] == "NO GAPS DETECTED - requires auditor review"


class BrokenCompletionAppend:
    """Fault the real writer once, after the completed record has started writing."""

    def __init__(self, fault, original_open):
        self.fault = fault
        self.original_open = original_open
        self.before = None
        self.partial = None
        self.block_restore = False

    def open(self, path, mode="r", *args, **kwargs):
        if path.name == "trail.jsonl" and mode == "r+b" and self.block_restore:
            raise PermissionError("synthetic restore failure")
        file = self.original_open(path, mode, *args, **kwargs)
        if path.name != "trail.jsonl" or mode not in {"a", "ab"} or self.before is not None:
            return file

        fault = self

        class Writer:
            completion = False

            def __enter__(self):
                file.__enter__()
                return self

            def __exit__(self, *error):
                result = file.__exit__(*error)
                if self.completion and fault.fault == "close":
                    raise OSError("synthetic close failure")
                return result

            def __getattr__(self, name):
                return getattr(file, name)

            def write(self, data):
                entry = json.loads(data)["record"]
                if entry["event"] != "run_end" or entry["data"]["status"] != "completed":
                    return file.write(data)
                self.completion = True
                fault.before = path.read_bytes()
                if fault.fault in {"short-raise", "short-return"}:
                    fault.partial = data[:17] if isinstance(data, bytes) else data[:17].encode()
                    count = file.write(data[:17])
                    file.flush()
                    if fault.fault == "short-raise":
                        raise OSError("synthetic partial append")
                    return count
                return file.write(data)

            def flush(self):
                file.flush()
                if self.completion and fault.fault == "flush":
                    raise OSError("synthetic flush failure")

        return Writer()


@pytest.mark.parametrize("fault", ["short-raise", "short-return", "flush", "close"])
def test_native_cli_recovers_short_or_uncertain_completion_append(native_audit, audit_folder, tmp_path, monkeypatch, fault):
    native_audit()
    out = tmp_path / "interrupted-append"
    broken = BrokenCompletionAppend(fault, Path.open)
    patch_open = broken.open
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", lambda path, *args, **kwargs: patch_open(path, *args, **kwargs))
        assert cli.main(["run", str(audit_folder), "--out", str(out)]) == 1
    assert broken.before is not None
    assert_failed_package(out)
    history = (out / "trail.jsonl").read_bytes()
    assert history.startswith(broken.before)
    recovered = [json.loads(line)["record"] for line in history[len(broken.before):].splitlines()]
    assert [entry["event"] for entry in recovered] == ["run_failed", "run_end"]
    assert recovered[-1]["data"]["status"] == "failed"

    native_audit()
    fresh = tmp_path / "completed-after-append-failure"
    assert cli.main(["run", str(audit_folder), "--out", str(fresh)]) == 0
    assert assert_completed_package(fresh)["verdict"] == "NO GAPS DETECTED - requires auditor review"
    snapshot = {path.name: path.read_bytes() for path in fresh.iterdir()}
    with pytest.raises(SystemExit, match="not empty"):
        cli.main(["run", str(audit_folder), "--out", str(fresh)])
    assert {path.name: path.read_bytes() for path in fresh.iterdir()} == snapshot


def test_native_cli_discloses_and_preserves_trail_when_partial_append_cannot_be_restored(
    native_audit, audit_folder, tmp_path, monkeypatch, capsys,
):
    native_audit()
    out = tmp_path / "unrestorable-append"
    broken = BrokenCompletionAppend("short-raise", Path.open)
    broken.block_restore = True
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "open", lambda path, *args, **kwargs: broken.open(path, *args, **kwargs))
        assert cli.main(["run", str(audit_folder), "--out", str(out)]) == 1
    assert "could not restore the audit trail" in capsys.readouterr().err.lower()
    assert sorted(path.name for path in out.iterdir()) == ["trail.jsonl"]
    assert (out / "trail.jsonl").read_bytes() == broken.before + broken.partial
    assert not verify_trail(out / "trail.jsonl", TRAIL_KEY.encode())[0]
