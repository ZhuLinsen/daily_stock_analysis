"""Shared synchronous Responses transport for ChatGPT plan usage."""
from contextlib import ExitStack, closing
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection, IncompleteRead
import json
import ssl
import time
from typing import Optional
from urllib.parse import urlsplit

import certifi

from src.config import get_config
from src.core.stock_execution_context import raise_if_stock_cancelled
from src.llm.model_source import CHATGPT_SIWC
from src.llm.native_engine import _MAX_ERROR_BODY_BYTES, _compute_call_deadline, _is_sse_content_type, _read_bytes_bounded
from src.llm.native_types import NativeAPIError, NativeIncompleteStreamError, sanitize_error_message
from src.llm.provider_cache import filter_prompt_cache_telemetry
from src.llm.sse import iter_sse_json_events
from src.llm.usage import normalize_litellm_usage, should_persist_usage_telemetry
from src.storage import persist_llm_usage
from src.services.chatgpt_oauth_service import ChatGPTError, RESOURCE, USAGE_LIMIT_PAUSED


_REQUEST_WRITE_TIMEOUT = 1.0
_READ_SIZE = 8192


@dataclass
class ChatGPTResponse:
    items: list
    model: str
    usage: dict
    response_id: Optional[str] = None

    def final_text(self):
        messages = [
            item for item in self.items if item.get("type") == "message" and item.get("role") == "assistant"
        ]
        final = [item for item in messages if item.get("phase") == "final_answer"]
        if not final and any(item.get("phase") is not None for item in messages):
            raise self.output_error("ChatGPT did not return a final answer")
        content = [part for item in (final or messages) for part in item.get("content", [])]
        if any(part.get("type") == "refusal" for part in content):
            raise self.output_error("ChatGPT refused the request")
        text = "\n".join(part["text"] for part in content if part.get("type") == "output_text")
        if not text.strip():
            raise self.output_error("ChatGPT returned no final text")
        return text

    def output_error(self, message):
        error = ChatGPTError("chatgpt_invalid_output", message, request_id=self.response_id)
        error.usage = self.usage
        return error


def consume_responses(stream, progress=None, request_id=None, on_completed=None, *, secrets=()):
    def protocol_error(message):
        return ChatGPTError("chatgpt_protocol_error", message, request_id=request_id)

    def check_item(item):
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise protocol_error("Invalid Responses output item")
        if item["type"] == "message" and (
            not isinstance(item.get("content"), list)
            or any(
                not isinstance(part, dict) or not isinstance(part.get("type"), str)
                or (part["type"] == "output_text" and not isinstance(part.get("text"), str))
                for part in item["content"]
            )
        ):
            raise protocol_error("Invalid Responses message content")

    done_items = {}
    completed = None
    characters = 0
    for event in stream:
        kind = event.get("type")
        if not isinstance(kind, str):
            raise protocol_error("Invalid Responses event type")
        if kind == "response.output_item.done":
            index = event.get("output_index")
            if type(index) is not int or index < 0 or index in done_items:
                raise protocol_error("Invalid output item index")
            item = event.get("item")
            check_item(item)
            done_items[index] = item
        elif kind == "response.completed":
            if completed is not None:
                raise protocol_error("Repeated completion event")
            completed = event.get("response")
            if not isinstance(completed, dict) or completed.get("status") != "completed":
                raise protocol_error("Invalid Responses completion")
            model = completed.get("model")
            response_id = completed.get("id")
            raw_usage = completed.get("usage")
            if not isinstance(model, str) or not model or not isinstance(response_id, str) or not response_id:
                raise protocol_error("Missing model or response identifier")
            if raw_usage is not None and not isinstance(raw_usage, dict):
                raise protocol_error("Invalid Responses usage")
            usage = normalize_litellm_usage(raw_usage, model=model, provider=CHATGPT_SIWC)
            usage["provider"] = CHATGPT_SIWC
            usage = filter_prompt_cache_telemetry(usage, get_config())
            if on_completed is not None:
                on_completed(usage, model)
        elif kind in {"response.failed", "response.incomplete", "error"}:
            response = event.get("response") if kind != "error" else {}
            if not isinstance(response, dict):
                raise protocol_error("Invalid failed Responses event")
            error = response.get("error")
            detail = error or response.get("incomplete_details") or event
            if not isinstance(detail, dict):
                raise protocol_error("Invalid Responses error detail")
            raise ChatGPTError.upstream(
                "chatgpt_inference_failed", "ChatGPT did not complete the response",
                detail, secrets=secrets,
                request_id=request_id or _safe_response_id(response.get("id"), secrets),
                classify_usage_limit=kind == "error" or (kind == "response.failed" and error is not None),
            )
        elif kind == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise protocol_error("Invalid Responses text delta")
            if progress:
                characters += len(delta)
                progress(characters)

    if completed is None:
        raise ChatGPTError("chatgpt_stream_incomplete", "ChatGPT stream ended without completion", request_id=request_id)

    items = completed.get("output")
    if not isinstance(items, list):
        raise protocol_error("Invalid terminal Responses output")
    for item in items:
        check_item(item)
    if not items:
        # Observed responses can put the complete output only in the done events.
        items = [done_items[index] for index in sorted(done_items)]
    return ChatGPTResponse(items, model, usage, _safe_response_id(response_id, secrets))



def _safe_response_id(identifier, secrets):
    return sanitize_error_message(identifier, secrets) if isinstance(identifier, str) else None


def request_responses(service, source, *, call_type, items, instructions, timeout, stock_code=None, tools=None, progress=None):
    completed_usage = None

    def record_usage(usage, model):
        nonlocal completed_usage
        completed_usage = usage
        if should_persist_usage_telemetry(usage):
            persist_llm_usage(usage, model, call_type=call_type, stock_code=stock_code)

    try:
        return _stream(service, source, items, instructions, timeout, tools, progress, record_usage)
    except ChatGPTError as exc:
        exc.usage = completed_usage
        raise


def _stream(service, source, items, instructions, timeout, tools, progress, record_usage):
    payload = {
        "model": source.model, "input": items, "instructions": instructions, "store": False, "stream": True,
    }
    if tools:
        payload.update(tools=tools, tool_choice="auto")

    deadline = _compute_call_deadline(raw_timeout=timeout, default_timeout=120.0, clock=time.monotonic)
    request_id = None

    def remaining():
        raise_if_stock_cancelled()
        if deadline is None:
            return timeout
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise ChatGPTError("chatgpt_timeout", "ChatGPT request timed out", request_id=request_id)
        return seconds

    remaining()
    bearer, epoch, pause_usage = service.prepare_request(source)
    secrets = (bearer,)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    url = urlsplit(f"{RESOURCE}/responses")

    try:
        with ExitStack() as resources:
            connection = resources.enter_context(closing(HTTPSConnection(
                url.hostname, url.port, timeout=remaining(),
                context=ssl.create_default_context(cafile=certifi.where()),
            )))
            connection.connect()
            socket = connection.sock

            with service.lock:
                service.ensure_dispatch_allowed(source, bearer, epoch)
                seconds = remaining()
                socket.settimeout(min(seconds, _REQUEST_WRITE_TIMEOUT) if seconds is not None else _REQUEST_WRITE_TIMEOUT)
                connection.putrequest("POST", url.path)
                connection.putheader("Authorization", f"Bearer {bearer}")
                connection.putheader("Accept", "text/event-stream")
                connection.putheader("Content-Type", "application/json")
                connection.putheader("Content-Length", str(len(body)))
                connection.endheaders(body)

            socket.settimeout(remaining())
            response = resources.enter_context(connection.getresponse())
            request_id = _safe_response_id(response.getheader("x-request-id"), secrets)

            def chunks():
                while not response.isclosed():
                    socket.settimeout(remaining())
                    data = response.read1(_READ_SIZE)
                    if not data:
                        if response.length:
                            raise IncompleteRead(data)
                        break
                    yield data

            if not 200 <= response.status < 300:
                error_body = _read_bytes_bounded(
                    chunks(), status_code=response.status, deadline=deadline, clock=time.monotonic,
                    cancel_check=remaining, max_bytes=_MAX_ERROR_BODY_BYTES, provider=CHATGPT_SIWC, secrets=secrets,
                )
                try:
                    detail = json.loads(error_body)
                except (ValueError, RecursionError):
                    detail = None
                error = ChatGPTError.upstream(
                    "chatgpt_http_error", "OpenAI rejected the request", detail, secrets=secrets,
                    status=response.status, request_id=request_id, classify_usage_limit=response.status == 429,
                )
                if error.code == USAGE_LIMIT_PAUSED:
                    pause_usage()
                raise error
            # ChatGPT plan responses can stream valid SSE without a Content-Type header.
            content_type = response.getheader("content-type")
            if content_type is not None and not _is_sse_content_type(content_type):
                raise ChatGPTError(
                    "chatgpt_protocol_error", "ChatGPT returned a non-streaming response", request_id=request_id,
                )
            events = iter_sse_json_events(
                chunks(), provider=CHATGPT_SIWC, secrets=secrets, cancel_check=remaining,
            )
            try:
                result = consume_responses(
                    (event for _, event in events), progress, request_id, record_usage, secrets=secrets,
                )
            except ChatGPTError as exc:
                if exc.code == USAGE_LIMIT_PAUSED:
                    pause_usage()
                raise
            remaining()
    except TimeoutError:
        raise ChatGPTError("chatgpt_timeout", "ChatGPT request timed out", request_id=request_id) from None
    except (IncompleteRead, NativeIncompleteStreamError):
        raise ChatGPTError("chatgpt_stream_incomplete", "ChatGPT stream ended without completion", request_id=request_id) from None
    except NativeAPIError:
        raise ChatGPTError("chatgpt_protocol_error", "ChatGPT returned an invalid event stream", request_id=request_id) from None
    except (OSError, HTTPException):
        raise ChatGPTError("chatgpt_stream_error", "Could not read the ChatGPT response", request_id=request_id) from None
    service.ensure_active(source)
    return result
