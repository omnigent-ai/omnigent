/** Whether a URL request needs Claude MCP navigation consent in chat. */
export function isClaudeMcpUrlConsent(policyName: string, url: string | null | undefined): boolean {
  return (
    (policyName === "claude_native_mcp_elicitation" ||
      policyName === "claude_sdk_mcp_elicitation") &&
    typeof url === "string" &&
    /^https?:\/\//i.test(url)
  );
}
