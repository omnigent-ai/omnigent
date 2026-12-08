import { afterEach, describe, expect, it, vi } from "vitest";

import { authenticatedFetch } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";
import {
  OTTO_CHAT_WINDOW,
  answerOttoPrompt,
  createOttoRule,
  deleteOttoRule,
  dismissSuggestion,
  getOttoNotificationPrefs,
  getOttoRules,
  getOttoStatus,
  isInAppPath,
  listNeedsYou,
  listOttoItems,
  listOttoPrompts,
  liveSuggestionState,
  needsYouFromWire,
  needsYouListFromWire,
  markOttoOpened,
  markOttoSeen,
  openOtto,
  ottoRulesFromWire,
  ottoStatusFromWire,
  runOttoPersonAction,
  saveOttoNotificationPrefs,
  sendToOtto,
  snoozeNeedsYou,
  snoozeSuggestion,
  snoozeUntil,
  updateOttoRule,
} from "./ottoApi";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

describe("Otto wire shapes", () => {
  it("reads the status, treating an unknown state as ready", () => {
    expect(
      ottoStatusFromWire({
        session_id: "s1",
        state: "dreaming" as never,
        needs_you_count: -2,
        unread: true,
        unread_item_id: "m9",
        unread_preview: "  The Lead replied.  ",
        first_run: false,
      }),
    ).toEqual({
      sessionId: "s1",
      state: "ready",
      offlineReason: null,
      needsYouCount: 0,
      unread: true,
      unreadItemId: "m9",
      unreadPreview: "The Lead replied.",
      firstRun: false,
    });
  });

  it("keeps known Needs-you rows with in-app links only", () => {
    const items = needsYouFromWire([
      { id: "a", kind: "decision", title: "Choose", waiting_since: 100, href: "/tickets/T-1" },
      { id: "b", kind: "approval", title: "Approve", waiting_since: 100, href: "https://x.test" },
      { id: "d", kind: "blocked", title: "Unblock", waiting_since: 100, href: "//x.test/a" },
      { id: "e", kind: "blocked", title: "Unblock", waiting_since: 100, href: "/\\x.test/a" },
      { id: "c", kind: "gossip" as never, title: "Nope", waiting_since: 100 },
    ]);
    expect(items).toEqual([
      {
        id: "a",
        kind: "decision",
        title: "Choose",
        where: null,
        waitingSinceMs: 100_000,
        why: null,
        href: "/tickets/T-1",
        refs: { ticketId: null, sessionId: null, elicitationId: null },
      },
      {
        id: "b",
        kind: "approval",
        title: "Approve",
        where: null,
        waitingSinceMs: 100_000,
        why: null,
        href: null,
        refs: { ticketId: null, sessionId: null, elicitationId: null },
      },
      expect.objectContaining({ id: "d", href: null }),
      expect.objectContaining({ id: "e", href: null }),
    ]);
  });
});

describe("in-app paths", () => {
  it("allows only paths inside the app, by the server's rule", () => {
    expect(isInAppPath("/tickets/T-1?tab=a#b")).toBe(true);
    expect(isInAppPath("/")).toBe(true);
    for (const href of [
      "https://example.com/",
      "//example.com/",
      "/\\example.com/",
      "/a\\b",
      "/\t/example.com/",
      "/a\nb",
      "/a\u007fb",
      "tickets/T-1",
      "",
    ]) {
      expect(isInAppPath(href), href).toBe(false);
    }
  });
});

describe("Needs-you list wire shape", () => {
  it("reads has_more and ignores the extra project and refs fields", () => {
    const list = needsYouListFromWire({
      items: [
        {
          id: "a",
          kind: "decision",
          title: "Choose",
          waiting_since: 1,
          project: { id: "p1", name: "web-app", board: "factory" },
          refs: { ticket_id: "t1" },
        },
      ],
      has_more: true,
    });
    expect(list.hasMore).toBe(true);
    expect(list.items[0]).not.toHaveProperty("project");
  });
});

describe("Needs-you refs", () => {
  it("keeps what an item is about", () => {
    const [item] = needsYouFromWire([
      {
        id: "a",
        kind: "approval",
        title: "Approve",
        waiting_since: 1,
        refs: { session_id: "s1", elicitation_id: "e1" },
      },
    ]);
    expect(item.refs).toEqual({ ticketId: null, sessionId: "s1", elicitationId: "e1" });
  });
});

describe("suggestion states and rules", () => {
  it("reads the rules and the snoozed or dismissed suggestions, dropping unknown states", () => {
    const rules = ottoRulesFromWire({
      rules: [
        {
          id: "r1",
          text: "Less like this: Look at the red build.",
          trigger_kind: "automation_failing",
          project_id: null,
          from_suggestion: "brief:d1",
          created_at: 1,
          updated_at: 1,
        },
        {
          id: "r2",
          text: "Less about web-app",
          trigger_kind: "gossip" as never,
          project_id: "p1",
          from_suggestion: null,
          created_at: 2,
          updated_at: 2,
        },
      ],
      suggestions: {
        "brief:d1": { state: "snoozed", until: 1_800_000_000 },
        "brief:d2": { state: "dismissed", until: null },
        "brief:d3": { state: "archived", until: null },
      },
    });
    expect(rules.rules).toEqual([
      {
        id: "r1",
        text: "Less like this: Look at the red build.",
        triggerKind: "automation_failing",
        projectId: null,
        fromSuggestion: "brief:d1",
      },
      {
        id: "r2",
        text: "Less about web-app",
        triggerKind: null,
        projectId: "p1",
        fromSuggestion: null,
      },
    ]);
    expect(rules.suggestions).toEqual({
      "brief:d1": { state: "snoozed", untilMs: 1_800_000_000_000 },
      "brief:d2": { state: "dismissed", untilMs: null },
    });
  });

  it("counts a snooze whose time has passed as no state", () => {
    const snoozed = { state: "snoozed" as const, untilMs: 1_000 };
    expect(liveSuggestionState(snoozed, 999)).toBe(snoozed);
    expect(liveSuggestionState(snoozed, 1_000)).toBeUndefined();
    expect(liveSuggestionState({ state: "dismissed", untilMs: null }, 1_000_000)).toEqual({
      state: "dismissed",
      untilMs: null,
    });
    expect(liveSuggestionState(undefined)).toBeUndefined();
  });
});

describe("snooze times", () => {
  // Wednesday 2026-12-02 15:30 local time.
  const wednesday = new Date(2026, 11, 2, 15, 30);

  it("comes back in an hour, tomorrow at 9 or next Monday at 9", () => {
    expect(snoozeUntil("hour", wednesday)).toEqual(new Date(2026, 11, 2, 16, 30));
    expect(snoozeUntil("tomorrow", wednesday)).toEqual(new Date(2026, 11, 3, 9, 0));
    expect(snoozeUntil("next_week", wednesday)).toEqual(new Date(2026, 11, 7, 9, 0));
  });

  it("skips to the following Monday when it's already Monday", () => {
    const monday = new Date(2026, 11, 7, 8, 0);
    expect(snoozeUntil("next_week", monday)).toEqual(new Date(2026, 11, 14, 9, 0));
  });
});

describe("the live client", () => {
  const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });

  afterEach(() => vi.mocked(authenticatedFetch).mockReset());

  it("reads Otto's status", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({
        session_id: "s1",
        state: "working",
        offline_reason: null,
        needs_you_count: 2,
        unread: true,
        unread_item_id: "m3",
        unread_preview: "The Lead replied.",
        first_run: false,
      }),
    );
    expect(await getOttoStatus()).toMatchObject({ sessionId: "s1", state: "working" });
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/assistant?provision=false");
  });

  it("creates Otto only when its page opens it", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async () =>
      json({
        session_id: null,
        state: "not_started",
        needs_you_count: 1,
        unread: false,
        first_run: true,
      }),
    );
    expect((await getOttoStatus()).state).toBe("not_started");
    await openOtto();
    expect(vi.mocked(authenticatedFetch).mock.calls.map(([url]) => url)).toEqual([
      "/v1/assistant?provision=false",
      "/v1/assistant",
    ]);
  });

  it("reads Needs you", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({
        items: [{ id: "a", kind: "decision", title: "Choose", waiting_since: 1 }],
        has_more: false,
      }),
    );
    expect((await listNeedsYou()).items.map((item) => item.id)).toEqual(["a"]);
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/assistant/needs-you");
  });

  it("reads Otto's newest chat items, oldest first", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({
        object: "list",
        data: [{ id: "m2" }, { id: "m1" }],
        first_id: "m2",
        last_id: "m1",
        has_more: false,
      }),
    );
    expect((await listOttoItems("s1")).map((item) => item.id)).toEqual(["m1", "m2"]);
    const [url] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe(`/v1/sessions/s1/items?limit=${OTTO_CHAT_WINDOW}&order=desc`);
  });

  it("sends the person's message to Otto's session", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(json({ status: "accepted" }));
    await sendToOtto("s1", "What needs me?");
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe("/v1/sessions/s1/events");
    expect(JSON.parse(String(init?.body))).toEqual({
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: "What needs me?" }] },
    });
  });

  it("uploads images to Otto's session, then sends them with the text", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async (url) =>
      String(url).endsWith("/resources/files")
        ? json({ id: "file_1", name: "board.png", bytes: 3, created_at: 1 })
        : json({ status: "accepted" }),
    );
    const image = new File(["png"], "board.png", { type: "image/png" });

    await sendToOtto("s1", "What's this?", [image]);

    const urls = vi.mocked(authenticatedFetch).mock.calls.map(([url]) => url);
    expect(urls).toEqual(["/v1/sessions/s1/resources/files", "/v1/sessions/s1/events"]);
    const [, init] = vi.mocked(authenticatedFetch).mock.calls[1];
    expect(JSON.parse(String(init?.body)).data.content).toEqual([
      { type: "input_text", text: "What's this?" },
      { type: "input_image", file_id: "file_1", filename: "board.png" },
    ]);
  });

  it("runs each person-only action on its project's board, as a plain person request", async () => {
    const ticket = { id: "t1", project_id: "p1", title: "Pick a base branch", stage_id: "open" };
    vi.mocked(authenticatedFetch).mockImplementation(async () =>
      json({ ticket, comment: { id: "c1" }, ...ticket, enabled: true }),
    );
    const feature = { id: "p1", name: "web-app", board: "board" } as const;
    const factory = { ...feature, board: "factory" } as const;
    const onTicket = { id: "t1", title: "Pick a base branch", number: 14, href: null };
    const signing = { ...onTicket, ask: null, approved: null };

    await runOttoPersonAction(
      { action: "post_comment", project: feature, ticket: onTicket, text: "Use main." },
      "Use main, please.",
    );
    await runOttoPersonAction({
      action: "post_comment",
      project: factory,
      ticket: onTicket,
      text: "Use main.",
    });
    await runOttoPersonAction({
      action: "sign_off",
      project: feature,
      ticket: signing,
      label: "risk-ok",
    });
    await runOttoPersonAction({
      action: "sign_off",
      project: factory,
      ticket: signing,
      label: "product-ok",
    });
    await runOttoPersonAction({ action: "factory_on", project: feature });

    const sent = vi.mocked(authenticatedFetch).mock.calls.map(([url, init]) => ({
      url,
      method: init?.method,
      body: JSON.parse(String(init?.body)),
      headers: init?.headers,
    }));
    expect(sent.map(({ url, method, body }) => ({ url, method, body }))).toEqual([
      {
        url: "/v1/projects/p1/tickets/t1/comments",
        method: "POST",
        body: { text: "Use main, please." },
      },
      {
        url: "/v1/projects/p1/factory/tickets/t1/comments",
        method: "POST",
        body: { text: "Use main." },
      },
      {
        url: "/v1/projects/p1/tickets/t1",
        method: "PATCH",
        body: { add_labels: [{ key: "risk-ok", value: "" }] },
      },
      {
        url: "/v1/projects/p1/factory/tickets/t1",
        method: "PATCH",
        body: { add_labels: [{ key: "product-ok", value: "" }] },
      },
      { url: "/v1/projects/p1/factory", method: "PUT", body: { enabled: true } },
    ]);
    // Nothing marks these as Otto's: no session or source header rides along.
    for (const { headers } of sent) {
      expect(JSON.stringify(headers ?? {})).not.toMatch(/source|session/i);
    }
  });

  it("marks the chat seen up to an item, and reports a refusal", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(null, { status: 204 }));
    await markOttoSeen("m3");
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe("/v1/assistant/seen");
    expect(init).toMatchObject({ method: "POST", body: JSON.stringify({ item_id: "m3" }) });

    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({ error: { message: "That item isn't in Otto's session" } }, 404),
    );
    await expect(markOttoSeen("x")).rejects.toBeInstanceOf(ApiError);
  });

  it("reads and saves notification preferences, sending only what changed", async () => {
    const wire = {
      toasts: true,
      sound: false,
      desktop: "needs_you",
      quiet_hours: { enabled: true, start_hour: 9, end_hour: 18, timezone: "Europe/London" },
    };
    vi.mocked(authenticatedFetch).mockResolvedValue(json(wire));
    expect((await getOttoNotificationPrefs()).quietHours.timezone).toBe("Europe/London");
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/assistant/notifications");

    vi.mocked(authenticatedFetch).mockResolvedValue(json({ ...wire, sound: true }));
    const saved = await saveOttoNotificationPrefs({ sound: true, quietHours: { startHour: 8 } });
    expect(saved.sound).toBe(true);
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[1];
    expect(url).toBe("/v1/assistant/notifications");
    expect(init?.method).toBe("PATCH");
    expect(JSON.parse(String(init?.body))).toEqual({ sound: true, quiet_hours: { start_hour: 8 } });
  });

  it("counts a visit to Otto's page, and ignores a failure", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(null, { status: 204 }));
    await markOttoOpened();
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe("/v1/assistant/opened");
    expect(init).toMatchObject({ method: "POST" });

    vi.mocked(authenticatedFetch).mockRejectedValue(new TypeError("offline"));
    await expect(markOttoOpened()).resolves.toBeUndefined();
  });

  it("reads Otto's waiting cards from its session and answers one as the person", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async () =>
      json({
        id: "s1",
        pending_elicitations: [
          {
            elicitation_id: "e1",
            params: { assistant_card: { version: 1, title: "File ticket", fields: [] } },
          },
        ],
      }),
    );
    expect((await listOttoPrompts("s1")).map((prompt) => prompt.title)).toEqual(["File ticket"]);
    expect(String(vi.mocked(authenticatedFetch).mock.calls[0][0])).toMatch(
      /^\/v1\/sessions\/s1\?include_items=false/,
    );

    vi.mocked(authenticatedFetch).mockResolvedValue(json({ queued: false }));
    await answerOttoPrompt("s1", "e1", "decline");
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[1];
    expect(url).toBe("/v1/sessions/s1/elicitations/e1/resolve");
    expect(init).toMatchObject({ method: "POST", body: JSON.stringify({ action: "decline" }) });
  });

  it("snoozes an item until a time, in epoch seconds, with the choice made", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(null, { status: 204 }));
    await snoozeNeedsYou("T-14", new Date(1_800_000_000_500), "tomorrow");
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe("/v1/assistant/needs-you/T-14/snooze");
    expect(JSON.parse(String(init?.body))).toEqual({ until: 1_800_000_000, choice: "tomorrow" });
  });

  it("snoozes and dismisses a suggestion, encoding its id", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({ id: "brief:d1", state: "snoozed", until: 1_800_000_000 }),
    );
    expect(await snoozeSuggestion("brief:d1", new Date(1_800_000_000_500), "hour")).toEqual({
      state: "snoozed",
      untilMs: 1_800_000_000_000,
    });
    const [snoozeUrl, snoozeInit] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(snoozeUrl).toBe("/v1/assistant/suggestions/brief%3Ad1/snooze");
    expect(snoozeInit).toMatchObject({ method: "POST" });
    expect(JSON.parse(String(snoozeInit?.body))).toEqual({ until: 1_800_000_000, choice: "hour" });

    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({ id: "brief:d1", state: "dismissed", until: null }),
    );
    expect(await dismissSuggestion("brief:d1")).toEqual({ state: "dismissed", untilMs: null });
    const [dismissUrl, dismissInit] = vi.mocked(authenticatedFetch).mock.calls[1];
    expect(dismissUrl).toBe("/v1/assistant/suggestions/brief%3Ad1/dismiss");
    expect(dismissInit).toMatchObject({ method: "POST", body: "{}" });
  });

  it("reads the person's rules and their suggestion states", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(json({ rules: [], suggestions: {} }));
    expect(await getOttoRules()).toEqual({ rules: [], suggestions: {} });
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/assistant/rules");
  });

  it("saves a rule with only the fields it has", async () => {
    const wire = {
      id: "r1",
      text: "Less like this: Look at the red build.",
      trigger_kind: "automation_failing",
      project_id: null,
      from_suggestion: "brief:d1",
      created_at: 1,
      updated_at: 1,
    };
    vi.mocked(authenticatedFetch).mockResolvedValue(json(wire));
    const saved = await createOttoRule({
      text: "Less like this: Look at the red build.",
      triggerKind: "automation_failing",
      fromSuggestion: "brief:d1",
    });
    expect(saved).toMatchObject({ id: "r1", triggerKind: "automation_failing" });
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(url).toBe("/v1/assistant/rules");
    expect(init).toMatchObject({ method: "POST" });
    expect(JSON.parse(String(init?.body))).toEqual({
      text: "Less like this: Look at the red build.",
      trigger_kind: "automation_failing",
      from_suggestion: "brief:d1",
    });
  });

  it("edits a rule's text and deletes a rule", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json({
        id: "r1",
        text: "Less about web-app",
        trigger_kind: null,
        project_id: "p1",
        from_suggestion: null,
        created_at: 1,
        updated_at: 2,
      }),
    );
    expect(await updateOttoRule("r1", "Less about web-app")).toMatchObject({
      id: "r1",
      projectId: "p1",
    });
    const [patchUrl, patchInit] = vi.mocked(authenticatedFetch).mock.calls[0];
    expect(patchUrl).toBe("/v1/assistant/rules/r1");
    expect(patchInit).toMatchObject({ method: "PATCH" });
    expect(JSON.parse(String(patchInit?.body))).toEqual({ text: "Less about web-app" });

    vi.mocked(authenticatedFetch).mockResolvedValue(json({ deleted: true }));
    await deleteOttoRule("r1");
    const [deleteUrl, deleteInit] = vi.mocked(authenticatedFetch).mock.calls[1];
    expect(deleteUrl).toBe("/v1/assistant/rules/r1");
    expect(deleteInit).toMatchObject({ method: "DELETE" });
  });
});
