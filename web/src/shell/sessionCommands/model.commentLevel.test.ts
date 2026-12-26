// @vitest-environment node
// Guards Comment grants from being treated as ownership.
import { describe, expect, it } from "vitest";

import { LEVEL_COMMENT, LEVEL_OWNER } from "@/lib/permissionsApi";
import { sessionOwnership } from "./model";

describe("sessionOwnership with comment grants", () => {
  it("does not treat a Comment grant as ownership, though its raw level is above Owner's", () => {
    // Session list rows carry no owner, so the grant level alone decides.
    const row = (level: number) => ({ owner: undefined, permission_level: level });
    expect(sessionOwnership(row(LEVEL_COMMENT), "viewer", false)).toBe("unknown");
    expect(sessionOwnership(row(LEVEL_OWNER), "viewer", false)).toBe("mine");
  });
});
