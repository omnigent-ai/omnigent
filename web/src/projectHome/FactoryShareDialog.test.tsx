import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import type * as IdentityModule from "@/lib/identity";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { FactoryShareButton } from "./FactoryShareDialog";

// The signed-in person, which a test sets before rendering.
const signedIn = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  getCurrentUserId: () => signedIn.id,
}));

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const SHARES = `/v1/projects/${PROJECT_ID}/factory/shares`;
const OWNER_ID = "owner@example.com";
const BOB = "bob@example.com";
const CAROL = "carol@example.com";

interface Share {
  user_id: string;
  level: string;
  granted_by: string | null;
  factory_enabled: boolean;
}

interface Recorded {
  method: string;
  path: string;
  body: unknown;
}

type Reply = [status: number, body: unknown];

function share(userId: string, level: string, factoryEnabled = true): Share {
  return { user_id: userId, level, granted_by: OWNER_ID, factory_enabled: factoryEnabled };
}

/**
 * The share routes over *initial*, in user-id pages of *pageSize*. `override`
 * answers a request first, e.g. to refuse a write as the server would.
 */
function serve(
  initial: Share[],
  {
    pageSize = 100,
    override,
  }: {
    pageSize?: number;
    override?: (
      method: string,
      path: string,
      body: unknown,
    ) => Reply | undefined | Promise<Reply | undefined>;
  } = {},
): Recorded[] {
  const recorded: Recorded[] = [];
  let shares = [...initial];
  async function answer(method: string, url: URL, body: unknown): Promise<Reply> {
    const fromOverride = await override?.(method, url.pathname, body);
    if (fromOverride) return fromOverride;
    if (url.pathname === SHARES && method === "GET") {
      const after = url.searchParams.get("after");
      const sorted = [...shares].sort((first, second) =>
        first.user_id.localeCompare(second.user_id),
      );
      const rest = after === null ? sorted : sorted.filter((entry) => entry.user_id > after);
      const page = rest.slice(0, pageSize);
      const more = rest.length > pageSize;
      return [
        200,
        { object: "list", data: page, next_cursor: more ? page[page.length - 1].user_id : null },
      ];
    }
    if (url.pathname.startsWith(`${SHARES}/`)) {
      const userId = decodeURIComponent(url.pathname.slice(SHARES.length + 1));
      shares = shares.filter((entry) => entry.user_id !== userId);
      if (method === "DELETE") return [204, null];
      const level = (body as { level: string }).level;
      shares.push(share(userId, level));
      return [200, { user_id: userId, level, factory_enabled: true }];
    }
    return [404, { error: { code: "not_found", message: "Not found." } }];
  }
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      recorded.push({ method, path: `${url.pathname}${url.search}`, body });
      const [status, reply] = await answer(method, url, body);
      return status === 204
        ? new Response(null, { status })
        : new Response(JSON.stringify(reply), {
            status,
            headers: { "Content-Type": "application/json" },
          });
    }),
  );
  return recorded;
}

function renderShare({ level = LEVEL_MANAGE, owner = true, queryDefaults = false } = {}) {
  // `queryDefaults` keeps the library's retries, so the dialog's own retry choice applies.
  const client = new QueryClient(
    queryDefaults ? {} : { defaultOptions: { queries: { retry: false } } },
  );
  const invalidate = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <FactoryShareButton
        projectId={PROJECT_ID}
        projectName="Payments"
        owner={owner}
        level={level}
      />
    </QueryClientProvider>,
  );
  return invalidate;
}

async function openShare() {
  fireEvent.click(screen.getByRole("button", { name: "Share" }));
  const dialog = await screen.findByTestId("factory-share-dialog");
  await waitFor(() => expect(within(dialog).queryByLabelText("Loading who has access")).toBeNull());
  return dialog;
}

async function pickOption(dialog: HTMLElement, label: string, option: string) {
  fireEvent.pointerDown(within(dialog).getByRole("combobox", { name: label }), {
    button: 0,
    pointerType: "mouse",
  });
  fireEvent.click(await screen.findByRole("option", { name: option }));
}

function rowItems(dialog: HTMLElement): HTMLElement[] {
  const list = within(dialog).getByRole("list", { name: "People with access" });
  return within(list).getAllByRole("listitem");
}

function rows(dialog: HTMLElement): string[] {
  return rowItems(dialog).map((item) => item.textContent ?? "");
}

const writes = (recorded: Recorded[]) => recorded.filter((call) => call.method !== "GET");

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  signedIn.id = null;
});

describe("Factory project sharing", () => {
  it.each([
    [LEVEL_READ, false],
    [LEVEL_EDIT, false],
    [LEVEL_MANAGE, true],
  ])("offers sharing at level %s only to a Manager (%s)", async (level, shown) => {
    const recorded = serve([]);
    renderShare({ level, owner: false });
    expect(screen.queryByRole("button", { name: "Share" }) !== null).toBe(shown);
    // Nothing is read until a Manager opens the dialog.
    expect(recorded).toEqual([]);
    if (!shown) return;
    await openShare();
    expect(recorded.map((call) => call.path)).toEqual([`${SHARES}?limit=100`]);
  });

  it("stays closed after losing Manager, even once it's given back", async () => {
    serve([]);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const button = (level: number) => (
      <QueryClientProvider client={client}>
        <FactoryShareButton
          projectId={PROJECT_ID}
          projectName="Payments"
          owner={false}
          level={level}
        />
      </QueryClientProvider>
    );
    const view = render(button(LEVEL_MANAGE));
    await openShare();
    view.rerender(button(LEVEL_EDIT));
    expect(screen.queryByTestId("factory-share-dialog")).toBeNull();
    view.rerender(button(LEVEL_MANAGE));
    expect(screen.getByRole("button", { name: "Share" })).toBeInTheDocument();
    expect(screen.queryByTestId("factory-share-dialog")).toBeNull();
  });

  it("lists the owner and every page of shares, noting a grantee without Factory", async () => {
    const recorded = serve([share(BOB, "editor"), share(CAROL, "viewer", false)], { pageSize: 1 });
    renderShare();
    const dialog = await openShare();
    expect(rows(dialog)).toEqual(["YouOwner", `${BOB}Editor`]);
    // The owner's access comes from owning the project: nothing can change it.
    const [ownerRow] = rowItems(dialog);
    expect(within(ownerRow).queryByRole("combobox")).toBeNull();
    expect(within(ownerRow).queryByRole("button")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: "Show more" }));
    expect(await within(dialog).findByText(CAROL)).toBeInTheDocument();
    expect(recorded.at(-1)?.path).toBe(`${SHARES}?after=bob%40example.com&limit=100`);
    expect(within(dialog).getByText(/Factory is off for their account/)).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Show more" })).toBeNull();
  });

  it("grants, changes and revokes through the share routes, rereading the list", async () => {
    const recorded = serve([]);
    renderShare();
    const dialog = await openShare();
    expect(within(dialog).getByText("Not shared with anyone yet.")).toBeInTheDocument();
    fireEvent.change(within(dialog).getByLabelText("User ID"), { target: { value: ` ${CAROL} ` } });
    await pickOption(dialog, "Level for the new share", "Editor");
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    const level = await within(dialog).findByRole("combobox", { name: `Level for ${CAROL}` });
    expect(level).toHaveTextContent("Editor");
    expect(within(dialog).getByLabelText("User ID")).toHaveValue("");

    await pickOption(dialog, `Level for ${CAROL}`, "Manager");
    await waitFor(() => expect(level).toHaveTextContent("Manager"));
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${CAROL}` }));
    expect(await within(dialog).findByText("Not shared with anyone yet.")).toBeInTheDocument();

    const carol = `${SHARES}/carol%40example.com`;
    expect(writes(recorded)).toEqual([
      { method: "PUT", path: carol, body: { level: "editor" } },
      { method: "PUT", path: carol, body: { level: "manager" } },
      { method: "DELETE", path: carol, body: undefined },
    ]);
    // The list is read again after each write.
    expect(recorded.filter((call) => call.method === "GET")).toHaveLength(4);
  });

  it("shows the server's refusal, keeps every level offered and rechecks access", async () => {
    serve([], {
      override: (method, _path, body) =>
        method === "PUT" && (body as { level: string }).level !== "viewer"
          ? [
              403,
              {
                error: {
                  code: "forbidden",
                  message: "Sharing is limited to read-only access on this Omnigent server.",
                },
              },
            ]
          : undefined,
    });
    const invalidate = renderShare();
    const dialog = await openShare();
    fireEvent.change(within(dialog).getByLabelText("User ID"), { target: { value: CAROL } });
    await pickOption(dialog, "Level for the new share", "Manager");
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "You can't do this: Sharing is limited to read-only access on this Omnigent server.",
    );
    expect(invalidate).toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
    expect(within(dialog).getByLabelText("User ID")).toHaveValue(CAROL);
    expect(within(dialog).getByText("Not shared with anyone yet.")).toBeInTheDocument();
    await pickOption(dialog, "Level for the new share", "Viewer");
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    expect(
      await within(dialog).findByRole("combobox", { name: `Level for ${CAROL}` }),
    ).toHaveTextContent("Viewer");
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });

  it("shows the server's refusal to share with the owner", async () => {
    serve([], {
      override: (method, path) =>
        method === "PUT" && path === `${SHARES}/owner%40example.com`
          ? [
              400,
              {
                error: {
                  code: "invalid_input",
                  message: "The owner already has access to this project",
                },
              },
            ]
          : undefined,
    });
    const invalidate = renderShare();
    const dialog = await openShare();
    fireEvent.change(within(dialog).getByLabelText("User ID"), { target: { value: OWNER_ID } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "The owner already has access to this project",
    );
    expect(within(dialog).getByText("Not shared with anyone yet.")).toBeInTheDocument();
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
  });

  it("keeps a person whose removal the server refuses, and rechecks access", async () => {
    const recorded = serve([share(CAROL, "viewer")], {
      override: (method) =>
        method === "DELETE"
          ? [
              403,
              {
                error: {
                  code: "forbidden",
                  message: "Only the project owner or a manager can share it",
                },
              },
            ]
          : undefined,
    });
    const invalidate = renderShare();
    const dialog = await openShare();
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${CAROL}` }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "You can't do this: Only the project owner or a manager can share it",
    );
    expect(within(dialog).getByText(CAROL)).toBeInTheDocument();
    expect(writes(recorded)).toHaveLength(1);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
  });

  it("holds a new write until one from a closed dialog lands", async () => {
    let release = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const recorded = serve([share(CAROL, "viewer")], {
      override: async (method) => {
        if (method === "PUT") await held;
        return undefined;
      },
    });
    renderShare();
    let dialog = await openShare();
    await pickOption(dialog, `Level for ${CAROL}`, "Manager");
    fireEvent.keyDown(dialog, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("factory-share-dialog")).toBeNull());
    dialog = await openShare();
    const remove = within(dialog).getByRole("button", { name: `Stop sharing with ${CAROL}` });
    // A removal sent now could reach the server first and be undone by the grant.
    expect(remove).toBeDisabled();
    fireEvent.click(remove);
    expect(writes(recorded)).toHaveLength(1);
    release();
    await waitFor(() => expect(remove).toBeEnabled());
    fireEvent.click(remove);
    expect(await within(dialog).findByText("Not shared with anyone yet.")).toBeInTheDocument();
    expect(writes(recorded).map((call) => call.method)).toEqual(["PUT", "DELETE"]);
  });

  it("asks before removing the caller's own row even when it's listed below Manager", async () => {
    // A list read before the caller was made Manager again can still show them as Viewer.
    signedIn.id = BOB;
    const recorded = serve([share(BOB, "viewer")]);
    renderShare({ owner: false });
    const dialog = await openShare();
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${BOB}` }));
    expect(await within(dialog).findByRole("alertdialog")).toHaveTextContent(
      "Remove your own access?",
    );
    expect(writes(recorded)).toEqual([]);
  });

  it("asks before any Manager's removal while the caller's id is unknown", async () => {
    const recorded = serve([share(BOB, "manager"), share(CAROL, "viewer")]);
    const invalidate = renderShare({ owner: false });
    const dialog = await openShare();
    // A Viewer can't be the caller, who manages the project.
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${CAROL}` }));
    await waitFor(() => expect(within(dialog).queryByText(CAROL)).toBeNull());
    expect(within(dialog).queryByRole("alertdialog")).toBeNull();
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${BOB}` }));
    expect(await within(dialog).findByRole("alertdialog")).toHaveTextContent(
      "Is this your own access?",
    );
    expect(writes(recorded)).toHaveLength(1);
    fireEvent.click(within(dialog).getByRole("button", { name: "Remove access" }));
    await waitFor(() =>
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factory-shared-project"] }),
    );
    expect(invalidate).toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
    expect(writes(recorded).map((call) => call.path)).toEqual([
      `${SHARES}/carol%40example.com`,
      `${SHARES}/bob%40example.com`,
    ]);
  });

  it.each([
    ["removing", `Stop sharing with ${BOB}`, "Remove my access", "DELETE", undefined],
    ["lowering", null, "Give up Manager", "PUT", { level: "viewer" }],
  ])(
    "asks before a Manager %s their own access, then leaves the dialog",
    async (_case, removeLabel, confirm, method, body) => {
      signedIn.id = BOB;
      const recorded = serve([share(BOB, "manager")]);
      const invalidate = renderShare({ owner: false });
      const dialog = await openShare();
      expect(rows(dialog)[0]).toBe("The project ownerOwner");
      expect(within(dialog).getByText("(you)")).toBeInTheDocument();
      const change = async () => {
        if (removeLabel) fireEvent.click(within(dialog).getByRole("button", { name: removeLabel }));
        else await pickOption(dialog, `Level for ${BOB}`, "Viewer");
      };
      await change();
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(within(dialog).queryByRole("alertdialog")).toBeNull();
      await change();
      fireEvent.click(within(dialog).getByRole("button", { name: confirm }));
      await waitFor(() => expect(screen.queryByTestId("factory-share-dialog")).toBeNull());
      expect(writes(recorded)).toEqual([{ method, path: `${SHARES}/bob%40example.com`, body }]);
      expect(invalidate).toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factory-shared-project"] });
    },
  );

  it.each([
    ["removal", "DELETE", "Remove my access"],
    ["downgrade", "PUT", "Give up Manager"],
  ])(
    "rereads the caller's access when the dialog closes before their %s lands",
    async (change, heldMethod, confirm) => {
      signedIn.id = BOB;
      let release = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      serve([share(BOB, "manager")], {
        override: async (method) => {
          if (method === heldMethod) await held;
          return undefined;
        },
      });
      const invalidate = renderShare({ owner: false });
      const dialog = await openShare();
      if (change === "removal")
        fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${BOB}` }));
      else await pickOption(dialog, `Level for ${BOB}`, "Viewer");
      fireEvent.click(within(dialog).getByRole("button", { name: confirm }));
      fireEvent.keyDown(dialog, { key: "Escape" });
      await waitFor(() => expect(screen.queryByTestId("factory-share-dialog")).toBeNull());
      expect(invalidate).not.toHaveBeenCalledWith({ queryKey: ["factory-shared-project"] });
      release();
      await waitFor(() =>
        expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factory-shared-project"] }),
      );
      expect(invalidate).toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
    },
  );

  it.each([
    [403, "forbidden", "This needs Manager access to the project"],
    [404, "not_found", "Project not found"],
  ])(
    "rechecks the caller's access once when the server refuses the list (%s)",
    async (status, code, message) => {
      const recorded = serve([], {
        override: (method) =>
          method === "GET" ? [status, { error: { code, message } }] : undefined,
      });
      const invalidate = renderShare({ queryDefaults: true });
      const dialog = await openShare();
      expect(within(dialog).getByRole("alert")).toHaveTextContent(message);
      expect(recorded.filter((call) => call.method === "GET")).toHaveLength(1);
      // The caller may have lost Manager, so their level is read again without a click.
      expect(invalidate).toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factory-shared-project"] });
    },
  );

  it("says sharing isn't available on a server without the share routes", async () => {
    // A route the server doesn't have answers FastAPI's plain 404.
    serve([], {
      override: (_method, path) =>
        path.startsWith(SHARES) ? [404, { detail: "Not Found" }] : undefined,
    });
    const invalidate = renderShare();
    const dialog = await openShare();
    expect(within(dialog).getByRole("status")).toHaveTextContent(
      "This server can’t share Factory projects yet.",
    );
    expect(within(dialog).queryByLabelText("User ID")).toBeNull();
    expect(within(dialog).queryByRole("list", { name: "People with access" })).toBeNull();
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
  });

  it("treats only the caller's exact id as their own", async () => {
    // Header sign-in keeps case, so these are two people.
    const other = "Bob@example.com";
    signedIn.id = BOB;
    const recorded = serve([share(BOB, "manager"), share(other, "manager")]);
    renderShare({ owner: false });
    const dialog = await openShare();
    expect(within(dialog).getAllByText("(you)")).toHaveLength(1);
    fireEvent.click(within(dialog).getByRole("button", { name: `Stop sharing with ${other}` }));
    await waitFor(() => expect(within(dialog).queryByText(other)).toBeNull());
    expect(within(dialog).queryByRole("alertdialog")).toBeNull();
    expect(screen.getByTestId("factory-share-dialog")).toBeInTheDocument();
    expect(writes(recorded)).toEqual([
      { method: "DELETE", path: `${SHARES}/Bob%40example.com`, body: undefined },
    ]);
    // A typed id that may be the caller's own asks before lowering it.
    fireEvent.change(within(dialog).getByLabelText("User ID"), {
      target: { value: "BOB@Example.com" },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Share" }));
    expect(await within(dialog).findByRole("alertdialog")).toHaveTextContent("Give up Manager?");
    expect(writes(recorded)).toHaveLength(1);
  });

  it("offers to try again when the list doesn't load", async () => {
    let failures = 1;
    serve([share(BOB, "viewer")], {
      override: (method) => {
        if (method !== "GET" || failures === 0) return undefined;
        failures -= 1;
        return [500, { error: { code: "internal", message: "Database unavailable" } }];
      },
    });
    const invalidate = renderShare();
    const dialog = await openShare();
    expect(within(dialog).getByRole("alert")).toHaveTextContent(
      "Couldn’t load who has access. Database unavailable",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findByText(BOB)).toBeInTheDocument();
    expect(within(dialog).queryByRole("alert")).toBeNull();
    // A server fault isn't an access change, so the caller's level isn't re-read.
    expect(invalidate).not.toHaveBeenCalledWith({ queryKey: factoryKeys.settings(PROJECT_ID) });
  });

  it("keeps loaded people when a later page fails, then loads it on retry", async () => {
    let failNext = true;
    serve([share(BOB, "editor"), share(CAROL, "viewer")], { pageSize: 1 });
    // Fail only the second page, once.
    const pageFetch = window.fetch;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (failNext && String(input).includes("after=")) {
          failNext = false;
          return new Response(
            JSON.stringify({ error: { code: "internal", message: "Database unavailable" } }),
            { status: 500, headers: { "Content-Type": "application/json" } },
          );
        }
        return pageFetch(input, init);
      }),
    );
    renderShare();
    const dialog = await openShare();
    fireEvent.click(within(dialog).getByRole("button", { name: "Show more" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "Couldn’t load more people. Database unavailable",
    );
    expect(within(dialog).getByText(BOB)).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findByText(CAROL)).toBeInTheDocument();
    expect(within(dialog).getByText(BOB)).toBeInTheDocument();
    expect(within(dialog).queryByRole("alert")).toBeNull();
  });
});
