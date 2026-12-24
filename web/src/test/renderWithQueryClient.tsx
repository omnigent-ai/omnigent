import { render, type RenderOptions } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { onTestFinished } from "vitest";

/**
 * Give isolated component renders the real query context their descendants need: `queryClient`
 * when a test seeds what its queries read, else a fresh client.
 */
export function renderWithQueryClient(
  ui: ReactNode,
  { queryClient, ...options }: RenderOptions & { queryClient?: QueryClient } = {},
) {
  const client = queryClient ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const Wrapper = options.wrapper;
  onTestFinished(() => client.clear());
  return render(ui, {
    ...options,
    wrapper: ({ children }) => (
      <QueryClientProvider client={client}>
        {Wrapper ? <Wrapper>{children}</Wrapper> : children}
      </QueryClientProvider>
    ),
  });
}
