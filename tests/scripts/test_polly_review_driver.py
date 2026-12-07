"""Verify that CI review input and model replies never become executable capabilities."""

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml

from dev import polly_review
from omnigent.databricks_ai_gateway import REQUEST_TAGS_HEADER

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", ("example.test",)
    )
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    monkeypatch.setenv("OMNIGENT_CI_PIPELINE", "polly-review")
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://gateway.example.test/serving-endpoints")
    monkeypatch.setenv("LLM_API_KEY", "test-model-key")
    monkeypatch.setenv("GH_TOKEN", "test-publisher-token")
    requests = []
    responses = []

    def send(request):
        requests.append(request)
        return responses.pop(0)

    client_class = httpx.AsyncClient

    def client(**options):
        assert options["follow_redirects"] is False
        assert options["trust_env"] is False
        return client_class(transport=httpx.MockTransport(send), **options)

    monkeypatch.setattr(polly_review.httpx, "AsyncClient", client)
    return requests, responses


def text_response(provider, text):
    if provider == "anthropic":
        body = {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}
    else:
        body = {
            "status": "completed",
            "output": [
                {"type": "reasoning"},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": text}],
                },
            ],
        }
    return httpx.Response(200, json=body)


async def test_independent_reviews_and_synthesis_have_only_text_and_gateway_auth(gateway):
    requests, responses = gateway
    responses.extend(
        [
            text_response("anthropic", "First independent review"),
            text_response("openai", "Second independent review"),
            text_response("openai", "## Summary\nReconciled review"),
        ]
    )
    content = json.dumps({"frozen_diff": "+example", "linked_issue": "Review this change."})
    result = await polly_review.review(content, "claude-review", "openai-review")
    assert result == "## Summary\nReconciled review"
    assert len(requests) == 3
    assert {request.url.host for request in requests} == {"gateway.example.test"}
    assert [request.url.path for request in requests] == [
        "/ai-gateway/anthropic/v1/messages",
        "/ai-gateway/codex/v1/responses",
        "/ai-gateway/codex/v1/responses",
    ]
    for request in requests:
        assert request.headers["Authorization"] == "Bearer test-model-key"
        assert json.loads(request.headers[REQUEST_TAGS_HEADER])["pipeline"] == "polly-review"
        payload = json.loads(request.content)
        assert not payload.get("tools")
        assert "test-model-key" not in request.content.decode()
        assert "test-publisher-token" not in str(request.headers) + request.content.decode()
    assert json.loads(requests[0].content)["messages"][0]["content"] == content
    assert json.loads(requests[1].content)["input"][0]["content"] == content
    synthesis = json.loads(json.loads(requests[2].content)["input"][0]["content"])
    assert synthesis["review_input"] == json.loads(content)
    assert synthesis["independent_reviews"] == [
        "First independent review",
        "Second independent review",
    ]


@pytest.mark.parametrize(
    "provider,body",
    [
        ("anthropic", {"stop_reason": "tool_use", "content": []}),
        ("anthropic", {"stop_reason": "max_tokens", "content": []}),
        ("anthropic", {"stop_reason": "end_turn", "content": [{"type": "tool_use"}]}),
        ("openai", {"status": "incomplete", "output": []}),
        ("openai", {"status": "completed", "output": [{"type": "function_call"}]}),
        ("openai", {"status": "completed", "output": [{"type": "mcp_call"}]}),
        ("openai", {"status": "completed", "output": []}),
    ],
)
async def test_non_text_or_incomplete_model_output_fails_closed(gateway, provider, body):
    requests, responses = gateway
    responses.append(httpx.Response(200, json=body))
    with pytest.raises(ValueError):
        await polly_review.model_review(provider, "review-model", "Review data")
    assert len(requests) == 1


@pytest.mark.parametrize("status", [302, 429, 503, 529])
async def test_redirects_are_not_followed_and_capacity_is_reported(gateway, status):
    requests, responses = gateway
    responses.append(httpx.Response(status, headers={"Location": "https://other.example.test"}))
    error = httpx.HTTPStatusError if status == 302 else RuntimeError
    with pytest.raises(error):
        await polly_review.model_review("openai", "review-model", "Review data")
    assert len(requests) == 1


async def test_review_budget_and_missing_configuration_fail_before_network(gateway, monkeypatch):
    requests, _ = gateway
    with pytest.raises(ValueError, match="models must be configured"):
        await polly_review.model_review("openai", "", "Review data")
    monkeypatch.setattr(polly_review, "MAX_INPUT_BYTES", 2)
    with pytest.raises(ValueError, match="input budget"):
        await polly_review.model_review("openai", "review-model", "éé")
    assert not requests


@pytest.mark.posix_only
def test_source_context_uses_indexed_regular_files_and_excludes_credentials(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    source = checkout / "app.py"
    source.write_text("print('trusted source')\n")
    private = tmp_path / "private.txt"
    private.write_text("test-private-value")
    (checkout / "secret-link").symlink_to(private)
    (checkout / ".databrickscfg").write_text("test-untracked-credential")
    subprocess.run(["git", "add", "app.py", "secret-link"], cwd=checkout, check=True)
    source.write_text("unstaged content must not be read")
    paths = [
        "app.py",
        "secret-link",
        "../private.txt",
        str(private),
        ".databrickscfg",
        ".git/config",
    ]
    assert polly_review.review_context(checkout, paths) == {"app.py": "print('trusted source')\n"}
    monkeypatch.setattr(polly_review, "MAX_CONTEXT_BYTES", 2)
    assert "Source omitted" in polly_review.review_context(checkout, paths)["app.py"]


def test_driver_sanitizes_provider_errors(tmp_path, monkeypatch, capsys):
    for name, text in {"prompt": "Review", "diff": "+example", "stats": '{"files": []}'}.items():
        (tmp_path / name).write_text(text)
    monkeypatch.setattr(polly_review, "review_context", lambda *_: {})
    monkeypatch.setenv("OMNIGENT_POLLY_ANTHROPIC_MODEL", "claude-review")
    monkeypatch.setenv("OMNIGENT_POLLY_MODEL", "openai-review")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "review",
            "--prompt",
            str(tmp_path / "prompt"),
            "--diff",
            str(tmp_path / "diff"),
            "--stats",
            str(tmp_path / "stats"),
        ],
    )

    async def failed(*_):
        raise RuntimeError("provider repeated test-model-key and private request data")

    monkeypatch.setattr(polly_review, "review", failed)
    with pytest.raises(SystemExit, match="Polly review failed: RuntimeError") as error:
        polly_review.main()
    assert "test-model-key" not in str(error.value) + capsys.readouterr().out


def test_workflow_has_no_agent_or_persisted_credentials_and_mints_token_after_review():
    workflow = yaml.safe_load((ROOT / ".github/workflows/polly-review.yml").read_text())
    steps = workflow["jobs"]["review"]["steps"]
    reviewer = next(step for step in steps if step.get("id") == "polly")
    token = next(step for step in steps if step.get("id") == "app-token")
    scan = next(
        step
        for step in steps
        if step.get("name") == "Scan review output for secrets before posting"
    )
    publisher = next(step for step in steps if step.get("id") == "publish")
    assert steps.index(reviewer) < steps.index(scan) < steps.index(token) < steps.index(publisher)
    assert "python -m dev.polly_review" in reviewer["run"]
    assert "GH_TOKEN" not in reviewer["env"]
    assert token["with"]["permission-pull-requests"] == "write"
    assert {key for key in token["with"] if key.startswith("permission-")} == {
        "permission-pull-requests"
    }
    assert token["with"]["repositories"] == "${{ github.event.repository.name }}"
    assert not any("omnigent run" in step.get("run", "") for step in steps)
    assert not any(".databrickscfg" in step.get("run", "") for step in steps)
    assert not any("LLM_API_KEY=" in step.get("run", "") for step in steps)
