"""Background title generation through an isolated SDK harness process."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid

from omnigent.debug_logging import runner_primary_session_id
from omnigent.runner.background_titles.service import (
    BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS,
    BackgroundTitleContext,
    BackgroundTitleHarnessError,
    background_title_max_output_tokens,
    build_background_title_instructions,
)

_logger = logging.getLogger("omnigent.runner.background_titles.sdk")
_CLAUDE_TITLE_MIN_OUTPUT_TOKENS = 256


async def generate_background_title(context: BackgroundTitleContext) -> str | None:
    """Generate a title with a synthetic tool-free SDK harness session."""
    spawn_env = dict(context.spawn_env)
    if context.harness in ("codex", "genie"):
        # Genie reads the same knobs under HARNESS_GENIE_*; the
        # minimal-config flag is read by the shared executor under its codex name.
        prefix = "HARNESS_GENIE_" if context.harness == "genie" else "HARNESS_CODEX_"
        spawn_env.update(
            {
                f"{prefix}DISABLE_NATIVE_TOOLS": "1",
                f"{prefix}ENABLE_WEB_SEARCH": "0",
                "HARNESS_CODEX_MINIMAL_CONFIG": "1",
                f"{prefix}SKILLS_FILTER": json.dumps("none"),
                f"{prefix}SKILLS_DIR": "",
            }
        )
        spawn_env.pop(f"{prefix}AGENT_NAME", None)
        spawn_env.pop(f"{prefix}BUNDLE_DIR", None)
    elif context.harness == "pi":
        spawn_env.update(
            {
                "HARNESS_PI_SKILLS_FILTER": json.dumps("none"),
                "HARNESS_PI_CONTEXT_FILES": "false",
                "HARNESS_PI_SYSTEM_PROMPT_MODE": "replace",
            }
        )
        spawn_env.pop("HARNESS_PI_AGENT_NAME", None)
        spawn_env.pop("HARNESS_PI_BUNDLE_DIR", None)
    else:
        spawn_env["HARNESS_CLAUDE_SDK_SKILLS_FILTER"] = json.dumps("none")
        spawn_env.pop("HARNESS_CLAUDE_SDK_AGENT_NAME", None)
        spawn_env.pop("HARNESS_CLAUDE_SDK_BUNDLE_DIR", None)

    max_output_tokens = background_title_max_output_tokens(context.additional_instructions)
    if context.harness == "claude-sdk":
        # Claude fails at the token ceiling; even a short non-English title can exceed 32 tokens.
        max_output_tokens = max(max_output_tokens, _CLAUDE_TITLE_MIN_OUTPUT_TOKENS)
    process_key = uuid.uuid4().hex
    event_body = {
        "type": "message",
        "role": "user",
        "content": f"<user_message>\n{context.prompt}\n</user_message>",
        "model": "session-title",
        "tools": [],
        "instructions": build_background_title_instructions(context.additional_instructions),
        "reasoning": {"effort": "low"},
        "max_output_tokens": max_output_tokens,
    }
    model_override = context.title_model or context.model_override
    if model_override is not None:
        event_body["model_override"] = model_override
    try:
        client = await context.process_manager.get_client(
            process_key,
            context.harness,
            env=spawn_env,
        )
        text_parts: list[str] = []
        async with asyncio.timeout(BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS):
            async with client.stream(
                "POST",
                f"/v1/sessions/{process_key}/events",
                json=event_body,
                timeout=None,
            ) as response:
                if response.status_code != 200:
                    raise BackgroundTitleHarnessError(
                        f"Harness returned HTTP {response.status_code}."
                    )
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:]
                    if payload == "[DONE]":
                        continue
                    event = json.loads(payload)
                    event_type = event.get("type")
                    if event_type == "policy_evaluation.requested":
                        evaluation_id = event.get("evaluation_id")
                        phase = event.get("phase")
                        if not isinstance(evaluation_id, str) or not evaluation_id:
                            raise BackgroundTitleHarnessError(
                                "Harness requested policy evaluation without an id."
                            )
                        action = (
                            "POLICY_ACTION_DENY"
                            if phase == "PHASE_TOOL_CALL"
                            else "POLICY_ACTION_ALLOW"
                        )
                        await client.post(
                            f"/v1/sessions/{process_key}/events",
                            json={
                                "type": "policy_verdict",
                                "evaluation_id": evaluation_id,
                                "action": action,
                            },
                        )
                    elif event_type == "response.output_text.delta":
                        delta = event.get("delta")
                        if isinstance(delta, str):
                            text_parts.append(delta)
                    elif event_type == "response.failed":
                        response_payload = event.get("response")
                        error_payload = (
                            response_payload.get("error")
                            if isinstance(response_payload, dict)
                            else None
                        )
                        error_message = (
                            error_payload.get("message")
                            if isinstance(error_payload, dict)
                            else None
                        )
                        detail = (
                            error_message.strip()
                            if isinstance(error_message, str) and error_message.strip()
                            else "Harness title generation failed."
                        )
                        _logger.warning(
                            "background title harness failed process=%s detail=%s",
                            process_key,
                            detail,
                            extra={"session_id": runner_primary_session_id()},
                        )
                        raise BackgroundTitleHarnessError(detail)
                    elif event_type == "response.completed":
                        break
        title = "".join(text_parts).strip()
        return title or None
    finally:
        await context.process_manager.release(process_key)
