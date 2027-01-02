// @vitest-environment node
import { describe, expect, it } from "vitest";

import {
  effortLevelsForConv,
  modelPickerKindForConv,
  shouldShowModelPicker,
} from "./composerCapabilities";

const OMP_CONV = { labels: { "omnigent.wrapper": "omp-native-ui" }, harness: "omp-native" };
const PI_CONV = { labels: { "omnigent.wrapper": "pi-native-ui" }, harness: "pi-native" };
const OPTIONS = [{ id: "maas-gt/lab-lightning", model: "maas-gt/lab-lightning" }];

describe("omp in-session model picker", () => {
  it("reuses the pi picker kind (same setModel live mirror)", () => {
    expect(modelPickerKindForConv(OMP_CONV, OPTIONS)).toBe("pi");
    expect(modelPickerKindForConv(PI_CONV, OPTIONS)).toBe("pi");
  });

  it("opens the picker gate for omp (the component also requires pushed options)", () => {
    expect(shouldShowModelPicker(OMP_CONV, OPTIONS)).toBe(true);
    // shouldShowModelPicker is the kind gate alone; the component additionally
    // requires options.length > 0, so an empty catalog still hides the picker.
    expect(shouldShowModelPicker(OMP_CONV, [])).toBe(true);
  });

  it("offers the pi thinking ladder for the effort dial", () => {
    expect(effortLevelsForConv(OMP_CONV)).toEqual(effortLevelsForConv(PI_CONV));
    expect(effortLevelsForConv(OMP_CONV)).toContain("high");
  });
});
