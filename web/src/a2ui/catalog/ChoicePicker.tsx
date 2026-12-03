import { ChoicePickerApi } from "@a2ui/web_core/catalogs/basic/v1";
import { useId } from "react";

import { useControlEnabled } from "@/a2ui/interaction";
import { Checkbox } from "@/components/ui/checkbox";
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group";

import { ValidationErrors } from "./ValidationErrors";
import { createCatalogComponent } from "./children";

export const ChoicePicker = createCatalogComponent(
  ChoicePickerApi,
  ({ props, context, accessibilityRef, validationErrorsRef }) => {
    const labelId = useId();
    const enabled = useControlEnabled(context.componentModel.id);
    const selected: string[] = props.value ?? [];
    const options = props.options ?? [];
    // The group takes @accessibility's label when it has one, so the visible label
    // names it only otherwise: aria-labelledby would outrank that aria-label.
    const labelledBy = props.label && !props.accessibility?.label ? labelId : undefined;
    return (
      <div className="flex min-w-0 flex-col gap-1">
        {props.label ? (
          <span id={labelId} className="text-ui font-medium">
            {props.label}
          </span>
        ) : null}
        {props.variant === "multipleSelection" ? (
          <div
            ref={accessibilityRef}
            role="group"
            aria-labelledby={labelledBy}
            className="flex flex-col gap-2"
          >
            {options.map((option) => (
              <label
                key={option.value}
                className="mobile-touch-target flex items-center gap-2 text-ui"
              >
                <Checkbox
                  checked={selected.includes(option.value)}
                  disabled={!enabled}
                  onCheckedChange={(checked) =>
                    props.setValue(
                      checked === true
                        ? [...selected.filter((value) => value !== option.value), option.value]
                        : selected.filter((value) => value !== option.value),
                    )
                  }
                />
                <span>{option.label}</span>
              </label>
            ))}
          </div>
        ) : (
          <RadioGroup
            ref={accessibilityRef}
            aria-labelledby={labelledBy}
            value={selected[0] ?? ""}
            disabled={!enabled}
            onValueChange={(value) => props.setValue([value])}
          >
            {options.map((option) => (
              <label
                key={option.value}
                className="mobile-touch-target flex items-center gap-2 text-ui"
              >
                <RadioGroupItem value={option.value} />
                <span>{option.label}</span>
              </label>
            ))}
          </RadioGroup>
        )}
        <ValidationErrors errors={props.validationErrors} errorsRef={validationErrorsRef} />
      </div>
    );
  },
);
