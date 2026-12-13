"""翻译上游失败时的领域结果契约。"""

import asyncio

import httpx
import pytest

from app.core.config import settings
from app.services.translation.openai import TranslationService
import app.services.translation.openai as translation_module


class _Response:
    status_code = 503
    text = "upstream unavailable"

    @staticmethod
    def json():
        return {"error": {"code": "model_not_found"}}


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def post(self, *args, **kwargs):
        return _Response()


class _ModelResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = "upstream response"

    def json(self):
        return self._payload


class _ModelClient:
    def __init__(self, responses):
        self.responses = responses
        self.models = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def post(self, *args, **kwargs):
        model = kwargs["json"]["model"]
        self.models.append(model)
        return self.responses[model]


async def test_translation_failure_is_structured_and_has_no_text(monkeypatch):
    """失败不能返回原文，必须能被路由识别为失败结果。"""
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: _Client())
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)

    service = TranslationService()
    result = await service.translate_to_chinese("An English description")

    assert result.__class__.__name__ == "TranslationResult"
    assert getattr(result, "status", None) == "failed"
    assert getattr(result, "text", "sentinel") is None


@pytest.mark.parametrize(
    "rejected_fields",
    [
        {"finish_reason": "length"},
        {"finish_reason": "content_filter"},
        {"finish_reason": None},
        {},
    ],
    ids=["length", "content-filter", "null", "missing"],
)
def test_translation_requires_stop_finish_reason(monkeypatch, rejected_fields):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_MODEL", "model-a")
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", "")
    content = "中文译文"
    choice = {"message": {"content": content}}
    client = _ModelClient(
        {
            "model-a": httpx.Response(
                200, json={"choices": [{**choice, "finish_reason": "stop"}]}
            )
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    service = TranslationService()

    complete = asyncio.run(service.translate_to_chinese("An English description"))
    assert complete.status == "ok"
    assert complete.text == content

    client.responses["model-a"] = httpx.Response(
        200, json={"choices": [{**choice, **rejected_fields}]}
    )
    errors = []
    sink = translation_module.logger.add(errors.append, level="ERROR")
    try:
        incomplete = asyncio.run(service.translate_to_chinese("An English description"))
    finally:
        translation_module.logger.remove(sink)

    assert incomplete.status == "failed"
    assert incomplete.text is None
    assert any("TRANSLATION-TRUNCATED" in error for error in errors)


async def test_dead_primary_model_is_skipped_on_next_request(monkeypatch):
    """model_not_found 只冷却死模型，备用模型成功后复用名单结果。"""
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_MODEL", "model-a")
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", "model-b")
    client = _ModelClient(
        {
            "model-a": _ModelResponse(
                503, {"error": {"code": "model_not_found"}}
            ),
            "model-b": _ModelResponse(
                200,
                {
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": "中文译文"}}
                    ]
                },
            ),
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)

    service = TranslationService()
    first = await service.translate_to_chinese("An English description")
    second = await service.translate_to_chinese("Another English description")

    assert first.status == "ok"
    assert first.text == "中文译文"
    assert first.model == "model-b"
    assert second.status == "ok"
    assert client.models == ["model-a", "model-b", "model-b"]


async def test_all_dead_models_open_circuit_and_alert_once(monkeypatch):
    """名单全灭后冷却内不再请求上游，熔断只告警一次。"""
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_MODEL", "model-a")
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", "model-b")
    client = _ModelClient(
        {
            model: _ModelResponse(
                503, {"error": {"code": "model_not_found"}}
            )
            for model in ("model-a", "model-b")
        }
    )
    alerts = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(
        translation_module,
        "report_translation_unavailable",
        lambda models, error_code: alerts.append((models, error_code)),
        raising=False,
    )

    service = TranslationService()
    first = await service.translate_to_chinese("An English description")
    second = await service.translate_to_chinese("Another English description")

    assert first.status == "failed"
    assert first.text is None
    assert second.status == "failed"
    assert getattr(service, "circuit_open", False) is True
    assert client.models == ["model-a", "model-b"]
    assert alerts == [(["model-a", "model-b"], "model_not_found")]


def test_translation_unavailable_reports_sentry_event(monkeypatch):
    """告警出口要发送固定指纹、错误级别和可行动文案。"""
    reporter = getattr(translation_module, "report_translation_unavailable", None)
    assert callable(reporter)

    events = []
    monkeypatch.setattr(
        translation_module.sentry_sdk,
        "capture_message",
        lambda message, **kwargs: events.append((message, kwargs)),
    )
    reporter(["model-a", "model-b"], "model_not_found")

    assert len(events) == 1
    message, kwargs = events[0]
    assert "model-a" in message and "model-b" in message
    assert "model_not_found" in message
    assert "检查网关渠道或改 OPENAI_MODEL / OPENAI_MODEL_FALLBACKS 后重启 media-resolver-api" in message
    assert kwargs["fingerprint"] == ["translation_upstream_unavailable"]
    assert kwargs["level"] == "error"


def test_translation_unavailable_alert_is_fail_open(monkeypatch):
    """Sentry 上报异常不能让翻译调用方崩溃。"""
    reporter = getattr(translation_module, "report_translation_unavailable", None)
    assert callable(reporter)

    def fail_capture(*args, **kwargs):
        raise RuntimeError("sentry unavailable")

    monkeypatch.setattr(
        translation_module.sentry_sdk, "capture_message", fail_capture
    )
    reporter(["model-a"], "model_not_found")


def _configure_translation(monkeypatch, *, model="model-a", fallbacks="model-b"):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(settings, "TRANSLATION_ENABLED", True)
    monkeypatch.setattr(settings, "OPENAI_MODEL", model)
    monkeypatch.setitem(settings.__dict__, "OPENAI_MODEL_FALLBACKS", fallbacks)


@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
async def test_length_and_content_filter_skip_fallback_and_negative_cache(
    monkeypatch, finish_reason
):
    """length/content_filter 不试备用模型、不触发熔断，并在 TTL 内负缓存跳过。"""
    _configure_translation(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(translation_module.time, "monotonic", lambda: now[0])

    captured_payloads = []

    class _InspectClient:
        def __init__(self, responses):
            self.responses = responses
            self.models = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def post(self, *args, **kwargs):
            payload = kwargs["json"]
            captured_payloads.append(payload)
            model = payload["model"]
            self.models.append(model)
            return self.responses[model]

    client = _InspectClient(
        {
            "model-a": _ModelResponse(
                200,
                {
                    "choices": [
                        {
                            "finish_reason": finish_reason,
                            "message": {"content": "半截译文"},
                        }
                    ]
                },
            ),
            "model-b": _ModelResponse(
                200,
                {
                    "choices": [
                        {"finish_reason": "stop", "message": {"content": "完整译文"}}
                    ]
                },
            ),
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)

    service = TranslationService()
    first = await service.translate_to_chinese("A long English description")
    second = await service.translate_to_chinese("A long English description")

    assert first.status == "failed"
    assert first.text is None
    assert second.status == "failed"
    assert second.text is None
    assert client.models == ["model-a"]
    assert captured_payloads[0]["max_tokens"] == 1024
    assert service.circuit_open is False
    assert service._consecutive_transient_failures == 0

    now[0] += service.negative_cache_ttl_seconds + 1.0
    client.responses["model-a"] = _ModelResponse(
        200,
        {"choices": [{"finish_reason": "stop", "message": {"content": "过期后译文"}}]},
    )
    after_ttl = await service.translate_to_chinese("A long English description")
    assert after_ttl.status == "ok"
    assert after_ttl.text == "过期后译文"
    assert client.models == ["model-a", "model-a"]

    long_result = await service.translate_to_chinese("a" * 1500)
    very_long_result = await service.translate_to_chinese("b" * 3000)
    assert long_result.status == "ok"
    assert very_long_result.status == "ok"
    assert captured_payloads[-2]["max_tokens"] == 3000
    assert captured_payloads[-1]["max_tokens"] == 4096


async def test_negative_cache_is_bounded_and_evicts_oldest(monkeypatch):
    """负缓存超过容量上限时淘汰最早条目，防止内存无限增长。"""
    _configure_translation(monkeypatch, fallbacks="")
    client = _ModelClient(
        {
            "model-a": _ModelResponse(
                200,
                {"choices": [{"finish_reason": "length", "message": {"content": "截"}}]},
            )
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)

    service = TranslationService()
    service._NEGATIVE_CACHE_MAX_SIZE = 2

    assert (await service.translate_to_chinese("first text")).status == "failed"
    assert (await service.translate_to_chinese("second text")).status == "failed"
    assert (await service.translate_to_chinese("third text")).status == "failed"
    assert len(service._negative_cache) == 2

    # second text 仍在负缓存中，不打上游；first text 已被淘汰，会重新请求上游。
    assert (await service.translate_to_chinese("second text")).status == "failed"
    assert len(client.models) == 3
    assert (await service.translate_to_chinese("first text")).status == "failed"
    assert len(client.models) == 4


async def test_transient_failures_skip_fallback_open_circuit_and_single_probe(
    monkeypatch,
):
    """超时/传输错/5xx/429 不试备用模型、不进负缓存，连续 3 次熔断，冷却后单次探测。"""
    _configure_translation(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(translation_module.time, "monotonic", lambda: now[0])

    timeouts_seen = []
    models_called = []
    outcomes = iter(
        [
            _ModelResponse(500, {"error": {"message": "gateway error"}}),
            httpx.ReadTimeout("read timed out"),
            _ModelResponse(429, {"error": {"code": "rate_limit"}}),
            httpx.ConnectError("connection refused"),
            _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "恢复译文"}}]},
            ),
            _ModelResponse(502, {"error": {"message": "bad gateway"}}),
            _ModelResponse(502, {"error": {"message": "bad gateway"}}),
            _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "再次成功"}}]},
            ),
        ]
    )

    class _TransientClient:
        def __init__(self, timeout):
            timeouts_seen.append(timeout)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def post(self, *args, **kwargs):
            models_called.append(kwargs["json"]["model"])
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    alerts = []
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: _TransientClient(kwargs.get("timeout"))
    )
    monkeypatch.setattr(
        translation_module,
        "report_translation_unavailable",
        lambda models, error_code: alerts.append((models, error_code)),
    )

    service = TranslationService()
    text = "Same text should not enter negative cache"

    for expected_failures in (1, 2):
        res = await service.translate_to_chinese(text)
        assert res.status == "failed"
        assert service._consecutive_transient_failures == expected_failures
        assert service.circuit_open is False

    third = await service.translate_to_chinese(text)
    assert third.status == "failed"
    assert service._consecutive_transient_failures == 3
    assert service.circuit_open is True
    assert models_called == ["model-a", "model-a", "model-a"]
    assert all(t is not None and t <= service.total_timeout_seconds for t in timeouts_seen)
    assert len(alerts) == 1

    # 冷却期内零上游访问
    during_cooldown = await service.translate_to_chinese(text)
    assert during_cooldown.status == "failed"
    assert len(models_called) == 3

    # 冷却结束后首次请求充当单次探测：再次瞬态失败立即重开熔断
    now[0] += service.circuit_cooldown_seconds + 1.0
    probe_fail = await service.translate_to_chinese(text)
    assert probe_fail.status == "failed"
    assert service.circuit_open is True
    assert len(models_called) == 4
    assert (await service.translate_to_chinese(text)).status == "failed"
    assert len(models_called) == 4

    # 再次冷却后探测成功：计数器归零，后续单次 502 不立刻熔断
    now[0] += service.circuit_cooldown_seconds + 1.0
    probe_ok = await service.translate_to_chinese(text)
    assert probe_ok.status == "ok"
    assert probe_ok.text == "恢复译文"
    assert service._consecutive_transient_failures == 0
    assert service.circuit_open is False

    # 恢复后连续两次 502 仍不熔断，随后一次成功将计数归零
    for expected in (1, 2):
        after_recovery = await service.translate_to_chinese("Another text")
        assert after_recovery.status == "failed"
        assert service._consecutive_transient_failures == expected
        assert service.circuit_open is False

    reset_ok = await service.translate_to_chinese("Reset text")
    assert reset_ok.status == "ok"
    assert service._consecutive_transient_failures == 0
    assert service.circuit_open is False


@pytest.mark.parametrize("status_code", [401, 403])
async def test_auth_errors_open_circuit_immediately(monkeypatch, status_code):
    """401/403 鉴权或余额错误立即熔断，不试备用模型。"""
    _configure_translation(monkeypatch)
    client = _ModelClient(
        {
            "model-a": _ModelResponse(
                status_code, {"error": {"code": "invalid_api_key"}}
            ),
            "model-b": _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "不应调用"}}]},
            ),
        }
    )
    alerts = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(
        translation_module,
        "report_translation_unavailable",
        lambda models, error_code: alerts.append((models, error_code)),
    )

    service = TranslationService()
    first = await service.translate_to_chinese("An English description")
    second = await service.translate_to_chinese("Another English description")

    assert first.status == "failed"
    assert second.status == "failed"
    assert service.circuit_open is True
    assert client.models == ["model-a"]
    assert alerts == [(["model-a"], "invalid_api_key")]


async def test_total_wall_clock_budget_bounds_slow_upstream_and_fallback(monkeypatch):
    """单次翻译受总墙钟预算约束，超时直接中断不串联备用模型。"""
    _configure_translation(monkeypatch)
    models_called = []
    timeouts_seen = []

    class _SlowClient:
        def __init__(self, timeout):
            timeouts_seen.append(timeout)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def post(self, *args, **kwargs):
            model = kwargs["json"]["model"]
            models_called.append(model)
            await asyncio.sleep(0.5)
            return _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "迟到译文"}}]},
            )

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kwargs: _SlowClient(kwargs.get("timeout"))
    )

    service = TranslationService()
    service.total_timeout_seconds = 0.06
    started = translation_module.time.monotonic()
    result = await service.translate_to_chinese("An English description")
    elapsed = translation_module.time.monotonic() - started

    assert result.status == "failed"
    assert result.text is None
    assert elapsed < 0.35
    assert models_called == ["model-a"]
    assert timeouts_seen[0] <= 0.06
    assert service._consecutive_transient_failures == 1

    # model_not_found 降级到备用模型时，传给备用模型的超时严格小于总预算（仅余量）
    fallback_timeouts = []

    class _PartialSlowFallbackClient:
        def __init__(self, timeout):
            fallback_timeouts.append(timeout)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return None

        async def post(self, *args, **kwargs):
            model = kwargs["json"]["model"]
            if model == "model-a":
                await asyncio.sleep(0.05)
                return _ModelResponse(503, {"error": {"code": "model_not_found"}})
            return _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "备用译文"}}]},
            )

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: _PartialSlowFallbackClient(kwargs.get("timeout")),
    )
    fallback_service = TranslationService()
    fallback_service.total_timeout_seconds = 0.2
    fallback_result = await fallback_service.translate_to_chinese("Fallback text")
    assert fallback_result.status == "ok"
    assert fallback_result.model == "model-b"
    assert len(fallback_timeouts) == 2
    assert fallback_timeouts[1] < fallback_timeouts[0] <= 0.2


async def test_negative_cache_handles_unpaired_surrogate_and_keeps_translated_text_compat(
    monkeypatch,
):
    """含孤立代理项的异常文本不会触发 UnicodeEncodeError，并兼容 _translated_text 静态方法。"""
    _configure_translation(monkeypatch, fallbacks="")
    truncated_response = httpx.Response(
        200,
        json={"choices": [{"finish_reason": "length", "message": {"content": "截断"}}]},
    )
    ok_response = httpx.Response(
        200,
        json={"choices": [{"finish_reason": "stop", "message": {"content": " 兼容译文 "}}]},
    )
    assert TranslationService._translated_text(truncated_response) is None
    assert TranslationService._translated_text(ok_response) == "兼容译文"

    client = _ModelClient({"model-a": truncated_response})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client)

    service = TranslationService()
    surrogate_text = "Broken description \ud800 end"
    first = await service.translate_to_chinese(surrogate_text)
    second = await service.translate_to_chinese(surrogate_text)

    assert first.status == "failed"
    assert first.text is None
    assert second.status == "failed"
    assert second.text is None
    assert client.models == ["model-a"]


async def test_non_transient_http_400_falls_back_while_500_breaks(monkeypatch):
    """单模型 400 允许回退备用模型，而网关 500 立即中止不试备用模型。"""
    _configure_translation(monkeypatch)
    client_400 = _ModelClient(
        {
            "model-a": _ModelResponse(
                400, {"error": {"code": "invalid_request_error"}}
            ),
            "model-b": _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "备用译文"}}]},
            ),
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_400)
    service = TranslationService()
    res_400 = await service.translate_to_chinese("An English description")
    assert res_400.status == "ok"
    assert res_400.text == "备用译文"
    assert res_400.model == "model-b"
    assert client_400.models == ["model-a", "model-b"]
    assert service._consecutive_transient_failures == 0
    assert service.circuit_open is False

    client_500 = _ModelClient(
        {
            "model-a": _ModelResponse(500, {"error": {"message": "server error"}}),
            "model-b": _ModelResponse(
                200,
                {"choices": [{"finish_reason": "stop", "message": {"content": "不应调用"}}]},
            ),
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_500)
    res_500 = await service.translate_to_chinese("Another English description")
    assert res_500.status == "failed"
    assert client_500.models == ["model-a"]
    assert service._consecutive_transient_failures == 1
