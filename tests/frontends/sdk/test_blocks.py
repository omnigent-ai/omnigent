"""Unit tests for block types and BlockContext."""

from __future__ import annotations

from omnigent_client._blocks import (
    BlockContext,
    CompactionBlock,
    ErrorBlock,
    FileBlock,
    NativeToolBlock,
    ReasoningBlock,
    ReasoningStartBlock,
    ResponseEndBlock,
    ResponseStartBlock,
    RetryBlock,
    TextChunk,
    TextDone,
    ToolGroup,
)


def test_block_context_defaults() -> None:
    """BlockContext has sensible defaults."""
    ctx = BlockContext()
    assert ctx.agent is None
    assert ctx.depth == 0
    assert ctx.turn == 0
    assert ctx.timestamp > 0


def test_all_blocks_have_context() -> None:
    """Every block type carries a BlockContext."""
    blocks = [
        ResponseStartBlock(model="test", response_id="r1"),
        ReasoningStartBlock(),
        ReasoningBlock(reasoning_text="thinking", summary_text="summary"),
        ToolGroup(executions=[]),
        NativeToolBlock(tool_type="web_search_call", label="search", data={}),
        TextChunk(text="hello"),
        TextDone(full_text="hello world", has_code_blocks=False),
        ErrorBlock(message="oops", source="llm"),
        RetryBlock(source="tool", attempt=2, max_attempts=3, delay_seconds=1.0),
        CompactionBlock(),
        FileBlock(file_id="f1", filename="test.png"),
        ResponseEndBlock(status="completed"),
    ]
    for block in blocks:
        assert hasattr(block, "ctx"), f"{type(block).__name__} missing ctx"
        assert isinstance(block.ctx, BlockContext)
