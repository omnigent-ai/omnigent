import { factoryRuntimeConfigErrorMessage } from "@/lib/factoryRuntimeConfig";

/** *otherFolder* says how to pick another folder where this one can't be made. */
export function friendlyDirectoryError(
  error: unknown,
  otherFolder = "Uncheck the box to choose another location.",
): string {
  const message = error instanceof Error ? error.message.toLowerCase() : "";
  if (message.includes("already exists")) {
    return "That folder already exists. Choose a different folder.";
  }
  if (message.includes("permission denied") || message.includes("not your host")) {
    return "You can’t create folders there. Reconnect your host or choose another location.";
  }
  if (
    message.includes("host not found") ||
    message.includes("host is offline") ||
    message.includes("host unavailable") ||
    message.includes("disconnected")
  ) {
    return "The host is offline. Reconnect it and try again.";
  }
  if (message.includes("timeout") || message.includes("timed out")) {
    return "The host didn’t respond. Check its connection and try again.";
  }
  if (
    message.includes("not a directory") ||
    message.includes("parent is a file") ||
    message.includes("path must")
  ) {
    return `That folder can’t be created. ${otherFolder}`;
  }
  return "The folder couldn’t be created. Check the host and try again.";
}

/** *fallback* is the copy for a failure with no specific advice. */
export function friendlyProjectError(
  error: unknown,
  fallback = "The project couldn’t be created. Try again.",
): string {
  const originalMessage = error instanceof Error ? error.message : "";
  const message = originalMessage.toLowerCase();
  if (message.includes("already exists")) {
    return "A project with this name already exists. Use a different name.";
  }
  if (message.includes("too long")) {
    return "The project name is too long. Use a shorter name.";
  }
  if (message.includes("unauthorized") || message.includes("sign in")) {
    return "Your session expired. Sign in and try again.";
  }
  if (
    message.includes("failed to fetch") ||
    message.includes("network") ||
    message.includes("connection")
  ) {
    return "The project couldn’t be created. Check your connection and try again.";
  }
  const runtimeGuidance = factoryRuntimeConfigErrorMessage(error);
  if (runtimeGuidance) return runtimeGuidance;
  return fallback;
}
