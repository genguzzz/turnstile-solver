# turnstile-solver

验证码求解服务（Cloudflare Turnstile、reCAPTCHA v2、传统图片验证码），实现 restockd 的外部求解协议（设置页「外部求解服务」）：

```
POST http://127.0.0.1:8192/solve   Authorization: Bearer <SOLVER_TOKEN>
{"kind":"turnstile"|"recaptcha_v2","site_key":"...","page_url":"https://shop.example/cart","action":""}
→ {"token":"...","user_agent":"..."}   失败 → {"error":"..."}
{"kind":"image","image":"<base64>","page_url":"..."} → {"token":"CR4KQ"}   （ddddocr，不开浏览器）
加 "click":"#login" → 真实页面点击模式（见下）
GET /healthz → {"ok":true,"browser":false}
```

原理：有头 Chromium（patchright，Xvfb）打开 `page_url`，但这一个请求被就地替换成只渲染 Turnstile
组件的最小页面——token 绑定的 hostname 正确，且不会访问商家真实页面（不触发它们的频率限制）。
浏览器按需启动，空闲 `IDLE_SEC`（默认 300 秒）后关闭；求解串行。

图片验证码用 ddddocr 默认模型（某商家结算码实测 8/8，约 8 ms）；每张图存到 `./samples/<时间>-<host>-<答案>.png`（最新 300 张），站点报码错时拿来对照。

reCAPTCHA v2 先按隐形组件渲染并 `execute`（WHMCS 自带验证码用隐形 key），复选框 key 退回点复选框；
出现图片挑战直接报错，不做破解。

点击模式（请求带 `click` = 页面自己提交按钮的选择器）：有的站点只认自家控件经**真实点击**生成、并在约 1 秒内
送达的 token。某 WHMCS 站点的登录实测：拦截页、注入控件、脚本 `execute` 页面控件拿到的 token
全被拒（Captcha verification failed）；真实点击 `#login` 后立刻提交能过，同样的 token 晚 1 秒提交就被拒。
此模式打开真实页面，先把按钮所在表单的 action 改成 `javascript:void(0)`（提交时什么都不发，占位值不会到站点），
用占位值填必填项，点击按钮，从控件写入的 `g-recaptcha-response` 字段读 token（它在表单提交前就填好）。
浏览器上下文在回包之后才关，调用方拿到后必须立刻提交（用已建好的连接），单次约 75% 通过，restockd 登录会整体重试 3 次。
所有步骤共用 `SOLVE_TIMEOUT` 一个总时限（站点慢时不叠加超时）。
不要改回网络拦截（`page.route` 拦表单 POST）：拦截回调在关闭上下文时触发会让同步 API 死锁，工作线程卡死、后续请求全部 120 s 超时。
卡住时 `docker exec turnstile-solver kill -USR1 <python 的 pid>` 把线程栈打到日志里（发给容器本身会被 init 接走）。

## 部署

镜像基于 FlareSolverr 镜像，只多一层 patchright 和 ddddocr。在服务器上：

```bash
git clone https://github.com/genguzzz/turnstile-solver && cd turnstile-solver
[ -f solver.env ] || echo "SOLVER_TOKEN=$(openssl rand -hex 24)" > solver.env && chmod 600 solver.env
docker compose up -d --build
```

restockd（或任何实现同一协议的调用方）设置：`solver.external_url = http://127.0.0.1:8192/solve`，`external_token` = `solver.env` 里的值。

## 实现要点（踩过的坑）

- patchright 的 `page.evaluate` 跑在隔离世界，看不到页面全局变量：组件回调把结果写到 `document.body.dataset`。
- `turnstile.render` 遇到 `action: null` 直接抛错：只在有值时传 `action` / `cData`。
- Turnstile iframe 在 closed shadow root 里，`page.frames` 拿不到：按外层 `#ts` 容器坐标点复选框（左侧 ~22px）。
- Playwright sync API 绑定启动线程：浏览器由单个 worker 线程持有，HTTP 线程通过队列提交（顺带串行化）。
- xvfb-run 当 PID 1 会一直等 Xvfb 的就绪信号：compose 里 `init: true`。

## 排障

- `docker logs turnstile-solver`：每次求解记录站点与耗时，失败原因原样返回给调用方。
- 超时会把页面截图存到容器内 `/tmp/last-fail.png`（`docker cp turnstile-solver:/tmp/last-fail.png .`）。
- 实测：Turnstile 冷启动 8 s、热 6–7 s；常驻约 300 MB，空闲 5 分钟后浏览器退出。
- 一直超时：Turnstile 判定环境可疑，通常是出口 IP 信誉或 Chromium 版本；先 `docker compose build --pull` 跟随 FlareSolverr 升级 Chromium。

## 许可

MIT，见 [LICENSE](LICENSE)。仅用于你有权访问的站点；遵守目标站点的服务条款是使用者自己的责任。
