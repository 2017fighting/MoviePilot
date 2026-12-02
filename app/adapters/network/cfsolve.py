"""
cfsolve 仿真后端的出网调用、代理解析、凭证合并与失败分流判定。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, cast
from urllib.parse import urlparse

from app.adapters.network.cloudflare import under_challenge
from app.adapters.network.http import RequestUtils, cookie_parse
from app.runtime.log import logger
from app.runtime.settings import get_runtime_setting

# cfsolve 契约 §16 接受的四类代理协议，以及缺端口时按协议补的默认端口。
_PROXY_DEFAULT_PORTS = {"http": 80, "https": 443, "socks5": 1080, "socks5h": 1080}
# 请求库形状的代理配置键，按「先 https 后 http」取值。
_REQUESTS_PROXY_KEYS = ("https", "http")
_CLEARANCE_PATH = "/clearance"
# 无盾分支带回的页面在错误明细里的键，契约 §9。
_PAGE_DETAILS_KEY = "page"
# 服务端 `max_timeout` 的钳制区间与排队预算，契约 §2.3 与 §14。
_MIN_SOLVE_TIMEOUT_MS = 35000
_MAX_SOLVE_TIMEOUT_MS = 180000
_QUEUE_BUDGET_SECONDS = 30
_HTTP_BUDGET_MARGIN_SECONDS = 5
# 解盾走直连时的出口约束，ADR-0001 D10：只在该约束成立时解盾结果才可用于本端重取。
_DIRECT_EGRESS_NOTE = "直连出口是 cfsolve 服务主机的出口，仅当服务与宿主同出口时成立"
# 契约 §11 里已经提交了 clearance 表单、结果未知的错误码：绝不能回退或重发。
_SUBMIT_UNKNOWN_CODE = "clearance_submit_unknown"
# 无盾分支的错误码：服务确认页面不是挑战页。
_NOT_CHALLENGED_CODE = "not_a_challenge_page"
# 服务未返回可用 JSON 或本端请求失败时，本地生成的可重试错误码。
_UNREACHABLE_CODE = "service_unreachable"
# 服务响应形状不符合契约时的本地错误码。
_INVALID_RESPONSE_CODE = "invalid_response"
# 后端未配置（服务地址或 profile 缺失）时的本地错误码。
_UNCONFIGURED_CODE = "not_configured"
# 重取阶段的本地错误码：解盾已成功，失败发生在随后那次取页面。
_REFETCH_CHALLENGED_CODE = "refetch_challenged"
_REFETCH_UNREACHABLE_CODE = "refetch_unreachable"


@dataclass(frozen=True, slots=True)
class CfSolveIdentity:
    """
    解盾身份：一个 profile 名以及它逐字对应的 User-Agent。

    :param profile: profile 名，解盾请求按它显式点名
    :param user_agent: 该 profile 每次解盾发出的 User-Agent
    """

    profile: str
    user_agent: str


@dataclass(frozen=True, slots=True)
class ClearanceSolution:
    """
    一次解盾交回的 clearance 凭证，只在本次页面读取内有效。

    :param cf_clearance: `cf_clearance` cookie 的值
    :param cookie_header: 可直接塞进 `Cookie:` 头的 `name=value; name=value` 串
    """

    cf_clearance: str
    cookie_header: str


@dataclass(frozen=True, slots=True)
class CfSolvePage:
    """
    cfsolve 服务在停下解盾时手里那份页面的快照，契约 §7.3 的 `Page`。

    :param url: 服务最终停留的地址；无盾分支上就是解盾请求用的那个地址
    :param status: 源站对那次响应的状态码，可能是 4xx/5xx
    :param html: 那份响应的 HTML 正文
    :param truncated: 服务是否已按 2 MiB 字符上限截断正文；截断是服务端行为，宿主不再二次裁剪，
        截断的页面仍按原样交付
    """

    url: str
    status: int
    html: str
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class CfSolveResult:
    """
    一次 cfsolve 调用（身份查询或解盾）的结果，带出失败分流与核对所需的字段。

    :param ok: 本次调用是否成功
    :param code: 服务返回的错误码，或本地生成的服务不可达/响应异常码；成功时为空串
    :param retryable: 服务声明的「原样重发有可能成功」，本地不可达类错误按可重试处理
    :param retry_with: 服务声明的重试指示；成功或未给出时为空串
    :param request_id: 服务请求标识，供与服务端日志对齐
    :param user_agent: 解盾身份；身份查询成功时为 profile 的 User-Agent
    :param proxy_host: 服务回显的脱敏出口，供核对出口是否一致
    :param solution: 解盾成功时的 clearance 凭证；失败或身份查询时为 None
    :param upstream_status: 无盾分支的源站状态码；其他情形为 None
    :param page: 服务随 `not_a_challenge_page` 带回的无盾页面；未请求、老版服务未带回或其他情形时为 None。
        宿主只对不需要登录态的页面读取直接交付它，不自己做任何裁剪
    :param turnstile: 解 token 版盾成功时的 turnstile token；其他情形为 None
    """

    ok: bool
    code: str = ""
    retryable: bool = False
    retry_with: str = ""
    request_id: str = ""
    user_agent: str = ""
    proxy_host: str = ""
    solution: Optional[ClearanceSolution] = None
    upstream_status: Optional[int] = None
    page: Optional[CfSolvePage] = None
    turnstile: Optional["TurnstileSolution"] = None


def should_fallback_to_browser(result: CfSolveResult) -> bool:
    """
    按错误码与 `retryable` 判定失败是否应回退浏览器仿真。

    分流不按 HTTP 状态类：5xx 里既有该回退的服务故障，也有绝不能重发的
    `clearance_submit_unknown`（clearance 表单已经提交出去，回退等于再提交一次）。

    :param result: cfsolve 调用结果
    :return: 应回退浏览器仿真时返回 True；成功、须直接失败或不可重发时返回 False
    """
    if result.ok:
        return False
    if result.code == _SUBMIT_UNKNOWN_CODE:
        return False
    return result.retryable


def _strip_credentials(proxy_url: str) -> str:
    """
    去掉代理串里的凭据，只保留协议、主机与端口。

    :param proxy_url: 形如 `scheme://[user:pass@]host:port` 的代理串
    :return: 不含凭据的代理串，供日志与告警核对出口
    """
    scheme, separator, rest = proxy_url.partition("://")
    if not separator:
        return proxy_url
    _, _, host_port = rest.rpartition("@")
    return f"{scheme}://{host_port}"


def _normalize_proxy_url(value: str) -> Optional[str]:
    """
    把配置里的代理串规范成 cfsolve 契约要求的形态。

    凭据若已是百分号编码形态则原样拼回，不再编码一次；无法解析时返回 None，
    由调用方把原值交给服务拒绝（服务对协议与端口有自己的校验）。

    :param value: 配置或调用方给出的代理串
    :return: 形如 `scheme://[user:pass@]host:port` 的代理串；空值或无法解析时为 None
    """
    text = (value or "").strip()
    if not text:
        return None
    candidate = text if "://" in text else f"http://{text}"
    parsed = urlparse(candidate)
    scheme = (parsed.scheme or "http").lower()
    if scheme not in _PROXY_DEFAULT_PORTS:
        return None
    try:
        host = parsed.hostname or ""
        port = parsed.port or _PROXY_DEFAULT_PORTS[scheme]
    except ValueError:
        return None
    if not host:
        return None
    userinfo = ""
    if parsed.username is not None:
        userinfo = parsed.username
        if parsed.password is not None:
            userinfo = f"{userinfo}:{parsed.password}"
        userinfo = f"{userinfo}@"
    return f"{scheme}://{userinfo}{host}:{port}"


def _with_browser_credentials(proxy_url: str, username: Any, password: Any) -> str:
    """
    把浏览器形状里同级声明的凭据拼回代理串。

    这类凭据来自 URL 解析，已是百分号编码形态，原样使用。

    :param proxy_url: 已规范的代理串
    :param username: 浏览器形状的代理用户名；None 表示未声明
    :param password: 浏览器形状的代理密码；None 表示未声明
    :return: 带凭据的代理串；已有凭据或未声明用户名时原样返回
    """
    scheme, separator, rest = proxy_url.partition("://")
    if not separator or not username or "@" in rest:
        return proxy_url
    userinfo = str(username) if password is None else f"{username}:{password}"
    return f"{scheme}://{userinfo}@{rest}"


def resolve_proxy(proxies: Optional[dict[str, Any]], use_proxy: Optional[bool]) -> str:
    """
    解析解盾出口，产出 cfsolve 契约要求的代理串或直连哨兵。

    「站点是否使用代理」是三态的：False 是用户明确直连，不再回退全局设置；True 与 None
    都按入参形状解析。入参支持浏览器形状（`server` 加可选凭据）与请求库形状
    （`https`/`http`），两者都为空时才回退全局代理设置（它已包含 `HTTPS_PROXY`/
    `HTTP_PROXY` 环境变量），仍为空才直连。

    :param proxies: 调用方给出的代理配置；None 表示未指定
    :param use_proxy: 站点是否使用代理；False 表示明确直连，True 表示使用代理，None 表示未指定
    :return: 形如 `scheme://[user:pass@]host:port` 的代理串，或 `direct`
    """
    if use_proxy is False:
        logger.debug(f"站点明确不使用代理，cfsolve 走直连；{_DIRECT_EGRESS_NOTE}")
        return "direct"
    if proxies:
        server = proxies.get("server")
        if server:
            normalized = _normalize_proxy_url(str(server))
            if normalized is None:
                return str(server)
            return _with_browser_credentials(
                normalized, proxies.get("username"), proxies.get("password"),
            )
        for key in _REQUESTS_PROXY_KEYS:
            value = proxies.get(key)
            if value:
                return _normalize_proxy_url(str(value)) or str(value)
    global_proxies = get_runtime_setting("PROXY")
    if global_proxies:
        for key in _REQUESTS_PROXY_KEYS:
            value = global_proxies.get(key)
            if value:
                return _normalize_proxy_url(str(value)) or str(value)
    logger.debug(f"未配置任何代理，cfsolve 走直连；{_DIRECT_EGRESS_NOTE}")
    return "direct"


def service_endpoint() -> Optional[str]:
    """
    读取 cfsolve 服务地址，去掉空白与末尾斜杠。

    :return: 服务地址；未配置时返回 None
    """
    url = str(get_runtime_setting("CFSOLVE_URL") or "").strip().rstrip("/")
    return url or None


def profile_name() -> Optional[str]:
    """
    读取解盾身份名；空值视为未点名 profile。

    :return: profile 名；未配置时返回 None
    """
    profile = str(get_runtime_setting("CFSOLVE_PROFILE") or "").strip()
    return profile or None


def is_configured() -> bool:
    """
    判断 cfsolve 后端是否已配置，供调用方跳过未配置的后端。

    :return: 服务地址与解盾身份都点名时返回 True
    """
    return bool(service_endpoint() and profile_name())


def _request_headers() -> dict[str, str]:
    """
    构造调用 cfsolve 的请求头，可选地带上传 Bearer 令牌。

    :return: 含 JSON 内容类型与可选鉴权头的请求头
    """
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = str(get_runtime_setting("CFSOLVE_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _error_page(details: dict[str, Any]) -> Optional[CfSolvePage]:
    """
    从错误明细里取出服务带回的页面，缺字段或形状不对时视为没带回。

    :param details: 错误响应的 `details` 对象
    :return: 服务带回的页面快照；未带回时为 None
    """
    page = details.get(_PAGE_DETAILS_KEY)
    if not isinstance(page, dict):
        return None
    html = page.get("html")
    status = page.get("status")
    if not isinstance(html, str) or not isinstance(status, int) or isinstance(status, bool):
        return None
    return CfSolvePage(
        url=str(page.get("url") or ""),
        status=status,
        html=html,
        truncated=bool(page.get("truncated")),
    )


def _max_timeout_ms(timeout_seconds: int) -> int:
    """
    把站点超时映射为服务端毫秒预算并按契约钳制。

    :param timeout_seconds: 站点超时，单位为秒；配置了单次解盾上限时以它优先
    :return: 落在服务端 35000～180000 毫秒区间内的解盾预算
    """
    configured = int(get_runtime_setting("CFSOLVE_MAX_TIMEOUT", 0) or 0)
    seconds = int(configured or timeout_seconds or 60)
    return max(_MIN_SOLVE_TIMEOUT_MS, min(_MAX_SOLVE_TIMEOUT_MS, seconds * 1000))


def _http_timeout_seconds(max_timeout_ms: int) -> int:
    """
    按解盾预算与本端排队余量给出 HTTP 客户端超时。

    :param max_timeout_ms: 服务端实际生效的解盾预算，单位为毫秒
    :return: HTTP 客户端超时秒数，覆盖服务端排队预算与少量网络余量
    """
    return int(max_timeout_ms / 1000) + _QUEUE_BUDGET_SECONDS + _HTTP_BUDGET_MARGIN_SECONDS


def query_identity() -> CfSolveResult:
    """
    按配置的 profile 名向服务查询解盾身份。

    解盾后半段要逐字比对身份，所以解盾前必须先拿到它。查询失败分为两种：服务不可达或
    响应形状异常（可重试，调用方回退浏览器），以及 profile 不在服务可用列表（配置错误，
    调用方直接失败）。

    :return: 成功时带出 profile 的 User-Agent；失败时带出错误码与可重试性
    """
    endpoint = service_endpoint()
    profile = profile_name()
    if not endpoint or not profile:
        # 未配置是配置问题而不是后端故障：重发不会变好，不该被当成可重试。
        return CfSolveResult(ok=False, code=_UNCONFIGURED_CODE, retryable=False)
    response = RequestUtils(headers=_request_headers(), timeout=_QUEUE_BUDGET_SECONDS).get_res(f"{endpoint}/")
    data: Any = None
    if response is not None:
        try:
            data = response.json()
        except Exception:
            data = None
        finally:
            response.close()
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        logger.warning("cfsolve 身份查询失败：服务不可达或响应不是约定的 JSON")
        return CfSolveResult(ok=False, code=_UNREACHABLE_CODE, retryable=True)
    available: list[str] = []
    for item in data["profiles"]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name:
            continue
        available.append(name)
        if name != profile:
            continue
        user_agent = str(item.get("user_agent") or "")
        if user_agent:
            return CfSolveResult(ok=True, user_agent=user_agent)
    logger.error(f"cfsolve profile {profile} 不在服务可用列表内：{', '.join(available) or '无'}")
    return CfSolveResult(ok=False, code="unknown_profile", retryable=False)


def solve_clearance(url: str, proxy: str, timeout: int) -> CfSolveResult:
    """
    请求服务解一次 cookie 版盾，交回 clearance 凭证。

    请求始终带 `include_response: true`（契约 §6/§10）：公开站点当前无盾时服务在
    `not_a_challenge_page` 的明细里带回它已经抓下的那一份页面，宿主不必再发一次没有
    clearance 保护的请求。

    :param url: 要解盾的页面地址，也是随后重取使用的地址
    :param proxy: 已解析的解盾出口，契约要求的代理串或 `direct`
    :param timeout: 站点超时，单位为秒，用于推导解盾预算
    :return: 解盾结果；失败时带出服务错误码、request_id 与可重试性，无盾时还带出服务带回的页面
    """
    endpoint = service_endpoint()
    profile = profile_name()
    if not endpoint or not profile:
        return CfSolveResult(ok=False, code=_UNCONFIGURED_CODE, retryable=False)
    max_timeout_ms = _max_timeout_ms(timeout)
    payload = {
        "url": url,
        "proxy": proxy,
        "profile": profile,
        "max_timeout": max_timeout_ms,
        "include_response": True,
    }
    proxy_host = _strip_credentials(proxy)
    response = RequestUtils(
        headers=_request_headers(),
        timeout=_http_timeout_seconds(max_timeout_ms),
    ).post_res(url=f"{endpoint}{_CLEARANCE_PATH}", json=payload)
    if response is None:
        logger.warning(
            f"cfsolve 解盾请求失败：服务不可达（code={_UNREACHABLE_CODE}, proxy={proxy_host}）"
        )
        return CfSolveResult(ok=False, code=_UNREACHABLE_CODE, retryable=True)
    try:
        # 成功响应体不带 request_id，请求标识只在响应头上，诊断日志必须靠它对齐服务端。
        request_id = str((getattr(response, "headers", None) or {}).get("X-Request-Id") or "")
        try:
            data = response.json()
        except Exception:
            data = None
    finally:
        response.close()
    if not isinstance(data, dict):
        logger.warning(
            f"cfsolve 解盾响应不是约定的 JSON（code={_INVALID_RESPONSE_CODE}, "
            f"proxy={proxy_host}, request_id={request_id}）"
        )
        return CfSolveResult(
            ok=False, code=_INVALID_RESPONSE_CODE, retryable=True, request_id=request_id,
        )
    error = data.get("error")
    if isinstance(error, dict):
        details = error.get("details")
        details = details if isinstance(details, dict) else {}
        upstream_status = details.get("upstream_status")
        return CfSolveResult(
            ok=False,
            code=str(error.get("code") or ""),
            retryable=bool(error.get("retryable")),
            retry_with=str(details.get("retry_with") or ""),
            request_id=str(details.get("request_id") or request_id),
            proxy_host=str(details.get("proxy_host") or ""),
            upstream_status=upstream_status if isinstance(upstream_status, int) else None,
            page=_error_page(details),
        )
    cookie_header = str(data.get("cookie_header") or "")
    cf_clearance = str(data.get("cf_clearance") or "")
    user_agent = str(data.get("user_agent") or "")
    if not cookie_header or not cf_clearance or not user_agent:
        logger.warning(
            f"cfsolve 解盾响应缺少 clearance 或解盾身份（code={_INVALID_RESPONSE_CODE}, "
            f"proxy={proxy_host}, request_id={request_id}）"
        )
        return CfSolveResult(
            ok=False, code=_INVALID_RESPONSE_CODE, retryable=True, request_id=request_id,
        )
    return CfSolveResult(
        ok=True,
        request_id=request_id,
        user_agent=user_agent,
        proxy_host=str(data.get("proxy_host") or ""),
        solution=ClearanceSolution(cf_clearance=cf_clearance, cookie_header=cookie_header),
    )


def is_not_challenged(result: CfSolveResult) -> bool:
    """
    判断服务是否确认页面当前没有 cookie 版盾。

    :param result: cfsolve 解盾结果
    :return: 错误码为 `not_a_challenge_page` 时返回 True
    """
    return not result.ok and result.code == _NOT_CHALLENGED_CODE


def merge_cookie_header(site_cookies: Optional[str], service_cookie_header: Optional[str]) -> str:
    """
    合并站点 cookie 与服务交回的 cookie 串。

    按 cookie 名去重，服务值覆盖站点同名项：站点 cookie 里常带一条过期 `cf_clearance`，
    同名两条时服务端通常取第一条，解盾就白做了。

    :param site_cookies: 调用方持有的站点 Cookie 请求头文本
    :param service_cookie_header: 解盾服务交回的 cookie 串
    :return: 去重后的 Cookie 请求头文本，服务值优先
    """
    merged: dict[str, str] = dict(cast(dict[str, str], cookie_parse(site_cookies or "")))
    merged.update(cast(dict[str, str], cookie_parse(service_cookie_header or "")))
    return "; ".join(f"{name}={value}" for name, value in merged.items())


def _requests_proxies(proxy: str) -> dict[str, Optional[str]]:
    """
    把解盾出口翻译成请求库的代理配置，保证重取与解盾走同一出口。

    直连时显式声明两个空代理项：请求库会用环境代理填补未出现的键，
    而站点级“不使用代理”是用户的明确选择，不能因此被改走 `HTTPS_PROXY`。

    :param proxy: 已解析的解盾出口
    :return: 请求库代理配置
    """
    if proxy == "direct":
        return {"http": None, "https": None}
    return {"http": proxy, "https": proxy}


def refetch_page(url: str, *, cookie_header: str, user_agent: str, proxy: str,
                 timeout: int, request_id: str) -> Optional[str]:
    """
    用解盾身份与同一出口重取页面。

    地址必须用解盾请求用的那个，而不是服务返回页面的最终地址：clearance 通常只在
    host-only 范围有效。重取仍命中挑战页特征时，这条告警是“解盾成功但请求失败”的
    唯一诊断信号，必须带出 code、代理与 request_id。

    :param url: 解盾请求用的页面地址
    :param cookie_header: 合并后的 Cookie 请求头文本
    :param user_agent: 解盾身份，重取必须逐字使用
    :param proxy: 已解析的解盾出口
    :param timeout: 请求超时，单位为秒
    :param request_id: 解盾请求的服务标识，用于与解盾服务日志对齐
    :return: 重取到的页面源码；重取失败或仍被挑战时返回 None
    """
    headers = {"User-Agent": user_agent}
    if cookie_header:
        headers["Cookie"] = cookie_header
    proxy_host = _strip_credentials(proxy)
    response = RequestUtils(
        headers=headers,
        proxies=_requests_proxies(proxy),
        timeout=timeout or 60,
    ).get_res(url)
    if response is None:
        logger.warning(
            f"cfsolve 解盾后重取未取到响应（code={_REFETCH_UNREACHABLE_CODE}, proxy={proxy_host}, "
            f"request_id={request_id}）"
        )
        return None
    try:
        status = int(getattr(response, "status_code", 0) or 0)
        page_headers = getattr(response, "headers", None) or {}
        text = getattr(response, "text", "") or ""
    finally:
        response.close()
    mitigated = str(page_headers.get("cf-mitigated") or "").lower()
    if "challenge" in mitigated or under_challenge(text):
        logger.warning(
            f"cfsolve 解盾后重取仍命中挑战页（code={_REFETCH_CHALLENGED_CODE}, proxy={proxy_host}, "
            f"request_id={request_id}）"
        )
        return None
    if status < 200 or status >= 400:
        logger.warning(
            f"cfsolve 解盾后重取被源站拒绝（code=upstream_status_{status}, proxy={proxy_host}, "
            f"request_id={request_id}）"
        )
        return None
    return text


# 解 turnstile 端点的路径，契约 §5。
_TURNSTILE_PATH = "/turnstile"
# 站点没有改名时 turnstile 组件生成 hidden input 所用的缺省字段名。
_DEFAULT_TURNSTILE_RESPONSE_FIELD = "cf-turnstile-response"


@dataclass(frozen=True, slots=True)
class TurnstileSolution:
    """
    一次解 token 版盾交回的 turnstile token，只对随后的那一次表单提交有效。

    :param token: turnstile token，原样交给站点，不 trim
    :param response_field_name: 提交表单时放 token 的字段名；调用方未点名时为缺省名
    """

    token: str
    response_field_name: str


def _solve_service_failure(
    response: Any, *, proxy: str, label: str,
) -> tuple[Optional[CfSolveResult], dict[str, Any], str]:
    """
    把解盾响应统一映射成失败结果或成功响应体。

    失败分流只看服务的 `code` 与 `retryable`，不看 HTTP 状态类：5xx 里既有该回退的服务
    故障，也有绝不能重发的码。响应为空、正文不是 JSON、或带 `error` 对象时返回失败结果，
    只有前两种在本函数记日志，服务给了 `code` 的失败由调用方按分流记日志；否则返回成功
    响应体与响应头上的请求标识。

    :param response: 统一请求工具交回的响应；None 表示服务不可达
    :param proxy: 本次解盾请求用的出口，只用于日志里脱敏后的核对
    :param label: 端点的中文名，用于失败日志
    :return: 失败结果、成功响应体与请求标识三元组；失败时后两项为空字典与空串
    """
    proxy_host = _strip_credentials(proxy)
    if response is None:
        logger.warning(
            f"cfsolve {label}请求失败：服务不可达（code={_UNREACHABLE_CODE}, proxy={proxy_host}）"
        )
        return CfSolveResult(ok=False, code=_UNREACHABLE_CODE, retryable=True), {}, ""
    try:
        # 成功响应体不带 request_id，请求标识只在响应头上，诊断日志必须靠它对齐服务端。
        request_id = str((getattr(response, "headers", None) or {}).get("X-Request-Id") or "")
        try:
            data = response.json()
        except Exception:
            data = None
    finally:
        response.close()
    if not isinstance(data, dict):
        logger.warning(
            f"cfsolve {label}响应不是约定的 JSON（code={_INVALID_RESPONSE_CODE}, "
            f"proxy={proxy_host}, request_id={request_id}）"
        )
        return (
            CfSolveResult(ok=False, code=_INVALID_RESPONSE_CODE, retryable=True, request_id=request_id),
            {},
            "",
        )
    error = data.get("error")
    if isinstance(error, dict):
        details = error.get("details")
        details = details if isinstance(details, dict) else {}
        upstream_status = details.get("upstream_status")
        # 服务给了 code 时不在这里记日志：按 code / retryable 的分流与日志归调用方。
        return (
            CfSolveResult(
                ok=False,
                code=str(error.get("code") or ""),
                retryable=bool(error.get("retryable")),
                retry_with=str(details.get("retry_with") or ""),
                request_id=str(details.get("request_id") or request_id),
                proxy_host=str(details.get("proxy_host") or ""),
                upstream_status=upstream_status if isinstance(upstream_status, int) else None,
            ),
            {},
            "",
        )
    return None, data, request_id


def solve_turnstile(
    url: str,
    *,
    html: Optional[str] = None,
    sitekey: Optional[str] = None,
    action: Optional[str] = None,
    cdata: Optional[str] = None,
    response_field_name: Optional[str] = None,
    proxy: str,
    timeout: int = 60,
) -> CfSolveResult:
    """
    请求服务解页面里的 turnstile widget，交回 turnstile token。

    调用方自带页面响应原始正文时按 `html` 页面来源交给服务，不再让服务自己 GET 一次；
    否则服务按 `navigate` 自己 GET `url`。`sitekey` / `action` / `cdata` 原样透传，服务只在
    同时收到 `sitekey` 时才采用 `action` / `cdata`，否则沿用页面第一个容器的值。
    `response_field_name` 不发给服务，只是随 token 一起带出，供调用方按站点改过的字段名提交。

    超时映射与错误映射与 `solve_clearance` 相同：按 `code` 与 `retryable` 分流，不按状态类。

    :param url: widget 所在页面的地址，必须与调用方实际请求的最终地址逐字一致
    :param html: 调用方拿到的页面响应原始正文；None 表示让服务自己导航
    :param sitekey: turnstile sitekey；None 表示沿用页面第一个容器上的值
    :param action: turnstile action；None 表示沿用容器上的值
    :param cdata: turnstile cdata；None 表示沿用容器上的值
    :param response_field_name: 提交表单时放 token 的字段名；None 或空白时用缺省名
    :param proxy: 已解析的解盾出口，契约要求的代理串或 `direct`
    :param timeout: 单次解盾上限，单位为秒，用于推导解盾预算
    :return: 解盾结果；成功时 `turnstile` 带出 token，失败时带出服务错误码、request_id 与可重试性
    """
    endpoint = service_endpoint()
    profile = profile_name()
    if not endpoint or not profile:
        return CfSolveResult(ok=False, code=_UNCONFIGURED_CODE, retryable=False)
    max_timeout_ms = _max_timeout_ms(timeout)
    payload: dict[str, Any] = {
        "url": url,
        "proxy": proxy,
        "profile": profile,
        "max_timeout": max_timeout_ms,
    }
    if html is None:
        payload["page_source"] = "navigate"
    else:
        payload["page_source"] = "html"
        payload["html"] = html
    for field, value in (("sitekey", sitekey), ("action", action), ("cdata", cdata)):
        if value:
            payload[field] = value
    response = RequestUtils(
        headers=_request_headers(),
        timeout=_http_timeout_seconds(max_timeout_ms),
    ).post_res(url=f"{endpoint}{_TURNSTILE_PATH}", json=payload)
    failure, data, request_id = _solve_service_failure(response, proxy=proxy, label="解 turnstile ")
    if failure is not None:
        return failure
    token = str(data.get("token") or "")
    user_agent = str(data.get("user_agent") or "")
    if not token or not user_agent:
        logger.warning(
            f"cfsolve 解 turnstile 响应缺少 token 或解盾身份（code={_INVALID_RESPONSE_CODE}, "
            f"proxy={_strip_credentials(proxy)}, request_id={request_id}）"
        )
        return CfSolveResult(ok=False, code=_INVALID_RESPONSE_CODE, retryable=True, request_id=request_id)
    return CfSolveResult(
        ok=True,
        request_id=request_id,
        user_agent=user_agent,
        proxy_host=str(data.get("proxy_host") or ""),
        turnstile=TurnstileSolution(
            token=token,
            response_field_name=(response_field_name or "").strip() or _DEFAULT_TURNSTILE_RESPONSE_FIELD,
        ),
    )


def identity() -> Optional[CfSolveIdentity]:
    """
    查询配置的 profile 对应的解盾身份，折叠成插件只需要的那两个字段。

    未配置、服务不可达或 profile 不在服务列表时返回 None，由调用方决定文案与回退；
    需要错误码做分流时改用 `query_identity`。

    :return: 解盾身份；未配置或查询失败时为 None
    """
    result = query_identity()
    if not result.ok:
        return None
    return CfSolveIdentity(profile=profile_name() or "", user_agent=result.user_agent)
