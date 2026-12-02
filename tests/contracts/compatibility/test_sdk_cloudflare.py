"""
验证插件可用的 Cloudflare 解盾 SDK 门面：只转发、带出身份与出口、不吞错误码。
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Optional
from unittest.mock import patch

import pytest

from app.sdk import cloudflare as cloudflare_sdk

_PROJECT_ROOT = Path(__file__).parents[3]
_CFSOLVE_ENDPOINT = "http://cfsolve.local:8080"
_SOLVED_USER_AGENT = "Mozilla/5.0 cfsolve-profile"
_INDEX_BODY = {
    "version": "0.1.0",
    "profiles": [{"name": "chrome-158-windows", "user_agent": _SOLVED_USER_AGENT}],
}
_CLEARANCE_BODY = {
    "cf_clearance": "fresh",
    "cookie_header": "cf_clearance=fresh; __cf_bm=bm-1",
    "profile": "chrome-158-windows",
    "user_agent": _SOLVED_USER_AGENT,
    "proxy_host": "http://proxy.example.com:8080",
}
_TURNSTILE_BODY = {
    "token": "0.token-value",
    "profile": "chrome-158-windows",
    "user_agent": _SOLVED_USER_AGENT,
    "proxy_host": "http://proxy.example.com:8080",
}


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
    模拟统一请求工具返回的 JSON 响应对象。

    :param payload: JSON 响应体；None 表示正文不是 JSON
    :param headers: 响应头
    """

    def __init__(
        self, payload: Optional[dict[str, Any]] = None, headers: Optional[dict[str, str]] = None,
    ) -> None:
        """
        保存响应替身的正文与头。

        :param payload: JSON 响应体；None 表示正文不是 JSON
        :param headers: 响应头
        """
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
    在统一请求工具这一层替身化 cfsolve 的 JSON POST 与身份查询。

    :param responses: 端点路径到 JSON 响应体的映射；路径缺席表示服务不可达
    """

    def __init__(self, **responses: Optional[dict[str, Any]]) -> None:
        """
        保存各端点的预设响应。

        :param responses: 端点路径到 JSON 响应体的映射；路径缺席表示服务不可达
        """
        self.responses = responses
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.gets: list[str] = []

    def __call__(self, **_: Any) -> Any:
        """
        扮演统一请求工具的构造函数。

        :return: 绑定了本替身记录的对象
        """
        stub = self

        class _Request:
            """
            按端点路径返回预设响应的请求工具替身。
            """

            def post_res(self, url: str, json: Optional[dict[str, Any]] = None,
                         **__: Any) -> Optional[_FakeHttpResponse]:
                """
                记录解盾请求并按路径返回预设响应。

                :param url: 请求地址
                :param json: 请求体
                :return: 预设的响应对象
                """
                stub.posts.append((url, json or {}))
                body = stub.responses.get(_path_of(url))
                if body is None:
                    return None
                return _FakeHttpResponse(payload=body, headers={"X-Request-Id": "rid-from-header"})

            def get_res(self, url: str, **__: Any) -> Optional[_FakeHttpResponse]:
                """
                记录身份查询并返回预设响应。

                :param url: 请求地址
                :return: 预设的响应对象
                """
                stub.gets.append(url)
                body = stub.responses.get(_path_of(url))
                if body is None:
                    return None
                return _FakeHttpResponse(payload=body)

        return _Request()


def _path_of(url: str) -> str:
    """
    取请求地址里端点之后的部分，作为替身的响应键。

    :param url: 请求地址
    :return: 端点路径
    """
    return url.removeprefix(_CFSOLVE_ENDPOINT)


@pytest.fixture
def cfsolve_settings(monkeypatch: pytest.MonkeyPatch) -> _Settings:
    """
    把 cfsolve 适配器的配置读取固定到已配置的后端。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :return: 已填入 cfsolve 默认配置的读取器
    """
    settings = _Settings(
        CFSOLVE_URL=_CFSOLVE_ENDPOINT,
        CFSOLVE_TOKEN="",
        CFSOLVE_PROFILE="chrome-158-windows",
        CFSOLVE_MAX_TIMEOUT=0,
        PROXY={"http": "http://global:8080", "https": "http://global:8080"},
    )
    monkeypatch.setattr("app.adapters.network.cfsolve.get_runtime_setting", settings)
    return settings


def test_sdk_cloudflare_identity_carries_profile_and_user_agent(cfsolve_settings: _Settings) -> None:
    """
    查询身份带出 profile 名与逐字 User-Agent，供插件自己发请求。
    """
    http = _CfSolveHttp(**{"/": _INDEX_BODY})

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        identity = cloudflare_sdk.identity()

    assert identity is not None
    assert identity.profile == "chrome-158-windows"
    assert identity.user_agent == _SOLVED_USER_AGENT


@pytest.mark.parametrize(
    "overrides",
    [
        {"CFSOLVE_URL": None},
        {"CFSOLVE_PROFILE": None},
    ],
)
def test_sdk_cloudflare_identity_is_none_when_unconfigured(
    cfsolve_settings: _Settings, overrides: dict[str, Any],
) -> None:
    """
    服务地址或 profile 未配置时身份为空，不抛异常也不发请求。
    """
    cfsolve_settings.values.update(overrides)
    http = _CfSolveHttp(**{"/": _INDEX_BODY})

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        identity = cloudflare_sdk.identity()

    assert identity is None
    assert not http.gets


def test_sdk_cloudflare_identity_is_none_when_service_is_unreachable(cfsolve_settings: _Settings) -> None:
    """
    服务不可达时身份为空，由插件决定文案与回退。
    """
    http = _CfSolveHttp()

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        identity = cloudflare_sdk.identity()

    assert identity is None


def test_sdk_cloudflare_query_identity_keeps_code_and_retryable_when_failing(
    cfsolve_settings: _Settings,
) -> None:
    """
    身份查询的带码入口原样交回适配器的错误码与可重试性，让插件能区分配置问题与服务不可达。
    """
    http = _CfSolveHttp()

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        unreachable = cloudflare_sdk.query_identity()

    assert unreachable.ok is False
    assert unreachable.code == "service_unreachable"
    assert unreachable.retryable is True

    cfsolve_settings.values["CFSOLVE_PROFILE"] = "chrome-999-nowhere"
    http = _CfSolveHttp(**{"/": _INDEX_BODY})

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        unknown_profile = cloudflare_sdk.query_identity()

    assert unknown_profile.ok is False
    assert unknown_profile.code == "unknown_profile"
    assert unknown_profile.retryable is False


def test_sdk_cloudflare_query_identity_matches_identity_when_succeeding(cfsolve_settings: _Settings) -> None:
    """
    身份查询成功时带码入口与 `identity()` 给出同一 profile 与逐字 User-Agent，插件两条路径拿到同一身份。
    """
    http = _CfSolveHttp(**{"/": _INDEX_BODY})

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = cloudflare_sdk.query_identity()
        identity = cloudflare_sdk.identity()

    assert result.ok is True and result.code == ""
    assert result.user_agent == _SOLVED_USER_AGENT
    # 插件两条路径拿到的是同一身份。
    assert identity is not None and identity.user_agent == result.user_agent
    assert identity.profile == "chrome-158-windows"


def test_sdk_cloudflare_proxy_url_resolves_global_proxy(cfsolve_settings: _Settings) -> None:
    """
    代理解析回退全局代理设置，给插件构造自己的请求代理。
    """
    assert cloudflare_sdk.proxy_url() == "http://global:8080"


def test_sdk_cloudflare_proxy_url_honours_explicit_direct(cfsolve_settings: _Settings) -> None:
    """
    插件明确声明不使用代理时直连，不回退全局代理。
    """
    assert cloudflare_sdk.proxy_url(use_proxy=False, proxies={"server": "http://127.0.0.1:7890"}) == "direct"


def test_sdk_cloudflare_solve_clearance_carries_identity_exit_and_credential(cfsolve_settings: _Settings) -> None:
    """
    解 clearance 带出解盾身份、出口与一次性凭证，供插件核对后自己发请求。
    """
    http = _CfSolveHttp(**{"/clearance": _CLEARANCE_BODY})

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = cloudflare_sdk.solve_clearance(
            "https://site.example.com/", proxy=cloudflare_sdk.proxy_url(), timeout=45,
        )

    assert result.ok is True
    assert result.user_agent == _SOLVED_USER_AGENT
    assert result.proxy_host == "http://proxy.example.com:8080"
    assert result.request_id == "rid-from-header"
    assert result.solution is not None
    assert result.solution.cf_clearance == "fresh"
    assert result.solution.cookie_header == "cf_clearance=fresh; __cf_bm=bm-1"
    _, payload = http.posts[0]
    assert payload["url"] == "https://site.example.com/"
    assert payload["proxy"] == "http://global:8080"
    assert payload["max_timeout"] == 45000


def test_sdk_cloudflare_solve_turnstile_carries_token_identity_and_exit(cfsolve_settings: _Settings) -> None:
    """
    解 turnstile 带出 token、解盾身份、出口与站点改过的响应字段名，且不占用 clearance 字段。
    """
    http = _CfSolveHttp(**{"/turnstile": _TURNSTILE_BODY})

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = cloudflare_sdk.solve_turnstile(
            "https://site.example.com/signin.php",
            sitekey="0x4AAA",
            response_field_name="custom-turnstile",
            proxy=cloudflare_sdk.proxy_url(),
            timeout=45,
        )

    assert result.ok is True
    assert result.user_agent == _SOLVED_USER_AGENT
    assert result.proxy_host == "http://proxy.example.com:8080"
    assert result.turnstile is not None
    assert result.turnstile.token == "0.token-value"
    assert result.turnstile.response_field_name == "custom-turnstile"
    _, payload = http.posts[0]
    assert payload["url"] == "https://site.example.com/signin.php"
    assert payload["sitekey"] == "0x4AAA"
    assert payload["proxy"] == "http://global:8080"


@pytest.mark.parametrize(
    ("solve", "path", "code", "retryable", "retry_with"),
    [
        ("solve_clearance", "/clearance", "unauthorized", False, "none"),
        ("solve_clearance", "/clearance", "queue_full", True, "same_request"),
        ("solve_turnstile", "/turnstile", "challenge_page_not_cleared", False, "none"),
        ("solve_turnstile", "/turnstile", "solve_timeout", True, "same_request"),
    ],
)
def test_sdk_cloudflare_failures_keep_code_and_retry_hint(
    cfsolve_settings: _Settings, solve: str, path: str, code: str, retryable: bool, retry_with: str,
) -> None:
    """
    两个解盾入口的失败都原样带出错误码、可重试性、重试指示与 request_id，不被门面吞掉。
    """
    http = _CfSolveHttp(**{
        path: {"error": {
            "code": code, "message": "服务消息", "retryable": retryable,
            "details": {"retry_with": retry_with, "request_id": "rid-err", "proxy_host": "direct"},
        }},
    })
    solve_function = getattr(cloudflare_sdk, solve)

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_function("https://site.example.com/", proxy="direct", timeout=45)

    assert result.ok is False
    assert result.code == code
    assert result.retryable is retryable
    assert result.retry_with == retry_with
    assert result.request_id == "rid-err"
    assert result.proxy_host == "direct"
    assert result.solution is None
    assert result.turnstile is None


@pytest.mark.parametrize("solve", ["solve_clearance", "solve_turnstile"])
def test_sdk_cloudflare_solvers_return_not_configured_without_raising(
    cfsolve_settings: _Settings, solve: str,
) -> None:
    """
    服务未配置时两个解盾入口返回 ok=False 与固定错误码，不发请求也不抛异常。
    """
    cfsolve_settings.values["CFSOLVE_PROFILE"] = None
    http = _CfSolveHttp()
    solve_function = getattr(cloudflare_sdk, solve)

    with patch("app.adapters.network.cfsolve.RequestUtils", http):
        result = solve_function("https://site.example.com/", proxy="direct", timeout=45)

    assert result.ok is False
    assert result.code == "not_configured"
    # 未配置是配置问题：不可重试，插件据此把它归入持久类而不是下一轮白跑。
    assert result.retryable is False
    assert not http.posts


def test_sdk_cloudflare_exports_adapter_types_by_identity() -> None:
    """
    门面再导出的结果类型就是适配器里的那一个，不复制定义。
    """
    from app.adapters.network import cfsolve

    assert cloudflare_sdk.CfSolveResult is cfsolve.CfSolveResult
    assert cloudflare_sdk.CfSolveIdentity is cfsolve.CfSolveIdentity
    assert cloudflare_sdk.ClearanceSolution is cfsolve.ClearanceSolution
    assert cloudflare_sdk.TurnstileSolution is cfsolve.TurnstileSolution
    # 公开契约：四个结果类型 + 五个直传函数；插件按 __all__ 判断可用能力。
    assert cloudflare_sdk.__all__ == [
        "ClearanceSolution", "CfSolveIdentity", "CfSolveResult", "TurnstileSolution",
        "identity", "proxy_url", "query_identity", "solve_clearance", "solve_turnstile",
    ]


def test_sdk_cloudflare_facade_defines_no_types_and_sends_no_requests() -> None:
    """
    门面只做惰性导入与直传：不定义类型、不直接发请求、不做失败分流。
    """
    tree = ast.parse((_PROJECT_ROOT / "app" / "sdk" / "cloudflare.py").read_text(encoding="utf-8"))
    assert isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Constant)
    for node in ast.walk(tree):
        assert not isinstance(node, ast.ClassDef)
        if isinstance(node, ast.ImportFrom):
            assert node.module in {"__future__", "typing", "app.adapters.network.cfsolve"}
        if isinstance(node, ast.If):
            raise AssertionError(f"门面不得含分流判断：第 {node.lineno} 行")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"post_res", "get_res", "post_json", "request", "warning", "error"}
