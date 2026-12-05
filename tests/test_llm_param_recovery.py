# -*- coding: utf-8 -*-
"""Tests for LiteLLM generation-parameter recovery."""

from src.llm.errors import (
    call_litellm_with_param_recovery,
    classify_litellm_generation_param_error,
)
from src.llm.generation_params import (
    apply_litellm_generation_params,
    clear_litellm_generation_param_recovery_cache,
)


def test_temperature_default_only_error_sets_temperature_to_one() -> None:
    recovery = classify_litellm_generation_param_error(
        RuntimeError(
            "Unsupported value: 'temperature' does not support 0.7 with this model. "
            "Only the default (1.0) value is supported."
        )
    )

    assert recovery is not None
    assert recovery.set_params == {"temperature": 1.0}
    assert recovery.omit_params == ()


def test_temperature_default_only_error_uses_named_default_value() -> None:
    recovery = classify_litellm_generation_param_error(
        RuntimeError(
            "Unsupported value: 'temperature' does not support 1.0 with this model. "
            "Only `0.6` is allowed."
        )
    )

    assert recovery is not None
    assert recovery.set_params == {"temperature": 0.6}
    assert recovery.omit_params == ()


def test_temperature_default_only_error_without_named_value_omits_temperature() -> None:
    recovery = classify_litellm_generation_param_error(
        RuntimeError(
            "Unsupported value: 'temperature' does not support 0.7 with this model. "
            "Only the default value is supported."
        )
    )

    assert recovery is not None
    assert recovery.set_params == {}
    assert recovery.omit_params == ("temperature",)


def test_unsupported_temperature_error_retries_once_and_caches_recovery() -> None:
    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("Unsupported parameter: temperature is not supported")
        return "ok"

    result = call_litellm_with_param_recovery(
        _call,
        model="openai/custom-temp-locked",
        call_kwargs={
            "model": "openai/custom-temp-locked",
            "messages": [],
            "temperature": 0.7,
        },
    )
    future_kwargs = apply_litellm_generation_params(
        {"model": "openai/custom-temp-locked", "messages": []},
        "openai/custom-temp-locked",
        0.7,
    )

    assert result == "ok"
    assert calls[0]["temperature"] == 0.7
    assert "temperature" not in calls[1]
    assert "temperature" not in future_kwargs


def test_recovery_cache_is_scoped_to_api_base() -> None:
    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("Unsupported parameter: temperature is not supported")
        return "ok"

    result = call_litellm_with_param_recovery(
        _call,
        model="openai/shared-model",
        call_kwargs={
            "model": "openai/shared-model",
            "messages": [],
            "api_base": "https://strict.example/v1",
            "temperature": 0.7,
        },
    )
    strict_kwargs = apply_litellm_generation_params(
        {"model": "openai/shared-model", "messages": [], "api_base": "https://strict.example/v1"},
        "openai/shared-model",
        0.7,
    )
    flexible_kwargs = apply_litellm_generation_params(
        {"model": "openai/shared-model", "messages": [], "api_base": "https://flex.example/v1"},
        "openai/shared-model",
        0.7,
    )

    assert result == "ok"
    assert "temperature" not in strict_kwargs
    assert flexible_kwargs["temperature"] == 0.7


def test_recovery_cache_skips_ambiguous_router_endpoints() -> None:
    clear_litellm_generation_param_recovery_cache()
    model_list = [
        {
            "model_name": "openai/shared-model",
            "litellm_params": {
                "model": "openai/shared-model",
                "api_base": "https://strict.example/v1",
            },
        },
        {
            "model_name": "openai/shared-model",
            "litellm_params": {
                "model": "openai/shared-model",
                "api_base": "https://flex.example/v1",
            },
        },
    ]
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("Unsupported parameter: temperature is not supported")
        return "ok"

    result = call_litellm_with_param_recovery(
        _call,
        model="openai/shared-model",
        call_kwargs={"model": "openai/shared-model", "messages": [], "temperature": 0.7},
        model_list=model_list,
    )
    future_kwargs = apply_litellm_generation_params(
        {"model": "openai/shared-model", "messages": []},
        "openai/shared-model",
        0.7,
        model_list=model_list,
    )

    assert result == "ok"
    assert future_kwargs["temperature"] == 0.7


def test_streaming_retry_does_not_cache_before_stream_is_consumed() -> None:
    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _broken_stream():
        raise RuntimeError("stream failed during iteration")
        yield  # pragma: no cover

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("Unsupported parameter: temperature is not supported")
        return _broken_stream()

    stream = call_litellm_with_param_recovery(
        _call,
        model="openai/stream-model",
        call_kwargs={
            "model": "openai/stream-model",
            "messages": [],
            "temperature": 0.7,
            "stream": True,
        },
        cache_recovery=False,
    )
    try:
        list(stream)
    except RuntimeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("stream should fail during iteration")

    future_kwargs = apply_litellm_generation_params(
        {"model": "openai/stream-model", "messages": []},
        "openai/stream-model",
        0.7,
    )

    assert "temperature" not in calls[1]
    assert future_kwargs["temperature"] == 0.7


def test_deprecated_temperature_error_retries_once_and_caches_recovery() -> None:
    from src.llm.native_types import NativeBadRequestError

    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise NativeBadRequestError(
                "`temperature` is deprecated for this model.",
                status_code=400,
                provider="anthropic",
            )
        return "ok"

    result = call_litellm_with_param_recovery(
        _call,
        model="anthropic/claude-custom-deprecated-temp",
        call_kwargs={
            "model": "anthropic/claude-custom-deprecated-temp",
            "messages": [],
            "temperature": 0.7,
        },
    )
    future_kwargs = apply_litellm_generation_params(
        {"model": "anthropic/claude-custom-deprecated-temp", "messages": []},
        "anthropic/claude-custom-deprecated-temp",
        0.7,
    )

    assert result == "ok"
    assert calls[0]["temperature"] == 0.7
    assert "temperature" not in calls[1]
    assert "temperature" not in future_kwargs


def test_deprecated_top_k_and_model_deprecated_classification() -> None:
    top_k_recovery = classify_litellm_generation_param_error(
        RuntimeError("`top_k` is deprecated for this model.")
    )
    assert top_k_recovery is not None
    assert top_k_recovery.omit_params == ("top_k",)
    assert top_k_recovery.reason == "top_k_unsupported"

    model_recovery = classify_litellm_generation_param_error(
        RuntimeError("The model claude-3-5-sonnet is deprecated.")
    )
    assert model_recovery is None


def test_deprecated_yaml_deployment_top_k_recovers_and_caches_end_to_end() -> None:
    import json

    import httpx

    from src.llm.transport import NativeUnifiedRouter

    clear_litellm_generation_param_recovery_cache()
    captured_payloads = []

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_payloads.append(body)
        if "top_k" in body:
            return httpx.Response(
                400,
                json={
                    "type": "error",
                    "error": {
                        "type": "invalid_request_error",
                        "message": "`top_k` is deprecated for this model.",
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_ok",
                "type": "message",
                "role": "assistant",
                "model": "claude-3-5-sonnet",
                "content": [{"type": "text", "text": "recovered"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 8, "output_tokens": 2},
            },
        )

    # This test relies on the current LiteLLM adapter forwarding the deployment
    # default for this fixture model so the mocked provider can reject it.
    model_list = [
        {
            "model_name": "anthropic-top-k",
            "litellm_params": {
                "model": "anthropic/claude-3-5-sonnet",
                "api_key": "sk-ant-test",
                "temperature": 0.4,
                "top_k": 40,
            },
        }
    ]
    router = NativeUnifiedRouter(
        model_list=model_list,
        http_transport=httpx.MockTransport(_handler),
        num_retries=0,
    )

    first_kwargs = apply_litellm_generation_params(
        {"model": "anthropic-top-k", "messages": [{"role": "user", "content": "hi"}]},
        "anthropic-top-k",
        1.0,
        model_list=model_list,
    )
    first_resp = call_litellm_with_param_recovery(
        lambda kw: router.completion(**kw),
        model="anthropic-top-k",
        call_kwargs=first_kwargs,
        model_list=model_list,
    )
    assert first_resp.choices[0].message.content == "recovered"
    assert len(captured_payloads) == 2
    assert captured_payloads[0]["top_k"] == 40
    assert "top_k" not in captured_payloads[1]

    second_kwargs = apply_litellm_generation_params(
        {"model": "anthropic-top-k", "messages": [{"role": "user", "content": "hi again"}]},
        "anthropic-top-k",
        1.0,
        model_list=model_list,
    )
    second_resp = call_litellm_with_param_recovery(
        lambda kw: router.completion(**kw),
        model="anthropic-top-k",
        call_kwargs=second_kwargs,
        model_list=model_list,
    )
    assert second_resp.choices[0].message.content == "recovered"
    assert len(captured_payloads) == 3
    assert "top_k" not in captured_payloads[2]
