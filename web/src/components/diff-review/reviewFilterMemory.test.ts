import { afterEach, describe, expect, it } from "vitest";

import { DEFAULT_DIFF_REVIEW_FILTERS, type DiffReviewFilters } from "./diffReviewModel";
import {
  MAX_REMEMBERED_REVIEW_FILTERS,
  readReviewFilters,
  rememberReviewFilters,
  resetRememberedReviewFilters,
} from "./reviewFilterMemory";

const onlyTests: DiffReviewFilters = { ...DEFAULT_DIFF_REVIEW_FILTERS, testFileView: "onlyTests" };

afterEach(() => resetRememberedReviewFilters());

describe("review filter memory", () => {
  it("gives each review the filters it last showed, and the defaults to one that chose none", () => {
    rememberReviewFilters("one", onlyTests);
    rememberReviewFilters("two", { ...DEFAULT_DIFF_REVIEW_FILTERS, selectedLanguages: ["Go"] });
    expect(readReviewFilters("one")).toEqual(onlyTests);
    expect(readReviewFilters("two").selectedLanguages).toEqual(["Go"]);
    expect(readReviewFilters("three")).toBe(DEFAULT_DIFF_REVIEW_FILTERS);
  });

  it("keeps nothing without a key", () => {
    rememberReviewFilters(null, onlyTests);
    expect(readReviewFilters(null)).toBe(DEFAULT_DIFF_REVIEW_FILTERS);
  });

  it("forgets a review whose filters went back to the defaults", () => {
    rememberReviewFilters("one", onlyTests);
    rememberReviewFilters("one", DEFAULT_DIFF_REVIEW_FILTERS);
    expect(readReviewFilters("one")).toBe(DEFAULT_DIFF_REVIEW_FILTERS);
  });

  it("leaves the owned-only choice to its own preference", () => {
    rememberReviewFilters("owned", { ...DEFAULT_DIFF_REVIEW_FILTERS, ownedFilesOnly: true });
    expect(readReviewFilters("owned")).toBe(DEFAULT_DIFF_REVIEW_FILTERS);
    rememberReviewFilters("both", { ...onlyTests, ownedFilesOnly: true });
    expect(readReviewFilters("both")).toEqual(onlyTests);
  });

  it("forgets the review shown least recently once it keeps too many", () => {
    for (let index = 0; index < MAX_REMEMBERED_REVIEW_FILTERS; index++) {
      rememberReviewFilters(`review-${index}`, onlyTests);
    }
    // Showing the first again makes the second the least recent.
    rememberReviewFilters("review-0", onlyTests);
    rememberReviewFilters("one-more", onlyTests);
    expect(readReviewFilters("review-0")).toEqual(onlyTests);
    expect(readReviewFilters("review-1")).toBe(DEFAULT_DIFF_REVIEW_FILTERS);
    expect(readReviewFilters("one-more")).toEqual(onlyTests);
  });
});
