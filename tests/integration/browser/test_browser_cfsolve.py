"""
验证 cfsolve 仿真后端的代理解析、解盾、重取与失败分流。
"""

from __future__ import annotations

from typing import Any, Optional
from unittest.mock import patch

import pytest

from app.adapters.network.browser import PlaywrightHelper
from app.adapters.network.cfsolve import resolve_proxy
from app.application.security.cookie import CookieHelper
from app.runtime.config import Settings
from tests.support.browser.contexts import _FakeContext, _FakePage

_PROXY_ENV_NAMES = (
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
)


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


@pytest.fixture
def settings_reader(monkeypatch: pytest.MonkeyPatch) -> _Settings:
    """
    让 cfsolve 适配器按用例给定的配置读取运行配置。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :return: 可在用例内继续补充配置项的读取器
    """
    reader = _Settings()
    monkeypatch.setattr("app.adapters.network.cfsolve.get_runtime_setting", reader)
    return reader


def test_resolve_proxy_keeps_explicit_direct_site() -> None:
    """
    站点明确不使用代理时直连，不回退到已配置的全局代理。
    """
    assert resolve_proxy({"server": "http://127.0.0.1:7890"}, False) == "direct"


def test_resolve_proxy_uses_playwright_shape(settings_reader: _Settings) -> None:
    """
    浏览器形状的代理配置按 server 解析。
    """
    settings_reader.values["PROXY"] = {"http": "http://global:8080", "https": "http://global:8080"}

    assert resolve_proxy({"server": "http://127.0.0.1:7890"}, True) == "http://127.0.0.1:7890"


def test_resolve_proxy_keeps_encoded_browser_credentials(settings_reader: _Settings) -> None:
    """
    浏览器形状的同级凭据已是编码形态，原样拼回而不二次编码。
    """
    proxies = {"server": "http://127.0.0.1:7890", "username": "user", "password": "p%40ss"}

    assert resolve_proxy(proxies, True) == "http://user:p%40ss@127.0.0.1:7890"


def test_resolve_proxy_prefers_https_from_requests_shape(settings_reader: _Settings) -> None:
    """
    请求库形状同时带 http 与 https 时取 https 项。
    """
    proxies = {"http": "http://plain:8080", "https": "http://secure:9090"}

    assert resolve_proxy(proxies, None) == "http://secure:9090"


def test_resolve_proxy_keeps_encoded_request_credentials(settings_reader: _Settings) -> None:
    """
    请求库形状的整串凭据已是编码形态，重拼后仍保持编码不动。
    """
    proxies = {"https": "http://user:p%40ss@proxy.example.com:8080"}

    assert resolve_proxy(proxies, True) == "http://user:p%40ss@proxy.example.com:8080"


def test_resolve_proxy_falls_back_to_global_settings(settings_reader: _Settings) -> None:
    """
    调用方未指定代理时回退全局代理设置。
    """
    settings_reader.values["PROXY"] = {"http": "http://global-http:8080", "https": "http://global-https:9090"}

    assert resolve_proxy(None, None) == "http://global-https:9090"


def test_resolve_proxy_returns_direct_without_any_proxy(settings_reader: _Settings) -> None:
    """
    入参与全局设置都为空时直连。
    """
    settings_reader.values["PROXY"] = None

    assert resolve_proxy(None, True) == "direct"


@pytest.fixture
def production_settings_reader(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """
    按生产组合根的登记方式（`getattr(settings, key)`）让 cfsolve 适配器读取一份隔离的配置。

    `PROXY_HOST` 留空、清空全部代理环境变量，让 `PROXY` 属性的取值只由用例显式设置的环境变量决定。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :return: 本用例独享的配置实例，未写进任何配置文件
    """
    for name in _PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    config = Settings(PROXY_HOST=None)
    monkeypatch.setattr(
        "app.adapters.network.cfsolve.get_runtime_setting", lambda key: getattr(config, key)
    )
    return config


def test_resolve_proxy_falls_back_to_proxy_environment_variables(
    monkeypatch: pytest.MonkeyPatch, production_settings_reader: Settings,
) -> None:
    """
    未配置 `PROXY_HOST` 时，全局回退取 `HTTPS_PROXY` / `HTTP_PROXY` 环境变量，与 `config.PROXY` 一致。
    """
    monkeypatch.setenv("HTTPS_PROXY", "http://env-https:7890")
    monkeypatch.setenv("HTTP_PROXY", "http://env-http:7891")

    assert production_settings_reader.PROXY_HOST is None
    assert resolve_proxy(None, None) == "http://env-https:7890"
    assert resolve_proxy({}, True) == "http://env-https:7890"

    monkeypatch.delenv("HTTPS_PROXY")
    assert resolve_proxy(None, None) == "http://env-http:7891"


def test_resolve_proxy_explicit_direct_ignores_proxy_environment_variables(
    monkeypatch: pytest.MonkeyPatch, production_settings_reader: Settings,
) -> None:
    """
    站点明确不使用代理时直连，即使环境变量里配了代理也不回退。
    """
    monkeypatch.setenv("HTTPS_PROXY", "http://env-https:7890")
    monkeypatch.setenv("HTTP_PROXY", "http://env-http:7891")

    assert resolve_proxy(None, False) == "direct"
    assert resolve_proxy({"server": "http://127.0.0.1:7890"}, False) == "direct"


def test_resolve_proxy_direct_without_proxy_environment_variables(
    monkeypatch: pytest.MonkeyPatch, production_settings_reader: Settings,
) -> None:
    """
    `PROXY_HOST` 与代理环境变量都没有时，全局回退为空，按直连处理。
    """
    assert production_settings_reader.PROXY is None

    assert resolve_proxy(None, None) == "direct"


@pytest.mark.parametrize(
    ("server", "expected"),
    [
        ("127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("http://proxy.example.com", "http://proxy.example.com:80"),
        ("https://proxy.example.com", "https://proxy.example.com:443"),
        ("socks5://proxy.example.com", "socks5://proxy.example.com:1080"),
        ("socks5h://proxy.example.com", "socks5h://proxy.example.com:1080"),
    ],
)
def test_resolve_proxy_completes_scheme_and_port(
    settings_reader: _Settings, server: str, expected: str,
) -> None:
    """
    缺协议按 http 处理，缺端口按协议补默认端口。
    """
    assert resolve_proxy({"server": server}, True) == expected


_CFSOLVE_ENDPOINT = "http://cfsolve.local:8080"
_SOLVED_USER_AGENT = "Mozilla/5.0 cfsolve-profile"
_INDEX_BODY = {
    "version": "0.1.0",
    "profiles": [
        {"name": "chrome-158-windows", "user_agent": _SOLVED_USER_AGENT, "platform": "windows"},
    ],
}


class _FakeHttpResponse:
    """
    模拟统一请求工具返回的响应对象。

    :param status_code: 响应状态码
    :param text: 响应正文
    :param payload: JSON 响应体；None 表示正文不是 JSON
    :param headers: 响应头
    """

    def __init__(
        self,
        status_code: int = 200,
        text: str = "",
        payload: Optional[dict[str, Any]] = None,
        headers: Optional[dict[str, str]] = None,
    ) -> None:
        """
        保存响应替身的状态与正文。

        :param status_code: 响应状态码
        :param text: 响应正文
        :param payload: JSON 响应体；None 表示正文不是 JSON
        :param headers: 响应头
        """
        self.status_code = status_code
        self.text = text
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
    在统一请求工具这一层替身化 cfsolve 的 JSON POST 与页面读取。

    :param index: `GET /` 的 JSON 响应体；None 表示服务不可达
    :param clearance: `POST /clearance` 的响应体，可换成响应替身以模拟非 JSON；None 表示服务不可达
    :param page: 重取页面时返回的响应；None 表示请求失败
    :param request_id: 解盾响应头里的服务请求标识
    """

    def __init__(
        self,
        index: Optional[dict[str, Any]] = None,
        clearance: Optional[Any] = None,
        page: Optional[_FakeHttpResponse] = None,
        request_id: str = "",
    ) -> None:
        """
        保存各端点的预设响应与调用记录。

        :param index: `GET /` 的 JSON 响应体；None 表示服务不可达
        :param clearance: `POST /clearance` 的响应体，可换成响应替身以模拟非 JSON；None 表示服务不可达
        :param page: 重取页面时返回的响应；None 表示请求失败
        :param request_id: 解盾响应头里的服务请求标识
        """
        self.index = index
        self.clearance = clearance
        self.page = page
        self.request_id = request_id
        self.posts: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
        self.index_gets: list[tuple[dict[str, Any], str]] = []
        self.page_gets: list[tuple[dict[str, Any], str]] = []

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
                if stub.clearance is None:
                    return None
                if isinstance(stub.clearance, _FakeHttpResponse):
                    return stub.clearance
                return _FakeHttpResponse(
                    payload=stub.clearance, headers={"X-Request-Id": stub.request_id},
                )

            def get_res(self, url: str, **_: Any) -> Optional[_FakeHttpResponse]:
                """
                记录 GET 并按地址返回身份或页面响应。

                :param url: 请求地址
                :return: 预设的响应对象
                """
                if url == f"{_CFSOLVE_ENDPOINT}/":
                    stub.index_gets.append((kwargs, url))
                    return _FakeHttpResponse(payload=stub.index) if stub.index is not None else None
                stub.page_gets.append((kwargs, url))
                return stub.page

        return _Request()


class _LogSpy:
    """
    记录适配器日志级别与消息，替代关闭了 propagate 的项目日志器。
    """

    def __init__(self) -> None:
        """
        初始化空的日志记录。
        """
        self.records: list[tuple[str, str]] = []

    def debug(self, message: str) -> None:
        """
        记录调试日志。

        :param message: 日志消息
        """
        self.records.append(("debug", message))

    def info(self, message: str) -> None:
        """
        记录信息日志。

        :param message: 日志消息
        """
        self.records.append(("info", message))

    def warning(self, message: str) -> None:
        """
        记录告警日志。

        :param message: 日志消息
        """
        self.records.append(("warning", message))

    def error(self, message: str) -> None:
        """
        记录错误日志。

        :param message: 日志消息
        """
        self.records.append(("error", message))

    def messages(self, level: str) -> list[str]:
        """
        返回指定级别的日志消息。

        :param level: 日志级别
        :return: 该级别的全部消息，按记录顺序
        """
        return [message for recorded_level, message in self.records if recorded_level == level]


@pytest.fixture
def cfsolve_backend(
    monkeypatch: pytest.MonkeyPatch, settings_reader: _Settings,
) -> _Settings:
    """
    把运行配置固定到 cfsolve 后端，并让两个模块共用同一份配置读取。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :param settings_reader: 适配器的配置读取替身
    :return: 已填入 cfsolve 默认配置的读取器
    """
    settings_reader.values.update(
        {
            "BROWSER_EMULATION": "cfsolve",
            "CFSOLVE_URL": _CFSOLVE_ENDPOINT,
            "CFSOLVE_TOKEN": "bearer-token",
            "CFSOLVE_PROFILE": "chrome-158-windows",
            "CFSOLVE_MAX_TIMEOUT": 0,
            "PROXY": None,
        }
    )
    monkeypatch.setattr("app.adapters.network.browser.get_runtime_setting", settings_reader)
    return settings_reader


@pytest.fixture
def cfsolve_logs(monkeypatch: pytest.MonkeyPatch) -> _LogSpy:
    """
    用记录器替换适配器日志器，断言失败日志携带的诊断字段。

    :param monkeypatch: pytest 提供的可撤销替换工具
    :return: 已挂到适配器上的日志记录器
    """
    spy = _LogSpy()
    monkeypatch.setattr("app.adapters.network.cfsolve.logger", spy)
    monkeypatch.setattr("app.adapters.network.browser.logger", spy)
    return spy


def _clearance_body(cookie_header: str = "cf_clearance=fresh; __cf_bm=bm-1",
                    user_agent: str = _SOLVED_USER_AGENT) -> dict[str, Any]:
    """
    构造一次成功解盾的响应体。

    :param cookie_header: 服务返回的 Cookie 请求头文本
    :param user_agent: 服务返回的解盾身份
    :return: 成功响应体
    """
    return {
        "cf_clearance": "fresh",
        "cookies": [{"name": "cf_clearance", "value": "fresh"}],
        "cookie_header": cookie_header,
        "profile": "chrome-158-windows",
        "user_agent": user_agent,
        "proxy_host": "direct",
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
    return {"error": {"code": code, "message": "服务消息", "retryable": retryable, "details": details}}


def test_cfsolve_page_source_refetches_with_clearance_identity_and_proxy(
    cfsolve_backend: _Settings,
) -> None:
    """
    解盾成功后用同一出口与解盾身份重取，Cookie 按名去重且服务值覆盖站点旧值。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_clearance_body(),
        page=_FakeHttpResponse(text="<html>private</html>"),
    )
    page = _FakePage()
    context = _FakeContext([page])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/torrents.php",
            cookies="uid=1; cf_clearance=stale",
            ua="site-ua",
            timeout=10,
            require_login=True,
            use_proxy=False,
        )

    assert source == "<html>private</html>"
    launch_context.assert_not_called()
    _, clearance_url, payload = http.posts[0]
    assert clearance_url == f"{_CFSOLVE_ENDPOINT}/clearance"
    assert payload["url"] == "https://site.example.com/torrents.php"
    assert payload["proxy"] == "direct"
    assert payload["profile"] == "chrome-158-windows"
    # 站点超时 10 秒低于服务端下限，按 35000 毫秒钳制
    assert payload["max_timeout"] == 35000
    request_kwargs, refetch_url = http.page_gets[0]
    assert refetch_url == "https://site.example.com/torrents.php"
    assert request_kwargs["headers"]["User-Agent"] == _SOLVED_USER_AGENT
    cookie_header = request_kwargs["headers"]["Cookie"]
    assert cookie_header.count("cf_clearance") == 1
    assert "cf_clearance=fresh" in cookie_header
    assert "uid=1" in cookie_header
    assert request_kwargs["proxies"] == {"http": None, "https": None}


def test_cfsolve_page_source_passes_bearer_token() -> None:
    """
    配置了 Bearer token 时解盾与身份查询都带上鉴权头。
    """
    settings = _Settings(
        BROWSER_EMULATION="cfsolve",
        CFSOLVE_URL=_CFSOLVE_ENDPOINT,
        CFSOLVE_TOKEN="bearer-token",
        CFSOLVE_PROFILE="chrome-158-windows",
        CFSOLVE_MAX_TIMEOUT=0,
        PROXY=None,
    )
    http = _CfSolveHttp(
        index=_INDEX_BODY, clearance=_clearance_body(), page=_FakeHttpResponse(text="<html/>"),
    )

    with patch("app.adapters.network.cfsolve.get_runtime_setting", settings), patch(
        "app.adapters.network.browser.get_runtime_setting", settings,
    ), patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ):
        PlaywrightHelper().get_page_source(url="https://site.example.com/", timeout=10)

    assert http.index_gets[0][0]["headers"]["Authorization"] == "Bearer bearer-token"
    assert http.posts[0][0]["headers"]["Authorization"] == "Bearer bearer-token"


@pytest.mark.parametrize("require_login", [False, None])
def test_cfsolve_page_source_serves_public_page_without_refetch(
    cfsolve_backend: _Settings, require_login: Optional[bool],
) -> None:
    """
    公开站点当前无盾且服务带回页面时直接交付那一份，不发第二次请求。

    这次重取是整条流程里唯一没有 clearance 的请求，它自己会被再次挑战；`require_login`
    省略与显式为 False 的含义相同，都是调用方不需要登录态页面。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body(
            "not_a_challenge_page",
            upstream_status=200,
            request_id="rid-open",
            page={
                "url": "https://site.example.com/",
                "status": 200,
                "html": "<html>open</html>",
                "truncated": False,
                "html_bytes": 18,
            },
        ),
        page=_FakeHttpResponse(text="<html>refetched</html>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10, require_login=require_login,
        )

    assert source == "<html>open</html>"
    launch_context.assert_not_called()
    # 身份查询一次、解盾一次，之后没有第二次页面请求
    assert len(http.index_gets) + len(http.posts) + len(http.page_gets) == 2
    assert not http.page_gets


def test_cfsolve_page_source_refetches_site_cookies_when_page_is_not_challenged(
    cfsolve_backend: _Settings,
) -> None:
    """
    需要登录态时即使服务带回无盾页面也重取：带回的是未登录视角，不能当交付物。

    重取带解盾身份与站点 cookie，不掺 clearance；断言请求头里的身份与 cookie 合并结果。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body(
            "not_a_challenge_page",
            upstream_status=200,
            request_id="rid-open",
            page={"url": "https://site.example.com/", "status": 200, "html": "<html>guest</html>"},
        ),
        page=_FakeHttpResponse(text="<html>private</html>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1; cf_clearance=stale", timeout=10,
            require_login=True,
        )

    assert source == "<html>private</html>"
    launch_context.assert_not_called()
    request_kwargs, refetch_url = http.page_gets[0]
    assert refetch_url == "https://site.example.com/"
    assert request_kwargs["headers"]["User-Agent"] == _SOLVED_USER_AGENT
    assert request_kwargs["headers"]["Cookie"] == "uid=1; cf_clearance=stale"


def test_cfsolve_page_source_refetches_when_service_returns_no_page(
    cfsolve_backend: _Settings,
) -> None:
    """
    老版服务确认无盾但不带回页面时，退化为只带站点 cookie 与解盾身份的重取。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body("not_a_challenge_page", upstream_status=200, request_id="rid-open"),
        page=_FakeHttpResponse(text="<html>open</html>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10, require_login=False,
        )

    assert source == "<html>open</html>"
    launch_context.assert_not_called()
    request_kwargs, refetch_url = http.page_gets[0]
    assert refetch_url == "https://site.example.com/"
    assert request_kwargs["headers"]["Cookie"] == "uid=1"
    assert request_kwargs["headers"]["User-Agent"] == _SOLVED_USER_AGENT


def test_cfsolve_page_source_stops_when_upstream_rejects_without_challenge(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    无盾但上游非 2xx 时返回空且不启动浏览器，告警带源站状态码与请求标识。

    公开页快路径只认 2xx：源站拒绝了服务的出口，带回的页面不是交付物，也不重取、不回退。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body(
            "not_a_challenge_page",
            upstream_status=404,
            request_id="rid-404",
            proxy_host="direct",
            page={"url": "https://site.example.com/", "status": 404, "html": "<html>404</html>"},
        ),
        page=_FakeHttpResponse(text="<html>open</html>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10, require_login=False,
        )

    assert source is None
    launch_context.assert_not_called()
    assert not http.page_gets
    warnings = cfsolve_logs.messages("warning")
    assert any("404" in message and "rid-404" in message for message in warnings)


def test_cfsolve_page_source_does_not_fall_back_after_unknown_submit(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    「已提交但结果未知」直接失败：不回退浏览器，避免把登录或提交表单再发一次。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body(
            "clearance_submit_unknown", retryable=False, stage="clearance", request_id="rid-unknown",
        ),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10,
        )

    assert source is None
    launch_context.assert_not_called()
    assert not http.page_gets
    errors = cfsolve_logs.messages("error")
    assert any("clearance_submit_unknown" in message and "rid-unknown" in message for message in errors)


def test_cfsolve_page_source_serves_truncated_page_as_is(cfsolve_backend: _Settings) -> None:
    """
    服务带回的页面被截断时仍按原样交付：截断是服务端行为，宿主不二次裁剪。
    """
    html = "<html>" + "x" * 4096
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body(
            "not_a_challenge_page",
            upstream_status=200,
            page={"url": "https://site.example.com/", "status": 200, "html": html,
                  "truncated": True, "html_bytes": 31457280},
        ),
        page=_FakeHttpResponse(text="<html>refetched</html>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ):
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", timeout=10, require_login=False,
        )

    assert source == html
    assert not http.page_gets


def test_cfsolve_page_source_requests_the_service_page(cfsolve_backend: _Settings) -> None:
    """
    解盾请求始终带 `include_response: true`，公开页快路径依赖服务把页面带回来。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY, clearance=_clearance_body(), page=_FakeHttpResponse(text="<html/>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ):
        PlaywrightHelper().get_page_source(url="https://site.example.com/", timeout=10)

    assert http.posts[0][2]["include_response"] is True


def test_cfsolve_page_source_falls_back_for_retryable_code(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    可重试错误码回退浏览器仿真，并沿用入参 Cookie 与浏览器标识。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body(
            "queue_full", retryable=True, request_id="rid-queue", queue_depth=32,
        ),
    )
    page = _FakePage()
    context = _FakeContext([page])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/",
            cookies="uid=1",
            ua="site-ua",
            timeout=10,
        )

    assert source == "<html>ok</html>"
    launch_context.assert_called_once_with(headless=False, user_agent="site-ua", proxies=None)
    assert page.headers == {"cookie": "uid=1"}
    assert any("queue_full" in message and "rid-queue" in message
               for message in cfsolve_logs.messages("warning"))


def test_cfsolve_page_source_falls_back_when_service_is_unreachable(
    cfsolve_backend: _Settings,
) -> None:
    """
    服务不可达（请求无响应或非 JSON）时回退浏览器仿真。
    """
    http = _CfSolveHttp(index=_INDEX_BODY, clearance=None)
    context = _FakeContext([_FakePage()])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", ua="site-ua", timeout=10,
        )

    assert source == "<html>ok</html>"
    launch_context.assert_called_once()


@pytest.mark.parametrize(
    ("overrides", "expected_debug"),
    [
        ({"CFSOLVE_URL": None}, "CFSOLVE_URL"),
        ({"CFSOLVE_PROFILE": None}, "CFSOLVE_PROFILE"),
        ({"CFSOLVE_PROFILE": "   "}, "CFSOLVE_PROFILE"),
    ],
)
def test_cfsolve_page_source_skips_unconfigured_backend(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
    overrides: dict[str, Any], expected_debug: str,
) -> None:
    """
    服务地址或 profile 为空时视为未配置，静默跳过并沿用浏览器流程。
    """
    cfsolve_backend.values.update(overrides)
    http = _CfSolveHttp(index=_INDEX_BODY, clearance=_clearance_body())
    context = _FakeContext([_FakePage()])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", ua="site-ua", timeout=10,
        )

    assert source == "<html>ok</html>"
    launch_context.assert_called_once()
    assert not http.posts
    assert not http.index_gets
    assert not cfsolve_logs.messages("warning")
    assert any(expected_debug in message for message in cfsolve_logs.messages("debug"))


def test_cfsolve_page_source_discards_ua_mismatch(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    解盾交回的 UA 与查询到的解盾身份不逐字相等时丢弃结果并发错误日志。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_clearance_body(user_agent="other-ua"),
        page=_FakeHttpResponse(text="<html>private</html>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10,
        )

    assert source is None
    launch_context.assert_not_called()
    assert not http.page_gets
    assert any("UA" in message for message in cfsolve_logs.messages("error"))


def test_cfsolve_page_source_stops_when_refetch_hits_challenge(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    解盾后重取仍命中挑战页时告警带 code、出口与请求标识，并返回空。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_clearance_body(),
        request_id="rid-solved",
        page=_FakeHttpResponse(
            status_code=403,
            headers={"cf-mitigated": "challenge"},
            text="<html><head><title>Just a moment...</title></head></html>",
        ),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10,
        )

    assert source is None
    launch_context.assert_not_called()
    warnings = cfsolve_logs.messages("warning")
    assert any(
        "refetch_challenged" in message and "direct" in message and "rid-solved" in message
        for message in warnings
    )


def test_cfsolve_action_opens_login_with_service_cookies_and_solved_identity(
    cfsolve_backend: _Settings,
) -> None:
    """
    受控登录先由 cfsolve 解盾，浏览器上下文只带服务返回的 Cookie 与解盾身份，由回调提交登录表单。

    站点此时只有用户名密码，入参 Cookie 不得混进登录页；回调产出的 Cookie 与 UA 可被后续请求使用。
    """
    http = _CfSolveHttp(index=_INDEX_BODY, clearance=_clearance_body())
    page = _FakePage()
    # 登录成功后站点下发的会话 Cookie，由回调从上下文读出。
    session_cookies = [{"name": "uid", "value": "9"}, {"name": "pass", "value": "abc"}]
    context = _FakeContext([page], cookies=session_cookies)
    page.context = context
    launch_user_agent = [_SOLVED_USER_AGENT]
    page.evaluate = lambda expression, *args, **kwargs: (
        launch_user_agent[0] if "navigator.userAgent" in expression else {"ok": True}
    )

    def login(current_page: _FakePage) -> tuple[str, str]:
        """
        模拟登录回调：提交表单后从上下文读取 Cookie 与页面 UA，与真实回调读取方式一致。
        """
        current_page.fill('input[name="username"]', "moviepilot")
        current_page.click('input[type="submit"]')
        return (
            CookieHelper.parse_cookies(current_page.context.cookies()),
            CookieHelper._page_user_agent(current_page),
        )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=login,
            cookies="uid=1; cf_clearance=stale",
            ua="site-ua",
            timeout=10,
            use_proxy=False,
        )

    # 回调产出的 Cookie 是在解盾身份上下文里取得的，返回的 UA 就是解盾身份 UA。
    assert result == ("uid=9; pass=abc; ", _SOLVED_USER_AGENT)
    launch_context.assert_called_once_with(
        headless=False, user_agent=_SOLVED_USER_AGENT, proxies=None,
    )
    # 登录前没有站点 cookie 可合并：请求头只含服务返回的 clearance，不带入参里的站点 Cookie。
    assert page.headers == {"cookie": "cf_clearance=fresh; __cf_bm=bm-1"}
    assert page.loaded_url == "https://site.example.com/login.php"
    assert page.fills == [('input[name="username"]', "moviepilot")]
    _, clearance_url, payload = http.posts[0]
    assert clearance_url == f"{_CFSOLVE_ENDPOINT}/clearance"
    assert payload["url"] == "https://site.example.com/login.php"
    assert payload["proxy"] == "direct"
    assert payload["profile"] == "chrome-158-windows"


@pytest.mark.parametrize(
    "overrides",
    [
        {"CFSOLVE_URL": None},
        {"CFSOLVE_PROFILE": None},
    ],
)
def test_cfsolve_action_keeps_browser_when_unconfigured(
    cfsolve_backend: _Settings, overrides: dict[str, Any],
) -> None:
    """
    未配置服务地址或 profile 时受控登录沿用浏览器，沿用入参 Cookie 与浏览器标识，不向服务发请求。
    """
    cfsolve_backend.values.update(overrides)
    http = _CfSolveHttp(index=_INDEX_BODY, clearance=_clearance_body())
    page = _FakePage()
    context = _FakeContext([page])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=lambda current_page: current_page.loaded_url,
            cookies="uid=1",
            ua="site-ua",
            timeout=10,
        )

    assert result == "https://site.example.com/login.php"
    launch_context.assert_called_once_with(headless=False, user_agent="site-ua", proxies=None)
    assert page.headers == {"cookie": "uid=1"}
    assert not http.index_gets
    assert not http.posts


def test_cfsolve_action_falls_back_to_browser_for_retryable_failure(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    可重试的解盾失败回退浏览器登录，沿用入参 Cookie 与浏览器标识，告警带 code 与请求标识。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body("queue_full", retryable=True, request_id="rid-queue"),
    )
    page = _FakePage()
    context = _FakeContext([page])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=lambda current_page: current_page.loaded_url,
            cookies="uid=1",
            ua="site-ua",
            timeout=10,
        )

    assert result == "https://site.example.com/login.php"
    launch_context.assert_called_once_with(headless=False, user_agent="site-ua", proxies=None)
    assert page.headers == {"cookie": "uid=1"}
    assert any("queue_full" in message and "rid-queue" in message
               for message in cfsolve_logs.messages("warning"))


def test_cfsolve_action_does_not_fall_back_after_unknown_submit(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    「已提交但结果未知」是终局失败：不启动浏览器、不执行登录回调，避免把登录表单再提交一次。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body("clearance_submit_unknown", request_id="rid-unknown"),
    )
    callback_calls: list[str] = []
    page = _FakePage()
    context = _FakeContext([page])

    def login(_page: _FakePage) -> str:
        """
        记录回调被调用；本用例断言它从未发生。
        """
        callback_calls.append("submitted")
        return "submitted"

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=login,
            timeout=10,
        )

    assert result is None
    launch_context.assert_not_called()
    assert callback_calls == []
    errors = cfsolve_logs.messages("error")
    assert any("clearance_submit_unknown" in message and "rid-unknown" in message
               for message in errors)
    assert not cfsolve_logs.messages("warning")


def test_cfsolve_action_does_not_fall_back_on_configuration_error(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    配置类错误是终局失败：不启动浏览器、不执行登录回调，错误日志带 code 与请求标识。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body("unauthorized", request_id="rid-auth"),
    )
    callback_calls: list[str] = []
    context = _FakeContext([_FakePage()])

    def login(_page: _FakePage) -> str:
        """
        记录回调被调用；本用例断言它从未发生。
        """
        callback_calls.append("submitted")
        return "submitted"

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=login,
            timeout=10,
        )

    assert result is None
    launch_context.assert_not_called()
    assert callback_calls == []
    assert any("unauthorized" in message and "rid-auth" in message
               for message in cfsolve_logs.messages("error"))


def test_cfsolve_action_does_not_fall_back_on_ua_mismatch(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    解盾交回的 UA 与解盾身份不逐字相等时丢弃本次解盾，不启动浏览器也不执行回调。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_clearance_body(user_agent="other-ua"),
        request_id="rid-mismatch",
    )
    callback_calls: list[str] = []
    context = _FakeContext([_FakePage()])

    def login(_page: _FakePage) -> str:
        """
        记录回调被调用；本用例断言它从未发生。
        """
        callback_calls.append("submitted")
        return "submitted"

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=login,
            timeout=10,
        )

    assert result is None
    launch_context.assert_not_called()
    assert callback_calls == []
    assert any("UA" in message and "rid-mismatch" in message
               for message in cfsolve_logs.messages("error"))


def test_cfsolve_action_opens_login_page_with_identity_when_not_challenged(
    cfsolve_backend: _Settings,
) -> None:
    """
    服务确认登录页无盾时仍由浏览器登录，但浏览器标识必须是解盾身份。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body("not_a_challenge_page", upstream_status=200, request_id="rid-open"),
    )
    page = _FakePage()
    context = _FakeContext([page])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        result = PlaywrightHelper().action(
            url="https://site.example.com/login.php",
            callback=lambda current_page: current_page.loaded_url,
            ua="site-ua",
            timeout=10,
        )

    assert result == "https://site.example.com/login.php"
    launch_context.assert_called_once_with(headless=False, user_agent=_SOLVED_USER_AGENT, proxies=None)
    assert page.headers is None


def test_cfsolve_page_source_falls_back_when_response_is_not_json(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    服务响应不是约定的 JSON 时按后端故障处理，回退浏览器仿真并告警含错误码。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_FakeHttpResponse(status_code=200, text="<html>not json</html>"),
    )
    context = _FakeContext([_FakePage()])

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context", return_value=context,
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", ua="site-ua", timeout=10,
        )

    assert source == "<html>ok</html>"
    launch_context.assert_called_once()
    assert any("invalid_response" in message for message in cfsolve_logs.messages("warning"))


def test_cfsolve_page_source_stops_on_configuration_error(
    cfsolve_backend: _Settings, cfsolve_logs: _LogSpy,
) -> None:
    """
    配置类错误直接失败并记错误日志：重发与回退都不会有别的结果。
    """
    http = _CfSolveHttp(
        index=_INDEX_BODY,
        clearance=_error_body("unauthorized", retryable=False, request_id="rid-auth"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ) as launch_context:
        source = PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10,
        )

    assert source is None
    launch_context.assert_not_called()
    assert any("unauthorized" in message and "rid-auth" in message
               for message in cfsolve_logs.messages("error"))


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (45, 45000),
        (600, 180000),
    ],
)
def test_cfsolve_page_source_maps_configured_solve_timeout(
    cfsolve_backend: _Settings, configured: int, expected: int,
) -> None:
    """
    配置的单次解盾上限优先于站点超时，并钳制在服务端区间内。
    """
    cfsolve_backend.values["CFSOLVE_MAX_TIMEOUT"] = configured
    http = _CfSolveHttp(
        index=_INDEX_BODY, clearance=_clearance_body(), page=_FakeHttpResponse(text="<html/>"),
    )

    with patch("app.adapters.network.cfsolve.RequestUtils", http), patch.object(
        PlaywrightHelper, "_PlaywrightHelper__launch_cloakbrowser_context",
    ):
        PlaywrightHelper().get_page_source(
            url="https://site.example.com/", cookies="uid=1", timeout=10,
        )

    assert http.posts[0][2]["max_timeout"] == expected
