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


import pytest


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "Invalid 'max_tokens': integer above maximum value. "
            "Expected a value <= 16384, but got 24576 instead.",
            16384,
        ),
        (
            "max_tokens is too large: 24576. This model supports at most 16384 completion tokens",
            16384,
        ),
        (
            "max_tokens: 24576 > 8192, which is the maximum allowed number of output tokens",
            8192,
        ),
        ("max_tokens must be <= 8192", 8192),
    ],
)
def test_over_large_max_tokens_learns_model_ceiling(message: str, expected: int) -> None:
    recovery = classify_litellm_generation_param_error(RuntimeError(message))

    assert recovery is not None
    assert recovery.cap_params == {"max_tokens": expected}
    assert recovery.set_params == {}
    assert recovery.reason == "max_tokens_above_model_cap"


def test_unrelated_max_token_messages_are_not_recovered() -> None:
    # 上下文长度错误与「参数本身不被支持」都不是输出预算过大，不能误判。
    assert (
        classify_litellm_generation_param_error(
            RuntimeError("This model's maximum context length is 128000 tokens")
        )
        is None
    )
    unsupported = classify_litellm_generation_param_error(
        RuntimeError("max_tokens is unsupported for this model")
    )
    assert unsupported is not None
    assert unsupported.reason != "max_tokens_above_model_cap"


def test_over_large_max_tokens_retries_with_ceiling_and_caches_it() -> None:
    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError(
                "max_tokens is too large: 24576. This model supports at most 16384 completion tokens"
            )
        return "ok"

    result = call_litellm_with_param_recovery(
        _call,
        model="openai/gpt-4o-mini",
        call_kwargs={
            "model": "openai/gpt-4o-mini",
            "messages": [],
            "max_tokens": 24576,
        },
    )

    assert result == "ok"
    assert calls[0]["max_tokens"] == 24576
    assert calls[1]["max_tokens"] == 16384
    # 学到的上限按「裁剪」缓存：超上限的预算被压到上限，其余保持调用方的值。
    def apply(max_tokens=None):
        kwargs = {"model": "openai/gpt-4o-mini", "messages": []}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        return apply_litellm_generation_params(kwargs, "openai/gpt-4o-mini", None)

    assert apply(24576)["max_tokens"] == 16384
    assert apply(2048)["max_tokens"] == 2048
    assert "max_tokens" not in apply()


def test_learned_output_cap_clamps_every_wire_alias() -> None:
    # 同一个预算在三种协议下用不同字段名出现，学到的上限必须能作用在其中任一个上。
    from src.llm.generation_params import GenerationParamRecovery, apply_litellm_param_recovery

    recovery = GenerationParamRecovery(cap_params={"max_completion_tokens": 16384}, reason="cap")

    for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
        updated = apply_litellm_param_recovery({key: 24576}, recovery)
        assert updated[key] == 16384

    # 调用方没设置预算时不下发新值，而是把上限交给协议适配器在合并部署默认值后裁剪
    unbudgeted = apply_litellm_param_recovery({}, recovery)
    assert "max_tokens" not in unbudgeted
    assert unbudgeted["_dsa_cap_output_tokens"] == 16384


def test_learned_output_cap_keeps_forced_wire_name_after_merge() -> None:
    # 上限修复与参数名修复并存时，仍必须保留强制使用 max_tokens 的指令，
    # 否则原生适配器会把预算映射回端点已经拒绝过的字段名。
    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError(
                "max_completion_tokens is not supported, use 'max_tokens' instead"
            )
        if len(calls) == 3:
            raise RuntimeError(
                "max_tokens is too large: 24576. This model supports at most 16384 completion tokens"
            )
        return "ok"

    call_litellm_with_param_recovery(
        _call,
        model="openai/relay-gpt5",
        call_kwargs={"model": "openai/relay-gpt5", "messages": [], "max_completion_tokens": 64},
    )
    call_litellm_with_param_recovery(
        _call,
        model="openai/relay-gpt5",
        call_kwargs={"model": "openai/relay-gpt5", "messages": [], "max_tokens": 24576},
    )
    future = apply_litellm_generation_params(
        {"model": "openai/relay-gpt5", "messages": [], "max_tokens": 24576},
        "openai/relay-gpt5",
        None,
    )

    assert future.get("_dsa_force_max_tokens") is True
    assert future.get("max_tokens") == 16384


def test_learned_output_cap_keeps_earlier_param_name_recovery() -> None:
    clear_litellm_generation_param_recovery_cache()
    calls = []

    def _call(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 1:
            raise RuntimeError("Unsupported parameter: temperature is not supported")
        return "ok"

    call_litellm_with_param_recovery(
        _call,
        model="openai/relay-gpt5",
        call_kwargs={"model": "openai/relay-gpt5", "messages": [], "temperature": 0.7},
    )

    def _call_cap(kwargs):
        calls.append(dict(kwargs))
        if len(calls) == 3:
            raise RuntimeError(
                "max_tokens is too large: 24576. This model supports at most 16384 completion tokens"
            )
        return "ok"

    call_litellm_with_param_recovery(
        _call_cap,
        model="openai/relay-gpt5",
        call_kwargs={"model": "openai/relay-gpt5", "messages": [], "max_tokens": 24576},
    )
    future = apply_litellm_generation_params(
        {"model": "openai/relay-gpt5", "messages": [], "max_tokens": 24576},
        "openai/relay-gpt5",
        0.7,
    )

    # 上限修复不能覆盖更早学到的参数名修复
    assert "temperature" not in future
    assert future["max_tokens"] == 16384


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
