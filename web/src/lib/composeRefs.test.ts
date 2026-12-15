import { createRef } from "react";
import { describe, expect, it, vi } from "vitest";
import { composeRefs } from "radix-ui/internal";

describe("composeRefs", () => {
  it("runs returned cleanups and detaches refs without cleanups", () => {
    const element = document.createElement("div");
    const objectRef = createRef<HTMLDivElement>();
    const onCleanup = vi.fn();
    const callback = vi.fn((value: HTMLDivElement | null) => {
      return value ? onCleanup : undefined;
    });
    const withoutCleanup = vi.fn();
    const merged = composeRefs(callback, withoutCleanup, objectRef, undefined);

    const cleanup = merged(element);
    expect(callback).toHaveBeenCalledExactlyOnceWith(element);
    expect(withoutCleanup).toHaveBeenCalledExactlyOnceWith(element);
    expect(objectRef.current).toBe(element);
    expect(cleanup).toBeTypeOf("function");
    if (typeof cleanup !== "function") throw new Error("Expected a cleanup");
    cleanup();
    expect(onCleanup).toHaveBeenCalledOnce();
    expect(callback).toHaveBeenCalledOnce();
    expect(withoutCleanup).toHaveBeenNthCalledWith(2, null);
    expect(objectRef.current).toBeNull();
  });

  it("returns no cleanup when none of the refs return one", () => {
    const element = document.createElement("div");
    const objectRef = createRef<HTMLDivElement>();
    const callback = vi.fn();
    const merged = composeRefs(callback, objectRef);
    expect(merged(element)).toBeUndefined();
    expect(objectRef.current).toBe(element);
    expect(merged(null)).toBeUndefined();
    expect(callback).toHaveBeenNthCalledWith(2, null);
    expect(objectRef.current).toBeNull();
  });

  it("supports React 18 ignoring the cleanup and calling the merged ref with null", () => {
    const element = document.createElement("div");
    const onCleanup = vi.fn();
    const callback = vi.fn((value: HTMLDivElement | null) => {
      return value ? onCleanup : undefined;
    });
    const objectRef = createRef<HTMLDivElement>();
    const merged = composeRefs(callback, objectRef);
    merged(element);
    merged(null);
    expect(callback).toHaveBeenNthCalledWith(2, null);
    expect(onCleanup).not.toHaveBeenCalled();
    expect(objectRef.current).toBeNull();
  });
});
