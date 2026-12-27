"""Bedrock regional request formats, independent of the HTTP client.

The caller supplies Chat Completions history and receives the same shape
for every AWS API. Only the first, recognized API prefix is removed.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import quote

from src.llm.native_types import (
    NativeBadRequestError,
    NativeConfigError,
    NativeContentFilterError,
    NativeIncompleteStreamError,
    check_in_band_json_error,
    classify_http_error,
)
from src.llm.response_content import strip_leading_think_wrapper
from src.llm.sse import iter_sse_json_events

_APIS = {"invoke", "converse", "chat", "responses", "messages"}
_REGION = r"[a-z]{2}(?:-[a-z0-9]+)+-\d+"
MANTLE_BASE = re.compile(rf"https://bedrock-mantle\.({_REGION})\.api\.aws/(?:openai/)?v1")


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
        mantle = MANTLE_BASE.fullmatch(self.base)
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
        if runtime and self.api == "responses" and self.model.startswith("openai.gpt-oss-"):
            raise ValueError(
                "GPT-OSS does not support Runtime Responses. Use Runtime Chat Completions "
                "or select a Mantle GPT-OSS model for Responses."
            )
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
        budget = chat.get("max_completion_tokens") or chat.get("max_tokens")
        if self.api == "chat":
            body = {**chat, "model": self.model}
            if budget:
                body.pop("max_tokens", None)
                body["max_completion_tokens"] = budget
            return body
        if self.uses_anthropic_messages:
            from src.llm.anthropic_transport import build_anthropic_payload

            params = {k: v for k, v in chat.items() if k != "model"}
            body = build_anthropic_payload(wire_model=self.model, **params)
            if budget is not None and body["max_tokens"] > budget:
                raise NativeBadRequestError("Thinking budget exceeds the requested max_tokens", status_code=400)
            if self.api == "invoke":
                body.pop("stream")
                body.pop("model")
                body["anthropic_version"] = "bedrock-2023-05-31"
            return body

        body = _converse_messages(chat)
        if self.nova:
            body["schemaVersion"] = "messages-v1"
        stop = chat.get("stop")
        params = {
            "maxTokens": budget,
            "temperature": chat.get("temperature"),
            "topP": chat.get("top_p"),
            "stopSequences": [stop] if isinstance(stop, str) else stop,
        }
        limits = {k: v for k, v in params.items() if v is not None}
        if limits:
            body["inferenceConfig"] = limits
        fmt = chat.get("response_format") or {}
        if fmt and fmt.get("type") != "text":
            spec = fmt.get("json_schema") or {}
            if self.nova or fmt.get("type") != "json_schema" or not isinstance(spec.get("schema"), dict):
                raise NativeBadRequestError(
                    "Unsupported response_format. Use a JSON schema on a compatible Converse model.",
                    status_code=400, provider=self.service, error_code="unsupported_response_format",
                )
            schema = {"name": spec.get("name") or "result", "schema": json.dumps(spec["schema"])}
            if spec.get("description"):
                schema["description"] = spec["description"]
            body["outputConfig"] = {
                "textFormat": {"type": "json_schema", "structure": {"jsonSchema": schema}}
            }
        return body

    @property
    def uses_anthropic_messages(self) -> bool:
        return self.api == "messages" or (self.api == "invoke" and not self.nova)

    @property
    def wraps_reasoning(self) -> bool:
        return self.service == "bedrock" and self.api == "chat" and self.model.startswith("openai.gpt-oss-")

    def completion(self, response: dict[str, Any]) -> dict[str, Any]:
        if self.api == "chat":
            if self.wraps_reasoning:
                for choice in response.get("choices", []):
                    message = choice.get("message") or {}
                    text = message.get("content")
                    if isinstance(text, str) and text.lstrip().lower().startswith("<reasoning>"):
                        message["content"] = strip_leading_think_wrapper(text)
            return response
        if self.uses_anthropic_messages:
            from src.llm.anthropic_transport import parse_anthropic_response

            reason = _finish(response["stop_reason"], self.service)
            parsed = parse_anthropic_response(response, default_model=self.model, provider=self.service)
            choice = parsed.choices[0]
            choice.finish_reason = reason
            if choice.message and reason != "tool_calls":
                choice.message.tool_calls = None
            return {**parsed.model_dump(), "usage": _usage(response.get("usage") or {})}

        reason = _finish(response["stopReason"], self.service)
        parts = response["output"]["message"]["content"]
        texts: list[str] = []
        calls: list[dict[str, Any]] = []
        for part in parts:
            if "toolUse" in part and reason == "tool_calls":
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
                    "finish_reason": reason,
                }
            ],
        }


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text", "") for part in content or [])


def _parts(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts = []
    for part in content or []:
        if "text" in part:
            parts.append({"text": part["text"]})
            continue
        image = part.get("image_url", {})
        url = image if isinstance(image, str) else image.get("url", "")
        media_type, sep, data = url.partition(";base64,")
        if not sep or not media_type.startswith("data:image/"):
            raise ValueError("This Bedrock API requires an inline base64 image")
        parts.append({"image": {"format": media_type[11:], "source": {"bytes": data}}})
    return parts


def _converse_messages(chat: dict[str, Any]) -> dict[str, Any]:
    system = []
    messages: list[dict[str, Any]] = []
    for item in chat["messages"]:
        role = item["role"]
        if role in {"system", "developer"}:
            if text := _text(item.get("content")):
                system.append(text)
            continue
        parts = _parts(item.get("content"))
        if role == "tool":
            role = "user"
            parts = [{"toolResult": {"toolUseId": item["tool_call_id"], "content": parts}}]
        for call in item.get("tool_calls") or []:
            f = call["function"]
            args = f.get("arguments") or "{}"
            parts.append({"toolUse": {
                "toolUseId": call["id"], "name": f["name"],
                "input": json.loads(args) if isinstance(args, str) else args,
            }})
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(parts)
        elif parts:
            messages.append({"role": role, "content": parts})

    body: dict[str, Any] = {"messages": messages}
    if system:
        body["system"] = [{"text": "\n\n".join(system)}]
    tools = []
    choice = chat.get("tool_choice")
    for tool in chat.get("tools") or []:
        f = tool["function"]
        schema = f.get("parameters") or {"type": "object", "properties": {}}
        tools.append({"toolSpec": {
            "name": f["name"], "description": f.get("description") or f["name"],
            "inputSchema": {"json": schema},
        }})
    if tools and choice != "none":
        target: dict[str, Any] = {"tools": tools}
        body["toolConfig"] = target
        if choice == "required":
            target["toolChoice"] = {"any": {}}
        if isinstance(choice, dict) and (name := choice.get("function", {}).get("name")):
            target["toolChoice"] = {"tool": {"name": name}}
    return body


def _tool(call_id: str, name: str, arguments: str) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _usage(data: dict[str, Any]) -> dict[str, Any]:
    if "prompt_tokens" in data:
        return data
    read = data.get("cacheReadInputTokens", data.get("cache_read_input_tokens"))
    write = data.get("cacheWriteInputTokens", data.get("cache_creation_input_tokens"))
    incoming = data.get("inputTokens", data.get("input_tokens", 0)) or 0
    outgoing = data.get("outputTokens", data.get("output_tokens", 0)) or 0
    incoming += (read or 0) + (write or 0)
    usage: dict[str, Any] = {
        "prompt_tokens": incoming, "completion_tokens": outgoing, "total_tokens": incoming + outgoing,
    }
    if read is not None:
        usage["cache_read_tokens"] = read
        usage["prompt_tokens_details"] = {"cached_tokens": read}
    if write is not None:
        usage["cache_write_tokens"] = write
    return usage


def _finish(reason: str, provider: str) -> str:
    # Only an explicit tool stop authorizes delivery of calls to the Agent.
    if reason in {"tool_calls", "tool_use"}:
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
        raise NativeContentFilterError(
            f"Bedrock blocked generation: {reason}", provider=provider, error_code=reason,
        )
    if reason in {"malformed_model_output", "malformed_tool_use"}:
        raise NativeBadRequestError(
            f"Bedrock rejected model output: {reason}", provider=provider, error_code=reason,
        )
    return "stop"


class Stream:
    """Translate Bedrock SSE or binary frames into the host's Chat delta format."""

    def __init__(self, route: Route):
        self.route = route
        self.calls: dict[int, dict[str, Any]] = {}
        self.blocks: dict[int, dict[str, Any]] = {}
        self.counts: dict[str, Any] = {}
        self.reason = "stop"
        self.finished = False
        self.prefix = "" if route.wraps_reasoning else None
        self.decoder = route.stream_decoder()

    def _events(
        self, chunks: Iterable[bytes], secrets: Iterable[str], cancel_check: Callable[[], None] | None,
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        if self.decoder is None:
            yield from iter_sse_json_events(
                chunks, provider=self.route.service, secrets=secrets, cancel_check=cancel_check,
            )
            return
        frames = self.decoder()
        for chunk in chunks:
            if cancel_check:
                cancel_check()
            frames.add_data(chunk)
            for frame in frames:
                if frame.headers.get(":message-type") != "event":
                    code = frame.headers.get(":exception-type", "streamError")
                    status = {
                        "throttlingException": 429, "validationException": 400,
                        "serviceUnavailableException": 503, "modelTimeoutException": 408,
                    }.get(code, 500)
                    raise classify_http_error(
                        status, json.dumps({"error": {"code": code, "message": code}}),
                        provider=self.route.service, secrets=secrets,
                    )
                payload = json.loads(frame.payload)
                kind = frame.headers.get(":event-type", "")
                if self.route.api == "invoke":
                    payload = json.loads(base64.b64decode(payload["bytes"]))
                    if self.route.nova:
                        kind, payload = next(iter(payload.items()))
                yield kind, payload

    def _answer(self, text: str) -> str:
        if self.prefix is None:
            return text
        self.prefix += text
        while True:
            start = self.prefix.lstrip()
            lower = start.lower()
            if "<reasoning>".startswith(lower):
                return ""
            if not lower.startswith("<reasoning>"):
                self.prefix = None
                return start
            end = lower.find("</reasoning>")
            if end < 0:
                return ""
            self.prefix = start[end + len("</reasoning>"):]

    def _delta(self, kind: str, event: dict[str, Any]) -> dict[str, Any] | None:
        for source in (event, event.get("message")):
            if isinstance(source, dict):
                self.counts.update(source.get("usage") or {})
        if self.route.api == "chat":
            if not event.get("choices"):
                return None
            choice = event["choices"][0]
            delta = choice.get("delta") or {}
            if delta.get("content"):
                delta["content"] = self._answer(delta["content"])
            for fragment in delta.pop("tool_calls", None) or []:
                index = fragment.get("index", 0)
                call = self.calls.setdefault(index, _tool("", "", ""))
                if fragment.get("id"):
                    call["id"] = fragment["id"]
                for key in ("name", "arguments"):
                    call["function"][key] += (fragment.get("function") or {}).get(key) or ""
            if choice.get("finish_reason"):
                self.finished = True
                self.reason = choice["finish_reason"]
            return delta

        delta = event.get("delta") or {}
        index = event.get("index", event.get("contentBlockIndex", 0))
        if kind in {"contentBlockDelta", "content_block_delta"}:
            if "text" in delta:
                if index in self.blocks:
                    self.blocks[index]["text"] += delta["text"]
                return {"content": delta["text"]}
            if kind == "content_block_delta":
                for field in ("thinking", "signature"):
                    if field in delta:
                        block = self.blocks[index]
                        block[field] = block.get(field, "") + delta[field]
            args = delta.get("partial_json", delta.get("toolUse", {}).get("input"))
            if args is not None:
                self.calls[index]["function"]["arguments"] += args
        if kind in {"contentBlockStart", "content_block_start"}:
            block = event.get("content_block") or event.get("start", {}).get("toolUse")
            if kind == "content_block_start" and block:
                self.blocks[index] = dict(block)
            if block and (kind == "contentBlockStart" or block.get("type") == "tool_use"):
                args = json.dumps(block["input"]) if block.get("input") else ""
                self.calls[index] = _tool(block.get("toolUseId") or block["id"], block["name"], args)
        if kind == "message_delta":
            self.reason = delta.get("stop_reason") or self.reason
        if kind in {"messageStop", "message_stop"}:
            self.reason = event.get("stopReason") or self.reason
            self.finished = True
        return None

    def _chunk(self, delta: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
        chunk = {
            "id": "bedrock", "model": self.route.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": reason}],
        }
        if reason and self.counts:
            chunk["usage"] = _usage(self.counts)
        return chunk

    def decode(
        self, chunks: Iterable[bytes], *, secrets: Iterable[str] = (),
        cancel_check: Callable[[], None] | None = None,
    ) -> Iterator[dict[str, Any]]:
        try:
            for kind, event in self._events(chunks, secrets, cancel_check):
                kind = event.get("type") or kind
                if kind == "error" or event.get("error"):
                    error = event.get("error") or event
                    check_in_band_json_error({"error": error}, provider=self.route.service, secrets=secrets)
                if delta := self._delta(kind, event):
                    yield self._chunk(delta)
            if not self.finished:
                raise NativeIncompleteStreamError(
                    "Bedrock stream ended before its final event", provider=self.route.service,
                )
            if self.prefix:
                yield self._chunk({"content": self.prefix})
            reason = _finish(self.reason, self.route.service)
            # Never expose an executable partial tool call, even if [DONE] follows it.
            if self.calls and reason == "tool_calls":
                calls = []
                for index in sorted(self.calls):
                    call = self.calls[index]
                    fn = call["function"]
                    fn["arguments"] = fn["arguments"] or "{}"
                    arguments = json.loads(fn["arguments"])
                    if not call["id"] or not fn["name"] or not isinstance(arguments, dict):
                        raise ValueError("Invalid Bedrock tool call")
                    if index in self.blocks:
                        self.blocks[index]["input"] = arguments
                    calls.append({**call, "index": len(calls)})
                delta = {"tool_calls": calls}
                if self.blocks:
                    delta["provider_blocks"] = [self.blocks[i] for i in sorted(self.blocks)]
                yield self._chunk(delta)
            yield self._chunk({}, reason)
        except (KeyError, ValueError, TypeError) as exc:
            raise NativeIncompleteStreamError(
                "Malformed Bedrock stream or tool arguments", provider=self.route.service,
            ) from exc
