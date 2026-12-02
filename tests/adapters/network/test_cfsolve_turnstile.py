"""
验证 cfsolve 适配器解 turnstile 的请求形状、结果字段与错误映射。
"""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import patch

import pytest

from app.adapters.network.cfsolve import solve_turnstile

_CFSOLVE_ENDPOINT = "http://cfsolve.local:8080"
_TURNSTILE_USER_AGENT = "Mozilla/5.0 cfsolve-profile"
_DEFAULT_RESPONSE_FIELD = "cf-turnstile-response"


class _Settings:
    """
    按名称提供运行配置的替身，未固定项返回调用方给出的默认值。

    :param values: 配置项名称与取值
    """

    def __init__(self, **values: Any) -> None:
        """
        保存本用例固定的配置项。

        :param values: 配置项名称与取值
        """
        self.values = values

    def __call__(self, key: str, default: Any = None) -> Any:
        """
        按名称返回配置值。

        :param key: 配置项名称
        :param default: 该名称未固定时返回的默认值
        :return: 固定值或默认值
        """
        return self.values.get(key, default)


class _FakeHttpResponse:
    """
    模拟统一请求工具返回的响应对象。

    :param status_code: 响应状态码
    :param payload: JSON 响应体；None 表示正文不是 JSON
    :param headers: 响应头
    """

    def __init__(
        self,
        status_code: int = 200,
        payload: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        """
        保存响应替身的状态与正文。

        :param status_code: 响应状态码
        :param payload: JSON 响应体；None 表示正文不是 JSON
        :param headers: 响应头
        """
        self.status_code = status_code
        self.text = ""
        self._payload = payload
        self.headers = dict(headers or {})
        self.closed = False

    def json(self) -> dict[str, Any]:
        """
        返回 JSON 响应体。

        :return: 预设的 JSON 响应体
        :raises ValueError: 预设正文不是 JSON 时抛出，模拟真实客户端的解析失败
        """
        if self._payload is None:
            raise ValueError("响应正文不是 JSON")
        return self._payload

    def close(self) -> None:
        """
        记录响应已释放。
        """
        self.closed = True


class _CfSolveHttp:
    """
    在统一请求工具这一层替身化 cfsolve 的 JSON POST。

    :param turnstile: `POST /turnstile` 的响应；None 表示服务不可达
    :param request_id: 解盾响应头里的服务请求标识
    """

    def __init__(self, turnstile: Optional[_FakeHttpResponse], request_id: str = "") -> None:
        """
        保存端点的预设响应与调用记录。

        :param turnstile: `POST /turnstile` 的响应；None 表示服务不可达
        :param request_id: 解盾响应头里的服务请求标识
        """
        self.turnstile = turnstile
        self.request_id = request_id
        self.posts: list[tuple[dict[str, Any], str, dict[str, Any]]] = []

    def __call__(self, **kwargs: Any) -> Any:
        """
        扮演统一请求工具的构造函数，把构造参数带进每次调用记录。

        :param kwargs: 统一请求工具的构造参数
        :return: 绑定了本替身记录的对象
        """
        stub = self

        class _Request:
            """
            记录构造参数并返回预设响应的请求工具替身。
            """

            def post_res(self, url: str, json: Optional[dict[str, Any]] = None,
                         **_: Any) -> Optional[_FakeHttpResponse]:
                """
                记录解盾请求并返回预设响应。

                :param url: 请求地址
                :param json: 请求体
                :return: 预设的响应对象
                """
                stub.posts.append((kwargs, url, json or {}))
                if stub.turnstile is None:
                    return None
                return _FakeHttpResponse(
                    status_code=stub.turnstile.status_code,
                    payload=stub.turnstile._payload,  # pylint: disable=protected-access
                    headers={"X-Request-Id": stub.request_id},
                )

        return _Request()


@pytest.fixture
def turnstile_backend(monkeypatch: pytest.MonkeyPatch) -> _Settings:
    """
    把运行配置固定到已配置的 cfsolve 后端。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :return: 已填入 cfsolve 默认配置的读取器
    """
    settings = _Settings(
        CFSOLVE_URL=_CFSOLVE_ENDPOINT,
        CFSOLVE_TOKEN="",
        CFSOLVE_PROFILE="chrome-158-windows",
        CFSOLVE_MAX_TIMEOUT=0,
    )
    monkeypatch.setattr("app.adapters.network.cfsolve.get_runtime_setting", settings)
    return settings


def _turnstile_body(token: str = "0.token-value") -> dict[str, Any]:
    """
    构造一次成功解 turnstile 的响应体，形状取自服务契约 §5。

    :param token: 服务交回的 turnstile token
    :return: 成功响应体
    """
    return {
        "token": token,
        "profile": "chrome-158-windows",
        "user_agent": _TURNSTILE_USER_AGENT,
        "proxy_host": "http://proxy.example.com:8080",
        "attempts": 1,
        "max_timeout_applied": 35000,
    }


def _error_body(code: str, retryable: bool = False, **details: Any) -> dict[str, Any]:
    """
    构造 cfsolve 的错误响应体。

    :param code: 错误码
    :param retryable: 服务声明的可重试性
    :param details: 错误明细
    :return: 错误响应体
    """
    return {
        "error": {"code": code, "message": "服务消息", "retryable": retryable, "details": details},
    }


def test_solve_turnstile_posts_contract_shape_and_returns_token(turnstile_backend: _Settings) -> None:
    """
    成功时按契约 §5 发请求，token 与解盾身份、出口一起带出。
    """
    http = _CfSolveHttp(_FakeHttpResponse(payload=_turnstile_body()), request_id="rid-ok")

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php",
            sitekey="0x4AAA",
            action="signin",
            cdata="c-data",
            proxy="http://user:p%40ss@proxy.example.com:8080",
            timeout=45,
        )

    assert result.ok is True
    assert result.code == ""
    assert result.retryable is False
    assert result.retry_with == ""
    assert result.request_id == "rid-ok"
    assert result.user_agent == _TURNSTILE_USER_AGENT
    assert result.proxy_host == "http://proxy.example.com:8080"
    assert result.turnstile is not None
    assert result.turnstile.token == "0.token-value"
    # 插件没有点名响应字段名时沿用服务契约的缺省名
    assert result.turnstile.response_field_name == _DEFAULT_RESPONSE_FIELD
    _, url, payload = http.posts[0]
    assert url == f"{_CFSOLVE_ENDPOINT}/turnstile"
    assert payload["url"] == "https://site.example.com/signin.php"
    assert payload["proxy"] == "http://user:p%40ss@proxy.example.com:8080"
    assert payload["profile"] == "chrome-158-windows"
    assert payload["sitekey"] == "0x4AAA"
    assert payload["action"] == "signin"
    assert payload["cdata"] == "c-data"
    assert payload["max_timeout"] == 45000
    assert "html" not in payload
    assert payload["page_source"] == "navigate"


def test_solve_turnstile_passes_html_and_echoes_response_field_name(
    turnstile_backend: _Settings,
) -> None:
    """
    调用方自带页面时按 html 页面来源发请求，并原样回显站点改过的响应字段名。
    """
    http = _CfSolveHttp(_FakeHttpResponse(payload=_turnstile_body()))

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php",
            html="<html><div class=\"cf-turnstile\" data-sitekey=\"0x4AAA\"></div></html>",
            response_field_name="custom-turnstile",
            proxy="direct",
            timeout=10,
        )

    assert result.ok is True
    assert result.turnstile is not None
    assert result.turnstile.response_field_name == "custom-turnstile"
    _, _, payload = http.posts[0]
    assert payload["page_source"] == "html"
    assert payload["html"].startswith("<html>")
    assert "sitekey" not in payload
    assert "action" not in payload
    assert "cdata" not in payload
    # 站点超时 10 秒低于服务端下限，按 35000 毫秒钳制
    assert payload["max_timeout"] == 35000


def test_solve_turnstile_sends_bearer_token_and_allows_direct(turnstile_backend: _Settings) -> None:
    """
    配置了 Bearer token 时请求带上鉴权头，直连哨兵原样交给服务。
    """
    turnstile_backend.values["CFSOLVE_TOKEN"] = "bearer-token"
    http = _CfSolveHttp(_FakeHttpResponse(payload=_turnstile_body()))

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php", proxy="direct", timeout=60,
        )

    assert result.ok is True
    request_kwargs, _, payload = http.posts[0]
    assert request_kwargs["headers"]["Authorization"] == "Bearer bearer-token"
    assert payload["proxy"] == "direct"


@pytest.mark.parametrize(
    ("code", "retryable", "retry_with", "expected_retryable"),
    [
        ("queue_full", True, "same_request", True),
        ("challenge_page_not_cleared", False, "none", False),
        ("unauthorized", False, "none", False),
        ("solve_timeout", True, "same_request", True),
    ],
)
def test_solve_turnstile_maps_service_errors_by_code_and_retryable(
    turnstile_backend: _Settings, code: str, retryable: bool, retry_with: str,
    expected_retryable: bool,
) -> None:
    """
    失败按服务的 code 与 retryable 分流，错误码、重试指示与 request_id 不被吞掉。
    """
    http = _CfSolveHttp(
        _FakeHttpResponse(
            status_code=503,
            payload=_error_body(
                code, retryable=retryable, retry_with=retry_with,
                request_id="rid-err", proxy_host="http://proxy.example.com:8080",
            ),
        ),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php",
            sitekey="0x4AAA", proxy="http://proxy.example.com:8080", timeout=60,
        )

    assert result.ok is False
    assert result.code == code
    assert result.retryable is expected_retryable
    assert result.retry_with == retry_with
    assert result.request_id == "rid-err"
    assert result.proxy_host == "http://proxy.example.com:8080"
    assert result.turnstile is None


def test_solve_turnstile_returns_unreachable_when_service_is_down(turnstile_backend: _Settings) -> None:
    """
    服务不可达时返回可重试的本地错误码，不抛异常。
    """
    http = _CfSolveHttp(None)

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php", proxy="direct", timeout=60,
        )

    assert result.ok is False
    assert result.code == "service_unreachable"
    assert result.retryable is True
    assert result.turnstile is None


def test_solve_turnstile_rejects_response_without_token_or_identity(turnstile_backend: _Settings) -> None:
    """
    成功形状里缺 token 或缺解盾身份时按响应异常处理，不交出半截结果。
    """
    http = _CfSolveHttp(_FakeHttpResponse(payload={**_turnstile_body(), "user_agent": ""}))

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php", proxy="direct", timeout=60,
        )

    assert result.ok is False
    assert result.code == "invalid_response"
    assert result.retryable is True
    assert result.turnstile is None


@pytest.mark.parametrize(
    "overrides",
    [
        {"CFSOLVE_URL": None},
        {"CFSOLVE_PROFILE": None},
        {"CFSOLVE_PROFILE": "   "},
    ],
)
def test_solve_turnstile_returns_not_configured_without_raising(
    turnstile_backend: _Settings, overrides: dict[str, Any],
) -> None:
    """
    服务地址或 profile 未配置时返回固定错误码，不发请求也不抛异常。
    """
    turnstile_backend.values.update(overrides)
    http = _CfSolveHttp(_FakeHttpResponse(payload=_turnstile_body()))

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_turnstile(
            "https://site.example.com/signin.php", proxy="direct", timeout=60,
        )

    assert result.ok is False
    assert result.code == "not_configured"
    # 未配置是配置问题：不可重试，插件据此把它归入持久类而不是下一轮白跑。
    assert result.retryable is False
    assert not http.posts
