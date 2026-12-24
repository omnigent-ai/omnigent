import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import * as api from "@/lib/factoryApi";
import { FactoryConfigTemplate } from "./FactoryConfigTemplate";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function setup(enabled = true) {
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{
          ...FALLBACK_SERVER_INFO,
          features: enabled ? { factory_config_templates: true } : {},
        }}
      >
        <FactoryConfigTemplate projectId="destination" />
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return client;
}

it("hides template actions on older servers", () => {
  setup(false);
  expect(screen.queryByText("Import template")).toBeNull();
});

it("previews untrusted text, cancels locally and applies only the confirmed revision", async () => {
  const client = setup();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const preview = { revision: "snapshot", changes: ["Set the mandate"], conflicts: [] };
  const inspect = vi.spyOn(api, "previewFactoryTemplate").mockResolvedValue(preview);
  const apply = vi.spyOn(api, "importFactoryTemplate").mockResolvedValue(preview);
  const body = JSON.stringify({ mandate: "<img src=untrusted>" });
  const file = {
    size: body.length,
    arrayBuffer: async () => new TextEncoder().encode(body).buffer,
  };
  const choose = () =>
    fireEvent.change(screen.getByLabelText("Template file"), { target: { files: [file] } });
  choose();
  await screen.findByText("Set the mandate");
  expect(inspect).toHaveBeenCalledWith("destination", body);
  expect(screen.getByText(/<img src=untrusted>/).querySelector("img")).toBeNull();
  fireEvent.click(screen.getByText("Cancel"));
  expect(apply).not.toHaveBeenCalled();
  inspect.mockResolvedValueOnce({ ...preview, conflicts: ["Mandate differs"] });
  choose();
  await screen.findByText(/Mandate differs/);
  fireEvent.click(screen.getByText("Confirm import"));
  expect(apply).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("Cancel"));
  choose();
  fireEvent.click(await screen.findByText("Confirm import"));
  await screen.findByText(/Template imported/);
  expect(apply).toHaveBeenCalledWith("destination", body, "snapshot");
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["factory", "destination"] });
});
