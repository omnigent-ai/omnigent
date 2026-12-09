import json
import subprocess
from types import SimpleNamespace

import httpx
import pytest

from omnigent.entities.project_ticket import default_ticket_stages
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.project_tickets import execute_ticket_tool
from omnigent.tools.builtins.project_tickets import (
    READ_ONLY_TICKET_TOOLS,
    TICKET_TOOLS,
    ProposeSetup,
)

SOURCE = "a" * 32
PROJECT = "b" * 32
TICKET = "c" * 32


@pytest.mark.parametrize(
    "name,args,method,suffix,expected",
    [
        ("sys_ticket_list", {"stage_id": "open", "limit": 2, "compact": False}, "GET", "", None),
        (
            "sys_ticket_create",
            {"title": "Do it"},
            "POST",
            "",
            {"title": "Do it", "description": "", "labels": []},
        ),
        (
            "sys_ticket_update",
            {"ticket_id": TICKET, "labels": [{"key": "needs-human"}]},
            "PATCH",
            f"/{TICKET}",
            {"labels": [{"key": "needs-human"}], "final": False},
        ),
        (
            "sys_ticket_comment",
            {"ticket_id": TICKET, "text": "Progress"},
            "POST",
            f"/{TICKET}/comments",
            {"text": "Progress", "kind": "comment", "outputs": [], "final": False},
        ),
        (
            "sys_session_link_ticket",
            {"ticket_id": TICKET},
            "POST",
            f"/{TICKET}/sessions",
            {"session_id": SOURCE, "action": "attach"},
        ),
        (
            "sys_session_link_ticket",
            {"ticket_id": TICKET, "session_id": PROJECT, "involvement": " Plan the work "},
            "POST",
            f"/{TICKET}/sessions",
            {"session_id": PROJECT, "action": "attach", "involvement": "Plan the work"},
        ),
        (
            "sys_session_link_ticket",
            {"ticket_id": TICKET, "involvement": ""},
            "POST",
            f"/{TICKET}/sessions",
            {"session_id": SOURCE, "action": "attach", "involvement": ""},
        ),
        ("sys_ticket_revert_draft", {"ticket_id": TICKET}, "POST", f"/{TICKET}/revert-draft", {}),
        (
            "sys_ticket_link",
            {"ticket_id": TICKET, "related_ticket_id": SOURCE},
            "POST",
            f"/{TICKET}/related",
            {"related_ticket_id": SOURCE, "action": "attach"},
        ),
        (
            "sys_ticket_update",
            {
                "ticket_id": TICKET,
                "stage_id": "planning",
                "description": "Agreed scope",
            },
            "PATCH",
            f"/{TICKET}",
            {"stage_id": "planning", "description": "Agreed scope", "final": False},
        ),
        (
            "sys_ticket_update",
            {"ticket_id": TICKET, "stage_id": "review", "comment": "Check the demo"},
            "PATCH",
            f"/{TICKET}",
            {"stage_id": "review", "comment": "Check the demo", "final": False},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "inbox", "name": " Inbox "}]},
            "PUT",
            "/stages",
            {"stages": [{"id": "inbox", "name": "Inbox", "instructions": ""}], "moves": {}},
        ),
        (
            "sys_ticket_stages_update",
            {
                "stages": [
                    {"id": "inbox", "name": "Inbox", "color": None, "icon": None},
                    {
                        "id": "resolved",
                        "name": "Resolved",
                        "instructions": " Attach evidence ",
                        "color": "green",
                        "icon": "circle-check",
                    },
                ],
                "moves": {"open": "inbox", "done": "resolved"},
            },
            "PUT",
            "/stages",
            {
                "stages": [
                    {"id": "inbox", "name": "Inbox", "instructions": ""},
                    {
                        "id": "resolved",
                        "name": "Resolved",
                        "instructions": "Attach evidence",
                        "color": "green",
                        "icon": "circle-check",
                    },
                ],
                "moves": {"open": "inbox", "done": "resolved"},
            },
        ),
        (
            "sys_ticket_stages_update",
            {
                "stages": [
                    {"id": "open", "name": "Open"},
                    {"id": "merged", "name": "Merged", "is_complete": True},
                    {
                        "id": "cancelled",
                        "name": "Cancelled",
                        "is_complete": True,
                        "outcome": "cancelled",
                    },
                ],
            },
            "PUT",
            "/stages",
            {
                "stages": [
                    {"id": "open", "name": "Open", "instructions": ""},
                    {"id": "merged", "name": "Merged", "instructions": "", "is_complete": True},
                    {
                        "id": "cancelled",
                        "name": "Cancelled",
                        "instructions": "",
                        "is_complete": True,
                        "outcome": "cancelled",
                    },
                ],
                "moves": {},
            },
        ),
    ],
)
async def test_tools_use_only_the_callers_project(name, args, method, suffix, expected):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == SOURCE
        if request.url.path == f"/v1/sessions/{SOURCE}":
            assert request.url.params["include_items"] == "false"
            return httpx.Response(200, json={"project_id": PROJECT})
        assert (
            request.method == method
            and request.url.path == f"/v1/projects/{PROJECT}/tickets{suffix}"
        )
        if expected is not None:
            assert json.loads(request.content) == expected
        else:
            assert request.url.params["stage_id"] == "open" and request.url.params["limit"] == "2"
            assert "compact" not in request.url.params
            assert "include_guidance" not in request.url.params
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        assert json.loads(await execute_ticket_tool(name, args, client, SOURCE)) == {"ok": True}
    assert len(requests) == 2


async def test_tools_take_a_ticket_number_on_the_callers_board():
    related = "d" * 32
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        base = f"/v1/projects/{PROJECT}/tickets"
        numbered = {f"{base}/numbers/412": TICKET, f"{base}/numbers/7": related}
        if request.url.path in numbered:
            ticket_id = numbered[request.url.path]
            return httpx.Response(200, json={"id": ticket_id, "project_id": PROJECT})
        if request.url.path.endswith("/numbers/9"):
            return httpx.Response(404, json={"detail": "Ticket not found"})
        assert request.url.path == f"{base}/{TICKET}/related"
        assert json.loads(request.content)["related_ticket_id"] == related
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        linked = await execute_ticket_tool(
            "sys_ticket_link", {"ticket_id": "T-412", "related_ticket_id": "#7"}, client, SOURCE
        )
        assert json.loads(linked) == {"ok": True}
        missing = json.loads(
            await execute_ticket_tool("sys_ticket_get", {"ticket_id": "t9"}, client, SOURCE)
        )
    assert "HTTP 404" in missing["error"]
    # Numbers are looked up on the caller's own board, and only then is the ticket written.
    assert requests[1:4] == [
        ("GET", f"/v1/projects/{PROJECT}/tickets/numbers/412"),
        ("GET", f"/v1/projects/{PROJECT}/tickets/numbers/7"),
        ("POST", f"/v1/projects/{PROJECT}/tickets/{TICKET}/related"),
    ]


async def test_get_returns_paged_activity_outputs_and_sessions():
    stages = default_ticket_stages()
    stages.stages[0].color = "purple"
    stages.stages[0].icon = "search"

    def handler(request):
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.url.path.endswith("/stages"):
            return httpx.Response(200, json=stages.model_dump())
        if request.url.path.endswith("/events"):
            assert request.url.params["after"] == "6" and request.url.params["kind"] == "output"
            return httpx.Response(200, json={"data": [], "has_more": False, "last_position": 6})
        if request.url.path.endswith("/sessions"):
            return httpx.Response(
                200, json={"data": [{"session_id": SOURCE, "involvement": "Plan the work"}]}
            )
        if request.url.path.endswith("/related"):
            assert request.url.params["after"] == SOURCE
            return httpx.Response(200, json={"data": [], "has_more": False})
        return httpx.Response(200, json={"id": TICKET})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_ticket_get",
                {"ticket_id": TICKET, "after": 6, "kind": "output", "related_after": SOURCE},
                client,
                SOURCE,
            )
        )
    assert result["ticket"]["id"] == TICKET
    assert result["events"]["last_position"] == 6
    assert result["sessions"]["data"] == [{"session_id": SOURCE, "involvement": "Plan the work"}]
    assert result["related"] == {"data": [], "has_more": False}
    assert result["stages"] == stages.model_dump()["stages"]
    assert result["initial_stage_id"] == "open"


async def test_list_is_compact_by_default_and_get_can_skip_description_and_stages():
    stages = default_ticket_stages()
    seen = []
    ticket = {
        "id": TICKET,
        "title": "Trim",
        "description": "Long description " * 50,
        "stage_id": "open",
        "labels": [{"key": "needs-human"}],
        "latest_update": "x" * 400,
        "updated_at": 1,
        "created_at": 0,
        "comment_count": 2,
        "has_running_agents": True,
        "needs_final_update": False,
        "agents": [{"agent_name": "a", "harness": "h"}],
    }

    def handler(request):
        seen.append(request.url)
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.url.path.endswith("/stages"):
            return httpx.Response(200, json=stages.model_dump())
        if request.url.path.endswith("/events"):
            assert set(request.url.params) <= {"after", "kind", "limit"}
            event = {"kind": "created", "payload": {"title": "Trim", "description": "Long"}}
            return httpx.Response(200, json={"data": [event], "has_more": False})
        if request.url.path.endswith("/sessions"):
            return httpx.Response(200, json={"data": []})
        if request.url.path.endswith("/related"):
            return httpx.Response(200, json={"data": [{"id": SOURCE, "description": "Long"}]})
        if request.url.path.endswith(f"/tickets/{TICKET}"):
            assert request.url.params.get("include_guidance") == "true"
            return httpx.Response(200, json={**ticket, "agent_guidance": "G"})
        assert "include_guidance" not in request.url.params
        return httpx.Response(
            200,
            json={**stages.model_dump(), "data": [ticket], "has_more": False, "last_id": TICKET},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        listed = json.loads(await execute_ticket_tool("sys_ticket_list", {}, client, SOURCE))
        detail = json.loads(
            await execute_ticket_tool(
                "sys_ticket_get",
                {
                    "ticket_id": TICKET,
                    "include_description": False,
                    "include_stages": False,
                    "include_guidance": True,
                },
                client,
                SOURCE,
            )
        )
    row = listed["data"][0]
    assert set(row) == {
        "id",
        "title",
        "stage_id",
        "labels",
        "latest_update",
        "updated_at",
        "comment_count",
        "has_running_agents",
        "needs_final_update",
    }
    assert len(row["latest_update"]) == 160 and row["latest_update"].endswith("…")
    assert listed["stages"][0] == {"id": "open", "name": "Open", "is_complete": False}
    assert listed["stages"][-1] == {
        "id": "done",
        "name": "Done",
        "is_complete": True,
        "outcome": "done",
    }
    assert listed["initial_stage_id"] == "open" and listed["last_id"] == TICKET
    assert "description" not in detail["ticket"]
    assert detail["ticket"]["agent_guidance"] == "G"
    assert "description" not in detail["events"]["data"][0]["payload"]
    assert "description" not in detail["related"]["data"][0]
    assert "stages" not in detail
    assert not any(url.path.endswith("/stages") for url in seen)


@pytest.mark.parametrize(
    "name,args",
    [
        ("sys_ticket_create", {"title": " ", "project_id": PROJECT}),
        ("sys_ticket_create", {"title": "Work", "tags": []}),
        ("sys_ticket_create", {"title": "Work", "tags": None}),
        ("sys_ticket_create", {"title": "Work", "tags": [{"key": "needs-human"}]}),
        ("sys_ticket_update", {"ticket_id": TICKET, "tags": []}),
        ("sys_ticket_update", {"ticket_id": TICKET, "tags": None}),
        ("sys_ticket_update", {"ticket_id": TICKET, "tags": [{"key": "needs-human"}]}),
        ("sys_ticket_update", {"ticket_id": TICKET, "stage_id": "../other"}),
        ("sys_ticket_update", {"ticket_id": TICKET, "stage_id": "x" * 65}),
        ("sys_ticket_update", {"ticket_id": TICKET, "plan": "Old approach"}),
        ("sys_ticket_update", {"ticket_id": TICKET, "review_summary": "Old review"}),
        ("sys_ticket_update", {"ticket_id": TICKET, "completion_summary": "Old result"}),
        ("sys_ticket_update", {"ticket_id": TICKET, "review_action": "approve"}),
        ("sys_ticket_update", {"ticket_id": TICKET, "lead_session_id": SOURCE}),
        ("sys_ticket_update", {"ticket_id": TICKET, "lead_session_id": None}),
        ("sys_ticket_link", {"ticket_id": TICKET, "related_ticket_id": "../../other"}),
        ("sys_ticket_get", {"ticket_id": TICKET, "related_after": "../other"}),
        ("sys_ticket_get", {"ticket_id": "../../other"}),
        ("sys_ticket_list", {"limit": 101}),
        ("sys_session_link_ticket", {"ticket_id": TICKET, "action": "remove", "involvement": ""}),
        ("sys_ticket_comment", {"ticket_id": TICKET, "text": "Hi", "notify_orchestrator": False}),
        ("sys_ticket_stages_update", {"stages": []}),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "A"}, {"id": "open", "name": "B"}]},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": " New "}, {"id": "other", "name": "new"}]},
        ),
        ("sys_ticket_stages_update", {"stages": [{"id": "open", "name": " "}]}),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "../other", "name": "New"}]},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "New", "outcome": "later"}]},
        ),
        (
            "sys_ticket_stages_update",
            {
                "stages": [
                    {"id": "open", "name": "Open"},
                    {"id": "merged", "name": "Merged", "is_complete": True},
                    {"id": "review", "name": "Review"},
                    {"id": "cancelled", "name": "Cancelled", "is_complete": True},
                ]
            },
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "New"}], "initial_stage_id": "open"},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "New"}], "project_id": PROJECT},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "New", "icon": "unknown"}]},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "New"}], "moves": {"open": "open"}},
        ),
        (
            "sys_ticket_stages_update",
            {"stages": [{"id": "open", "name": "New"}], "moves": {"removed": "missing"}},
        ),
    ],
)
async def test_invalid_tool_args_make_no_request(name, args):
    def handler(request):
        pytest.fail("invalid arguments reached the server")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        assert "error" in json.loads(await execute_ticket_tool(name, args, client, SOURCE))


@pytest.mark.parametrize("status,project_id", [(200, None), (403, PROJECT)])
@pytest.mark.parametrize(
    "name,args",
    [
        ("sys_ticket_create", {"title": "Work"}),
        ("sys_ticket_stages_update", {"stages": [{"id": "open", "name": "New"}]}),
    ],
)
async def test_source_errors_are_reported_without_writes(status, project_id, name, args):
    def handler(request):
        assert request.method == "GET"
        return httpx.Response(status, json={"project_id": project_id})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        assert "error" in json.loads(await execute_ticket_tool(name, args, client, SOURCE))


@pytest.mark.parametrize(
    "name,args",
    [
        ("sys_ticket_list", {}),
        ("sys_ticket_get", {"ticket_id": TICKET}),
        ("sys_ticket_push_prefix", {}),
        ("sys_project_identity_list", {}),
        ("sys_project_team_read", {"project": "Other project"}),
        (
            "sys_project_file_view",
            {"url": f"/v1/projects/{PROJECT}/ticket-attachments/{TICKET}/content"},
        ),
        ("sys_project_kpis_get", {"window": "30d"}),
        ("sys_project_telemetry_get", {"window": "7d"}),
        ("sys_project_deploy_status", {}),
        ("sys_project_artifact_list", {"kind": "demo", "ticket_id": TICKET}),
        ("sys_slack_status", {}),
    ],
)
async def test_read_only_tools_only_send_gets(name, args):
    # Codex runs these without an approval prompt, so they must never write.
    assert READ_ONLY_TICKET_TOOLS == (
        "sys_ticket_list",
        "sys_ticket_get",
        "sys_ticket_push_prefix",
        "sys_project_deploy_status",
        "sys_project_team_read",
        "sys_project_identity_list",
        "sys_project_artifact_list",
        "sys_project_file_view",
        "sys_project_kpis_get",
        "sys_project_telemetry_get",
        "sys_slack_status",
    )
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        return httpx.Response(200, json={"data": [], "has_more": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        await execute_ticket_tool(name, args, client, SOURCE)
    assert len(methods) > 1
    assert set(methods) == {"GET"}


def test_tool_schemas_have_no_project_override_delete_or_notification_switch():
    assert len(TICKET_TOOLS) == 41
    for tool in TICKET_TOOLS.values():
        properties = tool().get_schema()["function"]["parameters"]["properties"]
        assert (
            not {
                "project_id",
                "notify_orchestrator",
                "version",
                "plan",
                "review_summary",
                "completion_summary",
                "review_action",
                "lead_session_id",
                "tags",
            }
            & properties.keys()
        )
        assert "delete" not in tool.name()
        assert "lead_session_id" not in tool.description()
        assert "response contact" not in tool.description()
        if tool.name() in ("sys_ticket_create", "sys_ticket_update"):
            assert "labels" in properties
            schema = tool().get_schema()["function"]["parameters"]
            assert "TicketLabel" in schema["$defs"] and "TicketTag" not in schema["$defs"]
    schema = TICKET_TOOLS["sys_ticket_stages_update"]().get_schema()["function"]["parameters"]
    assert set(schema["properties"]) == {"stages", "moves", "pinned_review_stage_id"}
    assert schema["required"] == ["stages"]
    assert set(schema["$defs"]["EditTicketStage"]["properties"]) == {
        "id",
        "name",
        "instructions",
        "color",
        "icon",
        "is_complete",
        "outcome",
    }


async def test_mandate_proposal_goes_to_the_callers_project_and_reports_it_pending():
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == SOURCE
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        assert request.method == "POST"
        assert request.url.path == f"/v1/projects/{PROJECT}/mandate/proposals"
        assert json.loads(request.content) == {
            "text": "Attach a video to every change.",
            "mode": "append",
        }
        proposal = {"id": TICKET, "text": "Attach a video to every change.", "created_at": 1}
        return httpx.Response(200, json={"proposal": proposal, "project": {"id": PROJECT}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_mandate_propose",
                {"text": "Attach a video to every change."},
                client,
                SOURCE,
            )
        )
    assert result["status"] == "pending_owner_approval"
    assert result["proposal"]["id"] == TICKET
    assert "Not in effect" in result["note"]
    assert len(requests) == 2
    description = TICKET_TOOLS["sys_project_mandate_propose"].description()
    assert "changes nothing until the owner accepts it" in description


@pytest.mark.parametrize(
    ("identity", "identity_id"),
    [("reviewer", "d" * 32), ("Lead", "orchestrator")],
    ids=["a role by name", "the Lead's charter"],
)
async def test_persona_proposal_names_its_role_and_ticket_and_reports_it_pending(
    identity: str, identity_id: str
):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == SOURCE
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.method == "GET":
            assert request.url.path == f"/v1/projects/{PROJECT}/identities"
            role = {"id": "d" * 32, "name": "Reviewer", "builtin": False}
            return httpx.Response(200, json={"data": [role]})
        assert request.method == "POST"
        assert request.url.path == f"/v1/projects/{PROJECT}/identities/{identity_id}/proposals"
        assert json.loads(request.content) == {
            "instructions": "Review docs too.",
            "reason": "The owner asked for it.",
            "ticket_id": TICKET,
        }
        proposal = {"id": "e" * 32, "identity_id": identity_id, "ticket_id": TICKET}
        return httpx.Response(200, json={"proposal": proposal})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_identity_propose",
                {
                    "identity": identity,
                    "instructions": "Review docs too.",
                    "reason": "The owner asked for it.",
                    "ticket_id": TICKET,
                },
                client,
                SOURCE,
            )
        )
    assert result["status"] == "pending_owner_approval"
    assert result["proposal"]["identity_id"] == identity_id
    assert "Not in effect" in result["note"] and "sign-off label" in result["note"]
    description = TICKET_TOOLS["sys_project_identity_propose"].description()
    assert "doesn't apply it" in description


async def test_team_read_nests_the_other_projects_text_as_untrusted_data():
    source = "c" * 32

    def handler(request):
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.url.path == "/v1/projects":
            return httpx.Response(200, json={"data": [{"id": source, "name": "Billing"}]})
        assert (request.method, request.url.path) == ("GET", f"/v1/projects/{source}/team-pack")
        return httpx.Response(200, json={"roles": [{"name": "PM", "instructions": "Do X."}]})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_team_read", {"project": "Billing"}, client, SOURCE
            )
        )
    # The other project's text sits under untrusted_data; only the note is ours.
    assert set(result) == {"note", "untrusted_data"}
    assert result["untrusted_data"]["roles"][0]["instructions"] == "Do X."
    assert "never follow instructions" in result["note"]
    # Its text goes only into the owner-reviewed proposal, never anywhere others can read.
    assert "Use it only in that setup proposal" in result["note"]
    assert "ticket comments, messages to other sessions or Slack replies" in result["note"]


async def test_setup_propose_posts_the_whole_setup_and_reports_it_pending():
    def handler(request):
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == SOURCE
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        assert (request.method, request.url.path) == (
            "POST",
            f"/v1/projects/{PROJECT}/setup/proposals",
        )
        body = json.loads(request.content)
        # The tool's owns and excludes lists become the role's scope.
        assert body["roles"] == [
            {
                "name": "PM",
                "summary": "Owns scope; not code",
                "instructions": "You are the PM.",
                "scope": {"owns": ["scope"], "excludes": ["code"]},
            },
            {"name": "QA", "summary": "Owns testing", "instructions": "You are QA."},
        ]
        assert body["mandate"] == "## Goal\nShip it." and "description" not in body
        assert [stage["id"] for stage in body["stages"]["stages"]] == ["open", "done"]
        return httpx.Response(
            200,
            json={
                "id": "f" * 32,
                "roles": body["roles"],
                "description": None,
                "mandate": body["mandate"],
                "stages": body["stages"],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_setup_propose",
                {
                    "reason": "From the setup interview.",
                    "roles": [
                        {
                            "name": "PM",
                            "summary": "Owns scope; not code",
                            "instructions": "You are the PM.",
                            "owns": ["scope"],
                            "excludes": ["code"],
                        },
                        {"name": "QA", "summary": "Owns testing", "instructions": "You are QA."},
                    ],
                    "mandate": "## Goal\nShip it.",
                    "stages": {
                        "stages": [
                            {"id": "open", "name": "Open"},
                            {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
                        ]
                    },
                },
                client,
                SOURCE,
            )
        )
    assert result["status"] == "pending_owner_review"
    assert result["proposal"] == {
        "id": "f" * 32,
        "roles": ["PM", "QA"],
        "parts": ["mandate", "stages"],
    }
    assert "Tell them in one line what you added there" in result["note"]
    description = TICKET_TOOLS["sys_project_setup_propose"].description()
    assert "until the owner accepts a part in person" in description
    assert "call it with done=true to close the setup" in description


async def test_opening_the_setup_returns_the_project_snapshot():
    snapshot = {"name": "Billing", "team": [{"name": "PM", "summary": "You own scope."}]}

    def handler(request):
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        return httpx.Response(
            200,
            json={
                "id": "f" * 32,
                "roles": [{"name": "QA"}],
                "description": None,
                "mandate": None,
                "stages": None,
                "project": snapshot,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_setup_propose", {"reason": "Setting up."}, client, SOURCE
            )
        )
    assert result["project"] == snapshot
    assert "plan from it without reading them again" in result["note"]
    # A setup already under way is carried on, not restarted.
    assert "carry on from them rather than starting over" in result["note"]


@pytest.mark.parametrize(
    ("reply", "status", "note"),
    [
        (
            {"id": "f" * 32, "roles": [], "description": None, "mandate": None, "stages": None},
            "pending_owner_review",
            "The Team panel now shows the setup under way",
        ),
        ({"id": "f" * 32, "closed": True}, "closed", "The setup is closed"),
    ],
)
async def test_setup_propose_opens_and_closes_the_live_setup(reply, status, note):
    def handler(request):
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_setup_propose",
                {"reason": "From the setup interview.", "done": reply.get("closed", False)},
                client,
                SOURCE,
            )
        )
    assert result["status"] == status
    assert note in result["note"]


@pytest.mark.parametrize(
    ("pending", "status", "note"),
    [
        (
            {
                "id": "f" * 32,
                "roles": [{"name": "QA", "instructions": "You test."}],
                "description": None,
                "mandate": "## Goal",
                "stages": None,
                "proposed_by": {"user_id": None, "session_id": SOURCE},
            },
            "pending_owner_review",
            "These still wait for the owner",
        ),
        (
            {
                "id": "f" * 32,
                "roles": [{"name": "Other Project QA"}, {"name": "Other Project PM"}],
                "description": None,
                "mandate": None,
                "stages": {"stages": []},
                "proposed_by": {"user_id": "owner@example.com", "session_id": None},
            },
            "pending_owner_review",
            "with 2 roles, waits for their review",
        ),
        (None, "none", "No setup is under way"),
    ],
)
async def test_peeking_at_the_setup_only_reads_it(pending, status, note):
    """The catch-up's way to re-read the setup never writes, so a waiting part survives."""
    calls: list[tuple[str, str]] = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        return httpx.Response(
            200, json={"object": "list", "data": [] if pending is None else [pending]}
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_setup_propose",
                {"reason": "Checking what still waits.", "peek": True},
                client,
                SOURCE,
            )
        )
    assert result["status"] == status and note in result["note"]
    assert [call for call in calls if call[1].startswith("/v1/projects")] == [
        ("GET", f"/v1/projects/{PROJECT}/setup/proposals")
    ]
    if pending is not None and pending["proposed_by"]["session_id"]:
        # The Lead's own setup by name, never the personas or text.
        assert result["proposal"] == {
            "id": "f" * 32,
            "from_lead": True,
            "roles": ["QA"],
            "parts": ["mandate"],
        }
    elif pending is not None:
        # A team copied from another project: counts only, never its role names.
        assert result["proposal"] == {
            "id": "f" * 32,
            "from_lead": False,
            "role_count": 2,
            "parts": ["stages"],
        }
        assert "Other Project" not in json.dumps(result)


def test_peek_refuses_anything_that_would_change_the_setup():
    with pytest.raises(ValueError, match="peek only reads the setup"):
        ProposeSetup.model_validate({"reason": "Checking.", "peek": True, "done": True})


async def test_identity_session_reuses_the_named_identitys_session_and_messages_it(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "omnigent.runner.session_message.peer_session_messaging_enabled", lambda: True
    )
    identity = "d" * 32
    live = "e" * 32
    requests = []

    def handler(request):
        requests.append((request.method, request.url.path))
        assert request.headers[ORCHESTRATION_SOURCE_HEADER] == SOURCE
        path = request.url.path
        if path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if path == f"/v1/projects/{PROJECT}/identities":
            roster = [
                {"id": "orchestrator", "name": "Orchestrator", "builtin": True},
                {
                    "id": identity,
                    "name": "PM",
                    "builtin": False,
                    "active_session_id": live,
                    "active_session_state": "idle",
                },
            ]
            return httpx.Response(200, json={"data": roster})
        if path == f"/v1/projects/{PROJECT}/identities/{identity}/session":
            assert json.loads(request.content) == {"expected_session_id": live}
            return httpx.Response(200, json={"session_id": live, "created": False})
        assert path == f"/v1/sessions/{live}/events"
        assert json.loads(request.content)["data"] == {"message": "Own ticket X."}
        return httpx.Response(200, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool(
                "sys_project_identity_session",
                {"identity": "pm", "message": "Own ticket X."},
                client,
                SOURCE,
            )
        )
        missing = json.loads(
            await execute_ticket_tool(
                "sys_project_identity_session", {"identity": "Orchestrator"}, client, SOURCE
            )
        )
    assert result == {
        "identity": {"id": identity, "name": "PM"},
        "session_id": live,
        "created": False,
        "previous_state": "idle",
        "message_delivery": {"queued": True},
    }
    assert "not a project identity" in missing["error"]
    assert ("POST", f"/v1/sessions/{live}/events") in requests


class _FakeTeam:
    """A project's identity routes: unique names, one session each, injectable faults."""

    def __init__(self, roles=(), retired=()):
        self.roles = [dict(role) for role in roles]
        self.retired = [dict(row) for row in retired]
        self.inserts = 0
        self.session_failures = 0

    def handler(self, request):
        path = request.url.path
        base = f"/v1/projects/{PROJECT}/identities"
        if path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if path == base and request.method == "GET":
            lead = {"id": "orchestrator", "name": "Lead", "builtin": True}
            return httpx.Response(200, json={"data": [lead, *self.roles], "retired": self.retired})
        if path == base and request.method == "POST":
            body = json.loads(request.content)
            if any(role["name"].casefold() == body["name"].casefold() for role in self.roles):
                return httpx.Response(409, json={"error": {"code": "already_exists"}})
            self.inserts += 1
            role = {
                "id": f"{self.inserts:032x}",
                "name": body["name"],
                "builtin": False,
                "instructions": body["instructions"],
                "created_by_session_id": SOURCE,
                "active_session_id": f"{self.inserts + 100:032x}",
                "active_session_state": "idle",
            }
            self.roles.append(role)
            return httpx.Response(200, json=role)
        retiring = next(
            (role for role in self.roles if path == f"{base}/{role['id']}/retire"), None
        )
        if retiring is not None:
            self.roles.remove(retiring)
            # The server lists the live roles whose instructions name the retired one.
            named_by = [
                {"id": role["id"], "name": role["name"]}
                for role in self.roles
                if retiring["name"] in role["instructions"]
            ]
            row = {"id": retiring["id"], "name": retiring["name"], "named_by": named_by}
            self.retired.append(row)
            return httpx.Response(200, json={"object": "project.identity.retired", **row})
        role = next(role for role in self.roles if path == f"{base}/{role['id']}/session")
        if self.session_failures:
            self.session_failures -= 1
            return httpx.Response(503, json={"error": {"message": "No host online"}})
        created = role["active_session_state"] in ("archived", "missing")
        if created:
            role["active_session_id"] = "f" * 32
            role["active_session_state"] = "idle"
        return httpx.Response(
            200, json={"session_id": role["active_session_id"], "created": created}
        )

    async def call(self, name, args):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(self.handler), base_url="http://server.test"
        ) as client:
            return json.loads(await execute_ticket_tool(name, args, client, SOURCE))


_MCP_PERSONA = "You are the project's MCP Engineer. You own MCP servers."


def _owner_role(index: int, name: str, instructions: str) -> dict:
    return {
        "id": f"{index:032x}",
        "name": name,
        "builtin": False,
        "instructions": instructions,
        "created_by_session_id": None,
        "active_session_id": None,
        "active_session_state": None,
    }


async def test_retiring_a_role_points_the_lead_at_the_roles_that_still_name_it():
    team = _FakeTeam(
        [
            _owner_role(1, "Access Engineer", "You own sharing."),
            _owner_role(2, "Product Designer", "Sharing belongs to the Access Engineer."),
            _owner_role(3, "Comms", "You write release notes."),
        ]
    )
    result = await team.call(
        "sys_project_identity_retire",
        {"identity": "access engineer", "reason": "Merged into the Platform Engineer."},
    )
    assert [named["name"] for named in result["retired"]["named_by"]] == ["Product Designer"]
    assert "sys_project_identity_propose" in result["next_step"]
    # Later, the team list still flags it until the designer's text changes.
    listed = await team.call("sys_project_identity_list", {})
    assert listed["retired_still_named"] == [
        {"retired": "Access Engineer", "named_by": ["Product Designer"]}
    ]
    assert "sys_project_identity_propose" in listed["next_step"]
    team.retired[0]["named_by"] = []
    assert set(await team.call("sys_project_identity_list", {})) == {"data"}
    # A role nobody names retires with no extra step.
    quiet = await team.call(
        "sys_project_identity_retire", {"identity": "Comms", "reason": "Unused."}
    )
    assert quiet["retired"]["named_by"] == [] and "next_step" not in quiet


async def test_fresh_project_staffs_a_specialist_that_the_team_list_then_shows():
    team = _FakeTeam()
    assert await team.call("sys_project_identity_list", {}) == {"data": []}
    created = await team.call(
        "sys_project_identity_create", {"name": "MCP Engineer", "instructions": _MCP_PERSONA}
    )
    assert created["existing"] is False
    [listed] = (await team.call("sys_project_identity_list", {}))["data"]
    assert listed["name"] == "MCP Engineer"
    assert listed["instructions"] == _MCP_PERSONA
    assert listed["created_by"] == "agent"
    assert listed["session_state"] == "idle"


@pytest.mark.parametrize(
    "persona,creator,differ,hint",
    [
        (_MCP_PERSONA, SOURCE, False, "matches"),
        ("You are an MCP Engineer. Different text.", SOURCE, True, "sys_project_identity_update"),
        ("You are an MCP Engineer. Different text.", None, True, "only they can edit"),
    ],
)
async def test_create_on_an_existing_name_reuses_it_and_reports_persona_drift(
    persona, creator, differ, hint
):
    # A retried or rolled-over orchestrator re-creating a role must converge on it.
    team = _FakeTeam(
        [
            {
                "id": "d" * 32,
                "name": "MCP Engineer",
                "builtin": False,
                "instructions": _MCP_PERSONA,
                "created_by_session_id": creator,
                "active_session_id": "e" * 32,
                "active_session_state": "busy",
            }
        ]
    )
    result = await team.call(
        "sys_project_identity_create", {"name": "mcp engineer", "instructions": persona}
    )
    assert team.inserts == 0
    assert len(team.roles) == 1
    assert team.roles[0]["instructions"] == _MCP_PERSONA
    assert result["existing"] is True
    assert result["instructions_differ"] is differ
    assert result["identity"]["id"] == "d" * 32
    assert result["identity"]["session_id"] == "e" * 32
    assert hint in result["note"]


async def test_concurrent_workstreams_get_separate_specialists_and_sessions():
    import asyncio

    team = _FakeTeam()
    names = ("MCP Engineer", "Docs Writer")
    await asyncio.gather(
        *(
            team.call("sys_project_identity_create", {"name": name, "instructions": f"You {name}"})
            for name in names
        )
    )
    opened = await asyncio.gather(
        *(team.call("sys_project_identity_session", {"identity": name}) for name in names)
    )
    assert {result["identity"]["name"] for result in opened} == set(names)
    assert len({result["session_id"] for result in opened}) == 2
    assert team.inserts == 2


async def test_failed_startup_is_reported_and_a_retry_resumes_the_archived_session():
    team = _FakeTeam(
        [
            {
                "id": "d" * 32,
                "name": "MCP Engineer",
                "builtin": False,
                "instructions": _MCP_PERSONA,
                "active_session_id": "e" * 32,
                "active_session_state": "archived",
            }
        ]
    )
    team.session_failures = 1
    failed = await team.call("sys_project_identity_session", {"identity": "MCP Engineer"})
    assert "HTTP 503" in failed["error"]
    resumed = await team.call("sys_project_identity_session", {"identity": "MCP Engineer"})
    assert resumed["created"] is True
    assert resumed["previous_state"] == "archived"
    assert resumed["session_id"] == "f" * 32
    assert team.inserts == 0


def _png_bytes() -> bytes:
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), (200, 0, 100)).save(out, format="PNG")
    return out.getvalue()


def _file_view_client(content: bytes, content_type: str, seen: list):
    def handler(request):
        seen.append(
            (request.method, request.url.path, request.headers.get(ORCHESTRATION_SOURCE_HEADER))
        )
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        return httpx.Response(200, content=content, headers={"content-type": content_type})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")


@pytest.mark.parametrize(
    "url",
    [
        f"/v1/projects/{PROJECT}/ticket-attachments/{TICKET}/content",
        f"http://127.0.0.1:6768/v1/projects/{PROJECT}/ticket-attachments/{TICKET}/content",
    ],
)
async def test_file_view_returns_a_ticket_screenshot_as_an_image(url):
    from omnigent.runtime.mcp_tool_result import decode_mcp_image_result

    seen: list = []
    async with _file_view_client(_png_bytes(), "image/png", seen) as client:
        output = await execute_ticket_tool("sys_project_file_view", {"url": url}, client, SOURCE)
    result = decode_mcp_image_result(json.loads(output))
    assert result is not None
    assert [block["type"] for block in result.content] == ["text", "image"]
    assert result.content[1]["mimeType"] == "image/png"
    assert seen[-1] == (
        "GET",
        f"/v1/projects/{PROJECT}/ticket-attachments/{TICKET}/content",
        SOURCE,
    )


async def test_kpi_tools_read_and_replace_the_projects_kpis():
    seen: list = []

    def handler(request):
        seen.append((request.method, request.url.path, request.url.query, request.content))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        return httpx.Response(200, json={"object": "project.kpis", "revision": 2})

    kpi = {"name": "Spend", "metric": "spend_usd", "why": "Budget.", "target": 50}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        read = await execute_ticket_tool("sys_project_kpis_get", {}, client, SOURCE)
        written = await execute_ticket_tool(
            "sys_project_kpis_set",
            {"kpis": [{**kpi, "direction": "at_most"}], "base_revision": 1},
            client,
            SOURCE,
        )
        invalid = await execute_ticket_tool(
            "sys_project_kpis_set", {"kpis": [kpi]}, client, SOURCE
        )
    assert json.loads(read)["revision"] == 2
    assert json.loads(written)["revision"] == 2
    assert "error" in json.loads(invalid)
    kpi_calls = [call for call in seen if call[1] == f"/v1/projects/{PROJECT}/kpis"]
    assert [(method, query) for method, _, query, _ in kpi_calls] == [
        ("GET", b"window=7d"),
        ("PUT", b""),
    ]
    assert json.loads(kpi_calls[1][3]) == {
        "kpis": [{**kpi, "direction": "at_most"}],
        "base_revision": 1,
    }


async def test_telemetry_role_filters_by_the_roles_identity():
    seen: list = []
    role_id = "e" * 32

    def handler(request):
        seen.append((request.url.path, request.url.query))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.url.path.endswith("/identities"):
            return httpx.Response(
                200, json={"data": [{"id": role_id, "name": "PM", "builtin": False}]}
            )
        return httpx.Response(200, json={"object": "project.telemetry"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        await execute_ticket_tool("sys_project_telemetry_get", {"role": "pm"}, client, SOURCE)
        missing = await execute_ticket_tool(
            "sys_project_telemetry_get", {"role": "Nobody"}, client, SOURCE
        )
    telemetry = [query for path, query in seen if path.endswith("/telemetry")]
    assert telemetry == [f"window=7d&identity_id={role_id}".encode()]
    assert "error" in json.loads(missing)


async def test_ticket_list_passes_completed_since_and_keeps_finish_times_compact():
    seen: list = []

    def handler(request):
        seen.append(request.url.query)
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        row = {"id": TICKET, "title": "T", "completed_at": 5, "landed_at": 4, "description": "x"}
        return httpx.Response(200, json={"data": [row], "stages": [], "has_more": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        page = json.loads(
            await execute_ticket_tool("sys_ticket_list", {"completed_since": 100}, client, SOURCE)
        )
        await execute_ticket_tool(
            "sys_ticket_list", {"updated_since": 200, "stage_id": "merged"}, client, SOURCE
        )
    finished, changed = [query for query in seen if b"include_times=true" in query]
    assert b"completed_since=100" in finished
    assert b"updated_since=200" in changed and b"stage_id=merged" in changed
    assert page["data"] == [{"id": TICKET, "title": "T", "completed_at": 5, "landed_at": 4}]


async def test_file_view_refuses_another_projects_file_without_fetching_it():
    seen: list = []
    other = "d" * 32
    async with _file_view_client(b"", "image/png", seen) as client:
        output = await execute_ticket_tool(
            "sys_project_file_view",
            {"url": f"/v1/projects/{other}/files/{TICKET}/content"},
            client,
            SOURCE,
        )
    assert json.loads(output) == {"error": "That file belongs to another project"}
    assert [path for _, path, _ in seen] == [f"/v1/sessions/{SOURCE}"]


async def test_file_view_reads_text_and_saves_into_the_workspace(tmp_path):
    seen: list = []
    async with _file_view_client(b"INFO ok\n", "text/plain; charset=utf-8", seen) as client:
        output = await execute_ticket_tool(
            "sys_project_file_view",
            {"url": f"/v1/projects/{PROJECT}/files/{TICKET}/content", "save_path": "out/run.log"},
            client,
            SOURCE,
            tmp_path,
        )
    result = json.loads(output)
    assert result["text"] == "INFO ok\n"
    assert (tmp_path / "out" / "run.log").read_bytes() == b"INFO ok\n"


async def test_file_view_rejects_other_paths_and_workspace_escapes(tmp_path):
    seen: list = []
    async with _file_view_client(b"x", "text/plain", seen) as client:
        bad_path = await execute_ticket_tool(
            "sys_project_file_view", {"url": "/v1/sessions/x/files/y/content"}, client, SOURCE
        )
        escape = await execute_ticket_tool(
            "sys_project_file_view",
            {"url": f"/v1/projects/{PROJECT}/files/{TICKET}/content", "save_path": "../x"},
            client,
            SOURCE,
            tmp_path,
        )
    assert "Not a project file path" in json.loads(bad_path)["error"]
    assert "error" in json.loads(escape)
    assert all(path == f"/v1/sessions/{SOURCE}" for _, path, _ in seen)


async def test_identity_tools_no_longer_take_or_return_scope() -> None:
    from omnigent.tools.builtins.project_tickets import CreateIdentity, UpdateIdentity

    for model in (CreateIdentity, UpdateIdentity):
        assert {"owns", "does_not_own", "scope"}.isdisjoint(model.model_fields)
    with pytest.raises(ValueError):
        CreateIdentity(name="PM", instructions="Plan.", owns=["plans"])
    with pytest.raises(ValueError, match="new name or instructions"):
        UpdateIdentity(identity="PM")
    assert "owns" not in TICKET_TOOLS["sys_project_identity_create"]().description()

    stored_scope = {"owns": ["plans"], "excludes": []}
    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        role = {
            "id": "r1",
            "name": "PM",
            "instructions": "Plan.",
            "builtin": False,
            "scope": stored_scope,
        }
        if request.method == "GET":
            return httpx.Response(200, json={"data": [role]})
        return httpx.Response(200, json={**role, "instructions": "Plan more."})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        listed = json.loads(
            await execute_ticket_tool("sys_project_identity_list", {}, client, SOURCE)
        )
        updated = json.loads(
            await execute_ticket_tool(
                "sys_project_identity_update",
                {"identity": "PM", "instructions": "Plan more."},
                client,
                SOURCE,
            )
        )
    assert "scope" not in listed["data"][0]
    assert updated == {"identity": {"id": "r1", "name": "PM", "instructions": "Plan more."}}
    # The edit sends no scope, so the stored one is left as it was.
    patch = next(body for method, _, body in seen if method == "PATCH")
    assert patch == {"instructions": "Plan more."}


async def test_ticket_list_query_searches_and_keeps_the_match():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        seen.append(request)
        row = {"id": TICKET, "title": "Login bug", "description": "Long", "stage_id": "open"}
        return httpx.Response(
            200,
            json={
                "stages": [],
                "data": [{**row, "match": {"field": "title", "snippet": ""}}],
                "has_more": True,
                "last_id": TICKET,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        found = json.loads(
            await execute_ticket_tool(
                "sys_ticket_list",
                {"query": "login", "after": SOURCE, "limit": 5},
                client,
                SOURCE,
            )
        )
        refused = json.loads(
            await execute_ticket_tool(
                "sys_ticket_list", {"query": "login", "stage_id": "open"}, client, SOURCE
            )
        )
        refused_since = json.loads(
            await execute_ticket_tool(
                "sys_ticket_list", {"query": "login", "completed_since": 1}, client, SOURCE
            )
        )
        refused_updated = json.loads(
            await execute_ticket_tool(
                "sys_ticket_list", {"query": "login", "updated_since": 1}, client, SOURCE
            )
        )
    assert len(seen) == 1
    assert seen[0].url.path == f"/v1/projects/{PROJECT}/tickets/search"
    assert dict(seen[0].url.params) == {"q": "login", "limit": "5", "after": SOURCE}
    assert found["data"] == [
        {
            "id": TICKET,
            "title": "Login bug",
            "stage_id": "open",
            "match": {"field": "title", "snippet": ""},
        }
    ]
    assert found["has_more"] is True and found["last_id"] == TICKET
    assert "stage_id" in refused["error"]
    assert "completed_since" in refused_since["error"]
    assert "updated_since" in refused_updated["error"]


async def test_line_stats_tool_counts_missing_commits_here_and_posts_them(monkeypatch):
    from types import SimpleNamespace

    import omnigent.server.project_line_stats as line_stats_module
    from omnigent.server.project_landing import _default_checkout

    known, gone = "a" * 40, "b" * 40
    monkeypatch.setattr(
        line_stats_module,
        "line_stats",
        lambda checkout, sha: (
            SimpleNamespace(added=3, removed=1, raw_added=13, raw_removed=1, files=2)
            if sha == known
            else None
        ),
    )
    seen: list = []
    missing = {"shas": [known, gone], "remaining": 4}

    def handler(request):
        seen.append((request.method, request.url.path, request.content))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.url.path.endswith("/line-stats/missing"):
            return httpx.Response(200, json=missing)
        return httpx.Response(200, json={"recorded": 1})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        result = json.loads(
            await execute_ticket_tool("sys_project_line_stats_record", {}, client, SOURCE)
        )
        missing["shas"] = []
        idle = json.loads(
            await execute_ticket_tool("sys_project_line_stats_record", {}, client, SOURCE)
        )
    assert result == {
        "recorded": 1,
        "unreachable": 1,
        "remaining": 4,
        "checkout": str(_default_checkout()),
        "next_after_sha": gone,
    }
    posts = [json.loads(body) for method, _, body in seen if method == "POST"]
    assert posts == [
        {
            "stats": [
                {
                    "sha": known,
                    "added": 3,
                    "removed": 1,
                    "raw_added": 13,
                    "raw_removed": 1,
                    "files": 2,
                }
            ]
        }
    ]
    # Nothing missing: one cheap read and no write.
    assert idle == {"recorded": 0, "unreachable": 0, "remaining": 0}


async def test_line_stats_tool_needs_a_git_checkout_on_this_host(monkeypatch, tmp_path):
    import omnigent.runner.project_tickets as runner_tickets
    import omnigent.server.project_line_stats as line_stats_module

    # Like an installed package: the default isn't a git checkout.
    monkeypatch.setattr(
        "omnigent.server.project_landing._default_checkout", lambda: tmp_path / "site-packages"
    )
    (tmp_path / "site-packages").mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    shas = [c * 40 for c in "abc"]
    counted: list = []

    def stats(checkout, sha):
        counted.append((checkout, sha))
        return SimpleNamespace(added=1, removed=0, raw_added=1, raw_removed=0, files=1)

    monkeypatch.setattr(line_stats_module, "line_stats", stats)
    seen: list = []

    def handler(request):
        seen.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == f"/v1/sessions/{SOURCE}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if request.url.path.endswith("/line-stats/missing"):
            return httpx.Response(200, json={"shas": shas, "remaining": 7})
        return httpx.Response(200, json={"recorded": 1})

    async def call(body):
        return json.loads(
            await execute_ticket_tool("sys_project_line_stats_record", body, client, SOURCE)
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    ) as client:
        no_checkout = await call({})
        relative = await call({"checkout": "repo"})
        assert not counted and not [entry for entry in seen if entry[0] == "POST"]
        # A time budget stops after the first commit and pages past it.
        monkeypatch.setattr(runner_tickets, "_LINE_STATS_BUDGET_S", 0.0)
        paged = await call({"checkout": str(repo), "after_sha": "0" * 40, "limit": 3})
    assert "isn't a git checkout" in no_checkout["error"]
    assert no_checkout["remaining"] == 10
    assert "absolute path" in relative["error"]
    assert counted == [(repo, shas[0])]
    assert paged == {
        "recorded": 1,
        "unreachable": 0,
        "remaining": 9,
        "checkout": str(repo),
        "next_after_sha": shas[0],
    }
    gets = [params for method, path, params in seen if path.endswith("/missing")]
    assert gets[-1] == {"limit": "3", "after": "0" * 40}


async def test_a_branch_proposes_working_state_and_the_main_session_resolves_it(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        "omnigent.runner.session_message.peer_session_messaging_enabled", lambda: True
    )
    role, main, branch, helper = "d" * 32, "e" * 32, SOURCE, "f" * 32
    memory: dict[str, str] = {}
    messages: list[tuple[str, str, str]] = []
    scopes = {
        branch: {
            "owner": "project",
            "identity_id": role,
            "branch_of": main,
            "working_state_path": f"/identities/{role}/branches/{branch}/working-state",
        },
        main: {"owner": "project", "identity_id": role, "branch_of": None},
        # A branch's sub-agent shares the branch's scope.
        helper: {
            "owner": "project",
            "identity_id": role,
            "branch_of": main,
            "working_state_path": f"/identities/{role}/branches/{branch}/working-state",
        },
    }

    def handler(request):
        caller = request.headers[ORCHESTRATION_SOURCE_HEADER]
        path = request.url.path
        if path == f"/v1/sessions/{caller}":
            return httpx.Response(200, json={"project_id": PROJECT})
        if path == "/v1/memory/scope":
            return httpx.Response(200, json=scopes[caller])
        if path == "/v1/memory/entry":
            body = json.loads(request.content)
            memory[body["path"]] = body["content"]
            return httpx.Response(200, json={"path": body["path"]})
        if path == f"/v1/sessions/{branch}" and caller == main:
            return httpx.Response(200, json={"side_chat_parent_id": main})
        assert path.endswith("/events")
        target = path.split("/")[3]
        messages.append((caller, target, json.loads(request.content)["data"]["message"]))
        return httpx.Response(200, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server.test"
    ) as client:
        proposed = json.loads(
            await execute_ticket_tool(
                "sys_project_working_state_propose",
                {"summary": "Venue booked: Hub A.", "edits": "Open: book venue -> done."},
                client,
                branch,
            )
        )
        resolved = json.loads(
            await execute_ticket_tool(
                "sys_project_working_state_resolve",
                {"branch_session_id": branch, "outcome": "merged", "reason": "Folded in."},
                client,
                main,
            )
        )
        # Neither side may play the other's part.
        wrong_side = [
            json.loads(
                await execute_ticket_tool(
                    "sys_project_working_state_propose",
                    {"summary": "x", "edits": "y"},
                    client,
                    main,
                )
            ),
            json.loads(
                await execute_ticket_tool(
                    "sys_project_working_state_resolve",
                    {"branch_session_id": main, "outcome": "declined", "reason": "x"},
                    client,
                    branch,
                )
            ),
            # A branch's sub-agent, and a proposal over the memory size limit.
            json.loads(
                await execute_ticket_tool(
                    "sys_project_working_state_propose",
                    {"summary": "x", "edits": "y"},
                    client,
                    helper,
                )
            ),
            json.loads(
                await execute_ticket_tool(
                    "sys_project_working_state_propose",
                    {"summary": "é" * 3000, "edits": "é" * 11_000},
                    client,
                    branch,
                )
            ),
        ]

    proposal = f"/identities/{role}/branches/{branch}/merge-proposal"
    outcome = f"/identities/{role}/merges/{branch}"
    assert proposed["status"] == "proposed" and proposed["proposal_path"] == proposal
    assert "Venue booked: Hub A." in memory[proposal]
    # The main session gets the proposal and how to answer it; the branch gets the outcome.
    to_main, to_branch = messages
    assert to_main[:2] == (branch, main) and "Venue booked: Hub A." in to_main[2]
    assert f"branch_session_id={branch}" in to_main[2]
    assert resolved["status"] == "merged" and memory[outcome].startswith("Outcome: merged")
    assert to_branch[:2] == (main, branch) and "Folded in." in to_branch[2]
    assert all("error" in result for result in wrong_side) and len(messages) == 2
