// @vitest-environment node
import { describe, expect, it } from "vitest";
import {
  automationRunTaskId,
  SCHEDULED_TASK_LAUNCH_LABEL_KEY,
  SCHEDULED_TASK_ORIGIN_LABEL_KEY,
} from "./automationSessions";

describe("automationRunTaskId", () => {
  it("returns the automation of a run head or a session the run launched", () => {
    expect(automationRunTaskId({ labels: { [SCHEDULED_TASK_ORIGIN_LABEL_KEY]: "task_1" } })).toBe(
      "task_1",
    );
    expect(automationRunTaskId({ labels: { [SCHEDULED_TASK_LAUNCH_LABEL_KEY]: "task_2" } })).toBe(
      "task_2",
    );
  });

  it("returns null for ordinary sessions", () => {
    expect(automationRunTaskId({ labels: {} })).toBeNull();
    expect(automationRunTaskId({ labels: null })).toBeNull();
    expect(automationRunTaskId(undefined)).toBeNull();
  });
});
