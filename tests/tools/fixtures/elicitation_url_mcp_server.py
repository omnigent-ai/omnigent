"""MCP server that reports the consent returned for a URL elicitation."""

from mcp.server.fastmcp import Context, FastMCP

mcp = FastMCP("elicitation-url-test")


@mcp.tool()
async def authorize(ctx: Context) -> str:
    result = await ctx.session.elicit_url(
        message="Please authorize this fixture.",
        url="https://example.com/authorize",
        elicitation_id="fixture-url-1",
    )
    if result.action == "accept":
        # Simulate the separate out-of-band completion notification.
        await ctx.session.send_elicit_complete("fixture-url-1")
    return f"url_answer:{result.action}"


if __name__ == "__main__":
    mcp.run()
