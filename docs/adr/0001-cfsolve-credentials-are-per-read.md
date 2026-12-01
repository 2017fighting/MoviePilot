# cfsolve 仿真后端：解盾凭证只在一次页面读取内生效

**Status**: accepted (2026-12-01)
**Depends on**: cfsolve-server 在 `not_a_challenge_page` 时返回 `details.page`（A 分支的快路径；缺失时退化为 B 分支）

## Context

`BROWSER_EMULATION` 新增 `cfsolve` 后端（无浏览器的 cfsolve-server），与 `flaresolverr` 平行。
cfsolve 的契约与本项目既有设计冲突：`cf_clearance` 绑定**解盾出口**与**解盾身份**
（profile 钉死的 User-Agent），而本项目的站点 UA 是用户手填、代理是全局 `PROXY_*` 按站点开关；
且 cfsolve 的 `/clearance` 不收站点 cookie，解盾后拿到的页面是未登录视角。

实测（2026-12-01，`https://www.lionairthai.com/`，真实 managed challenge，出口 `137.175.107.221`）：

| 实验 | 结果 |
|---|---|
| `/clearance include_response=true` | 200，13.9 s，`cf_clearance` + `__cf_bm`，`page` 200/3557 B |
| `page.html` vs 带 cookie 重 GET | 内容等价，差异仅 CF 注入脚本里的 ray-id |
| cf_clearance + **不同 UA** | **403 重新挑战** |
| 站点 cookie + cf_clearance 混用 | 200 |
| POST 带 cf_clearance | 无 `cf-mitigated` |
| 无盾 URL / 404 非 CF 页 | `422 not_a_challenge_page`，`upstream_status` 分别为 200 / 404 |

## Decision

### D1. 解盾出口：解析函数产出代理串，三态输入，凭据不二次编码

`app/adapters/network/cfsolve.py` 的 `resolve_proxy(proxies, use_proxy) -> str`，返回 cfsolve
契约 §16 的 `scheme://[user:pass@]host:port` 或 `"direct"`：

| `use_proxy` | `proxies` | 结果 |
|---|---|---|
| `False`（站点级「不用代理」） | 忽略 | `"direct"`。**不**回退全局代理——`site.proxy=0` 是用户的明确直连 |
| `True` / `None` | Playwright 形状（含 `server`） | 用它：`server` 无 scheme 补 `http://`，无端口按 scheme 补默认（http 80 / https 443 / socks5(h) 1080） |
| `True` / `None` | requests 形状（含 `https` 或 `http`） | 取 `https` 键，按上条处理 |
| `True` / `None` | `None` | 回退 `settings.PROXY`（它会在 `PROXY_HOST` 为空时读 `HTTPS_PROXY`/`HTTP_PROXY`，`config.py:1484-1500`）；仍为空才 `"direct"` |

**凭据不二次编码**：两个真实来源（`settings.PROXY_SERVER` 经 `urlparse` 取出的 `username`/`password`、
`settings.PROXY` 的整串 URL）里的凭据**已经是百分号编码形态**，原样拼回；不 `quote`。只对来自裸配置、
未经 URL 解析的值编码。

现有三个浏览器调用点在站点开关关闭时传 `proxies=None`（`chain/site.py:822`、`rss.py:522`、
`chain/site.py:957`），它们无法区分「站点不用代理」和「未指定」。因此 `SiteBrowserPort.render` /
`RssBrowserPort.render` / `CookieBrowserPort.action` 的形参增加 `use_proxy: bool`（见 Coupled Updates）；
在端口签名落地前，cfsolve 分支把 `proxies=None` 按「未指定」处理并 `warn` 一句。

### D2. 解盾身份：`CFSOLVE_PROFILE` 必填

cfsolve 的 `GET /` **不报**服务端 `DEFAULT_PROFILE` 是哪个（API.md §3），`identity()` 在 profile 留空时
拿不到 UA，解盾与后续请求「同一身份」的前提就不成立。因此 `CFSOLVE_PROFILE` 必填；为空视为
「未配置 cfsolve」，与 `CFSOLVE_URL` 为空同等处理（静默跳过，`debug` 日志）。

解盾成功后，本次页面读取的所有后续请求用响应里的 `user_agent`；解盾**前**的身份由
`identity()`（`GET /` 按 `CFSOLVE_PROFILE` 查）提供，二者必须逐字相等——`solve_*` 返回后校验
`solution.user_agent == identity().user_agent`，不等则丢弃该结果并 `error` 日志。用户手填的站点
UA 在那次调用里不生效，写入配置描述。

### D3. 页面读取：按「是否需要登录态」分两支

`get_page_source` 在 cfsolve 分支下分两支，取决于调用方是否需要**登录态**页面（端口增加
`require_login` 形参；站点连测传 `not public`，RSS 渲染与插件签到恒为真）：

**A. 不需要登录态（公开页）——直接返回 cfsolve 带回的页面，不发第二次请求。**

前提是那次调用拿到了 `details.page` 且 `upstream_status` 为 2xx。这是 `details.page` 唯一正当的
用途：它省的不只是一次请求，而是**消掉第二次请求被再次挑战的整条失败面**（见下「为何不能只靠
重 GET」）。没拿到 `details.page`（老版 cfsolve-server）时退化为 B 分支。

**B. 需要登录态——用【站点 cookie 合并 `cookie_header`】+ 解盾身份 + D1 同一代理重 GET。**

- **合并规则**：按 cookie **名**去重，`cookie_header` 里的值**覆盖**站点 cookie 的同名项（站点 cookie
  常带一条过期 `cf_clearance`；同名两条在 `Cookie:` 头里时服务端通常取第一条，解盾白做且症状与
  「出口不一致」完全一样）。`__fs_cookie_str`（`browser.py:2472-2479`）直接 join，不复用。
- **UA**：优先 `identity().user_agent`，取不到用站点 UA（无 clearance 分支没有成功响应里的 UA）。
- **URL**：用 `/clearance` 请求的 `url`（`cf_clearance` 通常 host-only，cleared page 若被重定向到
  别的子域，其 cookie 域对原 URL 可能无效）。
- **重 GET 仍命中 `under_challenge`**：`warn` 带 `code` / `proxy_host` / `request_id`，返回 `None`。
  这是「解盾成功但请求失败」的唯一诊断信号，不能被 `SiteChain.__test` 的「无法通过Cloudflare！」吞掉。

**为何不能只靠重 GET 来「确认没盾」**（上一版方案的错误）：`not_a_challenge_page` 意味着**根本没解出
clearance**（本来就无盾），所以重 GET 是本次流程里**唯一没有 clearance 的那次请求**。它可能在第二次
时间点被挑战——速率型盾、路径型盾、或两次请求之间站点策略刚变——于是我们手里明明有过一份 200 的
页面，却返回 `None`，用户看到「无法打开网站」。A 分支把这个失败面从根上移除。

对 B 分支，“重 GET 被挑战”的完整解法是把这次的 403 页交给 `/clearance/from-response` 再解一次
（见 Considered Options），本次不做。

### D4. 失败分流：按 `code` 与 `retryable`，不按状态类

| 情形 | 动作 |
|---|---|
| `not_a_challenge_page` + 2xx | 走 D3 重 GET（无 clearance） |
| `not_a_challenge_page` + 非 2xx | `None` + `warn` 带 `upstream_status`（源站/代理拒绝了 cfsolve 出口，浏览器从另一出口再试成功率低，还要排 `CLOAKBROWSER_QUEUE_TIMEOUT`） |
| `clearance_submit_unknown` | **`None` + `error`，不回退、不重试**。cfsolve §11 明令禁止按 5xx 重试：`action()` 是登录表单 POST，回退等于再提交一次 |
| `retryable: true` 的码（`upstream_unreachable` / `cloudflare_rejected` / `solve_timeout` / `internal_error` / `queue_full` / `queue_timeout` / `shutting_down`） | 回退 CloakBrowser，`warn` 带 `code` |
| cfsolve 不可达 / 非 JSON / 客户端超时 | 回退 CloakBrowser（后端故障） |
| `unsupported_challenge` | `None` + `error`「cfsolve 不支持该挑战构建，需升级 profile/库」+ `request_id` |
| `unauthorized` / `proxy_required` / `invalid_proxy` / `unknown_profile` / `invalid_request` / `payload_too_large` / `not_found` / `method_not_allowed` | `None` + `error`「cfsolve 配置/请求错误（code）」+ `details.field` |

与 flaresolverr 分支「`solution` 为 `None` 一律回退」**有意不同**。所有 cfsolve 失败日志都带 `request_id`。

### D5. 凭证一次性，不进任何缓存

`cf_clearance` / `__cf_bm` 只在本次 `get_page_source` / `action` 调用内使用：不写回 `SiteCookieOper`，
不进 `app/runtime/cache` 任何 backend，不跨任务复用。

### D6. `action()`：端口补 `ua`，不合并站点 cookie

`action()` 服务于用户名密码登录——此时站点 cookie **还没生成**（`update_cookie` 正是产出它的地方），
没有「站点 cookie」可合并。现有 `CookieBrowserPort.action(url, callback, proxies, timeout)`
（`security/cookie.py:46`）没有 `ua` 形参，`_CookieBrowserAdapter` 与 `CookieHelper.get_site_cookie_ua`
也只透传 `proxies`/`timeout`。改法：端口增加 `ua: Optional[str]`，adapter 透传给
`PlaywrightHelper.action(ua=...)`；cfsolve 分支把 `solution.user_agent` 填进去。见 Coupled Updates。

### D7. 实现归属与依赖方向

- cfsolve HTTP 调用、`resolve_proxy`、错误分流、**结果类型**（`CfSolveResult` / `CfSolveIdentity` /
  `TurnstileSolution` / `ClearanceSolution`，均 dataclass 带 Sphinx 字段列表）：`app/adapters/network/cfsolve.py`。
- `app/sdk/cloudflare.py` 是**窄门面**：lazy import `app.adapters.network.cfsolve` 并直传，不定义类型、
  不含逻辑。依赖方向 `sdk → adapters` 单向（`app.sdk.network → app.adapters.network.http` 已有先例）；
  反向 `adapter → sdk` 被规则 05:286 与 `test_canonical_layers_do_not_depend_on_sdk_or_compat` 禁止。
- `PlaywrightHelper.__browser_emulation()` 的分发改**查表** `{backend: handler}`，不再堆 `elif`。

### D8. 设置项

| 键 | 说明 |
|---|---|
| `CFSOLVE_URL` | 服务地址。校验**不含 query/fragment**（防 `?token=` 泄露进设置快照） |
| `CFSOLVE_TOKEN` | Bearer，可选。以 `_token` 结尾，`secrets.py:33` 的 `is_secret_setting_key` 自动识别为凭据（已核：`_SECRET_FIELD_NAMES` 含 `token`，后缀规则命中） |
| `CFSOLVE_PROFILE` | **必填**，见 D2。取值来自 `GET /` 的 `profiles[].name` |
| `CFSOLVE_MAX_TIMEOUT` | 可选，秒，默认 `site.timeout`。cfsolve 的 `max_timeout` 是毫秒且 clamp 35000–180000，排队另有 30 s 预算；映射 `max_timeout_ms = max(35000, min(180000, timeout_s * 1000))`。没有它，`/sites` 连测与 RSS 批量会被单个站点拖住数分钟 |

### D9. SDK 门面 `app/sdk/cloudflare.py`

```python
def identity() -> Optional[CfSolveIdentity]       # GET / 查 CFSOLVE_PROFILE → (profile_name, user_agent)；None = 未配置/不可达
def proxy_url(use_proxy=True) -> str              # D1 的解析结果，给插件构造 requests 代理
def solve_turnstile(url, html=None, sitekey=None, action=None, cdata=None, timeout=None) -> CfSolveResult
def solve_clearance(url, timeout=None) -> CfSolveResult
```

- `CfSolveResult`：`ok` / `code` / `retryable` / `retry_with` / `request_id` / `user_agent` / `proxy_host` /
  `solution`。`user_agent` 与 `proxy_host` 是 cfsolve 成功响应的公共字段，**必须带出**——`proxy_host`
  是插件核对「出口是不是我这次用的那个」的唯一机器可读信号（API.md §8 ①）。
- 门面**不代发请求**：插件用 `identity().user_agent` + `proxy_url()` 自己发；插件用别的 UA 导致失效
  不在门面责任内，写进门面 docstring。
- `identity()` 每次查 `GET /`，不缓存（profile 列表可能随服务端重启变化；一次 HTTP 的代价相对解盾可忽略）。

### D10. 直连部署的出口约束

`resolve_proxy` 返回 `"direct"` 时，解盾出口是 **cfsolve-server 所在主机的出口 IP**，而 D3 B 分支的重 GET
从 MoviePilot 主机发出——二者不同出口时 clearance 必废，每次读页面白付 ~14 s（A 分支的页面由服务
自己抓取，不存在这个问题，但 A 分支也没 clearance 可用）。因此：`"direct"` 只在 cfsolve-server 与
MoviePilot **同出口**（同主机 / 同网络命名空间 / 同 NAT）时成立。写进 `CFSOLVE_URL` 配置描述与
`docs/development-setup.md`；`resolve_proxy` 返回 `"direct"` 时 `debug` 日志提示这条约束。

## Considered Options

- **改 cfsolve 让 `/clearance` 收 cookie 并带 jar 重访问**：扩展 cfsolve ADR 0002「服务不持有 cookie jar」
  的边界。放弃。
- **直接用 `include_response` 的 cleared page**：未登录视角。放弃。
- **只信 `proxies` 入参**：env 代理场景下解盾出口 ≠ 请求出口。放弃，见 D1。
- **`proxies=None` 回退全局代理**：反转站点级「不用代理」。放弃，见 D1 三态。
- **`CFSOLVE_PROFILE` 可选**：`GET /` 不报默认 profile，身份铁律无法保证。放弃，见 D2。
- **无盾时一律重 GET，丢弃 `details.page`**：重 GET 是流程里唯一没有 clearance 的请求，它自己会被
  挑战，于是手里有 200 的页面却返回空。放弃，见 D3 A 分支。
- **对需要登录态的站点也用 `details.page`**：未登录视角，调用方会误判「Cookie 已失效」。放弃，
  见 D3 B 分支。
- **重 GET 被挑战时改调 `/clearance/from-response`**：能彻底闭合 B 分支的死路，但多一次解盾、多两个
  状态（重取→交页面→再重取），且该端点输入一次性、失败后要回源重发。本次不做，留作后续。
- **5xx 一律回退 CloakBrowser**：会把 `clearance_submit_unknown` 重发。放弃，见 D4。
- **`CfSolveResult` 放 SDK**：adapter 不能 import sdk。放弃，见 D7。

## Consequences

- cfsolve 模式下，站点配置里的 UA 对页面读取无效；换身份改 `CFSOLVE_PROFILE`。
- 只钉 UA 字符串，其余浏览器指纹（TLS、时序）由 cfsolve profile 决定，宿主不可控。
- 出口 IP 变化会让已解出的 clearance 作废；这是 Cloudflare 的绑定。
- `"direct"` 的串行键在 cfsolve 服务端自成一队：所有未开代理的站点在服务端**串行**解盾。
- 三个浏览器端口签名增加 `use_proxy` 与 `require_login`，`CookieBrowserPort.action` 增加 `ua`。
- cfsolve 侧改动**重新进入范围**：A 分支的快路径依赖 `details.page`。
- cfsolve 侧：`Error::Blocked` / `NotChallenged` 带 `page: Box<PageDocument>`，不是裸 `PageDocument`——
  裸结构会让 `size_of::<Error>()` 从 16 B 涨到 128 B，进而在 `src/server/profiles.rs:31`
  （`LoadError::Profile { source: crate::Error }`）**新引入** `clippy::result_large_err`，并让
  `anyhow::Error::new` 多一次堆分配。`Box` 使 `Error` 回到 16 B，`page()` 返回
  `Option<&PageDocument>` 对外零感知。公开枚举变体加字段是 breaking change（`#[non_exhaustive]`
  只保护变体集合，不保护变体形状），fork 自维护，接受。`Challenged` 不加——它的下一步是
  `/clearance`，页面在调用方手里没意义。

## Coupled Updates（实施时逐项核对）

| 项 | 位置 | 备注 |
|---|---|---|
| 四个新设置项 + `BROWSER_EMULATION` 描述改「cloakbrowser / flaresolverr / cfsolve」 | `app/runtime/config.py:586-604` | |
| 重新生成设置目录 | `scripts/generate_system_settings_catalog.py` | 否则 `test_system_settings_catalog_matches_source_declarations` 挂 |
| **端口签名**：`SiteBrowserPort.render` / `RssBrowserPort.render` / `CookieBrowserPort.action` 加 `use_proxy`；`SiteBrowserPort.render` / `RssBrowserPort.render` 再加 `require_login`；`CookieBrowserPort.action` 加 `ua` | `chain/site.py:111`、`application/rss.py`、`application/security/cookie.py:46`；实现 `startup/composition/site.py` 三个 adapter；调用点 `chain/site.py:822/957`、`rss.py:522`、`CookieHelper.get_site_cookie_ua` | 这是 D1 三态、D3 A/B 分支与 D6 的前提。`require_login` 取值：站点连测 `not site_info.public`（`chain/site.py:820` 已读该字段），RSS 渲染与插件签到恒为 `True` |
| **基线整体重生成** | `scripts/architecture/baseline.py --write-host` → `dependency-baseline.json`（+2 模块 +N 边，**非 ratchet**，逐项精确比对，不能手改）、`runtime-contract-baseline.json`（`sdk_exports` +1） | 属「Reviewed baseline updates」：先跑非写入检查确认语义 diff 只有预期项 |
| `docs/architecture-overview.md:853-854` 模块数/边数 | 同步 | 否则 `test_architecture_overview_matches_generated_quality_metrics` 挂 |
| 规则 09 "New SDK roots must … receive explicit policy review" | `docs/rules/09-external-response.md:12-14`、`dependency-policy.json` | 核对是否有 SDK 模块枚举 |
| `BROWSER_EMULATION` 白名单加 `cfsolve` | `docker/browser.sh:110` | 否则误报「已按 CloakBrowser 处理」；`install_browser_kernel` 仍装内核（D4 回退路径需要） |
| `docker/entrypoint.sh:74` | **不改** | 默认值表 |
| 测试（`tests/integration/browser/`） | 新增 | **现有用例不设 `BROWSER_EMULATION`，靠代码兜底 `or "cloakbrowser"`**；cfsolve 用例必须自己设值并在收尾清理，并点名 `test_browser_helper.py:55/89/106/129` 与 `test_browser_queue.py:789-806` 的 monkeypatch 依赖这一前提。**flaresolverr 分支现无任何回归保护，D7 改查表时一并补齐**。cfsolve 用例：成功重 GET；`not_a_challenge_page`+2xx 且 `require_login=False` **直接用 `details.page`、不发第二次请求**；同情形但 `require_login=True` 走重 GET（断言 UA 来源与 cookie 合并）；`details.page` 缺失时退化为重 GET；非 2xx 返回 `None`；`clearance_submit_unknown` 不回退；`retryable` 码回退浏览器；`action()` 路径；未配置 URL/profile；`proxies` 三形状 × `use_proxy` 两值；`PROXY_HOST` 无 scheme / 无端口 / 密码含 `@` 不二次编码；站点 cookie 含旧 `cf_clearance` 的合并；重 GET 仍撞盾的 `warn` |
| 文档 | `docs/development-setup.md`、`docs/rules/05-architecture.md` 的 `adapters/network/` 行、`schemas/site.py:32` 的 `proxy` 描述 | 加 `cfsolve.py`、D10 出口约束 |
