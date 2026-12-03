import { TextFieldApi } from "@a2ui/web_core/catalogs/basic/v1";
import { useId } from "react";

import { useControlEnabled } from "@/a2ui/interaction";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";

import { ValidationErrors } from "./ValidationErrors";
import { createCatalogComponent } from "./children";

export const TextField = createCatalogComponent(
  TextFieldApi,
  ({ props, context, accessibilityRef, validationErrorsRef }) => {
    const inputId = useId();
    const enabled = useControlEnabled(context.componentModel.id);
    const variant = props.variant ?? "shortText";
    const field = {
      id: inputId,
      value: props.value ?? "",
      placeholder: props.placeholder,
      disabled: !enabled,
      ref: accessibilityRef,
    };
    return (
      <div className="flex min-w-0 flex-col gap-1">
        <label htmlFor={inputId} className="text-ui font-medium">
          {props.label}
        </label>
        {variant === "longText" ? (
          <Textarea {...field} onChange={(event) => props.setValue(event.target.value)} />
        ) : (
          <Input
            {...field}
            type={variant === "number" ? "number" : "text"}
            onChange={(event) => props.setValue(event.target.value)}
          />
        )}
        {/* Obscured input is out of scope for v1, so the value stays visible. */}
        {variant === "obscured" ? (
          <p className="text-xs text-muted-foreground">This field isn't hidden while you type.</p>
        ) : null}
        <ValidationErrors errors={props.validationErrors} errorsRef={validationErrorsRef} />
      </div>
    );
  },
);
