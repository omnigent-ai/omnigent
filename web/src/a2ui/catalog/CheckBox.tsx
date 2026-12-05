import { CheckBoxApi } from "@a2ui/web_core/catalogs/basic/v1";

import { useControlEnabled } from "@/a2ui/interaction";
import { Checkbox } from "@/components/ui/checkbox";

import { ValidationErrors } from "./ValidationErrors";
import { createCatalogComponent } from "./children";

export const CheckBox = createCatalogComponent(
  CheckBoxApi,
  ({ props, context, accessibilityRef, validationErrorsRef }) => {
    const enabled = useControlEnabled(context.componentModel.id);
    return (
      <div className="flex flex-col gap-1">
        <label className="mobile-touch-target flex items-center gap-2 text-ui">
          <Checkbox
            ref={accessibilityRef}
            checked={props.value === true}
            disabled={!enabled}
            onCheckedChange={(checked) => props.setValue(checked === true)}
          />
          <span>{props.label}</span>
        </label>
        <ValidationErrors errors={props.validationErrors} errorsRef={validationErrorsRef} />
      </div>
    );
  },
);
