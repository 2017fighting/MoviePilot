# Turnstile 签到：通用签到流程里的一个分支，不是站点处理器

**Status**: accepted (2026-12-01)
**Depends on**: ADR 0001 D2（`CFSOLVE_PROFILE` 必填）、D7（结果类型在 adapter，SDK 只做门面）、D9（`identity()` / `proxy_url()`）

## Context

部分 NexusPHP 站点的签到表单内嵌 Cloudflare Turnstile（**token 版盾**）。autosignin 插件的通用签到
流程 `__signin_base` 走 HTTP GET `attendance.php`，拿到带容器的页面后无法继续。宿主本身不消费
turnstile token，该能力只通过 ADR 0001 D9 的 SDK 门面暴露给插件。

## Decision

### D1. 位置：`__signin_base` HTTP 路径的分支，在签到证据判定之后

`_ISiteSigninHandler.match(url)` 只拿 URL，看不到页面。分支放在 `__signin_base` 的 `RequestUtils`
路径里，**在 `has_signin_evidence` 之后**：NexusPHP 原生 `attendance.php` 是「GET 即签到」，若 GET 已
签完（容器只在未签到时渲染），必须先返回成功。

24 个站点专用处理器各走自己的 `signin()`，不经 `__signin_base`，本次**拿不到** Turnstile 支持——
这是有意的范围限制，README 写明。

### D2. 检测：三种形态，边界要报出来而不是静默吞掉

`result.py` 新增纯函数 `find_turnstile_form(source) -> Optional[TurnstileForm]`，与
`is_challenge_page` 并列，返回 `form_action` / `sitekey` / `action` / `cdata` / `response_field` /
`hidden_inputs`。

| 形态 | 判定 | 本次 |
|---|---|---|
| 容器型 | 签到 form 内有 `.cf-turnstile`，`data-sitekey` 在容器上 | 支持 |
| 显式渲染型 | 页面引用 `turnstile/v0/api.js` 或内联 `turnstile.render(`，HTML 无容器 | 支持：`sitekey` / `action` / `cdata` / `responseField(name)` 从 `render({...})` 字面量取；取不到任一项 → 报「该站 Turnstile 形态暂不支持」，**不**落到「登录成功，签到未确认」 |
| 门控型 | 宿主 `hdwing.py:42-45` 记录的变体：`id="turnstile_gate"` + `ajax_turnstile.php`，sitekey 由 ajax 下发 | **不支持**，报「该站 Turnstile 形态暂不支持」 |

- 容器必须定位到**签到 form 内**的那个并显式传 `sitekey`/`action`/`cdata`：cfsolve 在 `page_source=html`
  且未给 `sitekey` 时取页面**第一个**容器且**忽略**传入的 action/cdata。
- `response_field` 读容器的 **`data-response-field-name`**（`data-response-field` 是布尔开关，控制组件
  是否生成 hidden input）；`data-response-field="false"` 时组件不生成 input、站点 JS 自行取
  `turnstile.getResponse()`，插件拿不到字段名 → 报不支持。无 `data-response-field-name` 时查 form 内
  `name` 含 `turnstile` 的 hidden input；都没有才用 Cloudflare 缺省 `cf-turnstile-response`。

### D3. 身份与代理：GET → 解盾 → POST 全程同一身份，同一 session

```python
identity = cf.identity()                 # ADR 0001 D9；None → 「请配置 cfsolve 或打开站点浏览器仿真」
proxy_url = cf.proxy_url(site_info.get("proxy"))
session = RequestUtils(ua=identity.user_agent, cookies=site_cookie, proxies=requests_shape(proxy_url), use_session=True)
res = session.get_res(checkin_url)       # 用解盾身份发首次 GET；res.url 是最终地址
if has_signin_evidence(res.text): return 已签到
form = find_turnstile_form(res.text)     # None → 走原逻辑
result = cf.solve_turnstile(url=res.url, html=res.text, sitekey=form.sitekey, action=form.action, cdata=form.cdata, timeout=remaining)
if not result.ok or result.user_agent != identity.user_agent: return 按 D4
session._cookies.update(res.cookies.get_dict())   # 站点在 GET 时轮换的 session cookie 以响应为准（同 opencd.py:114-117）
res = session.post_res(form.action, data={**form.hidden_inputs, form.response_field: result.solution.token})
```

- **探测 GET 也用解盾身份**：部分 NexusPHP 把 token 与 `$_SESSION` 里的 UA 比对，GET 用站点 UA、POST 用
  解盾 UA 会被拒。代价是 `find_turnstile_form` 为 `None` 的站点（绝大多数）多发了一次用 profile UA 的
  GET——可接受，因为 `identity()` 为 `None` 时根本不发。
- **实现顺序（2026-12-01 落地后补记）**：通用路径先用**站点 UA** 读完签到页并做「已签到」判定，只有页面
  里确实有签到表单内的 Turnstile 时才查身份、再用解盾身份重新 GET 一次（`res.url` 作为解盾与提交的地址），
  之后解盾 → 提交 → 回读全部同一身份、同一 session。首探只读不提交，跨 UA 的风险只落在**提交**上，而提交
  用的就是解盾身份；绝大多数无 Turnstile 的站点因此不多付一次身份查询与一次 GET。上面那条「探测 GET 也用
  解盾身份」指的是**解盾前的那次 GET**，仍然成立。
- **`render=True` 路径不支持**：宿主 `get_page_source` 返回 `page.content()`，是 DOM 序列化，Turnstile
  写进 input `.value` 的 token 不会出现在里面；页面不等组件完成；`page.close()`/`context.close()` 在
  返回前执行，没有可复用的 session。直接报「浏览器仿真不能代提交 Turnstile 签到，请关闭该站点浏览器仿真」。
- **URL**：`solve_turnstile` 的 `url` 与 D5 二次确认都用 `res.url`（跟随重定向后的最终地址）。

### D4. 预算与重试

- 整体 deadline：`budget = max(90, timeout + 30)` 秒，与 hdsky/opencd 一致。
- `remaining_ms = (deadline - now) * 1000`；`remaining_ms < 35000` 时**不调用** cfsolve，直接报
  「单站签到超时」（服务 clamp 下限 35 s，调了也白等）。
- `solve_turnstile` 的 `max_timeout` 传 `min(remaining_ms, 90000)`。
- HTTP 客户端超时 = `30 s`（服务端排队预算）+ `max_timeout` + 5 s 余量。
- `retry_with` 分流（`/turnstile` 只返回 `same_request` / `none`；`refetch_input` 只属 from-response，
  插件收不到）：`same_request` 最多原样重发 **1 次**，重发前再查 deadline；`none` 不重试。
  重发耗尽 → 「解盾失败（code）」，日志带 `request_id`。
- 错误码 → 文案（通知文案**不含** `unauthorized` / `token` / `429` 字样，code 只进日志）：

| code | 文案 |
|---|---|
| `challenge_page_not_cleared` | 签到页被 Cloudflare 挑战，请打开站点浏览器仿真 |
| `unsupported_challenge` | Turnstile 解盾服务不支持该站构建，请联系运维 |
| `unauthorized` / `unknown_profile` / `proxy_required` / `invalid_proxy` | Turnstile 解盾服务配置错误，请检查设置 |
| `invalid_request` | 签到请求构造错误（`details.field`），请反馈 |
| `payload_too_large` / `not_found` / `method_not_allowed` | 解盾服务地址或版本不匹配 |
| `queue_full` / `queue_timeout` / `shutting_down` | 解盾服务繁忙 |
| `solve_timeout` / `upstream_unreachable` / `cloudflare_rejected` / `internal_error` | 解盾失败（重发耗尽） |

### D5. 提交后确认，防重复签到

POST 后无论响应如何，用**同一 session（解盾身份）** GET `res.url` 二次确认（GET 无副作用）。
`has_signin_evidence` 对「含明确已签到文案但仍有提交按钮」的页面会否决——在 `find_turnstile_form`
命中的页面内忽略提交按钮否决。仍不成立才记失败，`SiteResult(site, 文案, False, False)`（`logged_in=False`，
进默认重试）。

### D6. POST 撞 cookie 盾

POST 收到 429 + `cf-mitigated: challenge`：文案「签到提交被 Cloudflare 挑战，本插件不支持，请打开浏览器仿真」，
不含 `429`。插件不接 `/clearance/from-response`。

### D7. 失败结果的形态与通知分类

- **`SiteResult` 加一个 `turnstile_code: Optional[str] = None` 字段**（不是单纯 `turnstile: bool`）：
  非 `None` 即「这是 Turnstile 分支的失败」，并携带 cfsolve 的 `code`，同时决定下面两件事。`NamedTuple`
  加带默认值的字段向后兼容：现有 24 个处理器返回 4 元组不受影响，`._replace()` 用法也不变。
- **不做登录回退替换**：`signin_site`（`__init__.py:1933-1943`）现在对 `not completed` 的结果做登录回退，
  首页可达时整体替换为「登录成功，签到未确认」（`completed=True`）。这会让 D4 的文案只留日志、不进通知、
  站点不进重试——而 Turnstile 失败时站点 cookie 是好的，首页必然可达，所以这条路径**必中**。判据改为
  `not result.completed and api_result is None and result.turnstile_code is None and (...)`。
  （不采用“替换时保留原文案”：那样文案可见了，但 `completed=True` 仍使 `_failure_reason` 不运行、
  新分类仍不命中、仍不进重试。）
- **重试按 code 分两类**，不是一刀切：`turnstile_code` 属于**瞬时**类才进 `retry_sites`——
  `queue_full` / `queue_timeout` / `shutting_down` / `solve_timeout` / `upstream_unreachable` /
  `cloudflare_rejected` / `internal_error`。**持久类不进**：`unsupported_challenge`（要升级库/运维）、
  `challenge_page_not_cleared`（要改配置或开浏览器仿真）、`unauthorized` / `unknown_profile` /
  `proxy_required` / `invalid_proxy` / `invalid_request` / `payload_too_large` / `not_found` /
  `method_not_allowed`（要改配置）。理由：持久类每个 cron 周期重试一次是白占线程 4 分钟、且永远不成功。
- Turnstile 分支**自己**的探测 / 提交失败也带 code：探测非 200 → `probe_http_error`（持久类）；提交非 200
  时看 `cf-mitigated`，为 `challenge` → `submit_challenged`（持久类，文案按 D6），否则 `submit_http_error`
  （持久类）。状态码只进日志，文案不写状态码——否则 `429` 会被 `_HTTP_STATUS 429` 规则归到「频率受限」，
  而 Turnstile 分支的失败一律归「解盾服务异常」。`not_configured` 在宿主侧 `retryable=False`，与这里的分类一致。
- `notification.py` 新规则「Turnstile 解盾服务异常」**插在 `_FAILURE_RULES` 首位**（`_LOGIN_FAILURE`
  的 `unauthorized` / `token` 匹配在 `Cloudflare` 规则之前，会抢先归类），匹配键用「解盾服务」。
- `auto_cf` 由**重试关键词**（默认 `"错误|失败"`）触发，与通知分类无关；文案沿用「签到失败，」前缀会
  计入 `retry_msg`，于是瞬间类失败可能触发一次 IP 优选。**在 `auto_cf` 统计里排除 `turnstile_code`
  非 `None` 的结果**（IP 优选换的是站点解析，与解盾服务的故障无关）；README 说明。

## Considered Options

- **独立 `_ISiteSigninHandler`**：`match(url)` 没有页面。放弃。
- **让 cfsolve 自己读页面第一个容器**：多容器页面解错、action/cdata 被忽略。放弃，见 D2。
- **只改 POST 的 UA**：GET 用站点 UA、POST 用解盾 UA，跨 UA 的 token 可能被拒。放弃，见 D3。
- **`render=True` 提取已解 token**：`page.content()` 拿不到 `.value`。放弃，见 D3。

## Consequences

- 一个 Turnstile 站最坏占用签到线程池一个线程约 **4 分钟**（排队 30 s + solve 90 s，重发一次 ×2）；
  `queue_cnt=5` 且多站共用一个代理时 cfsolve 按 proxy 串行会排队。README 提示 `queue_cnt` 不宜大于
  cfsolve 副本数。
- 「GET 即签到」与「GET 无副作用」各自成立的前提不同：前者是 NexusPHP 原生语义，后者是 D5 依赖；
  某站若 GET 有副作用，D5 的二次确认就不成立。实施时按站点核实。

## Coupled Updates（插件仓）

| 项 | 位置 |
|---|---|
| `plugin_version` 与 `package.v3.json` 的 `version` 同步 | `plugins.v3/autosignin/__init__.py:43`、`package.v3.json`；`plugin-gate.yml` 的 `check_plugin_versions.py` 会拒绝不一致 |
| `SiteResult` 加 `turnstile_code: Optional[str] = None` | `result.py`，配合 D7；Retry 分类常量表一并放那里 |
| 测试放 `tests/v3/autosignin/`，不放插件目录 | 仓 `AGENTS.md:25-26`；`find_turnstile_form` 样本：容器型 / 渲染型 / 门控型 / 多容器（登录框干扰）/ `data-response-field-name` / `data-response-field="false"` / 渲染型取不到 sitekey；`_failure_reason` 顺序回归；cookie 轮换；`remaining_ms < 35000` 不调用；**`turnstile_code` 非 None 时不走登录回退且瞬时类进重试、持久类不进** |
| README | 失败分类补「Turnstile 解盾服务异常」；24 个专用处理器不支持 Turnstile；`queue_cnt` 提示 |
| 插件 import 走 `app.sdk.cloudflare`，不走 `app.adapters.network.cfsolve` | 新增 import 守住 SDK 边界 |
