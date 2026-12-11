# turnstile-solver

自托管的验证码求解服务，一个 HTTP 接口拿 token：

- **Cloudflare Turnstile**（含非交互、托管复选框）
- **reCAPTCHA v2**（隐形优先，复选框 key 自动点复选框；出现图片挑战直接报错，不破解）
- **传统图片验证码**（字母数字，ddddocr 识别，约 10 ms，不开浏览器）

它是 [restockd](https://github.com/genguzzz/restockd)（VPS 补货监控 + 自动锁单）的配套服务：restockd
自动登录、下单遇到验证码时调用它；没有它，这些验证码只能进 restockd 的人工收件箱手动粘贴。
接口是普通 JSON over HTTP，其他程序也可以直接用。

## 快速开始

和 restockd 一起用：直接用 [restockd 的 Docker Compose 部署](https://github.com/genguzzz/restockd#部署docker-compose推荐)，
已包含本服务和 FlareSolverr，地址和 token 自动配好，下面的步骤可以跳过。

单独部署需要 Docker（含 compose 插件）。镜像 `ghcr.io/genguzzz/turnstile-solver`（amd64 / arm64）基于
[FlareSolverr](https://github.com/FlareSolverr/FlareSolverr)（已带 Chromium + Xvfb + Python），只多装 patchright 和 ddddocr。

```bash
git clone https://github.com/genguzzz/turnstile-solver && cd turnstile-solver
cp solver.env.example solver.env
sed -i "s/^SOLVER_TOKEN=.*/SOLVER_TOKEN=$(openssl rand -hex 24)/" solver.env && chmod 600 solver.env
docker compose pull && docker compose up -d     # 改了代码就 docker compose up -d --build
curl -s http://127.0.0.1:8192/healthz           # {"ok": true, "browser": false, "queued": 0}
```

这份 compose 用 host 网络、只监听 `127.0.0.1:8192`，调用方要在同一台机器上（代理出口写 `127.0.0.1` 也能直接用）。
要跨机器访问，改 `SOLVER_LISTEN` 并自己加防火墙 / 反向代理，务必保留 token。

### 接入 restockd

restockd 界面 → 设置 → 验证码求解：

| 字段 | 值 |
| --- | --- |
| 外部求解服务 URL | `http://127.0.0.1:8192/solve`（同一 compose 网络里为 `http://turnstile-solver:8192/solve`） |
| Token | `solver.env` 里的 `SOLVER_TOKEN` |

保存后，自动登录、锁单遇到的 Turnstile / reCAPTCHA / 图片验证码都会先交给本服务，失败才进人工收件箱。
站点配置了代理出口时，restockd 会把同一个代理传过来，token 从同一个 IP 生成。

## 配置

环境变量（写在 `solver.env` 或 `compose.yml`）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `SOLVER_TOKEN` | 空 | 调用方须带 `Authorization: Bearer <token>`；为空时不鉴权（启动日志会警告） |
| `SOLVER_LISTEN` | `127.0.0.1:8192` | 监听地址 |
| `SOLVE_TIMEOUT_SEC` | `60` | 单次求解总时限 |
| `IDLE_SEC` | `300` | 浏览器空闲多久后关闭（按需再启动） |
| `SAMPLES_DIR` | `/samples` | 图片验证码样本目录（compose 挂到 `./samples`） |
| `SAMPLES_KEEP` | `300` | 保留最新多少张样本 |
| `CHROMIUM_PATH` | `/usr/bin/chromium` | Chromium 路径（镜像内无需改） |
| `LOG_LEVEL` | `INFO` | 日志级别 |

常驻内存约 300 MB（浏览器运行时），compose 里限制 900 MB。

## 接口

```
POST /solve
Authorization: Bearer <SOLVER_TOKEN>
Content-Type: application/json
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `kind` | 是 | `turnstile` / `recaptcha_v2` / `image` |
| `page_url` | 是 | 出现验证码的页面 URL（token 绑定它的域名） |
| `site_key` | turnstile / recaptcha_v2 | 页面里控件的 sitekey |
| `action`、`cdata` | 否 | Turnstile 的 action / cData，页面有就照抄 |
| `proxy` | 否 | `http://user:pass@host:port` 或 `socks5://host:port`；浏览器经它访问，适合校验 IP 的站点 |
| `click` | 否 | 页面自己提交按钮的 CSS 选择器，启用点击模式（见下） |
| `cookies`、`user_agent` | 否 | 仅点击模式：调用方会话的 Cookie（`a=1; b=2`）与 UA，打开要登录态的页面（如带购物车的结算页） |
| `image` | image | 图片的 base64（png / jpg） |

响应总是 JSON：成功 `{"token": "...", "user_agent": "..."}`（`image` 时 `token` 是识别出的字符），
求解失败 `{"error": "..."}`（HTTP 200），参数错误 400，token 不对 401。请求串行处理，调用方超时建议 ≥ 120 s。

示例：

```bash
TOKEN=$(sed -n 's/^SOLVER_TOKEN=//p' solver.env)
curl -s http://127.0.0.1:8192/solve -H "Authorization: Bearer $TOKEN" \
  -d '{"kind":"turnstile","site_key":"0x4AAAAAAA...","page_url":"https://shop.example/cart"}'
curl -s http://127.0.0.1:8192/solve -H "Authorization: Bearer $TOKEN" \
  -d "{\"kind\":\"image\",\"image\":\"$(base64 -w0 code.png)\",\"page_url\":\"https://shop.example/checkout\"}"
```

`GET /healthz` 返回 `{"ok": true, "browser": <浏览器是否在运行>, "queued": <排队数>}`。

## 工作方式

**默认模式**：有头 Chromium（patchright，Xvfb 下）打开 `page_url`，但这个请求被就地替换成只渲染验证控件的
最小页面。控件跑在正确的域名上（token 绑定域名），又不会真正访问商家页面，不触发它们的频率限制。
非交互控件几秒内出 token；托管 Turnstile 会点复选框（最多 4 次）；reCAPTCHA 先按隐形控件 `execute`，
被拒再渲染复选框去点。

**点击模式**（请求带 `click`）：有些站点只认「自家控件经真实点击生成、并在约 1 秒内送达」的 token，
上面的方式拿到的 token 会被拒。此模式打开真实页面，把按钮所在表单的 action 改成 `javascript:void(0)`
（提交时什么都不发出），用占位值填必填项，点击按钮，从控件写入的响应字段（`g-recaptcha-response` /
`h-captcha-response` / `cf-turnstile-response`）读 token。浏览器上下文在回包之后才关；调用方拿到后要立刻
提交，单次通过率约 70%，失败重试即可。需要登录态的页面（结算页）带上 `cookies` 与 `user_agent`，控件就在调用方同一会话、同一浏览器身份里运行。

**图片验证码**：ddddocr 默认模型，首个请求时加载。每张图存为 `SAMPLES_DIR/<时间>-<域名>-<答案>.<扩展名>`，
站点报验证码错误时可以拿来对照。

## 排障

- `docker logs turnstile-solver`：每次求解记录域名、出口端口、耗时；失败原因原样返回给调用方。
- 卡住不动：`docker exec turnstile-solver kill -USR1 <python 进程 pid>`，线程栈会打到日志里
  （发给 PID 1 会被 init 接走）。
- 一直超时：多半是 Turnstile 判定环境可疑（出口 IP 信誉、Chromium 版本）。换出口试，或
  `docker compose build --pull` 跟随 FlareSolverr 升级 Chromium。

## 实现要点

改代码前先看这些，都是踩过的坑：

- patchright 的 `page.evaluate` 跑在隔离世界，看不到页面全局变量：控件回调把结果写到 `document.body.dataset`。
- `turnstile.render` 遇到 `action: null` 直接抛错：只在有值时传 `action` / `cData`。
- Turnstile iframe 在 closed shadow root 里，`page.frames` 拿不到：按外层容器坐标点复选框。
- Playwright 同步 API 绑定启动它的线程：浏览器由单个 worker 线程持有，HTTP 线程经队列提交（顺带串行化）。
- xvfb-run 当 PID 1 会一直等 Xvfb 的就绪信号：compose 里必须 `init: true`。
- 点击模式不要改用网络拦截（`page.route` 拦表单 POST）：拦截回调在关闭上下文时触发会让同步 API 死锁，
  worker 卡死，后续请求全部超时。

## 许可

MIT，见 [LICENSE](LICENSE)。只在你有权访问的站点上使用；遵守目标站点的服务条款是使用者自己的责任。
