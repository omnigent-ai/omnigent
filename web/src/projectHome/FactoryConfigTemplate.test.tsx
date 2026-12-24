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
  const body = "mandate: |\n  <img src=untrusted>\n";
  const file = {
    name: "setup.yml",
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

it("downloads YAML and limits the file picker to YAML templates", async () => {
  setup();
  const picker = screen.getByLabelText("Template file");
  expect(picker.getAttribute("accept")).toContain(".yaml,.yml");
  fireEvent.change(picker, { target: { files: [{ name: "setup.txt" }] } });
  await screen.findByText("Choose a .yaml or .yml file.");
  vi.spyOn(api, "exportFactoryTemplate").mockResolvedValue("version: 1\n");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:template");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  fireEvent.click(screen.getByText("Export template"));
  await vi.waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(click.mock.instances[0]).toMatchObject({ download: "factory-template.yaml" });
  expect(create.mock.calls[0][0]).toMatchObject({ type: "application/yaml" });
  expect(revoke).toHaveBeenCalledWith("blob:template");
});
