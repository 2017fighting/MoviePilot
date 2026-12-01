# MoviePilot

MoviePilot 的后端宿主：自动化媒体订阅、搜索、下载与整理，并与大量受 Cloudflare 保护的
私有站点（NexusPHP 等）交互。本词表只定义与站点访问、挑战解盾相关的领域术语。

## Language

### 站点访问与挑战

**浏览器仿真**:
宿主用真实浏览器内核代替 HTTP 客户端访问站点的模式，由 `BROWSER_EMULATION` 选择后端。
开启站点“浏览器仿真”开关后，站点页面读取走此后端。
_Avoid_: render、渲染、无头浏览器

**仿真后端**:
浏览器仿真的一种具体实现：`cloakbrowser`（本机 CloakBrowser）、`flaresolverr`（外部
FlareSolverr 服务）或 `cfsolve`（外部 cfsolve-server 服务）。
_Avoid_: 仿真类型、引擎

**cookie 版盾**:
Cloudflare 在请求到达站点前返回的中间页（“Just a moment…”），通过后得到 **clearance**。
GET 触发时通常是 403。
_Avoid_: 五秒盾、challenge page、盾页、人机验证页

**token 版盾**:
站点自己的表单里内嵌的 Cloudflare Turnstile 组件，提交表单前必须先解出一个
**turnstile token** 填进表单。它不是 **clearance**，不带 `cf_clearance`。
_Avoid_: turnstile widget、验证码、captcha

**clearance**:
**cookie 版盾**通过后下发的 `cf_clearance` cookie 值。只在**解盾出口**上有效：随后的请求
必须从同一出口 IP、带同一 User-Agent 发出。
_Avoid_: 通行证、cf_clearance cookie（那是它的载体，不是它本身）

**解盾出口**:
一次解盾所经过的代理（或直连）。**clearance** 与它绑定，所以解盾后的请求必须走同一出口。
出口是解盾服务所在主机的出口，不是宿主的：直连只在服务与宿主同出口时才成立。
_Avoid_: 出口 IP、代理

**解盾身份**:
解盾服务模仿的那款浏览器，由 **cfsolve profile** 决定，固定对应一个 User-Agent。
**clearance** 与它绑定。解盾**之前**就能查到它（按 profile 名问服务），因为解盾后的每一次
请求都要用它发；服务不告诉调用方它的默认 profile 是哪个，所以身份必须由调用方点名。
_Avoid_: UA 配置、fingerprint

**cfsolve profile**:
解盾身份的名字（如 `chrome-158-windows`），是解盾服务的配置项而不是可选的偏好：
不点名就没有身份，解出的凭证无法使用。选择规则是“随后的请求能逐字发出哪个 UA”。
_Avoid_: fingerprint 文件、浏览器配置、默认 profile

**挑战页**:
被 **cookie 版盾** 或 **token 版盾** 拦住的页面。识别规则统一由 `under_challenge` 与插件侧
补充特征维护，不按状态码判断。
_Avoid_: 403 页、盾页

### 解盾结果的归属

**一次性凭证**:
**clearance** 与 **turnstile token** 的性质：只在本次调用内使用，不写回站点配置、不缓存
跨任务复用。turnstile token 约 5 分钟有效、单次使用。
_Avoid_: 缓存的 cookie、站点凭证

**站点 User-Agent**:
用户在站点配置里填的 UA。在 `cfsolve` 仿真后端下，页面读取以服务返回的 **解盾身份**
为准，站点 User-Agent 在那次调用里不生效。
_Avoid_: UA、浏览器标识

**Turnstile 签到**:
站点签到表单本身内嵌 **token 版盾** 的情形。它不是一种站点类型，而是通用签到流程里
「取到签到页后发现表单带 Turnstile」的一个分支，不属于站点专用签到处理器。
有三种形态：表单内容器、脚本显式渲染、以及站点自建的门控（后者不支持）。
_Avoid_: Turnstile 站点、验证码签到
