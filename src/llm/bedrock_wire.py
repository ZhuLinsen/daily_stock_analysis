"""Bedrock regional request formats, independent of the HTTP client.

The caller supplies Chat Completions history and receives the same shape
for every AWS API. Only the first, recognized API prefix is removed.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

from src.llm.native_types import NativeConfigError

_APIS = {"invoke", "converse", "chat", "responses", "messages"}
_REGION = r"[a-z]{2}(?:-[a-z0-9]+)+-\d+"


def split_api_prefix(model: str) -> tuple[str | None, str]:
    """Keep slashes inside model IDs and ARNs unless the first segment selects an API."""
    prefix, sep, rest = model.partition("/")
    return (prefix, rest) if sep and prefix in _APIS else (None, model)


class Route:
    """An AWS origin, one API, and the full model or profile identifier."""

    def __init__(self, base: str, model: str, *, responses: bool = False):
        self.base = base.rstrip("/")
        runtime = re.fullmatch(
            rf"https://bedrock-runtime\.({_REGION})\.amazonaws\.com/openai/v1",
            self.base,
        )
        mantle = re.fullmatch(
            rf"https://bedrock-mantle\.({_REGION})\.api\.aws/(?:openai/)?v1", self.base
        )
        match = runtime or mantle
        if not match:
            raise ValueError("Expected a regional Bedrock Runtime or Mantle address")
        self.region = match[1]
        self.service = "bedrock-mantle" if mantle else "bedrock"
        self.origin = "https://" + self.base.split("/")[2]
        prefix, self.model = split_api_prefix(model)
        self.api = prefix or "chat"
        if responses:
            if prefix and prefix != "responses":
                raise NativeConfigError(
                    "The Bedrock model prefix conflicts with api_surface=responses.",
                    provider=self.service,
                )
            self.api = "responses"
        if not self.model.strip() or self.model in {".", ".."}:
            raise ValueError("Enter a Bedrock model ID")
        if mantle and self.api in {"invoke", "converse"}:
            raise ValueError("InvokeModel and Converse require Bedrock Runtime")
        self.nova = False
        if self.api == "invoke":
            # Invoke needs a model-specific body. An opaque profile cannot select one.
            target = re.fullmatch(
                r"(?:arn:[^:]+:bedrock:[^:]+:\d*:(?:foundation-model|inference-profile)/)?"
                r"(?:[a-z-]+\.)?(anthropic\.claude|amazon\.nova)-[\w.:-]+",
                self.model,
            )
            if not target:
                raise ValueError(
                    "Invoke requires a model ID or ARN identifying Claude or Nova. "
                    "Use Converse for other models or opaque profiles."
                )
            self.nova = target[1] == "amazon.nova"

    def stream_decoder(self) -> Any:
        """Check for the binary decoder before sending a billable request."""
        if self.api not in {"invoke", "converse"}:
            return None
        try:
            from botocore.eventstream import EventStreamBuffer
        except ImportError:
            raise NativeConfigError(
                'Run pip install "botocore>=1.39" for Bedrock InvokeModel or Converse streams.',
                provider="bedrock",
                error_code="bedrock_stream_dependency_missing",
            ) from None
        return EventStreamBuffer

    def url(self, stream: bool) -> str:
        if self.api == "messages":
            return f"{self.origin}/anthropic/v1/messages"
        if self.api in {"invoke", "converse"}:
            if self.api == "invoke":
                action = "invoke-with-response-stream" if stream else "invoke"
            else:
                action = "converse-stream" if stream else "converse"
            return f"{self.origin}/model/{quote(self.model, safe='')}/{action}"
        base = self.base
        if self.service == "bedrock-mantle":
            # A single channel can serve models that require different base paths.
            if self.model.startswith("openai.gpt-oss-"):
                base = f"{self.origin}/v1"
            elif re.match(r"^openai\.gpt-(?:[56](?:[.-]|$)|daybreak-)", self.model):
                base = f"{self.origin}/openai/v1"
        return f"{base}/" + (
            "responses" if self.api == "responses" else "chat/completions"
        )

    def headers(self, token: str | None, stream: bool) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if stream:
            headers["Accept"] = (
                "application/vnd.amazon.eventstream"
                if self.api in {"invoke", "converse"}
                else "text/event-stream"
            )
        if self.api == "messages":
            headers["anthropic-version"] = "2023-06-01"
            if token:
                headers["x-api-key"] = token
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def payload(self, chat: dict[str, Any]) -> dict[str, Any]:
        stream = bool(chat.get("stream"))
        budget = chat.get("max_completion_tokens") or chat.get("max_tokens")
        if self.api == "chat":
            body = {**chat, "model": self.model}
            if budget:
                body.pop("max_tokens", None)
                body["max_completion_tokens"] = budget
            return body
        if self.api == "responses":
            body = _responses(chat)
            body.update(model=self.model, stream=stream, store=False)
            if budget:
                body["max_output_tokens"] = max(16, budget)
            return body

        converse = self.api == "converse" or self.nova
        body = _messages(chat, converse)
        if converse:
            if self.nova:
                body["schemaVersion"] = "messages-v1"
            params = {
                "maxTokens": budget,
                "temperature": chat.get("temperature"),
                "topP": chat.get("top_p"),
            }
            limits = {k: v for k, v in params.items() if v is not None}
            if limits:
                body["inferenceConfig"] = limits
        else:
            body["max_tokens"] = budget or 4096
            if self.api == "invoke":
                body["anthropic_version"] = "bedrock-2023-05-31"
            else:
                body.update(model=self.model, stream=stream)
        return body

    def completion(self, response: dict[str, Any]) -> dict[str, Any]:
        if self.api == "chat":
            if self.service == "bedrock" and self.model.startswith("openai.gpt-oss-"):
                for choice in response.get("choices", []):
                    message = choice.get("message") or {}
                    text = message.get("content")
                    if isinstance(text, str) and text.lstrip().startswith(
                        "<reasoning>"
                    ):
                        _, closed, answer = text.partition("</reasoning>")
                        if closed:
                            message["content"] = answer.lstrip()
            return response
        if self.api == "responses":
            parts = response.get("output") or []
            reason = _response_stop(response)
        elif self.api == "converse" or self.nova:
            parts = response["output"]["message"]["content"]
            reason = response["stopReason"]
        else:
            parts = response["content"]
            reason = response["stop_reason"]
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for part in parts:
            kind = part.get("type")
            if kind == "message":
                texts.extend(
                    block.get("text") or block.get("refusal", "")
                    for block in part["content"]
                )
            elif kind == "function_call":
                calls.append(_tool(part["call_id"], part["name"], part["arguments"]))
            elif kind == "tool_use":
                calls.append(_tool(part["id"], part["name"], json.dumps(part["input"])))
            elif "toolUse" in part:
                call = part["toolUse"]
                calls.append(
                    _tool(call["toolUseId"], call["name"], json.dumps(call["input"]))
                )
            elif part.get("text"):
                texts.append(part["text"])
        msg: dict[str, Any] = {"role": "assistant", "content": "".join(texts)}
        if calls:
            msg["tool_calls"] = calls
        return {
            "id": response.get("id") or "bedrock",
            "object": "chat.completion",
            "created": 0,
            "model": self.model,
            "usage": _usage(response.get("usage") or {}),
            "choices": [
                {
                    "index": 0,
                    "message": msg,
                    "finish_reason": _finish(reason, bool(calls)),
                }
            ],
        }


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [])


def _parts(content: Any, converse: bool) -> list[dict[str, Any]]:
    if isinstance(content, str):
        content = [{"text": content}] if content else []
    parts = []
    for part in content or []:
        if "text" in part:
            parts.append(
                {"text": part["text"]}
                if converse
                else {"type": "text", "text": part["text"]}
            )
            continue
        image = part.get("image_url", {})
        url = image if isinstance(image, str) else image.get("url", "")
        media_type, sep, data = url.partition(";base64,")
        if not sep or not media_type.startswith("data:image/"):
            raise ValueError("This Bedrock API requires an inline base64 image")
        if converse:
            parts.append(
                {"image": {"format": media_type[11:], "source": {"bytes": data}}}
            )
        else:
            parts.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type[5:],
                        "data": data,
                    },
                }
            )
    return parts


def _messages(chat: dict[str, Any], converse: bool) -> dict[str, Any]:
    system = []
    messages: list[dict[str, Any]] = []
    for item in chat["messages"]:
        role = item["role"]
        if role in {"system", "developer"}:
            if text := _text(item.get("content")):
                system.append(text)
            continue
        parts: list[dict[str, Any]] = _parts(item.get("content"), converse)
        if role == "tool":
            role = "user"
            call_id = item["tool_call_id"]
            if converse:
                parts = [{"toolResult": {"toolUseId": call_id, "content": parts}}]
            else:
                parts = [
                    {"type": "tool_result", "tool_use_id": call_id, "content": parts}
                ]
        for call in item.get("tool_calls") or []:
            f = call["function"]
            args = f.get("arguments") or "{}"
            spec = {
                "name": f["name"],
                "input": json.loads(args) if isinstance(args, str) else args,
            }
            if converse:
                parts.append({"toolUse": {"toolUseId": call["id"], **spec}})
            else:
                parts.append({"type": "tool_use", "id": call["id"], **spec})
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(parts)
        elif parts:
            messages.append({"role": role, "content": parts})

    body: dict[str, Any] = {"messages": messages}
    if system:
        text = "\n\n".join(system)
        body["system"] = [{"text": text}] if converse else text
    tools = []
    choice = chat.get("tool_choice")
    for tool in chat.get("tools") or []:
        f = tool["function"]
        definition = {
            "name": f["name"],
            "description": f.get("description") or f["name"],
        }
        schema = f.get("parameters") or {"type": "object", "properties": {}}
        if converse:
            tools.append({"toolSpec": {**definition, "inputSchema": {"json": schema}}})
        else:
            tools.append({**definition, "input_schema": schema})
    if tools and choice != "none":
        target = body.setdefault("toolConfig", {}) if converse else body
        target["tools"] = tools
        field = "toolChoice" if converse else "tool_choice"
        if choice == "required":
            target[field] = {"any": {}} if converse else {"type": "any"}
        if isinstance(choice, dict) and (
            name := choice.get("function", {}).get("name")
        ):
            target[field] = (
                {"tool": {"name": name}} if converse else {"type": "tool", "name": name}
            )
    return body


def _responses(chat: dict[str, Any]) -> dict[str, Any]:
    items = []
    for m in chat["messages"]:
        role, content = m["role"], m.get("content")
        if role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": m["tool_call_id"],
                    "output": _text(content),
                }
            )
            continue
        if isinstance(content, list):
            content = [
                {"type": "input_image", "image_url": block["image_url"]["url"]}
                if "image_url" in block
                else {"type": "input_text", "text": block["text"]}
                for block in content
            ]
        if content:
            items.append({"role": role, "content": content})
        for call in m.get("tool_calls") or []:
            f = call["function"]
            items.append(
                {
                    "type": "function_call",
                    "call_id": call["id"],
                    "name": f["name"],
                    "arguments": f["arguments"],
                }
            )
    body: dict[str, Any] = {"input": items}
    if chat.get("tools"):
        body["tools"] = [
            {"type": "function", **t["function"], "strict": False}
            for t in chat["tools"]
        ]
        if choice := chat.get("tool_choice"):
            body["tool_choice"] = (
                {"type": "function", "name": choice["function"]["name"]}
                if isinstance(choice, dict)
                else choice
            )
    if fmt := chat.get("response_format"):
        if fmt.get("type") == "json_schema":
            fmt = {"type": "json_schema", **fmt["json_schema"]}
        body["text"] = {"format": fmt}
    return body


def _response_stop(event: dict[str, Any]) -> str:
    if event.get("status") == "completed":
        return "stop"
    if event.get("status") == "incomplete":
        return (event.get("incomplete_details") or {}).get("reason") or "length"
    raise ValueError("Bedrock Responses did not complete")


def _tool(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _usage(data: dict[str, Any]) -> dict[str, int]:
    incoming = (
        data.get("inputTokens")
        or data.get("input_tokens")
        or data.get("prompt_tokens")
        or 0
    )
    outgoing = (
        data.get("outputTokens")
        or data.get("output_tokens")
        or data.get("completion_tokens")
        or 0
    )
    return {
        "prompt_tokens": incoming,
        "completion_tokens": outgoing,
        "total_tokens": incoming + outgoing,
    }


def _finish(reason: str, tools: bool) -> str:
    if reason == "tool_calls":
        return "tool_calls"
    if reason in {
        "length",
        "max_tokens",
        "max_output_tokens",
        "model_context_window_exceeded",
    }:
        return "length"
    if reason in {
        "content_filter",
        "guardrail_intervened",
        "content_filtered",
        "refusal",
    }:
        return "content_filter"
    return "tool_calls" if tools else "stop"


class Stream:
    """Decode AWS event frames or SSE without buffering the entire answer."""

    def __init__(self, route: Route):
        self.route = route
        self.pending = bytearray()
        self.calls: dict[int, int] = {}
        self.counts: dict[str, Any] = {}
        self.reason = "stop"
        self.finished = False
        self.prefix = (
            ""
            if route.service == "bedrock" and route.model.startswith("openai.gpt-oss-")
            else None
        )
        decoder = route.stream_decoder()
        self.frames = decoder() if decoder else None

    def _events(self, data: bytes) -> Iterator[tuple[str, dict[str, Any]]]:
        if self.frames is not None:
            self.frames.add_data(data)
            for frame in self.frames:
                if frame.headers.get(":message-type") != "event":
                    raise ValueError(
                        "Bedrock stream error: "
                        + frame.headers.get(":exception-type", "unknown")
                    )
                payload = json.loads(frame.payload)
                kind = frame.headers.get(":event-type", "")
                if self.route.api == "invoke":
                    payload = json.loads(base64.b64decode(payload["bytes"]))
                    if self.route.nova:
                        kind, payload = next(iter(payload.items()))
                yield kind, payload
            return

        self.pending.extend(data)
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            if not line.startswith(b"data:"):
                continue
            value = line[5:].strip()
            if value == b"[DONE]":
                self.finished = True
            elif value:
                yield "", json.loads(value)

    def _answer(self, text: str) -> str:
        if self.prefix is None:
            return text
        self.prefix += text
        start = self.prefix.lstrip()
        if "<reasoning>".startswith(start):
            return ""
        answer = self.prefix
        if start.startswith("<reasoning>"):
            _, closed, answer = start.partition("</reasoning>")
            if not closed:
                return ""
            answer = answer.lstrip()
        self.prefix = None
        return answer

    def _delta(self, kind: str, event: dict[str, Any]) -> dict[str, Any] | None:
        kind = event.get("type") or kind
        if event.get("error") or kind in {"response.failed", "error"}:
            raise ValueError("Bedrock returned an error event")
        for source in (event, event.get("message"), event.get("response")):
            if isinstance(source, dict):
                self.counts.update(source.get("usage") or {})
        if self.route.api == "chat":
            if not event.get("choices"):
                return None
            choice = event["choices"][0]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                delta["content"] = self._answer(delta["content"])
            if choice.get("finish_reason"):
                self.finished = True
                self.reason = choice["finish_reason"]
            return delta

        delta = event.get("delta") or {}
        if kind in {"response.output_text.delta", "response.refusal.delta"}:
            return {"content": delta}
        if kind in {"contentBlockDelta", "content_block_delta"} and "text" in delta:
            return {"content": delta["text"]}

        index = event.get(
            "index", event.get("contentBlockIndex", event.get("output_index", 0))
        )
        block = (
            event.get("content_block")
            or event.get("item")
            or event.get("start", {}).get("toolUse")
        )
        if block and (
            kind == "contentBlockStart"
            or (kind == "content_block_start" and block.get("type") == "tool_use")
            or (
                kind == "response.output_item.added"
                and block.get("type") == "function_call"
            )
        ):
            self.calls[index] = len(self.calls)
            call = _tool(
                block.get("call_id") or block.get("toolUseId") or block["id"],
                block["name"],
                "",
            )
            call["index"] = self.calls[index]
            return {"tool_calls": [call]}

        args = None
        if kind == "contentBlockDelta":
            args = delta.get("toolUse", {}).get("input")
        elif kind == "content_block_delta":
            args = delta.get("partial_json")
        elif kind == "response.function_call_arguments.delta":
            args = delta
        if args is not None:
            return {
                "tool_calls": [
                    {"index": self.calls[index], "function": {"arguments": args}}
                ]
            }

        if kind == "message_delta":
            self.reason = delta.get("stop_reason") or self.reason
        if kind in {"messageStop", "message_stop"}:
            self.reason = event.get("stopReason") or self.reason
            self.finished = True
        if kind in {"response.completed", "response.incomplete"}:
            self.reason = _response_stop(event["response"])
            self.finished = True
        return None

    def _chunk(self, delta: dict[str, Any], reason: str | None = None) -> bytes:
        chunk: dict[str, Any] = {
            "object": "chat.completion.chunk",
            "id": "bedrock",
            "created": 0,
            "model": self.route.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        if reason and self.counts:
            chunk["usage"] = _usage(self.counts)
        return b"data: " + json.dumps(chunk).encode() + b"\n\n"

    def feed(self, data: bytes) -> Iterator[bytes]:
        for kind, event in self._events(data):
            if item := self._delta(kind, event):
                yield self._chunk(item)

    def end(self) -> bytes:
        if not self.finished:
            raise ValueError("Bedrock stream ended before its final event")
        # A token limit can cut off a leading tag or its closing delimiter.
        pending = self._chunk({"content": self.prefix}) if self.prefix else b""
        return (
            pending
            + self._chunk({}, _finish(self.reason, bool(self.calls)))
            + b"data: [DONE]\n\n"
        )
