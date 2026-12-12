import { DateTimeInputApi } from "@a2ui/web_core/catalogs/basic/v1";
import { useId } from "react";

import { useControlEnabled } from "@/a2ui/interaction";
import { Input } from "@/components/ui/input";

import { ValidationErrors } from "./ValidationErrors";
import { createCatalogComponent } from "./children";

type InputType = "date" | "time" | "datetime-local";

function inputType(enableDate: boolean, enableTime: boolean): InputType {
  if (enableDate && enableTime) return "datetime-local";
  return enableTime ? "time" : "date";
}

/**
 * The part of a local date, time or date-time that a native input of `type` shows, as
 * web_core's upstream DateTimeInput normalizes it: a native input shows nothing for a
 * value outside its own format, such as a date-time in a date input. Values carry no
 * offset; the server and syncInstance refuse one.
 */
function normalizeDateTimeValue(value: string | undefined, type: InputType): string {
  if (!value) return "";
  if (value.includes("T")) {
    const [datePart = "", timePart = ""] = value.split("T");
    if (type === "date") return datePart.substring(0, 10);
    if (type === "time") return timePart.substring(0, 5);
    return `${datePart.substring(0, 10)}T${timePart.substring(0, 5)}`;
  }
  if (type === "date") return value.includes("-") ? value.substring(0, 10) : "";
  if (type === "time") return value.includes(":") ? value.substring(0, 5) : "";
  return "";
}

export const DateTimeInput = createCatalogComponent(
  DateTimeInputApi,
  ({ props, context, accessibilityRef, validationErrorsRef }) => {
    const inputId = useId();
    const enabled = useControlEnabled(context.componentModel.id);
    const type = inputType(props.enableDate === true, props.enableTime === true);
    return (
      <div className="flex min-w-0 flex-col gap-1">
        {props.label ? (
          <label htmlFor={inputId} className="text-ui font-medium">
            {props.label}
          </label>
        ) : null}
        <Input
          id={inputId}
          ref={accessibilityRef}
          type={type}
          value={normalizeDateTimeValue(props.value, type)}
          min={normalizeDateTimeValue(props.min, type) || undefined}
          max={normalizeDateTimeValue(props.max, type) || undefined}
          disabled={!enabled}
          // As upstream, a date-time is written back with seconds.
          onChange={(event) => {
            const { value } = event.target;
            props.setValue(/T\d{2}:\d{2}$/.test(value) ? `${value}:00` : value);
          }}
        />
        <ValidationErrors errors={props.validationErrors} errorsRef={validationErrorsRef} />
      </div>
    );
  },
);
