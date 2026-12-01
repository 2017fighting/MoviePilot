"""
插件可用的 Cloudflare 解盾门面：查询解盾身份、解析解盾出口、解 token 版盾与 cookie 版盾。

本模块只做惰性导入与直传，不定义类型、不代发请求、不做失败分流；结果类型与实现都在
`app.adapters.network.cfsolve`，这里只是再导出。门面不代发请求：插件必须用查询到的 UA
（`identity().user_agent` 或结果里的 `user_agent`）与代理（`proxy_url()`）自己发请求，并核对
结果里的 `proxy_host` 与本次实际出口一致；用别的 UA 或出口导致凭证失效不在门面责任内。
解出的 `cf_clearance` 与 turnstile token 都是一次性凭证，不写回配置、不进缓存。
身份查询有两个入口：`identity()` 把失败折叠成 None，`query_identity()` 原样带出错误码与可重试性，
需要按配置错误 / 服务不可达分流的插件用后者。
"""

from __future__ import annotations

from typing import Any, Optional

# 结果类型由适配器定义并在此再导出；适配器不能反向依赖 SDK，依赖方向只能是 sdk → adapters。
from app.adapters.network.cfsolve import (
    CfSolveIdentity,
    CfSolveResult,
    ClearanceSolution,
    TurnstileSolution,
)

__all__ = [
    "ClearanceSolution",
    "CfSolveIdentity",
    "CfSolveResult",
    "TurnstileSolution",
    "identity",
    "proxy_url",
    "query_identity",
    "solve_clearance",
    "solve_turnstile",
]


def identity() -> Optional[CfSolveIdentity]:
    """
    查询配置的 cfsolve profile 对应的解盾身份。

    插件必须用返回的 `user_agent` 自己发请求；解盾结果里的 `user_agent` 必须与它逐字相等。

    :return: 解盾身份；服务未配置、不可达或 profile 未知时为 None
    """
    from app.adapters.network.cfsolve import identity as query

    return query()


def query_identity() -> CfSolveResult:
    """
    查询配置的 cfsolve profile 对应的解盾身份，失败时带出错误码而不是折叠成 None。

    需要按失败原因分流的插件用这个入口：`not_configured` / `unknown_profile` 是要改配置的持久类，
    `service_unreachable` / `invalid_response` 是可重试的瞬时类；只关心身份本身的插件仍用 `identity()`。
    成功时 `user_agent` 与 `identity()` 给出的逐字相同。

    :return: 身份查询结果；成功时带出 profile 的 User-Agent，失败时带出错误码与可重试性，不抛异常
    """
    from app.adapters.network.cfsolve import query_identity as query

    return query()


def proxy_url(use_proxy: Optional[bool] = True, proxies: Optional[dict[str, Any]] = None) -> str:
    """
    解析解盾出口，给插件构造自己的请求代理。

    返回 cfsolve 契约要求的 `scheme://[user:pass@]host:port` 或 `direct`；
    插件随后发的请求必须走同一出口。

    :param use_proxy: 站点是否使用代理；False 表示明确直连，None 表示未指定
    :param proxies: 调用方持有的代理配置，浏览器形状或请求库形状；None 表示未指定
    :return: 代理串或 `direct`
    """
    from app.adapters.network.cfsolve import resolve_proxy

    return resolve_proxy(proxies, use_proxy)


def solve_clearance(url: str, *, proxy: str, timeout: int = 60) -> CfSolveResult:
    """
    请求 cfsolve 解一次 cookie 版盾，交回 clearance 凭证。

    插件必须用结果里的 `user_agent` 与传入的同一 `proxy` 自己发后续请求，并核对
    `proxy_host`；`solution.cookie_header` 只对本次请求有效。

    :param url: 要解盾的页面地址
    :param proxy: `proxy_url()` 解析出的解盾出口
    :param timeout: 单次解盾上限，单位为秒
    :return: 解盾结果；失败时带出错误码、可重试性与 `retry_with`，不抛异常
    """
    from app.adapters.network.cfsolve import solve_clearance as solve

    return solve(url, proxy, timeout)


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
    请求 cfsolve 解页面里的 turnstile widget，交回 turnstile token。

    插件必须用结果里的 `user_agent` 与传入的同一 `proxy` 自己提交表单，字段名取
    `turnstile.response_field_name`；token 只对那一次提交有效。

    :param url: widget 所在页面的地址，必须与插件实际请求的最终地址逐字一致
    :param html: 插件拿到的页面响应原始正文；None 表示让服务自己导航
    :param sitekey: turnstile sitekey；None 表示沿用页面第一个容器上的值
    :param action: turnstile action；None 表示沿用容器上的值
    :param cdata: turnstile cdata；None 表示沿用容器上的值
    :param response_field_name: 提交表单时放 token 的字段名；None 时用缺省名
    :param proxy: `proxy_url()` 解析出的解盾出口
    :param timeout: 单次解盾上限，单位为秒
    :return: 解盾结果；成功时 `turnstile` 带 token，失败时带出错误码、可重试性与 `retry_with`，不抛异常
    """
    from app.adapters.network.cfsolve import solve_turnstile as solve

    return solve(
        url,
        html=html,
        sitekey=sitekey,
        action=action,
        cdata=cdata,
        response_field_name=response_field_name,
        proxy=proxy,
        timeout=timeout,
    )
