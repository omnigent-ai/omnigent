import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import {
  exportFactoryTemplate,
  importFactoryTemplate,
  previewFactoryTemplate,
  writeErrorMessage,
  type FactoryTemplatePreview,
} from "@/lib/factoryApi";

import type { NewFactoryTemplate } from "@/lib/projectsApi";

type Preview = FactoryTemplatePreview & { body: string };

type TemplateDestination =
  | { projectId: string; onChoose?: never; disabled?: never }
  | { projectId: null; onChoose: (template: NewFactoryTemplate) => void; disabled?: boolean };

export function FactoryConfigTemplate({ projectId, onChoose, disabled }: TemplateDestination) {
  const info = useServerInfo();
  const client = useQueryClient();
  const picker = useRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  if (!isFeatureEnabled(info, "factory_config_templates")) return null;

  async function perform(action: () => Promise<void>) {
    setBusy(true);
    setError("");
    setSaved(false);
    try {
      await action();
    } catch (reason) {
      setError(writeErrorMessage(reason));
    } finally {
      setBusy(false);
    }
  }

  async function download() {
    if (projectId === null) return;
    const documentData = await exportFactoryTemplate(projectId);
    const blob = new Blob([documentData], { type: "application/yaml" });
    const url = URL.createObjectURL(blob);
    try {
      const link = document.createElement("a");
      link.href = url;
      link.download = "factory-template.yaml";
      link.click();
    } finally {
      URL.revokeObjectURL(url);
    }
  }

  async function read(file: File) {
    if (!/\.ya?ml$/i.test(file.name)) throw new Error("Choose a .yaml or .yml file.");
    if (file.size > 512 * 1024) throw new Error("Choose a YAML file up to 512 KiB.");
    const body = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
    const result = await previewFactoryTemplate(projectId, body);
    setPreview({ ...result, body });
  }

  async function apply(selected: Preview) {
    if (projectId === null) {
      onChoose({ body: selected.body, revision: selected.revision });
      setPreview(null);
      return;
    }
    await importFactoryTemplate(projectId, selected.body, selected.revision);
    setPreview(null);
    setSaved(true);
    await client.invalidateQueries({ queryKey: ["factory", projectId] });
  }

  return (
    <section
      aria-label="Project template"
      className={onChoose ? "my-3 space-y-2 text-sm" : "space-y-2"}
    >
      {projectId !== null && <h4 className="font-medium">Project template</h4>}
      {(projectId !== null || preview) && (
        <>
          <p className="text-muted-foreground">
            Use a YAML file to copy the mandate, Lead charter, active role names and instructions,
            ticket kinds and stages. Access, approvals, routing, credentials, session settings,
            sessions and tickets stay in their projects. Check instructions for sensitive text
            before sharing.
          </p>
          {onChoose && (
            <p>
              Continue to choose a name and runtime. Only Create project from YAML saves the new
              Factory.
            </p>
          )}
        </>
      )}
      {preview ? (
        <div className="space-y-2 rounded-md border p-3">
          <h5 className="font-medium">Import preview</h5>
          {preview.conflicts.map((message) => (
            <p role="alert" key={message}>
              Conflict — {message}
            </p>
          ))}
          {preview.changes.length > 0 ? (
            <ul className="list-disc pl-5">
              {preview.changes.map((change) => (
                <li key={change}>{change}</li>
              ))}
            </ul>
          ) : (
            !preview.conflicts.length && (
              <p>
                {onChoose
                  ? "Use the default Factory setup."
                  : "This setup already matches. Nothing to import."}
              </p>
            )
          )}
          <p>Review all instructions before importing. They can change how agents work.</p>
          <pre
            dir="ltr"
            className="max-h-60 overflow-auto whitespace-pre-wrap break-words rounded bg-muted p-2 text-xs"
          >
            {preview.body}
          </pre>
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={() => {
                setPreview(null);
                setError("");
              }}
            >
              Cancel
            </Button>
            <Button
              type="button"
              disabled={
                busy ||
                disabled ||
                !!preview.conflicts.length ||
                (!onChoose && !preview.changes.length)
              }
              onClick={() => void perform(() => apply(preview))}
            >
              {onChoose ? "Continue with YAML" : "Confirm import"}
            </Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-wrap gap-2">
          {!onChoose && (
            <Button
              type="button"
              variant="outline"
              disabled={busy}
              onClick={() => void perform(download)}
            >
              Export template
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            disabled={busy || disabled}
            onClick={() => picker.current?.click()}
          >
            {onChoose ? "Import YAML file" : "Import template"}
          </Button>
          <input
            hidden
            ref={picker}
            type="file"
            accept=".yaml,.yml,application/yaml,text/yaml"
            aria-label="Template file"
            onChange={(event) => {
              const file = event.target.files?.[0];
              event.target.value = "";
              if (file) void perform(() => read(file));
            }}
          />
        </div>
      )}
      {busy && <p role="status">Processing template…</p>}
      {saved && <p role="status">Template imported. Check roles and routing in Agent teams.</p>}
      {error && <p role="alert">{error}</p>}
    </section>
  );
}
