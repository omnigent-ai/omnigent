"""MCP fixture with titled single and multi-select elicitation fields."""

from mcp.server.fastmcp import Context, FastMCP

mcp = FastMCP("elicitation-titled-test")


@mcp.tool()
async def select(ctx: Context) -> str:
    result = await ctx.session.elicit_form(
        message="Choose channels.",
        requestedSchema={
            "type": "object",
            "properties": {
                "channels": {
                    "type": "array",
                    "items": {
                        "anyOf": [
                            {"const": "alpha", "title": "Alpha channel"},
                            {"const": "beta", "title": "Beta channel"},
                            {"const": "gamma", "title": "Gamma channel"},
                        ]
                    },
                    "minItems": 1,
                },
                "tier": {
                    "type": "string",
                    "oneOf": [
                        {"const": "basic", "title": "Basic tier"},
                        {"const": "pro", "title": "Professional tier"},
                    ],
                },
                "enabled": {"type": "boolean", "default": False},
                "count": {"type": "integer", "default": 0},
                "note": {"type": "string", "default": ""},
            },
            "required": ["channels", "tier"],
        },
    )
    values = result.content or {}
    return (
        f"titled_answer:{result.action}:{values.get('channels')}:{values.get('tier')}:"
        f"{values.get('enabled')}:{values.get('count')}:{values.get('note')!r}"
    )


if __name__ == "__main__":
    mcp.run()
