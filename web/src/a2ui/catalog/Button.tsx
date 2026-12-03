import { ButtonApi } from "@a2ui/web_core/catalogs/basic/v1";

import { useControlEnabled } from "@/a2ui/interaction";
import { Button as ButtonFrame } from "@/components/ui/button";

import { createCatalogComponent, renderChild } from "./children";

const VARIANT = { primary: "default", default: "outline", borderless: "ghost" } as const;

export const Button = createCatalogComponent(
  ButtonApi,
  ({ props, buildChild, context, accessibilityRef }) => {
    const enabled = useControlEnabled(context.componentModel.id);
    return (
      <ButtonFrame
        ref={accessibilityRef}
        type="button"
        variant={VARIANT[props.variant ?? "default"]}
        disabled={!enabled || props.isValid === false}
        onClick={() => void props.action?.()}
        // A long label wraps within its form, growing the button, rather than overflowing it.
        className="mobile-touch-target h-auto min-h-8 max-w-full whitespace-normal [&_p]:m-0"
      >
        {renderChild(buildChild, props.child)}
      </ButtonFrame>
    );
  },
);
