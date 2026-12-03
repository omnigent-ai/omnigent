/** A component's failing checks, linked to its input by the renderer. */
export function ValidationErrors({
  errors,
  errorsRef,
}: {
  errors: string[] | undefined;
  errorsRef?: (element: Element | null) => void;
}) {
  if (!errors?.length) return null;
  return (
    <p ref={errorsRef} className="text-xs text-destructive">
      {errors.join(" ")}
    </p>
  );
}
