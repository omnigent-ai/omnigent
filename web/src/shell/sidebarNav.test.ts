import { describe, expect, it, vi } from "vitest";
import type { Conversation, SessionSortBy } from "@/hooks/useConversations";
import { clearOptimisticTitles, recordOptimisticTitle } from "@/lib/optimisticTitles";
import { LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ } from "@/lib/permissionsApi";
import { orderSessionFamilies } from "@/lib/sessionFamilies";
import type { SidebarCustomOrder } from "@/lib/sidebarViewPreferences";
import {
  type ActiveChatOverride,
  appendPinWrites,
  bareConversationId,
  computeNextActiveOverride,
  conversationDisplayLabel,
  dedupeConversationsById,
  filterConversations,
  getConversationIconKind,
  groupConversations,
  getConversationAgentType,
  customSortOrder,
  isOwnedByViewer,
  isSharedAutomationRun,
  migratePinnedConversationIds,
  moveCustomOrder,
  moveMemberOrder,
  orderByPinnedTimestamp,
  pinOrderWrites,
  placeForksBelowSources,
  resolveSidebarDrop,
  sessionInSidebarFolder,
  sessionsListAcceptsDrop,
  sortConversations,
  startCustomOrder,
  STATUS_BUCKETS,
  statusBucket,
  dateBucket,
  withAutomationFolder,
} from "./sidebarNav";

function conversation(
  id: string,
  title: string | null,
  createdAt: Date,
  options: { labels?: Record<string, string>; updatedAt?: Date; archived?: boolean } = {},
): Conversation {
  return {
    id,
    object: "conversation",
    title,
    created_at: Math.floor(createdAt.getTime() / 1000),
    updated_at: Math.floor((options.updatedAt ?? createdAt).getTime() / 1000),
    labels: options.labels ?? {},
    permission_level: null,
    archived: options.archived,
  };
}

describe("filterConversations", () => {
  it("matches title and id case-insensitively", () => {
    const conversations = [
      conversation("conv_alpha", "Weather Notes", new Date(2026, 4, 14, 10)),
      conversation("conv_beta", "Build UI", new Date(2026, 4, 14, 9)),
      conversation("conv_gamma", null, new Date(2026, 4, 14, 8)),
    ];

    expect(filterConversations(conversations, " weather ").map((c) => c.id)).toEqual([
      "conv_alpha",
    ]);
    expect(filterConversations(conversations, "GAMMA").map((c) => c.id)).toEqual(["conv_gamma"]);
  });

  it("matches native wrapper default labels for untitled sessions", () => {
    const conversations = [
      conversation("conv_native", null, new Date(2026, 4, 14, 9), {
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      }),
      conversation("conv_codex", null, new Date(2026, 4, 14, 8), {
        labels: { "omnigent.wrapper": "codex-native-ui" },
      }),
      conversation("conv_pi", null, new Date(2026, 4, 14, 8), {
        labels: { "omnigent.wrapper": "pi-native-ui" },
      }),
      conversation("conv_other", null, new Date(2026, 4, 14, 8)),
    ];

    expect(filterConversations(conversations, "claude").map((c) => c.id)).toEqual(["conv_native"]);
    expect(filterConversations(conversations, "codex").map((c) => c.id)).toEqual(["conv_codex"]);
    expect(filterConversations(conversations, "pi").map((c) => c.id)).toEqual(["conv_pi"]);
  });
});

describe("computeNextActiveOverride", () => {
  const a = conversation("a", "A", new Date(2026, 4, 14, 9));
  const b = conversation("b", "B", new Date(2026, 4, 14, 10));

  it("returns null when no chat is active", () => {
    expect(computeNextActiveOverride(undefined, [a, b], null)).toBeNull();
  });

  it("snaps to the active chat's current updated_at on first observation", () => {
    expect(computeNextActiveOverride("a", [a, b], null)).toEqual({
      id: "a",
      updatedAt: a.updated_at,
    });
  });

  it("keeps the existing snapshot when activeId hasn't changed", () => {
    // The whole point of the freeze: a server-side updated_at bump on
    // the active chat must not refresh the snapshot.
    const frozen: ActiveChatOverride = { id: "a", updatedAt: 100 };
    const aBumped = { ...a, updated_at: 999 };
    expect(computeNextActiveOverride("a", [aBumped, b], frozen)).toBe(frozen);
  });

  it("snaps to the new active chat when navigating between chats", () => {
    expect(computeNextActiveOverride("b", [a, b], { id: "a", updatedAt: 100 })).toEqual({
      id: "b",
      updatedAt: b.updated_at,
    });
  });

  it("drops the override while the new active chat hasn't loaded yet", () => {
    expect(computeNextActiveOverride("c", [a, b], { id: "a", updatedAt: 100 })).toBeNull();
  });
});

describe("isOwnedByViewer", () => {
  it("prefers the owner, then reads the viewer's own grant level", () => {
    const me = "me@example.com";
    const cases: [string, Parameters<typeof isOwnedByViewer>[0], boolean][] = [
      ["the viewer's own row", { owner: me }, true],
      ["another owner's row", { owner: "other@example.com" }, false],
      ["no owner or level (permissions off)", {}, true],
      ["no owner, owner level", { owner: null, permission_level: LEVEL_OWNER }, true],
      // No owner-level grant left: the server sends owner: null with the viewer's own grant.
      ["no owner, read grant", { owner: null, permission_level: LEVEL_READ }, false],
      ["no owner, edit grant", { owner: null, permission_level: LEVEL_EDIT }, false],
    ];
    for (const [name, row, owned] of cases) {
      expect(isOwnedByViewer(row, me), name).toBe(owned);
    }
  });
});

describe("bareConversationId", () => {
  const hex = "0123456789abcdef0123456789abcdef";

  it("strips a legacy prefix down to the bare hex tail", () => {
    expect(bareConversationId(`conv_${hex}`)).toBe(hex);
    expect(bareConversationId(`ag_${hex}`)).toBe(hex);
  });

  it("strips dashes from a canonical uuid and lowercases", () => {
    expect(bareConversationId("01234567-89AB-CDEF-0123-456789ABCDEF")).toBe(hex);
  });

  it("is idempotent on an already-bare id", () => {
    expect(bareConversationId(hex)).toBe(hex);
  });

  it("leaves a non-uuid value unchanged", () => {
    expect(bareConversationId("not-a-uuid")).toBe("not-a-uuid");
  });
});

describe("migratePinnedConversationIds", () => {
  const hex = "0123456789abcdef0123456789abcdef";

  it("rewrites legacy prefixed pins to bare hex", () => {
    expect(migratePinnedConversationIds([`conv_${hex}`])).toEqual([hex]);
  });

  it("collapses a legacy id and its bare twin into one, keeping order", () => {
    const other = "fedcba9876543210fedcba9876543210";
    expect(migratePinnedConversationIds([`conv_${other}`, `conv_${hex}`, hex])).toEqual([
      other,
      hex,
    ]);
  });
});

describe("dedupeConversationsById", () => {
  it("keeps the first occurrence of each id", () => {
    const first = conversation("conv_a", "list copy", new Date(2026, 4, 14, 9));
    const dup = conversation("conv_a", "backfill copy", new Date(2026, 4, 14, 8));
    const other = conversation("conv_b", "B", new Date(2026, 4, 14, 7));

    const deduped = dedupeConversationsById([first, other, dup]);
    expect(deduped.map((c) => c.id)).toEqual(["conv_a", "conv_b"]);
    expect(deduped[0].title).toBe("list copy");
  });
});

describe("orderByPinnedTimestamp", () => {
  const pinned = (id: string, pinnedAt: number | undefined, updatedAt: Date) =>
    conversation(id, id, new Date(2026, 4, 14, 8), {
      updatedAt,
      labels: pinnedAt === undefined ? {} : { "omnigent.pinned": String(pinnedAt) },
    });

  it("orders oldest pin first, ignoring updated_at", () => {
    // conv_a pinned LATER (larger value) but is the most recently active; it
    // must still render below conv_b, which was pinned earlier.
    const convA = pinned("conv_a", 2000, new Date(2026, 4, 14, 23));
    const convB = pinned("conv_b", 1000, new Date(2026, 4, 14, 9));
    expect(orderByPinnedTimestamp([convA, convB]).map((c) => c.id)).toEqual(["conv_b", "conv_a"]);
  });

  it("holds a pinned row's slot when its updated_at is bumped", () => {
    const convA = pinned("conv_a", 1000, new Date(2026, 4, 14, 9));
    const convB = pinned("conv_b", 2000, new Date(2026, 4, 14, 8));
    const before = orderByPinnedTimestamp([convA, convB]).map((c) => c.id);
    // conv_b gets a new message (latest updated_at) — its slot must not move.
    const bumped = { ...convB, updated_at: Math.floor(new Date(2026, 4, 14, 23).getTime() / 1000) };
    expect(orderByPinnedTimestamp([convA, bumped]).map((c) => c.id)).toEqual(before);
  });

  it("sinks a missing/unparseable pin value to the bottom, stably", () => {
    const withTime = pinned("conv_a", 1000, new Date(2026, 4, 14, 9));
    const noLabel = pinned("conv_b", undefined, new Date(2026, 4, 14, 8));
    expect(orderByPinnedTimestamp([noLabel, withTime]).map((c) => c.id)).toEqual([
      "conv_a",
      "conv_b",
    ]);
  });

  it("uses the family pin position for every member without pinning each member", () => {
    const member = pinned("peer", undefined, new Date(2026, 4, 14, 9));
    member.family = {
      id: "family",
      representative_id: "representative",
      pinned: true,
      pinned_at: "500",
    };
    const other = pinned("other", 1000, new Date(2026, 4, 14, 9));
    expect(orderByPinnedTimestamp([other, member]).map((row) => row.id)).toEqual(["peer", "other"]);
    expect(member.labels["omnigent.pinned"]).toBeUndefined();
  });

  it("does not mutate the input array", () => {
    const convA = pinned("conv_a", 2000, new Date(2026, 4, 14, 9));
    const convB = pinned("conv_b", 1000, new Date(2026, 4, 14, 8));
    const input = [convA, convB];
    orderByPinnedTimestamp(input);
    expect(input.map((c) => c.id)).toEqual(["conv_a", "conv_b"]);
  });
});

describe("pinOrderWrites", () => {
  const pins = (...values: (number | undefined)[]) =>
    values.map((value, index) =>
      conversation(`conv_${index}`, null, new Date(2026, 4, 14, 8), {
        labels: value === undefined ? {} : { "omnigent.pinned": String(value) },
      }),
    );

  it("rewrites only the moved pin, between its new neighbours", () => {
    expect(pinOrderWrites(pins(1000, 2000, 3000), "conv_2", "conv_1")).toEqual([
      { id: "conv_2", pinnedAt: 1500 },
    ]);
    expect(pinOrderWrites(pins(1000, 2000, 3000), "conv_0", "conv_1")).toEqual([
      { id: "conv_0", pinnedAt: 2500 },
    ]);
  });

  it("moves to the top or bottom just past the end value", () => {
    expect(pinOrderWrites(pins(1000, 2000, 3000), "conv_2", "conv_0")).toEqual([
      { id: "conv_2", pinnedAt: 999 },
    ]);
    expect(pinOrderWrites(pins(1000, 2000, 3000), "conv_0", "conv_2")).toEqual([
      { id: "conv_0", pinnedAt: 3001 },
    ]);
  });

  it("renumbers every pin when there's no room between the neighbours", () => {
    // conv_0 already holds 1000, so it isn't rewritten.
    expect(pinOrderWrites(pins(1000, 1000, 1000), "conv_2", "conv_1")).toEqual([
      { id: "conv_2", pinnedAt: 1001 },
      { id: "conv_1", pinnedAt: 1002 },
    ]);
    expect(pinOrderWrites(pins(1000, undefined, undefined), "conv_0", "conv_1")).toEqual([
      { id: "conv_1", pinnedAt: 1000 },
      { id: "conv_0", pinnedAt: 1001 },
      { id: "conv_2", pinnedAt: 1002 },
    ]);
  });

  it("renumbers below now when the existing values are too large to count up from", () => {
    vi.useFakeTimers({ now: 1791337307018 });
    try {
      const writes = pinOrderWrites(pins(1e20, 1e20, 1e20), "conv_2", "conv_1");
      expect(writes).toEqual([
        { id: "conv_0", pinnedAt: 1791337307015 },
        { id: "conv_2", pinnedAt: 1791337307016 },
        { id: "conv_1", pinnedAt: 1791337307017 },
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("renumbers once repeated moves leave no representable value between neighbours", () => {
    // Adjacent doubles at epoch-ms scale: their midpoint rounds to one of them.
    const low = 1791337307018;
    const high = low + 2 ** -12;
    expect(pinOrderWrites(pins(low, high, 5000000000000), "conv_2", "conv_1")).toEqual([
      { id: "conv_2", pinnedAt: low + 1 },
      { id: "conv_1", pinnedAt: low + 2 },
    ]);
  });

  it("inserts a not-yet-pinned session above the row it's dropped on", () => {
    expect(pinOrderWrites(pins(1000, 2000), "new", "conv_1")).toEqual([
      { id: "new", pinnedAt: 1500 },
    ]);
    expect(pinOrderWrites(pins(1000, 2000), "new", "conv_0")).toEqual([
      { id: "new", pinnedAt: 999 },
    ]);
  });

  it("inserts a not-yet-pinned session below the row with below", () => {
    expect(pinOrderWrites(pins(1000, 2000), "new", "conv_1", true)).toEqual([
      { id: "new", pinnedAt: 2001 },
    ]);
    expect(pinOrderWrites(pins(1000, 2000), "new", "conv_0", true)).toEqual([
      { id: "new", pinnedAt: 1500 },
    ]);
    // An existing pin still moves into the row's slot.
    expect(pinOrderWrites(pins(1000, 2000, 3000), "conv_0", "conv_1", true)).toEqual(
      pinOrderWrites(pins(1000, 2000, 3000), "conv_0", "conv_1"),
    );
  });

  it("is a no-op for a drop on itself or an unknown row", () => {
    expect(pinOrderWrites(pins(1000, 2000), "conv_0", "conv_0")).toEqual([]);
    expect(pinOrderWrites(pins(1000, 2000), "conv_0", "missing")).toEqual([]);
  });

  it("reorders family representatives without pinning their context rows", () => {
    const rows = pins(100, 200, undefined);
    const family = { id: "family", representative_id: "conv_1", pinned: true, pinned_at: "200" };
    rows[1].family = family;
    rows[2].family = family;
    expect(pinOrderWrites(rows, "conv_0", "conv_1")).toEqual([{ id: "conv_0", pinnedAt: 201 }]);
    rows[0].labels = { "omnigent.pinned": "200" };
    expect(pinOrderWrites(rows, "new", "conv_1")).toEqual([
      { id: "new", pinnedAt: 201 },
      { id: "conv_1", pinnedAt: 202 },
    ]);
    expect(pinOrderWrites(rows, "conv_0", "conv_2")).toEqual([]);
  });

  it("produces values that orderByPinnedTimestamp sorts into the dragged order", () => {
    const rows = pins(1000, 2000, 3000, 4000);
    const writes = new Map(pinOrderWrites(rows, "conv_3", "conv_1").map((w) => [w.id, w.pinnedAt]));
    const next = rows.map((c) =>
      writes.has(c.id) ? { ...c, labels: { "omnigent.pinned": String(writes.get(c.id)) } } : c,
    );
    expect(orderByPinnedTimestamp(next).map((c) => c.id)).toEqual([
      "conv_0",
      "conv_3",
      "conv_1",
      "conv_2",
    ]);
  });

  it("appends a new pin past every shown row's value with appendPinWrites", () => {
    const rows = pins(1000, 2000, undefined);
    rows[2].family = { id: "family", representative_id: "parent", pinned: true, pinned_at: "3000" };
    expect(appendPinWrites(rows, "new")).toEqual([{ id: "new", pinnedAt: 3001 }]);
    // A pin without a value sorts last, so it's numbered first.
    expect(appendPinWrites(pins(1000, undefined), "new")).toEqual([
      { id: "conv_1", pinnedAt: 1001 },
      { id: "new", pinnedAt: 1002 },
    ]);
    expect(appendPinWrites([], "new")).toEqual([]);
  });

  it("keeps a valueless pin below a family shown without its representative when appending", () => {
    // Shown order: conv_0 (1000), conv_1 (a family member, family at 3000), conv_2 (no value).
    const rows = pins(1000, undefined, undefined);
    rows[1].family = { id: "family", representative_id: "parent", pinned: true, pinned_at: "3000" };
    const writes = appendPinWrites(rows, "new");
    expect(writes).toEqual([
      { id: "conv_2", pinnedAt: 3001 },
      { id: "new", pinnedAt: 3002 },
    ]);
    const byId = new Map(writes.map((w) => [w.id, w.pinnedAt]));
    const next = [...rows, conversation("new", null, new Date(2026, 4, 14, 8))].map((c) =>
      byId.has(c.id) ? { ...c, labels: { "omnigent.pinned": String(byId.get(c.id)) } } : c,
    );
    expect(orderByPinnedTimestamp(next).map((c) => c.id)).toEqual([
      "conv_0",
      "conv_1",
      "conv_2",
      "new",
    ]);
  });

  it("doesn't give a valueless nested family row a value when appending", () => {
    const rows = pins(1000, undefined, undefined);
    rows[1].family = { id: "family", representative_id: "parent", pinned: true };
    expect(appendPinWrites(rows, "new")).toEqual([{ id: "new", pinnedAt: 1001 }]);
    rows[0].family = rows[1].family;
    rows[0].labels = {};
    expect(appendPinWrites(rows.slice(0, 2), "new")).toEqual([]);
  });

  it("numbers valueless pins just below now when no shown row has a value", () => {
    vi.useFakeTimers({ now: 5000 });
    try {
      expect(appendPinWrites(pins(undefined, undefined), "new")).toEqual([
        { id: "conv_0", pinnedAt: 4998 },
        { id: "conv_1", pinnedAt: 4999 },
        { id: "new", pinnedAt: 5000 },
      ]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("falls back to a plain pin when the values are too large to step past", () => {
    expect(appendPinWrites(pins(Number.MAX_SAFE_INTEGER), "new")).toEqual([]);
  });
});

describe("getConversationAgentType", () => {
  it("returns 'Claude Code' for claude-native-ui sessions", () => {
    const conv = conversation("conv_native", null, new Date(2026, 4, 14, 9), {
      labels: { "omnigent.wrapper": "claude-code-native-ui" },
    });
    // claude-code-native-ui is the wrapper label assigned to sessions started
    // via `omnigent claude`. Any other label value must not match.
    expect(getConversationAgentType(conv)).toBe("Claude Code");
  });

  it("returns 'Codex' for codex-native-ui sessions", () => {
    const conv = conversation("conv_codex", null, new Date(2026, 4, 14, 9), {
      labels: { "omnigent.wrapper": "codex-native-ui" },
    });
    // codex-native-ui is the wrapper label assigned to sessions started
    // via `omnigent codex`. It gets its own filter bucket and row icon.
    expect(getConversationAgentType(conv)).toBe("Codex");
  });

  it("returns 'Pi' for pi-native-ui sessions", () => {
    const conv = conversation("conv_pi", null, new Date(2026, 4, 14, 9), {
      labels: { "omnigent.wrapper": "pi-native-ui" },
    });
    expect(getConversationAgentType(conv)).toBe("Pi");
  });

  it("returns 'Kiro' for kiro-native-ui sessions", () => {
    const conv = conversation("conv_kiro", null, new Date(2026, 4, 14, 9), {
      labels: { "omnigent.wrapper": "kiro-native-ui" },
    });
    expect(getConversationAgentType(conv)).toBe("Kiro");
  });

  it("returns 'Antigravity' for antigravity-native-ui sessions", () => {
    const conv = conversation("conv_agy", null, new Date(2026, 4, 14, 9), {
      labels: { "omnigent.wrapper": "antigravity-native-ui" },
    });
    // antigravity-native-ui is the wrapper label assigned to sessions started
    // via `omnigent antigravity` or the web-UI Antigravity picker. It gets its
    // own filter bucket and friendly sidebar name.
    expect(getConversationAgentType(conv)).toBe("Antigravity");
  });

  it("returns agent_name for YAML-based sessions", () => {
    const conv: Conversation = {
      ...conversation("conv_yaml", "My session", new Date(2026, 4, 14, 9)),
      agent_name: "databricks_coding_agent",
    };
    // agent_name comes from the agent spec's `name:` field; it's the canonical
    // identity for YAML-based agents and is preferred over the id.
    expect(getConversationAgentType(conv)).toBe("databricks_coding_agent");
  });

  it("returns 'Other' when no wrapper label and no agent_name", () => {
    const conv = conversation("conv_plain", "Some chat", new Date(2026, 4, 14, 9));
    // Sessions with no wrapper and no agent_name are unclassified; 'Other'
    // is the catch-all bucket in the filter dropdown.
    expect(getConversationAgentType(conv)).toBe("Other");
  });

  it("prefers native wrapper labels over agent_name when both are set", () => {
    // In practice the native wrapper never sets agent_name, but if it did the
    // wrapper label wins so the filter bucket stays consistent with the row icon.
    const claudeConv: Conversation = {
      ...conversation("conv_both", null, new Date(2026, 4, 14, 9), {
        labels: { "omnigent.wrapper": "claude-code-native-ui" },
      }),
      agent_name: "some_agent",
    };
    const codexConv: Conversation = {
      ...conversation("conv_both_codex", null, new Date(2026, 4, 14, 9), {
        labels: { "omnigent.wrapper": "codex-native-ui" },
      }),
      agent_name: "some_agent",
    };
    const piConv: Conversation = {
      ...conversation("conv_both_pi", null, new Date(2026, 4, 14, 9), {
        labels: { "omnigent.wrapper": "pi-native-ui" },
      }),
      agent_name: "some_agent",
    };
    expect(getConversationAgentType(claudeConv)).toBe("Claude Code");
    expect(getConversationAgentType(codexConv)).toBe("Codex");
    expect(getConversationAgentType(piConv)).toBe("Pi");
  });

  it("returns 'Other' when agent_name is null", () => {
    const conv: Conversation = {
      ...conversation("conv_null_name", "Chat", new Date(2026, 4, 14, 9)),
      agent_name: null,
    };
    // Explicit null is equivalent to absent — do not render null as the type name.
    expect(getConversationAgentType(conv)).toBe("Other");
  });
});

describe("getConversationIconKind", () => {
  it("maps native wrapper labels and nessie agent names to row icon kinds", () => {
    expect(
      getConversationIconKind(
        conversation("conv_claude", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
      ),
    ).toBe("claude");
    expect(
      getConversationIconKind(
        conversation("conv_codex", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "codex-native-ui" },
        }),
      ),
    ).toBe("codex");
    expect(
      getConversationIconKind(
        conversation("conv_opencode", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "opencode-native-ui" },
        }),
      ),
    ).toBe("opencode");
    expect(
      getConversationIconKind(
        conversation("conv_pi", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "pi-native-ui" },
        }),
      ),
    ).toBe("pi");
    expect(
      getConversationIconKind(
        conversation("conv_kiro", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "kiro-native-ui" },
        }),
      ),
    ).toBe("kiro");
    expect(
      getConversationIconKind(
        conversation("conv_agy", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "antigravity-native-ui" },
        }),
      ),
    ).toBe("antigravity");
    expect(
      getConversationIconKind({
        ...conversation("conv_nessie", null, new Date(2026, 4, 14, 9)),
        agent_name: "nessie",
      }),
    ).toBe("nessie");
    expect(
      getConversationIconKind(conversation("conv_other", null, new Date(2026, 4, 14, 9))),
    ).toBeNull();
  });
});

describe("conversationDisplayLabel", () => {
  it("uses the title when present and a 'New session' fallback otherwise", () => {
    expect(
      conversationDisplayLabel(
        conversation("conv_abcdefghijklmnopqrstuvwxyz", "Named chat", new Date(2026, 4, 14, 9)),
      ),
    ).toBe("Named chat");
    expect(
      conversationDisplayLabel(
        conversation("conv_abcdefghijklmnopqrstuvwxyz", null, new Date(2026, 4, 14, 9)),
      ),
    ).toBe("New session");
  });

  it("falls back to 'Claude Code' for claude-native sessions with no title", () => {
    expect(
      conversationDisplayLabel(
        conversation("conv_abcdefghijklmnopqrstuvwxyz", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
      ),
    ).toBe("Claude Code");
  });

  it("falls back to 'Codex' for codex-native sessions with no title", () => {
    expect(
      conversationDisplayLabel(
        conversation("conv_abcdefghijklmnopqrstuvwxyz", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "codex-native-ui" },
        }),
      ),
    ).toBe("Codex");
  });

  it("falls back to 'Pi' for pi-native sessions with no title", () => {
    expect(
      conversationDisplayLabel(
        conversation("conv_abcdefghijklmnopqrstuvwxyz", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "pi-native-ui" },
        }),
      ),
    ).toBe("Pi");
  });

  it("prefers the actual title over the claude-native fallback once set", () => {
    expect(
      conversationDisplayLabel(
        conversation(
          "conv_abcdefghijklmnopqrstuvwxyz",
          "investigate the regression",
          new Date(2026, 4, 14, 9),
          { labels: { "omnigent.wrapper": "claude-code-native-ui" } },
        ),
      ),
    ).toBe("investigate the regression");
  });

  it("shows the optimistic first-prompt label while the title is unset", () => {
    recordOptimisticTitle("conv_abcdefghijklmnopqrstuvwxyz", "debug the login redirect");
    try {
      expect(
        conversationDisplayLabel(
          conversation("conv_abcdefghijklmnopqrstuvwxyz", null, new Date(2026, 4, 14, 9), {
            labels: { "omnigent.wrapper": "claude-code-native-ui" },
          }),
        ),
      ).toBe("debug the login redirect");
    } finally {
      clearOptimisticTitles();
    }
  });

  it("lets the real title supersede the optimistic label once it lands", () => {
    recordOptimisticTitle("conv_abcdefghijklmnopqrstuvwxyz", "debug the login redirect");
    try {
      expect(
        conversationDisplayLabel(
          conversation(
            "conv_abcdefghijklmnopqrstuvwxyz",
            "debug the login redirect",
            new Date(2026, 4, 14, 9),
            {
              labels: { "omnigent.wrapper": "claude-code-native-ui" },
            },
          ),
        ),
      ).toBe("debug the login redirect");
      // A server title — the seed, a generated title, or a rename — always
      // wins over the stashed prompt.
      expect(
        conversationDisplayLabel(
          conversation(
            "conv_abcdefghijklmnopqrstuvwxyz",
            "Login redirect loop",
            new Date(2026, 4, 14, 9),
            {
              labels: { "omnigent.wrapper": "claude-code-native-ui" },
            },
          ),
        ),
      ).toBe("Login redirect loop");
    } finally {
      clearOptimisticTitles();
    }
  });

  it("falls back to the wrapper name when no optimistic label was stashed", () => {
    // Sessions born outside the landing form (forks, CLI, imports) never
    // record one.
    expect(
      conversationDisplayLabel(
        conversation("conv_abcdefghijklmnopqrstuvwxyz", null, new Date(2026, 4, 14, 9), {
          labels: { "omnigent.wrapper": "claude-code-native-ui" },
        }),
      ),
    ).toBe("Claude Code");
  });
});

// Drag-and-drop routing: dropping a session onto a project folder files it
// there; onto the "Chats" / remove-from-project zone unfiles it; onto "Pinned"
// pins it. "Shared with me" is never a drop target, so dropping there yields a
// null target → no-op.
describe("resolveSidebarDrop", () => {
  // Source builder — defaults to an unfiled, unpinned session.
  const src = (over: Partial<{ project: string | null; isPinned: boolean }> = {}) => ({
    id: "c1",
    project: null,
    isPinned: false,
    ...over,
  });

  it("files an unfiled session into the project it's dropped on", () => {
    expect(resolveSidebarDrop(src(), { type: "project", name: "Sprint 42" })).toEqual({
      kind: "move",
      project: "Sprint 42",
      unpin: false,
    });
  });

  it("moves a filed session into a different project", () => {
    expect(
      resolveSidebarDrop(src({ project: "Backlog" }), { type: "project", name: "Sprint 42" }),
    ).toEqual({ kind: "move", project: "Sprint 42", unpin: false });
  });

  it("is a no-op when dropped on its own project folder (no pointless PATCH)", () => {
    expect(
      resolveSidebarDrop(src({ project: "Sprint 42" }), { type: "project", name: "Sprint 42" }),
    ).toEqual({ kind: "none" });
  });

  it("ungroups a filed session dropped on the remove-from-project zone", () => {
    expect(resolveSidebarDrop(src({ project: "Sprint 42" }), { type: "ungroup" })).toEqual({
      kind: "ungroup",
      project: "Sprint 42",
      unpin: false,
    });
  });

  it("is a no-op when an already-unfiled session is dropped on the ungroup zone", () => {
    expect(resolveSidebarDrop(src(), { type: "ungroup" })).toEqual({ kind: "none" });
  });

  it("pins an unpinned session dropped on the Pinned zone", () => {
    expect(resolveSidebarDrop(src({ project: "Sprint 42" }), { type: "pin" })).toEqual({
      kind: "pin",
    });
    // Also pins an unfiled session (pinning is independent of project membership).
    expect(resolveSidebarDrop(src(), { type: "pin" })).toEqual({ kind: "pin" });
  });

  it("is a no-op when an already-pinned session is dropped on the Pinned zone", () => {
    expect(
      resolveSidebarDrop(src({ project: "Sprint 42", isPinned: true }), { type: "pin" }),
    ).toEqual({ kind: "none" });
  });

  // Pinned sessions float into the Pinned section regardless of project label,
  // so moving/unfiling one must ALSO unpin it or it appears stuck in Pinned.
  it("moves AND unpins a pinned session dropped on a different project", () => {
    expect(
      resolveSidebarDrop(src({ project: "Backlog", isPinned: true }), {
        type: "project",
        name: "Sprint 42",
      }),
    ).toEqual({ kind: "move", project: "Sprint 42", unpin: true });
  });

  it("unpins a pinned session dropped on its OWN project folder so it lands there", () => {
    // Not a no-op when pinned: the session is hidden up in Pinned, so re-file
    // (harmless same-label write) and unpin to reveal it in the folder.
    expect(
      resolveSidebarDrop(src({ project: "Sprint 42", isPinned: true }), {
        type: "project",
        name: "Sprint 42",
      }),
    ).toEqual({ kind: "move", project: "Sprint 42", unpin: true });
  });

  it("ungroups AND unpins a pinned, filed session dropped on Chats", () => {
    expect(
      resolveSidebarDrop(src({ project: "Sprint 42", isPinned: true }), { type: "ungroup" }),
    ).toEqual({ kind: "ungroup", project: "Sprint 42", unpin: true });
  });

  it("unpins a pinned, unfiled session dropped on Chats (drops it into the flat list)", () => {
    expect(resolveSidebarDrop(src({ isPinned: true }), { type: "ungroup" })).toEqual({
      kind: "unpin",
    });
  });

  it("reorders a pinned session dropped on another pinned row", () => {
    expect(resolveSidebarDrop(src({ isPinned: true }), { type: "pin-order", id: "c2" })).toEqual({
      kind: "reorder-pin",
      targetId: "c2",
    });
    expect(resolveSidebarDrop(src({ isPinned: true }), { type: "pin-order", id: "c1" })).toEqual({
      kind: "none",
    });
  });

  it("pins an unpinned session dropped on a pinned row", () => {
    expect(resolveSidebarDrop(src(), { type: "pin-order", id: "c2" })).toEqual({
      kind: "pin",
      targetId: "c2",
    });
  });

  it("is a no-op when dropped on nothing droppable (e.g. Shared with me)", () => {
    expect(resolveSidebarDrop(src({ project: "Sprint 42" }), null)).toEqual({ kind: "none" });
    expect(resolveSidebarDrop(src(), null)).toEqual({ kind: "none" });
    expect(resolveSidebarDrop(src({ isPinned: true }), null)).toEqual({ kind: "none" });
  });
});

describe("statusBucket", () => {
  const base = conversation("a", "A", new Date(2026, 0, 1));
  it("puts approvals and failures ahead of everything else", () => {
    expect(
      statusBucket({ ...base, status: "running", pending_elicitations_count: 1 }, true, true),
    ).toBe("Needs attention");
    expect(statusBucket({ ...base, status: "failed" }, true, true)).toBe("Needs attention");
  });
  it("ranks working, then unread, then draft, then done", () => {
    expect(statusBucket({ ...base, status: "running" }, false, true)).toBe("Working");
    expect(statusBucket({ ...base, status: "idle" }, true, true)).toBe("Unread");
    expect(statusBucket({ ...base, status: "idle" }, false, true)).toBe("Draft");
    expect(statusBucket({ ...base, status: "idle" }, false, false)).toBe("Done");
  });
  it("puts a turn parked on a terminal prompt in Needs attention", () => {
    const parked = { ...base, blocked_on: "permission prompt" };
    expect(statusBucket({ ...parked, status: "running" }, false, false)).toBe("Needs attention");
    expect(statusBucket({ ...parked, status: "idle" }, false, false)).toBe("Done");
  });
  it("keeps an ended turn with a running background shell in Working", () => {
    const shells = { ...base, background_work_running: true };
    expect(statusBucket({ ...shells, status: "idle" }, true, true)).toBe("Working");
    expect(statusBucket({ ...shells, status: "failed" }, false, false)).toBe("Needs attention");
  });
});

describe("dateBucket", () => {
  const now = new Date(2026, 8, 30, 10, 0);
  const at = (date: Date) => date.getTime() / 1000;
  it("buckets by local calendar day", () => {
    expect(dateBucket(at(new Date(2026, 8, 30, 0, 0)), now)).toBe("today");
    expect(dateBucket(at(new Date(2026, 8, 29, 23, 59)), now)).toBe("yesterday");
    expect(dateBucket(at(new Date(2026, 8, 29, 0, 0)), now)).toBe("yesterday");
    expect(dateBucket(at(new Date(2026, 8, 28, 23, 59)), now)).toBe("in the last 7 days");
    expect(dateBucket(at(new Date(2026, 8, 23, 0, 0)), now)).toBe("in the last 7 days");
    expect(dateBucket(at(new Date(2026, 8, 22, 23, 59)), now)).toBe("in the last 30 days");
    expect(dateBucket(at(new Date(2026, 7, 31, 0, 0)), now)).toBe("in the last 30 days");
    expect(dateBucket(at(new Date(2026, 7, 30, 23, 59)), now)).toBe("earlier");
  });
});

describe("groupConversations", () => {
  it("returns non-empty groups in bucket order, keeping row order", () => {
    const rows = ["a", "b", "c", "d"].map((id) => conversation(id, id, new Date(2026, 0, 1)));
    const keys: Record<string, (typeof STATUS_BUCKETS)[number]> = {
      a: "Done",
      b: "Working",
      c: "Done",
      d: "Working",
    };
    const groups = groupConversations(rows, (c) => keys[c.id], STATUS_BUCKETS);
    expect(groups.map((g) => [g.title, g.conversations.map((c) => c.id)])).toEqual([
      ["Working", ["b", "d"]],
      ["Done", ["a", "c"]],
    ]);
  });

  it("puts a row with no key in the last group instead of dropping it", () => {
    const rows = ["a", "b"].map((id) => conversation(id, id, new Date(2026, 0, 1)));
    const groups = groupConversations(rows, (c) => (c.id === "a" ? "Working" : undefined), [
      "Working",
      "Done",
    ]);
    expect(groups.map((g) => [g.title, g.conversations.map((c) => c.id)])).toEqual([
      ["Working", ["a"]],
      ["Done", ["b"]],
    ]);
  });

  it("retains an empty Working group in status order", () => {
    const done = conversation("done", "Done", new Date(2026, 0, 1));
    expect(groupConversations([done], () => "Done", STATUS_BUCKETS, "Working")).toEqual([
      { title: "Working", conversations: [] },
      { title: "Done", conversations: [done] },
    ]);
  });
});

describe("sessionsListAcceptsDrop", () => {
  const drag = (project: string | null, isPinned: boolean) => ({ id: "s", project, isPinned });
  it("ungroups or unpins in the default view", () => {
    expect(sessionsListAcceptsDrop(drag("Customer X", false), false)).toBe(true);
    expect(sessionsListAcceptsDrop(drag(null, true), false)).toBe(true);
    expect(sessionsListAcceptsDrop(drag(null, false), false)).toBe(false);
  });
  it("never removes a session from its project in a grouped view", () => {
    expect(sessionsListAcceptsDrop(drag("Customer X", false), true)).toBe(false);
    expect(sessionsListAcceptsDrop(drag("Customer X", true), true)).toBe(false);
    expect(sessionsListAcceptsDrop(drag(null, true), true)).toBe(true);
  });
});

it("keeps Created stable across updates, active-row overrides, and hover freezes", () => {
  const old = { ...conversation("a", "old", new Date(1000)), created_at: 1, updated_at: 300 };
  const newer = { ...conversation("b", "new", new Date(2000)), created_at: 2, updated_at: 100 };
  const sameSecond = { ...newer, id: "c" };
  const frozen = new Map([
    [old.id, 999],
    [newer.id, 1],
  ]);
  const active = { id: newer.id, updatedAt: 500 };
  const ids = (rows: Conversation[]) =>
    sortConversations(rows, active, frozen, "created_at").map((row) => row.id);
  expect(ids([old, newer, sameSecond])).toEqual(["c", "b", "a"]);
  expect(ids([{ ...old, updated_at: 1000 }, sameSecond, newer])).toEqual(["c", "b", "a"]);
  expect(sortConversations([old, newer], null).map((row) => row.id)).toEqual(["a", "b"]);
});

it("orders equal-updated_at rows by id whether or not the order is frozen", () => {
  const same = new Date("2026-10-14T10:00:00Z");
  const a = conversation("a", "A", same);
  const b = conversation("b", "B", same);
  const c = conversation("c", "C", same);
  const frozen = new Map<string, number>();
  const first = sortConversations([a, b, c], null, frozen).map((row) => row.id);
  // A refresh can hand the same rows back in another order while the pointer is inside.
  expect(sortConversations([c, a, b], null, frozen).map((row) => row.id)).toEqual(first);
  // With the pointer outside, arrival order still must not show through.
  expect(first).toEqual(["c", "b", "a"]);
  expect(sortConversations([c, a, b], null).map((row) => row.id)).toEqual(["c", "b", "a"]);
});

it("keeps nested drafts at the representative's active or frozen sort position", () => {
  const parent = { ...conversation("parent", "Parent", new Date(1000)), updated_at: 300 };
  const other = { ...parent, id: "other", updated_at: 200 };
  const draft = {
    ...parent,
    id: "temp:draft",
    provisional: true,
    family: { id: "family", representative_id: parent.id, pinned: false },
  };
  for (const frozen of [null, new Map([[parent.id, 100]])]) {
    const rows = sortConversations(
      [parent, other, draft],
      { id: parent.id, updatedAt: 100 },
      frozen,
    );
    expect(rows[0].id).toBe(other.id);
  }
  const tiedParent = { ...parent, id: "conv_a", created_at: 150, updated_at: 200 };
  const tiedOther = { ...tiedParent, id: "conv_b", created_at: 160 };
  const tiedDraft = {
    ...draft,
    created_at: 300,
    family: { ...draft.family, representative_id: tiedParent.id },
  };
  const rows = [tiedParent, tiedOther, tiedDraft];
  expect(sortConversations(rows, null).map((row) => row.id)).toEqual([
    "conv_b",
    "conv_a",
    "temp:draft",
  ]);
  expect(
    sortConversations(
      rows,
      null,
      null,
      "updated_at",
      customSortOrder({ base: "updated", since: 100, ids: [] }),
    ).map((row) => row.id),
  ).toEqual(["conv_b", "conv_a", "temp:draft"]);
});

it("orders nested sessions by the selected ordering beneath their head and drafts", () => {
  const family = { id: "family", representative_id: "parent", pinned: false };
  const row = (id: string, createdAt: number, updatedAt: number, extra = {}): Conversation => ({
    ...conversation(id, id, new Date(0)),
    created_at: createdAt,
    updated_at: updatedAt,
    family,
    ...extra,
  });
  const rows = [
    row("parent", 10, 20),
    row("older", 20, 50),
    row("newer", 30, 40),
    row("temp:draft", 60, 20, { provisional: true }),
    row("other", 25, 45, { family: undefined }),
  ];
  const order = (sortBy: SessionSortBy, activeOverride: ActiveChatOverride | null = null) =>
    orderSessionFamilies(sortConversations(rows, activeOverride, null, sortBy)).map((c) => c.id);

  expect(order("updated_at")).toEqual(["parent", "temp:draft", "older", "newer", "other"]);
  expect(order("created_at")).toEqual(["parent", "temp:draft", "newer", "older", "other"]);
  // The open nested session holds its slot until you navigate away.
  expect(order("updated_at", { id: "older", updatedAt: 35 })).toEqual([
    "other",
    "parent",
    "temp:draft",
    "newer",
    "older",
  ]);
});

describe("Custom order", () => {
  // Whole-second server timestamps, as the API returns them.
  const row = (id: string, createdAt: number, updatedAt = createdAt): Conversation => ({
    ...conversation(id, id, new Date(0)),
    created_at: createdAt,
    updated_at: updatedAt,
  });
  const ids = (rows: Conversation[]) => rows.map((c) => c.id);

  it("starts from the automatic order on screen at the newest server time", () => {
    const rows = [row("a", 10, 300), row("b", 20, 100), row("c", 30, 200)];
    expect(startCustomOrder("updated", rows, null, null)).toEqual({
      base: "updated",
      since: 300,
      ids: ["a", "c", "b"],
    });
    expect(startCustomOrder("created", rows, null, null).ids).toEqual(["c", "b", "a"]);
    // A hover-frozen key is what the viewer sees, so it is what Custom keeps.
    expect(startCustomOrder("updated", rows, null, new Map([["b", 400]])).ids).toEqual([
      "b",
      "a",
      "c",
    ]);
    expect(startCustomOrder("created", [], null, null)).toEqual({
      base: "created",
      since: 0,
      ids: [],
    });
  });

  it("fixes saved rows, puts new sessions above them and history below", () => {
    const order = customSortOrder({ base: "updated", since: 100, ids: ["s1", "s2"] });
    const rows = [
      row("history-tie", 100),
      row("s2", 1, 900),
      row("history", 50, 80),
      row("new-older", 101, 999),
      row("s1", 2, 3),
      row("new-newer", 150),
      row("history-active", 40, 999),
    ];
    expect(ids(sortConversations(rows, null, null, "updated_at", order))).toEqual([
      "new-newer",
      "new-older",
      "s1",
      "s2",
      "history-active",
      "history-tie",
      "history",
    ]);
  });

  it("keeps a family's custom slot through new members and representative promotion", () => {
    const family = { id: "origin", representative_id: "a", pinned: false };
    const a = { ...row("a", 1), family };
    const b = { ...row("b", 200), family };
    const x = row("x", 2);
    const order = { base: "updated" as const, since: 100, ids: ["x", "origin"] };
    const ordered = (rows: Conversation[]) =>
      ids(
        orderSessionFamilies(
          sortConversations(rows, null, null, "updated_at", customSortOrder(order)),
        ),
      );
    expect(ordered([a, b, x])).toEqual(["x", "a", "b"]);
    const promoted = { ...b, family: { ...family, representative_id: "b" } };
    expect(ordered([promoted, x])).toEqual(["x", "b"]);
    expect(moveCustomOrder(order, [promoted, x], "b", "x", null, null)?.ids).toEqual([
      "origin",
      "x",
    ]);
  });

  it("promotes out of unsaved history without moving a less active family head", () => {
    const family = { id: "F", representative_id: "head", pinned: false };
    const order = { base: "updated" as const, since: 100, ids: ["saved"] };
    const rows = [
      row("saved", 1),
      { ...row("head", 10), family },
      { ...row("child", 50), family },
      row("end", 30),
    ];
    const promote = (target: string, edge: "before" | "after") =>
      moveCustomOrder(order, rows, "child", target, null, null, edge);
    expect(promote("head", "before")?.ids).toEqual(["saved", "child", "F"]);
    expect(promote("end", "after")?.ids).toEqual(["saved", "F", "end", "child"]);
  });

  it("places a promoted session on the requested side even when already adjacent", () => {
    const order = { base: "created" as const, since: 10, ids: ["nest", "other"] };
    const family = { id: "nest", representative_id: "head", pinned: false };
    const rows = [{ ...row("head", 1), family }, row("other", 2), { ...row("child", 3), family }];
    const place = (target: string, edge: "before" | "after") =>
      moveCustomOrder(order, rows, "child", target, null, null, edge)?.ids;
    expect(place("other", "after")).toEqual(["nest", "other", "child"]);
    expect(place("head", "after")).toEqual(["nest", "child", "other"]);
    expect(place("head", "before")).toEqual(["child", "nest", "other"]);
    expect(moveCustomOrder(order, rows, "head", "other", null, null, "before")).toBeNull();
  });

  describe("member placement", () => {
    const family = { id: "nest", representative_id: "head", pinned: false };
    const member = (id: string, time: number) => ({ ...row(id, time), family });
    const rows = [member("head", 1), member("one", 4), member("two", 3), member("three", 2)];
    const order: SidebarCustomOrder = {
      base: "updated",
      since: 10,
      ids: ["source", "other", "nest"],
      members: { nest: ["one", "hidden", "two", "three"], source: ["from", "unloaded"] },
    };
    const listed = (saved: SidebarCustomOrder, visible: Conversation[]) =>
      ids(
        orderSessionFamilies(
          sortConversations(visible, null, null, "updated_at", customSortOrder(saved)),
        ),
      );

    it("keeps hidden members and the family slot when reordering within a nest", () => {
      const moved = moveMemberOrder(order, rows, "three", "two", "before", null, null)!;
      expect(moved.ids).toEqual(order.ids);
      expect(listed(moved, [...rows, row("other", 2), member("hidden", 20)])).toEqual([
        "other",
        "head",
        "one",
        "hidden",
        "three",
        "two",
      ]);
      expect(listed(moved, rows)).toEqual(["head", "one", "three", "two"]);
    });

    it("places an incoming member even if its automatic position is already adjacent", () => {
      const from = {
        ...row("from", 5),
        family: { ...family, id: "source", representative_id: "parent" },
      };
      const moved = moveMemberOrder(order, [...rows, from], "from", "one", "before", null, null)!;
      expect(moved.ids).toEqual(order.ids);
      expect(moved.members?.source).toEqual(["unloaded"]);
      expect(listed(moved, [...rows, member("from", 0)])).toEqual([
        "head",
        "from",
        "one",
        "two",
        "three",
      ]);
    });

    it("removes a standalone slot without pulling the destination family up on later moves", () => {
      const original = [...rows, row("source", 6), row("other", 5)];
      const moved = moveMemberOrder(
        { ...order, members: undefined },
        original,
        "source",
        "two",
        "after",
        null,
        null,
      )!;
      expect(moved.ids).toEqual(["other", "nest"]);
      expect(listed(moved, [...rows, member("source", 6), row("other", 5)])).toEqual([
        "other",
        "head",
        "one",
        "two",
        "source",
        "three",
      ]);
    });

    it("restores member positions without shifting an unsaved family's slot", () => {
      const saved = { ...order, ids: [], members: { nest: ["three", "two", "one"] } };
      expect(listed(saved, [...rows, row("outside", 3)])).toEqual([
        "head",
        "three",
        "two",
        "one",
        "outside",
      ]);
    });

    it("starts with the visible frozen order, keeping drafts out of the saved sequence", () => {
      const draft = { ...member("draft", 5), provisional: true };
      const visible = [...rows, draft];
      const frozen = new Map([["three", 8]]);
      const initial = startCustomOrder("updated", visible, null, frozen);
      const moved = moveMemberOrder(initial, visible, "two", "one", "before", null, frozen)!;
      expect(moved.members?.nest).toEqual(["three", "two", "one"]);
      expect(listed(moved, visible)).toEqual(["head", "draft", "three", "two", "one"]);
      expect(moveMemberOrder(initial, visible, "one", "draft", "after", null, frozen)).toBeNull();
      expect(moveMemberOrder(initial, visible, "draft", "one", "after", null, frozen)).toBeNull();
    });
  });

  it("moves within a list and saves only through the deepest row it touches", () => {
    const order = { base: "updated" as const, since: 100, ids: ["s1", "s2", "s3"] };
    // s2 is saved but not loaded; h1..h3 are history loaded after Custom started.
    const rows = [
      row("n1", 200),
      row("s1", 1),
      row("s3", 3),
      ...["h1", "h2", "h3"].map((id, index) => row(id, 50 - index, 90 - index)),
    ];
    expect(moveCustomOrder(order, rows, "s1", "s3", null, null)?.ids).toEqual([
      "n1",
      "s2",
      "s3",
      "s1",
    ]);
    expect(moveCustomOrder(order, rows, "s3", "n1", null, null)?.ids).toEqual([
      "s3",
      "n1",
      "s1",
      "s2",
    ]);
    const deep = moveCustomOrder(order, rows, "h2", "s1", null, null)!;
    expect(deep.ids).toEqual(["n1", "h2", "s1", "s2", "s3", "h1"]);
    // The saved order renders exactly as moved; unsaved h3 keeps following Updated.
    expect(ids(sortConversations(rows, null, null, "updated_at", customSortOrder(deep)))).toEqual([
      "n1",
      "h2",
      "s1",
      "s3",
      "h1",
      "h3",
    ]);
    expect(moveCustomOrder(order, rows, "s1", "s1", null, null)).toBeNull();
    expect(moveCustomOrder(order, rows, "s1", "deleted", null, null)).toBeNull();
  });

  it("saves a fork right below its source when both share a list and group", () => {
    const order = { base: "updated" as const, since: 100, ids: ["s1", "s2"] };
    const rows = [row("fork", 200), row("s1", 1), row("s2", 2), row("h1", 50)];
    const listed = (saved: SidebarCustomOrder) =>
      sortConversations(rows, null, null, "updated_at", customSortOrder(saved));
    const list = listed(order);
    const place = (
      sources: Record<string, string>,
      lists = [list],
      groups: ReadonlyMap<string, string> | null = null,
    ) =>
      placeForksBelowSources(
        order,
        rows,
        lists,
        groups,
        new Map(Object.entries(sources)),
        null,
        null,
      );

    const placed = place({ fork: "s1" })!;
    expect(placed.ids).toEqual(["s1", "fork", "s2"]);
    expect(ids(listed(placed))).toEqual(["s1", "fork", "s2", "h1"]);
    // Below unsaved history, positions are saved through the fork.
    expect(place({ fork: "h1" })?.ids).toEqual(["s1", "s2", "h1", "fork"]);
    // A source in another list or group, or a fork already below it, keeps the slot.
    expect(place({ fork: "s2" }, [list.slice(0, 2), list.slice(2)])).toBeNull();
    expect(
      place(
        { fork: "s1" },
        [list],
        new Map([
          ["fork", "Working"],
          ["s1", "Done"],
        ]),
      ),
    ).toBeNull();
    expect(
      placeForksBelowSources(
        placed,
        rows,
        [listed(placed)],
        null,
        new Map([["fork", "s1"]]),
        null,
        null,
      ),
    ).toBeNull();
    expect(place({ unlisted: "s1" })).toBeNull();
    const placeOne = (fork: Conversation, ...listedRows: Conversation[]) =>
      placeForksBelowSources(
        order,
        [fork, ...listedRows],
        [[fork, ...listedRows]],
        null,
        new Map([[fork.id, listedRows[0].id]]),
        null,
        null,
      );
    // Best effort: a fork created in Custom's cutoff second keeps its slot, as
    // does one already below its source, behind a row from the same second.
    expect(placeOne(row("fork", 100), row("s1", 1))).toBeNull();
    expect(placeOne(row("fork", 300), row("n1", 300))).toBeNull();
    // One from that second sorting above its source still moves below it.
    expect(placeOne(row("z_fork", 300), row("n1", 300))?.ids).toEqual(["n1", "z_fork", "s1", "s2"]);
    // An unsaved nest sorts by its newest member, so one from the fork's second
    // can already put the fork below the nest, where it stays.
    const newFamily = { id: "new_origin", representative_id: "m1", pinned: false };
    expect(
      placeOne(
        row("fork", 200),
        { ...row("m2", 150), family: newFamily },
        { ...row("m1", 120), family: newFamily },
        { ...row("m3", 200), family: newFamily },
      ),
    ).toBeNull();

    // A nested source puts the fork below its whole nest.
    const family = { id: "origin", representative_id: "n1", pinned: false };
    const nestOrder = { base: "updated" as const, since: 100, ids: ["s1", "origin"] };
    const nestRows = [
      row("fork", 200),
      row("s1", 1),
      { ...row("n1", 2), family },
      { ...row("n2", 3), family },
    ];
    const nestList = orderSessionFamilies(
      sortConversations(nestRows, null, null, "updated_at", customSortOrder(nestOrder)),
    );
    const nested = placeForksBelowSources(
      nestOrder,
      nestRows,
      [nestList],
      null,
      new Map([["fork", "n2"]]),
      null,
      null,
    )!;
    expect(
      ids(
        orderSessionFamilies(
          sortConversations(nestRows, null, null, "updated_at", customSortOrder(nested)),
        ),
      ),
    ).toEqual(["s1", "n1", "n2", "fork"]);
  });
});

describe("automation runs shared with the viewer", () => {
  const ORIGIN = "omnigent.scheduled_task_origin";
  const INITIAL_RUN = "omnigent.scheduled_task_initial_run";
  const LAUNCH = "omnigent.scheduled_task_launch";
  const session = (labels: Record<string, string>, owner: string | null = "alice@example.com") =>
    ({ ...conversation("conv_1", "Run", new Date(0), { labels }), owner }) as Conversation;

  it.each([
    ["a run's own session", { [ORIGIN]: "st_1", [INITIAL_RUN]: "run_1" }, true],
    ["a session a run's tree launched", { [LAUNCH]: "st_1" }, true],
    ["a fork of a run's session", { [ORIGIN]: "st_1" }, false],
    ["an initial-run label without an origin", { [INITIAL_RUN]: "run_1" }, false],
    ["an ordinary shared session", {}, false],
  ])("counts %s", (_label, labels, expected) => {
    expect(isSharedAutomationRun(session(labels), "bob@example.com")).toBe(expected);
  });

  it("leaves the viewer's own runs to their own filing", () => {
    const labels = { [ORIGIN]: "st_1", [INITIAL_RUN]: "run_1" };
    expect(isSharedAutomationRun(session(labels, "bob@example.com"), "bob@example.com")).toBe(
      false,
    );
    expect(isSharedAutomationRun(session(labels, null), "bob@example.com")).toBe(false);
  });

  it("files a shared run only in the default automation folder, when asked", () => {
    const run = { ...session({ [LAUNCH]: "st_1" }), project_id: "Alpha" };
    const automation = { id: "p_1", name: "Omnigent Automation" };
    expect(sessionInSidebarFolder(run, automation, "bob@example.com", true)).toBe(true);
    expect(sessionInSidebarFolder(run, automation, "bob@example.com", false)).toBe(false);
    // Not where its owner filed it.
    expect(
      sessionInSidebarFolder(run, { id: "Alpha", name: "Alpha" }, "bob@example.com", true),
    ).toBe(false);
  });

  it("places the default automation folder where a new project would go", () => {
    const projects = [
      { id: "p_a", name: "Alpha" },
      { id: "p_z", name: "Zeta" },
    ];
    const placeholder = {
      id: null,
      name: "Omnigent Automation",
      placeholder: true,
    };
    expect(withAutomationFolder(projects, true, false)).toEqual([
      projects[0],
      placeholder,
      projects[1],
    ]);
    // Uppercase sorts before lowercase, as the server compares names.
    expect(withAutomationFolder([{ id: "p_l", name: "lower" }], true, false)).toEqual([
      placeholder,
      { id: "p_l", name: "lower" },
    ]);
    // A manual order puts unranked projects last.
    expect(withAutomationFolder(projects, true, true)).toEqual([...projects, placeholder]);
    expect(withAutomationFolder(projects, false, false)).toBe(projects);
    const existing = [{ id: "Omnigent Automation", name: "Omnigent Automation" }];
    expect(withAutomationFolder(existing, true, false)).toBe(existing);
  });
});
