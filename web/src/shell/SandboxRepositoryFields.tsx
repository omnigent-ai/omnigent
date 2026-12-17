import { GitBranchIcon } from "lucide-react";

/**
 * Repository and branch inputs for a new sandbox's working directory.
 *
 * @param testIdPrefix - Prefix for the input and error test ids, e.g. `"switch-host"`
 *   gives `switch-host-sandbox-repo-input`.
 * @param textSize - Text size class matching the surrounding dialog.
 * @param repositoryError - Inline problem with the repository URL, or `null`.
 * @param branchError - Inline problem with the branch, or `null`.
 */
export function SandboxRepositoryFields({
  testIdPrefix,
  textSize,
  repoUrl,
  onRepoUrlChange,
  repoBranch,
  onRepoBranchChange,
  repositoryError,
  branchError,
}: {
  testIdPrefix: string;
  textSize: "text-xs" | "text-sm";
  repoUrl: string;
  onRepoUrlChange: (value: string) => void;
  repoBranch: string;
  onRepoBranchChange: (value: string) => void;
  repositoryError: string | null;
  branchError: string | null;
}) {
  const repoId = `${testIdPrefix}-sandbox-repo`;
  const branchId = `${testIdPrefix}-sandbox-branch`;
  const inputClass = `rounded-md border border-input aria-invalid:border-destructive bg-background px-3 py-2 font-mono ${textSize} outline-none transition-colors focus-visible:border-ring`;
  return (
    <>
      <div className="flex flex-col gap-1">
        <label htmlFor={repoId} className={`${textSize} font-medium text-muted-foreground`}>
          Repository (optional)
        </label>
        <input
          id={repoId}
          type="text"
          value={repoUrl}
          onChange={(e) => onRepoUrlChange(e.target.value)}
          placeholder="https://github.com/org/repo"
          data-testid={`${repoId}-input`}
          aria-invalid={repositoryError !== null || undefined}
          className={inputClass}
        />
        {repositoryError !== null ? (
          <p
            role="alert"
            className={`${textSize} text-destructive`}
            data-testid={`${repoId}-error`}
          >
            {repositoryError}
          </p>
        ) : (
          <p className={`${textSize} text-muted-foreground`}>
            Cloned into the sandbox as the session's working directory. Leave blank to start in an
            empty sandbox.
          </p>
        )}
      </div>
      <div className="flex flex-col gap-1">
        <label
          htmlFor={branchId}
          className={`flex items-center gap-1.5 ${textSize} font-medium text-muted-foreground`}
        >
          <GitBranchIcon className="size-3.5" />
          Branch (optional)
        </label>
        <input
          id={branchId}
          type="text"
          value={repoBranch}
          onChange={(e) => onRepoBranchChange(e.target.value)}
          placeholder="main"
          data-testid={`${branchId}-input`}
          aria-invalid={branchError !== null || undefined}
          className={inputClass}
        />
        {branchError !== null && (
          <p
            role="alert"
            className={`${textSize} text-destructive`}
            data-testid={`${branchId}-error`}
          >
            {branchError}
          </p>
        )}
      </div>
    </>
  );
}
