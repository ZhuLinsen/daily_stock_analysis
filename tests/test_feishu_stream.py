from unittest import mock

import bot.platforms.feishu_stream as feishu_stream
from bot.platforms.feishu_stream import (
    FEISHU_DOMAIN,
    LARK_DOMAIN,
    FeishuReplyClient,
    FeishuStreamClient,
)
from src.formatters import format_feishu_markdown


class DummyFeishuReplyClient(FeishuReplyClient):
    def __init__(self, max_bytes: int = 1000):
        # Bypass parent init to avoid SDK dependency
        self._max_bytes = max_bytes
        self.calls = []

    def _send_interactive_card(
        self,
        content: str,
        message_id: str | None = None,
        chat_id: str | None = None,
        receive_id_type: str = "chat_id",
        at_user: bool = False,
        user_id: str | None = None,
    ) -> bool:
        self.calls.append(
            {
                "content": content,
                "message_id": message_id,
                "chat_id": chat_id,
                "receive_id_type": receive_id_type,
                "at_user": at_user,
                "user_id": user_id,
            }
        )
        return True


def test_reply_client_uses_lark_domain_from_config():
    builder = mock.MagicMock()
    builder.app_id.return_value = builder
    builder.app_secret.return_value = builder
    builder.domain.return_value = builder
    builder.log_level.return_value = builder

    config = mock.Mock(feishu_domain="lark", feishu_max_bytes=20000)
    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch.object(feishu_stream, "get_config", return_value=config), \
            mock.patch.object(feishu_stream, "lark", create=True) as lark:
        lark.Client.builder.return_value = builder
        FeishuReplyClient("cli_test", "secret")

    builder.domain.assert_called_once_with(LARK_DOMAIN)


def test_stream_and_reply_clients_share_lark_domain():
    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="lark",
    )
    reply_client = mock.Mock()
    ws_client = mock.Mock()

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(
                feishu_stream,
                "FeishuReplyClient",
                return_value=reply_client,
            ) as reply_client_class, \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True) as lark:
        ws.Client.return_value = ws_client
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start()

    ws.Client.assert_called_once_with(
        app_id="cli_test",
        app_secret="secret",
        event_handler=mock.ANY,
        domain=LARK_DOMAIN,
        log_level=lark.LogLevel.WARNING,
        auto_reconnect=True,
    )
    reply_client_class.assert_not_called()
    ws_client.start.assert_called_once_with()

    with mock.patch.object(feishu_stream, "FeishuReplyClient") as reply_client_class:
        client._create_message_handler = mock.Mock(return_value=mock.Mock())
        with mock.patch.object(feishu_stream, "FeishuStreamHandler"), \
                mock.patch.object(feishu_stream, "lark", create=True):
            client._create_event_handler()

    reply_client_class.assert_called_once_with(
        "cli_test",
        "secret",
        domain=LARK_DOMAIN,
    )


def test_invalid_stream_domain_falls_back_to_feishu(caplog):
    assert feishu_stream._resolve_feishu_domain("invalid") == FEISHU_DOMAIN
    assert "falling back to feishu" in caplog.text


def test_reply_text_chunked_keeps_reply_and_at_user(monkeypatch):
    sleep_calls = []
    monkeypatch.setattr(
        "bot.platforms.feishu_stream.time.sleep",
        lambda seconds: sleep_calls.append(seconds),
    )
    client = DummyFeishuReplyClient(max_bytes=1000)

    message_id = "msg_123"
    user_id = "user_456"
    text = "A" * 3000  # longer than max_bytes so it will be chunked

    result = client.reply_text(message_id=message_id, text=text, at_user=True, user_id=user_id)

    assert result is True
    # Should produce multiple chunks
    assert len(client.calls) >= 2
    assert sleep_calls == [1] * (len(client.calls) - 1)

    for call in client.calls:
        assert call["message_id"] == message_id
        assert call["chat_id"] is None
        assert call["at_user"] is True
        assert call["user_id"] == user_id


def test_reply_text_uses_legacy_feishu_markdown_formatter():
    client = DummyFeishuReplyClient(max_bytes=1000)
    text = "# 日报\n\n## 📊 分析结果摘要\n\n| 股票 | 信号 |\n| --- | --- |\n| 600519 | 强势 |"

    result = client.reply_text(message_id="msg_123", text=text)

    assert result is True
    assert client.calls[0]["content"] == format_feishu_markdown(text)


def test_send_to_chat_chunked_uses_chat_id(monkeypatch):
    sleep_calls = []
    monkeypatch.setattr(
        "bot.platforms.feishu_stream.time.sleep",
        lambda seconds: sleep_calls.append(seconds),
    )
    client = DummyFeishuReplyClient(max_bytes=1000)

    chat_id = "chat_123"
    text = "B" * 3000  # longer than max_bytes so it will be chunked

    result = client.send_to_chat(chat_id=chat_id, text=text, receive_id_type="chat_id")

    assert result is True
    assert len(client.calls) >= 2
    assert sleep_calls == [1] * (len(client.calls) - 1)

    for call in client.calls:
        assert call["message_id"] is None
        assert call["chat_id"] == chat_id
        assert call["receive_id_type"] == "chat_id"
        assert call["at_user"] is False
        assert call["user_id"] is None


def test_send_to_chat_uses_legacy_feishu_markdown_formatter():
    client = DummyFeishuReplyClient(max_bytes=1000)
    text = "# 日报\n\n[详情](https://example.com/report)"

    result = client.send_to_chat(chat_id="chat_123", text=text)

    assert result is True
    assert client.calls[0]["content"] == format_feishu_markdown(text)


def test_stream_background_fails_fast_on_sdk_import_error_and_syncs_package_flag(monkeypatch):
    """OR-COR-0da35f7a: permanent SDK ImportError must fail fast and sync bot.platforms.FEISHU_SDK_AVAILABLE."""
    import builtins
    import bot.platforms as bot_platforms

    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "_stream_client", None)
    monkeypatch.setattr(feishu_stream, "lark", None)
    monkeypatch.setattr(feishu_stream, "ws", None)
    monkeypatch.setattr(feishu_stream, "_LARK_STREAM_CACHE", {})

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "lark_oapi" or name.startswith("lark_oapi."):
            raise ModuleNotFoundError("No module named 'websockets'", name="websockets")
        return real_import(name, globals, locals, fromlist, level)

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    monkeypatch.setattr(builtins, "__import__", fake_import)
    with mock.patch("src.config.get_config", return_value=config):
        started = bot_platforms.start_feishu_stream_background()

    assert started is False
    assert feishu_stream.FEISHU_SDK_AVAILABLE is False
    assert bot_platforms.FEISHU_SDK_AVAILABLE is False
    assert feishu_stream._stream_client is None


def test_stream_background_fails_fast_when_websockets_missing_in_clean_subprocess():
    """OR-COR-0da35f7a: real lark_oapi installed without websockets must fail fast without retrying."""
    import importlib.util
    import subprocess
    import sys
    from pathlib import Path

    if importlib.util.find_spec("lark_oapi") is None:
        return

    repo_root = Path(__file__).resolve().parents[1]
    script = "\n".join([
        "import sys, threading",
        "from unittest import mock",
        "sys.modules['websockets'] = None",
        "import bot.platforms as bp",
        "import bot.platforms.feishu_stream as fs",
        "assert 'lark_oapi' not in sys.modules, 'lark_oapi imported eagerly'",
        "assert bp.FEISHU_SDK_AVAILABLE is True",
        "cfg = mock.Mock(feishu_app_id='cli_test', feishu_app_secret='secret', feishu_domain='feishu', feishu_stream_enabled=True)",
        "with mock.patch('src.config.get_config', return_value=cfg):",
        "    started = bp.start_feishu_stream_background()",
        "assert started is False, f'expected False, got {started}'",
        "assert fs.FEISHU_SDK_AVAILABLE is False",
        "assert bp.FEISHU_SDK_AVAILABLE is False",
        "from bot.platforms import FEISHU_SDK_AVAILABLE as imported_flag",
        "assert imported_flag is False",
        "assert fs._stream_client is None",
        "assert not any(t.name == 'FeishuStreamClient' and t.is_alive() for t in threading.enumerate())",
        "print('FAIL_FAST_OK')",
    ])
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "FAIL_FAST_OK" in proc.stdout


def test_run_in_background_does_not_retry_permanent_import_error():
    """Permanent ImportError inside start() must stop immediately instead of spinning in 5s retries."""
    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    calls = 0

    def failing_start():
        nonlocal calls
        calls += 1
        raise ImportError("No module named 'websockets'")

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True), \
            mock.patch.object(feishu_stream, "lark", create=True):
        client = FeishuStreamClient()
        with mock.patch.object(client, "start", side_effect=failing_start):
            client.start_background()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert calls == 1
    assert client.is_running is False


def test_stop_during_background_startup_is_not_overwritten():
    """OR-COR-bdc36c5c: stop() during slow background SDK/reply init must stay stopped and never connect."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_init = threading.Event()
    allow_resume = threading.Event()
    ws_client = mock.Mock()

    def slow_reply_client(*args, **kwargs):
        entered_init.set()
        assert allow_resume.wait(timeout=5)
        return mock.Mock()

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "FeishuReplyClient", side_effect=slow_reply_client), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.return_value = ws_client
        client = FeishuStreamClient()
        client.start_background()
        assert entered_init.wait(timeout=2)

        client.stop()
        assert client.is_running is False

        allow_resume.set()
        assert client._background_thread is not None
        client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    assert client._message_handler is None
    ws.Client.assert_not_called()
    ws_client.start.assert_not_called()


def test_stop_during_ws_client_construction_does_not_start_ws_or_reopen_running():
    """OR-COR-bdc36c5c: stop() during ws.Client construction must not call ws_client.start() or flip is_running."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_ws_ctor = threading.Event()
    allow_resume = threading.Event()
    ws_client = mock.Mock()

    def slow_ws_ctor(*args, **kwargs):
        entered_ws_ctor.set()
        assert allow_resume.wait(timeout=5)
        return ws_client

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.side_effect = slow_ws_ctor
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            assert entered_ws_ctor.wait(timeout=2)

            client.stop()
            assert client.is_running is False

            allow_resume.set()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    ws_client.start.assert_not_called()


def test_stop_at_pre_start_log_prevents_ws_client_start():
    """OR-COR-bdc36c5c: stop() during pre-start logging must prevent ws_client.start()."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_log = threading.Event()
    allow_resume = threading.Event()
    ws_client = mock.Mock()
    real_info = feishu_stream.logger.info

    def pausing_info(msg, *args, **kwargs):
        if "Client started, waiting for messages" in str(msg):
            entered_log.set()
            assert allow_resume.wait(timeout=5)
        return real_info(msg, *args, **kwargs)

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True), \
            mock.patch.object(feishu_stream.logger, "info", side_effect=pausing_info):
        ws.Client.return_value = ws_client
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            assert entered_log.wait(timeout=2)

            client.stop()
            assert client.is_running is False

            allow_resume.set()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    ws_client.start.assert_not_called()


def test_real_ws_client_start_guard_aborts_if_stopped_after_registration():
    """OR-COR-bdc36c5c: even if stop() races after ws_client registration, guarded _get_conn_url aborts before dialing."""
    import threading

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    entered_start = threading.Event()
    allow_connect = threading.Event()
    conn_url_called = False

    class FakeSDKWSClient:
        def __init__(self, **kwargs):
            self._auto_reconnect = kwargs.get("auto_reconnect", True)

        def _get_conn_url(self) -> str:
            nonlocal conn_url_called
            conn_url_called = True
            return "wss://example.invalid/ws"

        def start(self) -> None:
            entered_start.set()
            assert allow_connect.wait(timeout=5)
            # Mirrors lark_oapi.ws.Client.start(): calls _get_conn_url inside _connect()
            try:
                self._get_conn_url()
            except Exception:
                if self._auto_reconnect:
                    raise AssertionError("auto_reconnect should be disabled on stop abort")
                raise

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.side_effect = lambda **kwargs: FakeSDKWSClient(**kwargs)
        client = FeishuStreamClient()
        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            assert entered_start.wait(timeout=2)

            client.stop()
            assert client.is_running is False

            allow_connect.set()
            assert client._background_thread is not None
            client._background_thread.join(timeout=2)

    assert not client._background_thread.is_alive()
    assert client.is_running is False
    assert client._ws_client is None
    assert conn_url_called is False


def test_restart_refused_while_previous_background_thread_alive(monkeypatch):
    """OR-COR-b8c53e76: stop() + start_background() while old receive thread is alive must not spawn a second thread."""
    import threading
    import bot.platforms as bot_platforms

    config = mock.Mock(
        feishu_app_id="cli_test",
        feishu_app_secret="secret",
        feishu_domain="feishu",
    )
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    release_second = threading.Event()

    ws1 = mock.Mock(name="ws1")
    ws1._auto_reconnect = True

    def ws1_start():
        first_started.set()
        assert release_first.wait(timeout=5)

    ws1.start.side_effect = ws1_start

    ws2 = mock.Mock(name="ws2")
    ws2._auto_reconnect = True

    def ws2_start():
        second_started.set()
        assert release_second.wait(timeout=5)

    ws2.start.side_effect = ws2_start

    with mock.patch.object(feishu_stream, "FEISHU_SDK_AVAILABLE", True), \
            mock.patch("src.config.get_config", return_value=config), \
            mock.patch.object(feishu_stream, "ws", create=True) as ws, \
            mock.patch.object(feishu_stream, "lark", create=True):
        ws.Client.side_effect = [ws1, ws2]
        client = FeishuStreamClient()
        monkeypatch.setattr(feishu_stream, "_stream_client", client)

        with mock.patch.object(client, "_create_event_handler", return_value=mock.Mock()):
            client.start_background()
            thread1 = client._background_thread
            assert first_started.wait(timeout=2)
            assert thread1 is not None and thread1.is_alive()

            # Stop while SDK receive loop thread is still blocked/alive
            client.stop()
            assert client.is_running is False
            assert ws1._auto_reconnect is False
            assert thread1.is_alive()

            # Restart attempt while old thread is alive must be refused (no colliding 2nd thread)
            assert bot_platforms.start_feishu_stream_background() is False
            assert client._background_thread is thread1
            assert client.is_running is False
            assert ws.Client.call_count == 1

            # Once old thread exits, restart succeeds cleanly
            release_first.set()
            thread1.join(timeout=2)
            assert not thread1.is_alive()

            assert bot_platforms.start_feishu_stream_background() is True
            thread2 = client._background_thread
            assert thread2 is not None and thread2 is not thread1
            assert second_started.wait(timeout=2)
            assert client.is_running is True
            assert ws.Client.call_count == 2

            client.stop()
            release_second.set()
            thread2.join(timeout=2)

    assert client.is_running is False


def test_send_raw_card_to_chat_resolves_lazy_sdk_symbols(monkeypatch):
    """Ensure #2782 Card 2.0 _send_raw_card_to_chat resolves CreateMessageRequest lazily when globals are None."""
    fake_req = mock.Mock(name="built_request")
    fake_req_builder = mock.MagicMock()
    fake_req_builder.receive_id_type.return_value = fake_req_builder
    fake_req_builder.request_body.return_value = fake_req_builder
    fake_req_builder.build.return_value = fake_req
    fake_req_cls = mock.MagicMock()
    fake_req_cls.builder.return_value = fake_req_builder

    fake_body = mock.Mock(name="built_body")
    fake_body_builder = mock.MagicMock()
    fake_body_builder.receive_id.return_value = fake_body_builder
    fake_body_builder.content.return_value = fake_body_builder
    fake_body_builder.msg_type.return_value = fake_body_builder
    fake_body_builder.build.return_value = fake_body
    fake_body_cls = mock.MagicMock()
    fake_body_cls.builder.return_value = fake_body_builder

    fake_resp = mock.Mock()
    fake_resp.success.return_value = True

    reply_client = FeishuReplyClient.__new__(FeishuReplyClient)
    reply_client._client = mock.MagicMock()
    reply_client._client.im.v1.message.create.return_value = fake_resp

    # Module globals remain None while private cache holds lazy-loaded SDK symbols
    monkeypatch.setattr(feishu_stream, "FEISHU_SDK_AVAILABLE", True)
    monkeypatch.setattr(feishu_stream, "CreateMessageRequest", None)
    monkeypatch.setattr(feishu_stream, "CreateMessageRequestBody", None)
    monkeypatch.setattr(
        feishu_stream,
        "_LARK_STREAM_CACHE",
        {
            "CreateMessageRequest": fake_req_cls,
            "CreateMessageRequestBody": fake_body_cls,
        },
    )

    status = reply_client._send_raw_card_to_chat(
        '{"schema":"2.0"}',
        chat_id="oc_chat_1",
        receive_id_type="chat_id",
    )

    assert status == "ok"
    reply_client._client.im.v1.message.create.assert_called_once_with(fake_req)
    fake_body_builder.receive_id.assert_called_once_with("oc_chat_1")
    fake_body_builder.content.assert_called_once_with('{"schema":"2.0"}')
    fake_body_builder.msg_type.assert_called_once_with("interactive")
