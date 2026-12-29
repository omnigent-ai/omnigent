import { vi } from "vitest";

/** Record real Factory client requests while faking only the HTTP boundary. */
export function serveFactoryHttp(answer: (url: URL) => Response | Promise<Response>): URL[] {
  const requests: URL[] = [];
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = new URL(input instanceof Request ? input.url : String(input), "http://localhost");
    requests.push(url);
    return answer(url);
  });
  return requests;
}
