// @vitest-environment node
import { describe, expect, it } from "vitest";
import { formatVideoTime, isRemoteVideoUrl, isVideoFile } from "./video";

it("formats chapter offsets", () => {
  expect(formatVideoTime(125.9)).toBe("2:05");
});

describe("video detection", () => {
  it.each([
    "demo.mp4",
    "DEMO.WEBM",
    "demo.mov",
    "demo.m4v",
    "demo.ogv",
    "demo.mkv",
    "https://example.com/demo.mp4?token=abc#t=5",
  ])("recognizes %s", (path) => {
    expect(isVideoFile(path)).toBe(true);
  });
  it("recognizes video MIME types and rejects mislabeled code", () => {
    expect(isVideoFile("recording", "video/mp4; codecs=avc1")).toBe(true);
    expect(isVideoFile("demo.webm", "application/octet-stream")).toBe(true);
    expect(isVideoFile("recording", "video/x-matroska")).toBe(true);
    expect(isVideoFile("demo.mkv", "text/html")).toBe(false);
    expect(isVideoFile("source.ts", "video/mp2t")).toBe(false);
    expect(isVideoFile("demo.mp4", "text/plain")).toBe(false);
  });
  it("reads workspace paths as literal filenames, where ? and # belong to the name", () => {
    for (const path of ["take#2.mkv", "what?.mkv", "clips/take#2.mp4", "notes/what?.webm"]) {
      expect(isVideoFile(path)).toBe(true);
      expect(isVideoFile(path, "application/octet-stream")).toBe(true);
    }
    for (const path of [
      "draft.mkv#notes.txt",
      "archive.mkv#1/notes.md",
      "clips.mkv/notes",
      "demo.mp4?raw=1",
      "clip.webm#t=1",
    ]) {
      expect(isVideoFile(path)).toBe(false);
    }
  });
  it("reads an HTTP(S) URL's name from its path, without its query or fragment", () => {
    expect(isVideoFile("https://example.com/demo.mkv?signature=abc")).toBe(true);
    expect(isVideoFile("//example.com/clips/demo.webm#t=1")).toBe(true);
    expect(isVideoFile("https://example.com/notes?file=demo.mp4")).toBe(false);
    expect(isVideoFile("https://example.com/demo.mkv/notes")).toBe(false);
    expect(isVideoFile("https://[bad/demo.mp4")).toBe(false);
  });
  it("permits direct HTTP links, including signed URLs, and excludes unsafe schemes", () => {
    expect(isRemoteVideoUrl("https://example.com/demo.mp4?signature=abc")).toBe(true);
    expect(isRemoteVideoUrl("//example.com/demo.webm")).toBe(true);
    expect(isRemoteVideoUrl("https://example.com/demo.mkv?signature=abc")).toBe(true);
    expect(isRemoteVideoUrl("https://example.com//demo.mp4")).toBe(true);
    expect(isRemoteVideoUrl("https://example.com//demo.mkv?signature=abc")).toBe(true);
    for (const value of [
      "javascript:demo.mp4",
      "data:video/mp4;base64,AA",
      "file:///demo.mp4",
      "demo.mp4",
      "https://example.com/page",
      "https://example.mp4",
    ]) {
      expect(isRemoteVideoUrl(value)).toBe(false);
    }
  });
});
