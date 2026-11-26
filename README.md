# turnstile-solver

验证码 token 求解服务（Cloudflare Turnstile、reCAPTCHA v2），实现 restockd 的外部求解协议（设置页「外部求解服务」）：

```
POST http://127.0.0.1:8192/solve   Authorization: Bearer <SOLVER_TOKEN>
{"kind":"turnstile"|"recaptcha_v2","site_key":"...","page_url":"https://usvps24.com/cart","action":""}
→ {"token":"...","user_agent":"..."}   失败 → {"error":"..."}
GET /healthz → {"ok":true,"browser":false}
```

原理：有头 Chromium（patchright，Xvfb）打开 `page_url`，但这一个请求被就地替换成只渲染 Turnstile
组件的最小页面——token 绑定的 hostname 正确，且不会访问商家真实页面（不触发它们的频率限制）。
浏览器按需启动，空闲 `IDLE_SEC`（默认 300 秒）后关闭；求解串行。

reCAPTCHA v2 先按隐形组件渲染并 `execute`（WHMCS 自带验证码用隐形 key），复选框 key 退回点复选框；
出现图片挑战直接报错，不做破解。注意：这样拿到的 token 有的站点后端不认（SixtyNet 的 WHMCS 登录实测
「Captcha verification failed」，同一账号真实浏览器点按钮能登录），只适合校验宽松的站点。

## 部署（greencloud）

镜像基于 FlareSolverr 镜像，只多一层 patchright。

```bash
rsync -a --exclude .git ./ greencloud:/opt/turnstile-solver/
ssh greencloud
cd /opt/turnstile-solver
[ -f solver.env ] || echo "SOLVER_TOKEN=$(openssl rand -hex 24)" > solver.env && chmod 600 solver.env
docker compose up -d --build
```

restockd 设置：`solver.external_url = http://127.0.0.1:8192/solve`，`external_token` = `solver.env` 里的值。

## 实现要点（踩过的坑）

- patchright 的 `page.evaluate` 跑在隔离世界，看不到页面全局变量：组件回调把结果写到 `document.body.dataset`。
- `turnstile.render` 遇到 `action: null` 直接抛错：只在有值时传 `action` / `cData`。
- Turnstile iframe 在 closed shadow root 里，`page.frames` 拿不到：按外层 `#ts` 容器坐标点复选框（左侧 ~22px）。
- Playwright sync API 绑定启动线程：浏览器由单个 worker 线程持有，HTTP 线程通过队列提交（顺带串行化）。
- xvfb-run 当 PID 1 会一直等 Xvfb 的就绪信号：compose 里 `init: true`。

## 排障

- `docker logs turnstile-solver`：每次求解记录站点与耗时，失败原因原样返回给调用方。
- 超时会把页面截图存到容器内 `/tmp/last-fail.png`（`docker cp turnstile-solver:/tmp/last-fail.png .`）。
- 实测（2026-11-24，绿云）：usvps24 冷启动 8 s、热 6–7 s；常驻约 300 MB，空闲 5 分钟后浏览器退出。
- 一直超时：Turnstile 判定环境可疑，通常是出口 IP 信誉或 Chromium 版本；先 `docker compose build --pull` 跟随 FlareSolverr 升级 Chromium。
