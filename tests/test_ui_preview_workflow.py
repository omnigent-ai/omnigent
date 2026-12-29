import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(".github/workflows")
WORKFLOW = (WORKFLOWS / "ui-preview.yml").read_text()
DEPLOY_WORKFLOW = yaml.safe_load(WORKFLOW)
JOBS = DEPLOY_WORKFLOW["jobs"]
DEPLOY_JOB = JOBS["deploy"]
PROVISION_STEP = next(step for step in DEPLOY_JOB["steps"] if step.get("id") == "app")
PREVIEW_HEAD = {"repo": {"id": 2}, "ref": "topic/preview", "sha": "a" * 40}
APP_NAME = "omnigent-ui-preview-pr-123"
APP_DESCRIPTION = "https://github.com/omnigent-ai/omnigent/pull/123"
APP_CREATOR = "preview-deployer"
APP_URL = "https://preview.example.com"

Reply = tuple[str, object, int]


def test_preview_build_runs_in_pr_scope_without_shared_caches() -> None:
    workflow = yaml.safe_load((WORKFLOWS / "ui-preview-build.yml").read_text())
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"pull_request", "push"}
    assert {"labeled", "synchronize"} <= set(triggers["pull_request"]["types"])
    assert triggers["push"]["branches"] == ["main"]
    assert "web/**" in triggers["push"]["paths"]
    gate = workflow["jobs"]["gate"]
    assert gate["uses"] == "./.github/workflows/security-gate.yml"
    assert "contains(github.event.pull_request.labels.*.name, 'ui-preview')" in gate["if"]
    build = workflow["jobs"]["build"]
    assert build["needs"] == "gate"
    assert build["permissions"] == {"contents": "read"}
    assert "secrets." not in str(workflow)
    actions = {step["uses"]: step.get("with", {}) for step in build["steps"] if "uses" in step}
    assert not any(action.startswith(("./", "actions/cache")) for action in actions)
    checkout = next(args for name, args in actions.items() if name.startswith("actions/checkout@"))
    assert checkout["ref"] == "${{ github.event.pull_request.head.sha || github.sha }}"
    assert checkout["persist-credentials"] is False
    assert "allow-unsafe-pr-checkout" not in checkout
    pnpm = next(args for name, args in actions.items() if "/setup-pnpm@" in name)
    assert pnpm["cache"] == ""
    upload = next(
        args for name, args in actions.items() if name.startswith("actions/upload-artifact@")
    )
    assert (
        upload["name"]
        == "app-deploy-${{ github.event.pull_request.number || 'main' }}-${{ github.run_attempt }}"
    )
    for step in build["steps"]:
        if step.get("uses", "").startswith("astral-sh/setup-uv@"):
            assert step["with"]["enable-cache"] is False


def test_preview_deploy_only_consumes_the_selected_build() -> None:
    triggers = DEPLOY_WORKFLOW.get("on", DEPLOY_WORKFLOW.get(True))
    assert "push" not in triggers
    assert triggers["workflow_run"] == {"workflows": ["UI Preview Build"], "types": ["completed"]}
    assert "actions/checkout" not in WORKFLOW
    assert "allow-unsafe-pr-checkout" not in WORKFLOW
    resolve = JOBS["resolve-pr"]
    assert "github.event.workflow_run.event == 'pull_request'" in resolve["if"]
    for job in (resolve, DEPLOY_JOB):
        assert "github.event.workflow_run.conclusion == 'success'" in job["if"]
        assert (
            "github.event.workflow_run.path == '.github/workflows/ui-preview-build.yml'"
            in job["if"]
        )
    assert "github.event.workflow_run.event == 'push'" in DEPLOY_JOB["if"]
    assert "github.event.workflow_run.head_branch == 'main'" in DEPLOY_JOB["if"]
    assert (
        "github.event.workflow_run.head_repository.id == github.event.repository.id"
        in DEPLOY_JOB["if"]
    )
    assert "github.event.workflow_run.event == 'pull_request'" in DEPLOY_JOB["environment"]
    assert "needs.resolve-pr.outputs.trusted != 'true'" in DEPLOY_JOB["environment"]
    assert "'ui-preview-fork'" in DEPLOY_JOB["environment"]
    assert "needs.resolve-pr.outputs.number" in DEPLOY_JOB["if"]
    download = next(
        step
        for step in DEPLOY_JOB["steps"]
        if step.get("uses", "").startswith("actions/download-artifact@")
    )
    assert download["with"]["run-id"] == "${{ github.event.workflow_run.id }}"
    assert download["with"]["name"] == (
        "app-deploy-${{ needs.resolve-pr.outputs.number || 'main' }}-"
        "${{ github.event.workflow_run.run_attempt }}"
    )
    assert DEPLOY_JOB["steps"][0]["id"] == "recheck"
    assert DEPLOY_JOB["steps"][0]["if"] == "github.event.workflow_run.event == 'pull_request'"


@pytest.mark.parametrize(
    ("changes", "trusted"),
    [
        pytest.param({}, False, id="external-fork"),
        pytest.param({"author_association": "MEMBER"}, True, id="maintainer-fork"),
        pytest.param({"base": {"repo": {"id": 2}}}, True, id="same-repo"),
        pytest.param({"state": "closed"}, None, id="closed"),
        pytest.param({"draft": True}, None, id="draft"),
        pytest.param({"labels": []}, None, id="label-removed"),
        pytest.param({"head": PREVIEW_HEAD | {"sha": "b" * 40}}, None, id="new-commit"),
        pytest.param({"head": PREVIEW_HEAD | {"ref": "other"}}, None, id="wrong-branch"),
        pytest.param({"head": PREVIEW_HEAD | {"repo": {"id": 3}}}, None, id="wrong-repo"),
    ],
)
def test_preview_checks_the_live_pr_before_and_after_approval(
    tmp_path: Path, changes: dict, trusted: bool | None
) -> None:
    if not shutil.which("bash") or not shutil.which("jq"):
        pytest.skip("Workflow execution requires bash and jq")

    pr = {
        "number": 123,
        "state": "open",
        "draft": False,
        "labels": [{"name": "ui-preview"}],
        "author_association": "CONTRIBUTOR",
        "head": PREVIEW_HEAD,
        "base": {"repo": {"id": 1}},
        **changes,
    }
    output = tmp_path / "github-output"

    def run(step: dict, response: object) -> subprocess.CompletedProcess[str]:
        # Feed GitHub responses to the real workflow shell without network access.
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", "gh() { cat; }\n" + step["run"]],
            env={
                "PATH": os.environ["PATH"],
                "GITHUB_OUTPUT": str(output),
                "GITHUB_REPOSITORY": "example/project",
                "HEAD_OWNER": "contributor",
                "HEAD_REPO_ID": "2",
                "HEAD_BRANCH": "topic/preview",
                "HEAD_SHA": "a" * 40,
                "PR_NUMBER": "123",
            },
            input=json.dumps(response),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    lookup = run(JOBS["resolve-pr"]["steps"][0], [pr])
    assert lookup.returncode == 0, lookup.stderr
    expected = f"number=123\ntrusted={json.dumps(trusted)}\n" if trusted is not None else ""
    assert output.read_text() == expected
    recheck = run(DEPLOY_JOB["steps"][0], pr)
    assert recheck.returncode == (0 if trusted is not None else 1), recheck.stderr


def _app(state: str = "STARTING", **fields: object) -> dict[str, object]:
    return {
        "id": "app-1",
        "name": APP_NAME,
        "description": APP_DESCRIPTION,
        "creator": APP_CREATOR,
        "compute_status": {"state": state, "message": "Provisioning app dependencies"},
        "url": APP_URL,
        **fields,
    }


def _reply(command: str, output: object = None, code: int = 0) -> Reply:
    return command, output, code


def _run_provision(
    tmp_path: Path, replies: list[Reply]
) -> tuple[subprocess.CompletedProcess[str], list[str], str]:
    if not shutil.which("bash") or not shutil.which("jq"):
        pytest.skip("Workflow execution requires bash and jq")

    for index, (command, output, code) in enumerate(replies):
        (tmp_path / f"{index}.command").write_text(command)
        (tmp_path / f"{index}.output").write_text(
            output if isinstance(output, str) else json.dumps(output)
        )
        (tmp_path / f"{index}.code").write_text(str(code))
    (tmp_path / "index").write_text("0")

    cli = tmp_path / "databricks"
    cli.write_text(
        r"""#!/usr/bin/env bash
set -euo pipefail
index=$(<"$PREVIEW_TEST_DIR/index")
printf '%s\n' "$((index + 1))" > "$PREVIEW_TEST_DIR/index"
printf '%s\n' "$*" >> "$PREVIEW_TEST_DIR/commands"
if [[ ! -f "$PREVIEW_TEST_DIR/$index.command" ]]; then
  echo "Unexpected Databricks call: $*" >&2
  exit 99
fi
expected=$(<"$PREVIEW_TEST_DIR/$index.command")
if [[ "$1 $2" != "apps $expected" ]]; then
  echo "Expected apps $expected, got $*" >&2
  exit 99
fi
code=$(<"$PREVIEW_TEST_DIR/$index.code")
if [[ "$code" == 0 ]]; then
  printf '%s\n' "$(<"$PREVIEW_TEST_DIR/$index.output")"
else
  printf '%s\n' "$(<"$PREVIEW_TEST_DIR/$index.output")" >&2
fi
exit "$code"
"""
    )
    cli.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$PREVIEW_TEST_DIR/sleeps"\n')
    sleep.chmod(0o755)

    env = {key: value for key, value in os.environ.items() if not key.startswith("DATABRICKS_")}
    env.pop("BASH_ENV", None)
    env.update(
        {
            "PATH": f"{tmp_path}{os.pathsep}{env['PATH']}",
            "PREVIEW_TEST_DIR": str(tmp_path),
            "APP_NAME": APP_NAME,
            "APP_DESCRIPTION": APP_DESCRIPTION,
            "DATABRICKS_CLIENT_ID": APP_CREATOR,
            "GITHUB_OUTPUT": str(tmp_path / "github-output"),
        }
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", PROVISION_STEP["run"]],
        env=env,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    commands = (tmp_path / "commands").read_text().splitlines()
    output_path = tmp_path / "github-output"
    output = output_path.read_text() if output_path.exists() else ""
    return result, commands, output


def test_provision_new_app(tmp_path: Path) -> None:
    result, commands, output = _run_provision(
        tmp_path, [_reply("list", []), _reply("create", _app()), _reply("get", _app("ACTIVE"))]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    create = next(command for command in commands if command.startswith("apps create "))
    payload = json.loads(create.split("--json ", 1)[1].split(" --no-wait", 1)[0])
    assert payload == {"name": APP_NAME, "description": APP_DESCRIPTION}
    assert not any(command.startswith("apps delete") for command in commands)


def test_provision_recreates_timed_out_app_after_deletion_finishes(tmp_path: Path) -> None:
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            *[_reply("get", _app())] * 41,
            _reply("delete"),
            _reply("list", [_app()]),
            _reply("list", []),
            _reply("create", _app(id="app-2")),
            _reply("get", _app("ACTIVE", id="app-2", url="https://retry.example.com")),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == "url=https://retry.example.com\n"
    assert "Provisioning app dependencies" in result.stdout
    assert "Provisioning attempt 2/3" in result.stdout
    assert f"apps delete {APP_NAME} --auto-approve" in commands
    assert sum(command.startswith("apps create") for command in commands) == 2
    assert (tmp_path / "sleeps").read_text().splitlines() == ["15"] * 40 + ["3", "15"]


def test_provision_stops_after_three_attempts(tmp_path: Path) -> None:
    replies = [_reply("list", [])]
    for attempt in range(3):
        app = _app(id=f"app-{attempt}")
        replies.extend([_reply("create", app), *[_reply("get", app)] * 41])
        if attempt < 2:
            replies.extend([_reply("delete"), _reply("list", [])])
    result, commands, output = _run_provision(tmp_path, replies)
    assert result.returncode != 0
    assert "after 3 attempts" in result.stdout
    assert sum(command.startswith("apps create") for command in commands) == 3
    assert sum(command.startswith("apps delete") for command in commands) == 2
    assert output == ""


def test_provision_recovers_undeployed_app_from_previous_run(tmp_path: Path) -> None:
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", [_app()]),
            _reply("get", _app()),
            *[_reply("get", _app())] * 41,
            _reply("delete"),
            _reply("list", []),
            _reply("create", _app(id="app-2")),
            _reply("get", _app("ACTIVE", id="app-2")),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert sum(command.startswith("apps create") for command in commands) == 1


def test_provision_preserves_active_deployed_app(tmp_path: Path) -> None:
    app = _app("ACTIVE", active_deployment={"deployment_id": "deployed"})
    result, commands, output = _run_provision(
        tmp_path, [_reply("list", [app]), _reply("get", app)]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert commands == ["apps list -o json", f"apps get {APP_NAME} -o json"]


def test_provision_starts_stopped_deployed_app(tmp_path: Path) -> None:
    deployed = {"active_deployment": {"deployment_id": "deployed"}}
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", [_app("STOPPED", **deployed)]),
            _reply("get", _app("STOPPED", **deployed)),
            _reply("start", ""),
            _reply("get", _app("STOPPED", **deployed)),
            _reply("get", _app("STARTING", **deployed)),
            _reply("get", _app("ACTIVE", **deployed)),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert commands == [
        "apps list -o json",
        f"apps get {APP_NAME} -o json",
        f"apps start {APP_NAME} --no-wait",
        f"apps get {APP_NAME} -o json",
        f"apps get {APP_NAME} -o json",
        f"apps get {APP_NAME} -o json",
    ]


@pytest.mark.parametrize("state", ["STARTING", "UPDATING"])
def test_provision_waits_for_transient_deployed_app(tmp_path: Path, state: str) -> None:
    deployed = {"active_deployment": {"deployment_id": "deployed"}}
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", [_app(state, **deployed)]),
            _reply("get", _app(state, **deployed)),
            _reply("get", _app(state, **deployed)),
            _reply("get", _app("ACTIVE", **deployed)),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert commands == [
        "apps list -o json",
        f"apps get {APP_NAME} -o json",
        f"apps get {APP_NAME} -o json",
        f"apps get {APP_NAME} -o json",
    ]


def test_provision_waits_for_stopping_deployed_app_then_starts(tmp_path: Path) -> None:
    deployed = {"active_deployment": {"deployment_id": "deployed"}}
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", [_app("STOPPING", **deployed)]),
            _reply("get", _app("STOPPING", **deployed)),
            _reply("get", _app("STOPPED", **deployed)),
            _reply("start", ""),
            _reply("get", _app("ACTIVE", **deployed)),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert commands == [
        "apps list -o json",
        f"apps get {APP_NAME} -o json",
        f"apps get {APP_NAME} -o json",
        f"apps start {APP_NAME} --no-wait",
        f"apps get {APP_NAME} -o json",
    ]


def test_provision_rechecks_deployed_app_readiness_after_last_poll(tmp_path: Path) -> None:
    deployed = {"active_deployment": {"deployment_id": "deployed"}}
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", [_app("STOPPED", **deployed)]),
            _reply("get", _app("STOPPED", **deployed)),
            _reply("start", ""),
            *[_reply("get", _app("STARTING", **deployed))] * 40,
            _reply("get", _app("ACTIVE", **deployed)),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert not any(command.startswith(("apps delete", "apps create")) for command in commands)
    assert len(commands) == 44


@pytest.mark.parametrize(
    ("scenario", "replies", "expected_message"),
    [
        (
            "initial-error",
            [
                _reply("list", [_app("ERROR", active_deployment={"deployment_id": "deployed"})]),
                _reply("get", _app("ERROR", active_deployment={"deployment_id": "deployed"})),
            ],
            "Existing deployed app compute did not become ACTIVE",
        ),
        (
            "start-cli-error",
            [
                _reply("list", [_app("STOPPED", active_deployment={"deployment_id": "deployed"})]),
                _reply("get", _app("STOPPED", active_deployment={"deployment_id": "deployed"})),
                _reply("start", "Start denied", code=1),
            ],
            "Start denied",
        ),
        (
            "poll-error",
            [
                _reply("list", [_app("STOPPED", active_deployment={"deployment_id": "deployed"})]),
                _reply("get", _app("STOPPED", active_deployment={"deployment_id": "deployed"})),
                _reply("start", ""),
                _reply("get", _app("ERROR", active_deployment={"deployment_id": "deployed"})),
            ],
            "Existing deployed app compute did not become ACTIVE",
        ),
        (
            "poll-timeout",
            [
                _reply("list", [_app("STOPPED", active_deployment={"deployment_id": "deployed"})]),
                _reply("get", _app("STOPPED", active_deployment={"deployment_id": "deployed"})),
                _reply("start", ""),
                *[_reply("get", _app("STARTING", active_deployment={"deployment_id": "deployed"}))]
                * 41,
            ],
            "Existing deployed app compute did not become ACTIVE",
        ),
        (
            "stopping-timeout",
            [
                _reply(
                    "list", [_app("STOPPING", active_deployment={"deployment_id": "deployed"})]
                ),
                _reply("get", _app("STOPPING", active_deployment={"deployment_id": "deployed"})),
                *[_reply("get", _app("STOPPING", active_deployment={"deployment_id": "deployed"}))]
                * 41,
            ],
            "Existing deployed app compute did not become ACTIVE",
        ),
        (
            "identity-changed",
            [
                _reply("list", [_app("STOPPED", active_deployment={"deployment_id": "deployed"})]),
                _reply("get", _app("STOPPED", active_deployment={"deployment_id": "deployed"})),
                _reply("start", ""),
                _reply(
                    "get",
                    _app(
                        "ACTIVE", id="replacement", active_deployment={"deployment_id": "deployed"}
                    ),
                ),
            ],
            "App identity changed",
        ),
    ],
    ids=lambda item: item if isinstance(item, str) else None,
)
def test_provision_fails_without_recreating_unhealthy_deployed_app(
    tmp_path: Path, scenario: str, replies: list[Reply], expected_message: str
) -> None:
    result, commands, output = _run_provision(tmp_path, replies)
    assert result.returncode != 0
    assert expected_message in (result.stdout + result.stderr)
    assert len(commands) == len(replies)
    assert not any(command.startswith(("apps delete", "apps create")) for command in commands)
    if scenario == "stopping-timeout":
        assert not any(command.startswith("apps start") for command in commands)
    assert output == ""


@pytest.mark.parametrize("state", ["ERROR", "STOPPED"])
def test_provision_retries_terminal_compute_states(tmp_path: Path, state: str) -> None:
    result, commands, _ = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            _reply("get", _app(state)),
            _reply("get", _app(state)),
            _reply("delete"),
            _reply("list", []),
            _reply("create", _app(id="app-2")),
            _reply("get", _app("ACTIVE", id="app-2")),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert sum(command.startswith("apps create") for command in commands) == 2


def test_provision_rechecks_readiness_before_deleting(tmp_path: Path) -> None:
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            *[_reply("get", _app())] * 40,
            _reply("get", _app("ACTIVE")),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={APP_URL}\n"
    assert not any(command.startswith("apps delete") for command in commands)


@pytest.mark.parametrize(
    "changed_fields",
    [
        {"creator": "another-principal"},
        {"description": "another-app"},
        {"resources": [{"name": "database"}]},
        {"active_deployment": {"deployment_id": "deployed"}},
        {"pending_deployment": {"deployment_id": "deploying"}},
        {"pending_update": {"update_id": "updating"}},
        {"default_source_code_path": "/Workspace/another-app"},
    ],
)
def test_provision_refuses_to_delete_configured_or_foreign_app(
    tmp_path: Path, changed_fields: dict[str, object]
) -> None:
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            _reply("get", _app("ERROR")),
            _reply("get", _app("ERROR", **changed_fields)),
        ],
    )
    assert result.returncode != 0
    assert "refusing to recreate" in result.stdout
    assert not any(command.startswith("apps delete") for command in commands)
    assert output == ""


@pytest.mark.parametrize("replacement_timing", ["provisioning", "deletion"])
def test_provision_aborts_if_app_identity_changes(tmp_path: Path, replacement_timing: str) -> None:
    replies = [_reply("list", []), _reply("create", _app())]
    if replacement_timing == "provisioning":
        replies.append(_reply("get", _app("ACTIVE", id="replacement")))
    else:
        replies.extend(
            [
                _reply("get", _app("ERROR")),
                _reply("get", _app("ERROR")),
                _reply("delete"),
                _reply("list", [_app(id="replacement")]),
            ]
        )
    result, commands, output = _run_provision(tmp_path, replies)
    assert result.returncode != 0
    assert "App identity changed" in result.stdout
    assert sum(command.startswith("apps create") for command in commands) == 1
    assert output == ""


def test_provision_does_not_create_until_deletion_is_confirmed(tmp_path: Path) -> None:
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            _reply("get", _app("ERROR")),
            _reply("get", _app("ERROR")),
            _reply("delete"),
            *[_reply("list", [_app()])] * 20,
        ],
    )
    assert result.returncode != 0
    assert "App still exists after deletion" in result.stdout
    assert sum(command.startswith("apps create") for command in commands) == 1
    assert output == ""


@pytest.mark.parametrize("failing_call", range(6))
def test_provision_does_not_retry_cli_errors(tmp_path: Path, failing_call: int) -> None:
    replies = [
        _reply("list", []),
        _reply("create", _app()),
        _reply("get", _app("ERROR")),
        _reply("get", _app("ERROR")),
        _reply("delete"),
        _reply("list", []),
    ][: failing_call + 1]
    replies[-1] = _reply(replies[-1][0], "Permission denied", code=1)
    result, commands, output = _run_provision(tmp_path, replies)
    assert result.returncode != 0
    assert "Permission denied" in result.stderr
    assert len(commands) == failing_call + 1
    assert output == ""


def test_provision_timeout_fits_within_deploy_job() -> None:
    assert PROVISION_STEP["timeout-minutes"] == 40
    assert DEPLOY_JOB["timeout-minutes"] == 60


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "Unavailable",
        "https://",
        "https:///missing-host",
        "http://preview.example.com",
        "https://preview.example.com/\nurl=other",
        "https://preview.example.com/\r",
        "https://preview.example.com/\t",
        "https://pre view.example.com",
        "https://preview.example.com/\x00",
        "https://preview.example.com/\x1f",
        "https://preview.example.com/\x7f",
        " https://preview.example.com",
        "https://preview.example.com/\u00a0",
        "https://preview.example.com:invalid",
        "https://preview.example.com:70000",
        "https://preview.example.com:0",
        "https://[invalid",
        "https://user@preview.example.com",
        "https://preview.example.com\\extra",
    ],
)
def test_provision_rejects_unavailable_url(tmp_path: Path, url: str | None) -> None:
    result, commands, output = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            _reply("get", _app("ACTIVE", url=url)),
        ],
    )
    assert result.returncode != 0
    assert "App has no usable preview URL" in result.stdout
    assert not any(command.startswith("apps delete") for command in commands)
    assert output == ""


@pytest.mark.parametrize(
    "url",
    [
        "https://preview.example.com/",
        "https://preview.example.com:443/path?view=1#preview",
        "https://[2001:db8::1]:8443/preview",
    ],
)
def test_provision_preserves_valid_https_url(tmp_path: Path, url: str) -> None:
    result, _, output = _run_provision(
        tmp_path,
        [
            _reply("list", []),
            _reply("create", _app()),
            _reply("get", _app("ACTIVE", url=url)),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert output == f"url={url}\n"


def test_cleanup_worker_requires_reconciler_identity_fields() -> None:
    for field in (
        "expected_id",
        "expected_create_time",
        "expected_update_time",
        "expected_creator",
    ):
        assert f"{field}:" in WORKFLOW
        assert f"inputs.{field}" in WORKFLOW


def test_cleanup_worker_revalidates_and_verifies_deletion() -> None:
    assert "App changed after cleanup review; refusing deletion" in WORKFLOW
    assert ".id == $id" in WORKFLOW
    assert ".create_time == $create_time" in WORKFLOW
    assert ".update_time == $update_time" in WORKFLOW
    assert "App still exists after deletion" in WORKFLOW


def test_dispatch_cleanup_preserves_workspace_source() -> None:
    assert 'if [[ "$DISPATCHED" != true && -n "$SOURCE_PATH" ]]' in WORKFLOW


def test_dispatch_cleanup_reports_foreign_creator_without_claiming_deletion() -> None:
    assert 'if [[ "$EXPECTED_CREATOR" != "$DATABRICKS_CLIENT_ID" ]]' in WORKFLOW
    assert "record_result retain 'app belongs to another deployment principal'" in WORKFLOW
    assert "name: ui-preview-cleanup-result" in WORKFLOW
    assert "if: steps.delete.outputs.action == 'deleted' ||" in WORKFLOW


def test_dispatch_cleanup_has_a_separate_concurrency_group() -> None:
    assert "format('cleanup-{0}', inputs.pr_number)" in WORKFLOW


def test_main_preview_deploys_share_one_concurrency_group() -> None:
    group = DEPLOY_WORKFLOW["concurrency"]["group"]
    cancel = DEPLOY_WORKFLOW["concurrency"]["cancel-in-progress"]
    assert "github.event.workflow_run.head_sha" not in group
    assert group.rstrip().endswith("|| 'main' }}")
    assert cancel == (
        "${{ github.event_name == 'pull_request' || github.event_name == 'pull_request_target' }}"
    )
