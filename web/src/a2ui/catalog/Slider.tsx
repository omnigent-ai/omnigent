import { SliderApi } from "@a2ui/web_core/catalogs/basic/v1";
import { useId } from "react";

import { useControlEnabled } from "@/a2ui/interaction";

import { ValidationErrors } from "./ValidationErrors";
import { createCatalogComponent } from "./children";

export const Slider = createCatalogComponent(
  SliderApi,
  ({ props, context, accessibilityRef, validationErrorsRef }) => {
    const inputId = useId();
    const enabled = useControlEnabled(context.componentModel.id);
    const min = props.min ?? 0;
    const step = props.steps ? (props.max - min) / props.steps : "any";
    return (
      <div className="flex min-w-0 flex-col gap-1">
        {props.label ? (
          <label htmlFor={inputId} className="text-ui font-medium">
            {props.label}
          </label>
        ) : null}
        <input
          id={inputId}
          ref={accessibilityRef}
          type="range"
          min={min}
          max={props.max}
          step={step}
          value={props.value ?? min}
          disabled={!enabled}
          onChange={(event) => props.setValue(Number(event.target.value))}
          className="w-full cursor-pointer accent-primary disabled:cursor-not-allowed disabled:opacity-50"
        />
        <ValidationErrors errors={props.validationErrors} errorsRef={validationErrorsRef} />
      </div>
    );
  },
);
