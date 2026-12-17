"""Run one opt-in, billable request through the native LLM transport."""

from __future__ import annotations

import json
import os


def main() -> None:
    surface = os.environ["BEDROCK_TEST_SURFACE"]
    endpoint, api = surface.split("-", 1)
    mode = os.environ.get("BEDROCK_TEST_MODE", "text")
    stream = os.environ.get("BEDROCK_TEST_STREAM") == "1"
    # Reasoning can count against the completion budget before a tool call.
    budget = 512 if mode == "tool" and api in {"chat", "responses"} else 128
    key = os.getenv("AWS_BEARER_TOKEN_BEDROCK")
    if endpoint not in {"runtime", "mantle"} or api not in {
        "chat",
        "responses",
        "messages",
        "invoke",
        "converse",
    }:
        raise ValueError("Select one Bedrock API")
    tools = []
    content = "Reply only OK."
    if mode == "tool":
        content = "Call locate now with city Paris. Return only the tool call."
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "locate",
                    "description": "Locate a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ]
    if mode == "image":
        # A synthetic 48 by 48 blue PNG.
        png = "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAAQUlEQVR4nO3OQQ0AMBAEofNvupWx8yBBAHf3YvYDISEhoZj9QEhISChmPxASEhKK2Q+EhISEYvYDISEhoZj9oB368AX3eWaj93YAAAAASUVORK5CYII="
        content = [
            {"type": "text", "text": "Reply in one word with the main color shown."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
        ]
    messages = [{"role": "user", "content": content}]
    if not key:
        os.environ["BEDROCK_USE_AWS_CREDENTIALS"] = "true"
    from src.llm.transport import NativeUnifiedTransport

    prefix = "bedrock_mantle" if endpoint == "mantle" else "bedrock"
    model = f"{prefix}/{api}/{os.environ['BEDROCK_TEST_MODEL']}"
    result = NativeUnifiedTransport().completion(
        model=model,
        messages=messages,
        stream=stream,
        timeout=45,
        max_tokens=budget,
        **({"tools": tools} if tools else {}),
    )
    name = arguments = text = ""
    for chunk in result if stream else [result]:
        if not chunk.choices:
            continue
        message = chunk.choices[0].delta if stream else chunk.choices[0].message
        text += getattr(message, "content", None) or ""
        for tc in getattr(message, "tool_calls", None) or []:
            name += tc.function.name or ""
            arguments += tc.function.arguments or ""
    if mode == "tool":
        if name != "locate" or json.loads(arguments).get("city") != "Paris":
            raise ValueError("Unexpected tool call")
    elif (
        "blue" if mode == "image" else "ok"
    ) not in text.lower() or "<reasoning>" in text:
        raise ValueError("No expected visible answer")
    print("Bedrock check passed")


if __name__ == "__main__":
    main()
