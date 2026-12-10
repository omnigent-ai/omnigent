// Unit tests for `cellRunsApi.ts`: the cell-run request, its result mapping, and
// which failures read as an unknown outcome rather than a refusal.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CellRunOutcomeUnknownError, runSessionCell } from "./cellRunsApi";
import { authenticatedFetch } from "./identity";
import { ApiError } from "./sessionsApi";

vi.mock("./identity", () => ({
  authenticatedFetch: vi.fn(),
}));

const mockAuthenticatedFetch = vi.mocked(authenticatedFetch);

function response(
  json: () => Promise<unknown>,
  init: { status?: number; statusText?: string; contentType?: string } = {},
): Response {
  const status = init.status ?? 200;
  return {
    ok: status < 400,
    status,
    statusText: init.statusText ?? "OK",
    headers: new Headers({ "content-type": init.contentType ?? "application/json" }),
    json,
  } as unknown as Response;
}

describe("runSessionCell", () => {
  beforeEach(() => {
    mockAuthenticatedFetch.mockReset();
  });

  it("posts the source and maps the run's result", async () => {
    mockAuthenticatedFetch.mockResolvedValue(
      response(async () => ({
        status: "completed",
        exit_code: 0,
        stdout: "1\n",
        stderr: "",
        stdout_truncated: false,
        stderr_truncated: false,
        duration_ms: 40,
      })),
    );

    await expect(runSessionCell("conv/1", "print(1)")).resolves.toEqual({
      status: "completed",
      exitCode: 0,
      stdout: "1\n",
      stderr: "",
      stdoutTruncated: false,
      stderrTruncated: false,
      durationMs: 40,
      error: null,
    });
    expect(mockAuthenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/conv%2F1/cell-runs",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ language: "python", code: "print(1)" }),
      }),
    );
  });

  it.each([
    [
      "a rejected request",
      () => Promise.reject(new TypeError("Failed to fetch")),
      "may have run. Running it again can repeat its effects.",
    ],
    [
      "an interrupted result",
      () => Promise.resolve(response(() => Promise.reject(new TypeError("network error")))),
      "may have run. Running it again can repeat its effects.",
    ],
    [
      "a gateway timeout",
      () =>
        Promise.resolve(
          response(async () => ({ error: { message: "Upstream timed out." } }), {
            status: 504,
            statusText: "Gateway Timeout",
          }),
        ),
      "Upstream timed out. The run may still be in progress, and running it again can repeat its effects.",
    ],
    [
      "a proxy's reset",
      () =>
        Promise.resolve(
          response(() => Promise.reject(new SyntaxError("Unexpected token")), {
            status: 503,
            statusText: "Service Unavailable",
            contentType: "text/plain",
          }),
        ),
      "503 Service Unavailable The run may still be in progress",
    ],
  ] as const)(
    "reports %s as an unknown outcome, not a refusal",
    async (_name, fetched, message) => {
      mockAuthenticatedFetch.mockImplementation(fetched);

      const error = await runSessionCell("conv_1", "open('f', 'a').write('x')").catch(
        (caught: unknown) => caught,
      );

      expect(error).toBeInstanceOf(CellRunOutcomeUnknownError);
      expect((error as Error).message).toContain(message);
    },
  );

  it.each([
    [403, "Denied by policy"],
    [503, "No runner is serving this session."],
  ])("keeps a structured %i refusal a definite failure", async (status, message) => {
    mockAuthenticatedFetch.mockResolvedValue(
      response(async () => ({ error: { code: "refused", message } }), { status }),
    );

    const error = await runSessionCell("conv_1", "print(1)").catch((caught: unknown) => caught);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).not.toBeInstanceOf(CellRunOutcomeUnknownError);
    expect(error).toMatchObject({ status, message });
  });
});
