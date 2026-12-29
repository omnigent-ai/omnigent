// Session list rows in the shapes the server sends them. A test fixture with
// fields the server leaves out (such as `object`) hides wire-shape bugs.

import type { Conversation } from "@/hooks/useConversations";

/**
 * A `GET /v1/sessions?visibility=mine` page as the list route returns it: a run
 * of the route against the server's route-test app, with one titled, labelled
 * session and one bare one. Ids and timestamps are replaced; nothing else is.
 * The route dumps each `SessionListItem` with `exclude_none`, so null fields
 * and `object` are absent.
 */
export const WIRE_SESSION_PAGE = {
  object: "list",
  data: [
    {
      id: "sess_titled",
      agent_id: "ag_wire",
      agent_name: "wire-agent",
      status: "idle",
      created_at: 1_700_000_000,
      updated_at: 1_700_000_000,
      title: "Example title",
      project_id: "Example",
      labels: {},
      pending_elicitations_count: 0,
      pending_elicitations_revision: 0,
      background_work_running: false,
      archived: false,
      comments_count: 0,
      viewer_unread: false,
      pull_requests_synced: false,
    },
    {
      id: "sess_bare",
      agent_id: "ag_wire",
      agent_name: "wire-agent",
      status: "idle",
      created_at: 1_700_000_000,
      updated_at: 1_700_000_000,
      labels: {},
      pending_elicitations_count: 0,
      pending_elicitations_revision: 0,
      background_work_running: false,
      archived: false,
      comments_count: 0,
      viewer_unread: false,
      pull_requests_synced: false,
    },
  ],
  first_id: "sess_titled",
  last_id: "sess_bare",
  has_more: false,
  page_boundary: { id: "sess_bare", created_at: 1_700_000_000, updated_at: 1_700_000_000 },
} as const;

/**
 * A list row with only the fields `SessionListItem` always sends: every other
 * field defaults to null, so the list route leaves it out.
 */
export const WIRE_MINIMAL_ROW = {
  id: "sess_minimal",
  agent_id: "ag_wire",
  status: "idle",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_000,
  labels: {},
  pending_elicitations_count: 0,
  pending_elicitations_revision: 0,
  background_work_running: false,
  archived: false,
  comments_count: 0,
  viewer_unread: false,
} as const;

/**
 * A titled list row as a server that names the viewer's access level sends it,
 * with `fields` over it. No `object`, as on the wire.
 */
export function wireListRow(id: string, fields: Partial<Conversation> = {}): Conversation {
  return {
    id,
    agent_id: "ag_wire",
    agent_name: "wire-agent",
    status: "idle",
    created_at: 1_700_000_000,
    updated_at: 1_700_000_000,
    title: id,
    labels: {},
    permission_level: 4,
    pending_elicitations_count: 0,
    pending_elicitations_revision: 0,
    background_work_running: false,
    archived: false,
    comments_count: 0,
    viewer_unread: false,
    pull_requests_synced: false,
    ...fields,
  };
}

/**
 * A `SessionListItem` with every field set, dumped as the list route dumps it
 * (`model_dump(exclude_none=True)`), including the fields this client doesn't
 * declare and a status it doesn't name.
 */
export const WIRE_FULL_ROW = {
  family: {
    id: "fam_1",
    representative_id: "sess_full",
    pinned: true,
    pinned_at: "1700000000000",
  },
  id: "sess_full",
  agent_id: "ag_1",
  agent_name: "example-agent",
  harness: "claude-native",
  status: "waiting",
  created_at: 1_700_000_000,
  updated_at: 1_700_000_100,
  title: "Example title",
  labels: { "omnigent.pinned": "1700000000000" },
  runner_id: "run_1",
  host_id: "host_1",
  runner_online: true,
  host_online: true,
  reasoning_effort: "high",
  permission_level: 4,
  owner: "alice",
  external_session_id: "ext_1",
  shared_with_others: false,
  pending_elicitations_count: 1,
  pending_elicitations_revision: 3,
  background_work_running: true,
  blocked_on: "permission prompt",
  workspace: "/work/example",
  git_branch: "feature/example",
  archived: false,
  comments_count: 2,
  comments_updated_at: 1_700_000_050_000_000,
  viewer_last_seen: 1_700_000_090,
  viewer_unread: true,
  viewer_read_state_revision: 1_700_000_090_000_000,
  search_snippet: "…match…",
  parent_session_id: "sess_parent",
  project_id: "proj_1",
  pull_request: {
    url: "https://example.com/example/repo/pull/7",
    provider: "github",
    provider_display: {
      id: "github",
      display_name: "GitHub",
      request_name: "pull request",
      number_prefix: "#",
    },
    repository: "example/repo",
    number: 7,
    title: "Example PR",
    state: "OPEN",
    is_draft: false,
    state_checked_at: 1_700_000_080.5,
  },
  additional_pull_request_numbers: [6, 5],
  pull_requests_synced: true,
} as const;

/**
 * The bare row of {@link WIRE_SESSION_PAGE} as the updates stream sends it: a
 * full dump without `search_snippet`, null fields included.
 */
export const WIRE_STREAMED_ROW = {
  family: null,
  id: "sess_streamed",
  agent_id: "ag_wire",
  agent_name: "wire-agent",
  harness: null,
  status: "idle",
  created_at: 1_700_000_200,
  updated_at: 1_700_000_200,
  title: null,
  labels: {},
  runner_id: null,
  host_id: null,
  runner_online: null,
  host_online: null,
  reasoning_effort: null,
  permission_level: null,
  owner: null,
  external_session_id: null,
  shared_with_others: null,
  pending_elicitations_count: 0,
  pending_elicitations_revision: 0,
  background_work_running: false,
  blocked_on: null,
  workspace: null,
  git_branch: null,
  archived: false,
  comments_count: 0,
  comments_updated_at: null,
  viewer_last_seen: null,
  viewer_unread: false,
  viewer_read_state_revision: null,
  parent_session_id: null,
  project_id: null,
  pull_request: null,
  additional_pull_request_numbers: null,
  pull_requests_synced: false,
} as const;
