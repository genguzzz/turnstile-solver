"""Captcha solver for restockd's external-solver contract (Turnstile, reCAPTCHA v2, image codes).

POST /solve   Authorization: Bearer <SOLVER_TOKEN>
  request  {"kind":"turnstile"|"recaptcha_v2","site_key":"...","page_url":"https://shop.example/cart","action":"","cdata":"",
            "proxy":"socks5://127.0.0.1:1080"}   (proxy optional: the site's egress; the token is made from that IP)
           add "click":"#login" to use the real page instead (see below); with it, optional
           "cookies":"a=1; b=2" and "user_agent":"..." open that page in the caller's session
           {"kind":"image","image":"<base64 png/jpg>","page_url":"..."}   (classic text captcha, OCR by ddddocr)
  response {"token":"...","user_agent":"..."} | {"error":"..."}   (image: token = recognised text)
GET  /healthz -> ok

How: a headful Chromium (patchright, under Xvfb) opens page_url, but that one request is
fulfilled locally with a minimal page that only renders the widget. The widget therefore runs
on the right hostname (tokens are bound to it) without touching the shop's real page. The
browser starts on demand and closes after IDLE_SEC without requests.

Click mode ("click": CSS selector of the page's own submit button): some sites only accept a token
from their own widget fired by a real click and posted within about a second (seen on a WHMCS
login). The solver then loads the real page, points that form's action at javascript:void(0) so
nothing is sent, fills empty required fields with throw-away values, clicks the button and reads the
token the widget writes to its response field: the caller must submit it at once. Pages behind the
caller's session (a WHMCS checkout with its cart) get the caller's cookies and user agent, so the
widget runs in the same session and from the same browser identity that will post the form.

reCAPTCHA v2 is rendered invisible and executed (WHMCS uses invisible keys); a checkbox key
falls back to the checkbox. An image challenge is not solved: the request fails instead.

Image codes skip the browser: ddddocr's default model (loaded on first use) reads them in ~50 ms.
Every image is kept in SAMPLES_DIR as <time>-<host>-<answer>.<ext> (newest SAMPLES_KEEP) so a
wrong answer can be checked later against what the site rejected.
"""

import base64
import faulthandler
import json
import logging
import os
import queue
import signal
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from patchright.sync_api import sync_playwright

LISTEN = os.environ.get("SOLVER_LISTEN", "127.0.0.1:8192")
TOKEN = os.environ.get("SOLVER_TOKEN", "")
CHROMIUM = os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium")
IDLE_SEC = int(os.environ.get("IDLE_SEC", "300"))
SOLVE_TIMEOUT = int(os.environ.get("SOLVE_TIMEOUT_SEC", "60"))
SAMPLES_DIR = os.environ.get("SAMPLES_DIR", "/samples")
SAMPLES_KEEP = int(os.environ.get("SAMPLES_KEEP", "300"))

log = logging.getLogger("turnstile-solver")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")

STUB = """<!doctype html><html><head><meta charset="utf-8"><title>verify</title></head>
<body style="margin:40px">
<div id="ts"></div>
<script>
// Defined before api.js loads (its onload callback must exist by then). Results go into the DOM:
// patchright evaluates in an isolated world that cannot see page globals.
window.__tsReady = function () {
  var options = %(options)s;
  options.callback = function (t) { document.body.dataset.tsToken = t; };
  options['error-callback'] = function (e) { document.body.dataset.tsError = 'code ' + String(e); return true; };
  options['expired-callback'] = function () { delete document.body.dataset.tsToken; };
  try { turnstile.render('#ts', options); } catch (e) { document.body.dataset.tsError = 'render: ' + String(e); }
};
</script>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js?onload=__tsReady&render=explicit"></script>
</body></html>"""


RC_STUB = """<!doctype html><html><head><meta charset="utf-8"><title>verify</title></head>
<body style="margin:40px">
<div id="rc"></div>
<script>
// Same contract as STUB: results in the DOM. Invisible first; a key of the checkbox type
// rejects invisible rendering, then the checkbox is rendered and clicked by the solver.
window.__rcReady = function () {
  var base = {sitekey: %(site_key)s,
    callback: function (t) { document.body.dataset.tsToken = t; },
    'error-callback': function () { document.body.dataset.tsError = 'widget error'; },
    'expired-callback': function () { delete document.body.dataset.tsToken; }};
  try {
    var id = grecaptcha.render('rc', Object.assign({size: 'invisible'}, base));
    grecaptcha.execute(id);
    document.body.dataset.rcMode = 'invisible';
  } catch (e) {
    try {
      document.getElementById('rc').innerHTML = '';
      grecaptcha.render('rc', base);
      document.body.dataset.rcMode = 'checkbox';
    } catch (e2) { document.body.dataset.tsError = 'render: ' + String(e2); }
  }
};
</script>
<script src="https://www.google.com/recaptcha/api.js?onload=__rcReady&render=explicit"></script>
</body></html>"""

KINDS = ("turnstile", "recaptcha_v2", "image")

# Form fields a widget writes its token to, in the order they are looked for.
RESPONSE_FIELDS = ("g-recaptcha-response", "h-captcha-response", "cf-turnstile-response")

# Runs on the submit button before the click: point its form at javascript:void(0) so submitting it sends
# nothing, and fill the empty required / credential inputs with throw-away values so the browser's own
# validation lets the click through. The token is then read from the widget's response field.
PREPARE_FORM = """(button) => {
  const form = button.form || button.closest('form');
  if (!form) return false;
  form.setAttribute('action', 'javascript:void(0)');
  for (const input of form.querySelectorAll('input')) {
    if (input.name === 'accepttos') input.checked = true;  // WHMCS terms box, often required by the page's own checks
    if (input.value || input.type === 'hidden' || input.type === 'checkbox' || input.type === 'radio') continue;
    if (!input.required && input.type !== 'email' && input.type !== 'password') continue;
    input.value = input.type === 'email' ? 'solver@example.com' : 'solver-placeholder-1';
  }
  return true;
}"""

# Reads the first non-empty widget response field (the widget fills it before the form is submitted).
READ_RESPONSE = """(names) => {
  for (const name of names) {
    for (const field of document.getElementsByName(name)) {
      if (field.value) return field.value;
    }
  }
  return '';
}"""


class ImageReader:
    """ddddocr wrapper: one model, loaded lazily, used under a lock (onnx session is not shared-safe)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.ocr = None

    def read(self, data):
        with self.lock:
            if self.ocr is None:
                import ddddocr  # heavy import: only when the first image arrives

                self.ocr = ddddocr.DdddOcr(show_ad=False)
            raw = self.ocr.classification(data)
        return "".join(ch for ch in raw if ch.isalnum()).upper()


def save_sample(data, host, answer):
    """Keep the image for later diagnosis; never fail the request because of it."""
    try:
        os.makedirs(SAMPLES_DIR, exist_ok=True)
        ext = "jpg" if data[:3] == b"\xff\xd8\xff" else "png"
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{int(time.time() * 1000) % 1000:03d}-{host or 'unknown'}-{answer or 'EMPTY'}.{ext}"
        with open(os.path.join(SAMPLES_DIR, name), "wb") as f:
            f.write(data)
        for old in sorted(os.listdir(SAMPLES_DIR))[:-SAMPLES_KEEP]:
            os.remove(os.path.join(SAMPLES_DIR, old))
        return name
    except OSError as exc:
        log.warning("save sample: %s", exc)
        return ""


READER = ImageReader()


def proxy_option(raw):
    """restockd's egress URL (http://user:pass@host:port, socks5://host:port) -> Playwright proxy dict."""
    if not raw:
        return None
    parts = urlsplit(raw)
    scheme = {"socks5h": "socks5"}.get(parts.scheme, parts.scheme)
    if scheme not in ("http", "https", "socks5") or not parts.hostname or not parts.port:
        raise ValueError(f"unsupported proxy scheme or address: {scheme}")
    option = {"server": f"{scheme}://{parts.hostname}:{parts.port}"}
    if parts.username:
        if scheme == "socks5":
            raise ValueError("Chromium does not support socks5 proxies with credentials")
        option["username"], option["password"] = unquote(parts.username), unquote(parts.password or "")
    return option


def parse_cookies(header, page_url):
    """'a=1; b=2' (a Cookie header) -> Playwright cookies scoped to page_url's host, path /."""
    target = urlsplit(page_url)
    base = f"{target.scheme}://{target.netloc}/"
    cookies = []
    for part in header.split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name:
            cookies.append({"name": name, "value": value, "url": base})
    return cookies


class Browser:
    """One Chromium, started lazily and owned by a single worker thread.

    Playwright's sync API is bound to the thread that started it, while the HTTP server uses a
    thread per request; requests are therefore handed to the worker through a queue (which also
    serialises solves - they are rare and short)."""

    def __init__(self):
        self.jobs = queue.Queue()
        self.pw = None
        self.browser = None
        self.last_used = 0.0
        self.closing = []  # contexts to close after the reply went out (click-mode tokens age fast)
        threading.Thread(target=self._worker, daemon=True).start()

    def solve(self, kind, site_key, page_url, action="", cdata="", proxy="", click="", cookies="", user_agent=""):
        done = Future()
        self.jobs.put((done, (kind, site_key, page_url, action, cdata, proxy, click, cookies, user_agent)))
        return done.result(timeout=SOLVE_TIMEOUT + 60)

    def _worker(self):
        while True:
            try:
                done, args = self.jobs.get(timeout=30)
            except queue.Empty:
                if self.browser is not None and time.time() - self.last_used > IDLE_SEC:
                    self._stop()
                continue
            if not done.set_running_or_notify_cancel():
                continue
            self.last_used = time.time()
            try:
                self._start()
                done.set_result(self._solve(*args))
            except Exception as exc:  # noqa: BLE001
                self._stop()  # a broken browser must not poison the next request
                done.set_exception(exc)
            finally:
                for context in self.closing:
                    try:
                        context.close()
                    except Exception:  # noqa: BLE001
                        pass
                self.closing.clear()
                self.last_used = time.time()

    def _start(self):
        if self.browser is not None:
            return
        log.info("starting chromium")
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(
            executable_path=CHROMIUM,
            headless=False,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--window-size=800,600"],
        )

    def _stop(self):
        if self.pw is None:
            return
        log.info("stopping chromium")
        try:
            if self.browser is not None:
                self.browser.close()
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self.browser, self.pw = None, None

    def _solve(self, kind, site_key, page_url, action, cdata, proxy="", click="", cookies="", user_agent=""):
        if click:
            return self._solve_click(page_url, click, proxy, cookies, user_agent)
        target = urlsplit(page_url)
        stub_url = f"{target.scheme}://{target.netloc}{target.path or '/'}"
        if kind == "recaptcha_v2":
            html = RC_STUB % {"site_key": json.dumps(site_key)}
        else:
            # Only pass action / cData when given: turnstile.render throws on null values.
            options = {"sitekey": site_key}
            if action:
                options["action"] = action
            if cdata:
                options["cData"] = cdata
            html = STUB % {"options": json.dumps(options)}
        # Some sites only accept a token made from the IP that posts the form (or refuse this host's IP):
        # restockd passes the site's egress proxy, and the widget runs through it.
        context = self.browser.new_context(viewport={"width": 800, "height": 600}, proxy=proxy_option(proxy))
        try:
            page = context.new_page()
            page.route(stub_url + "*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html))
            page.goto(stub_url, wait_until="domcontentloaded", timeout=30_000)
            deadline = time.time() + SOLVE_TIMEOUT
            clicked, next_click = 0, time.time() + 3  # give non-interactive mode a chance first
            while time.time() < deadline:
                token = page.evaluate("document.body.dataset.tsToken || ''")
                if token:
                    return {"token": token, "user_agent": page.evaluate("navigator.userAgent")}
                error = page.evaluate("document.body.dataset.tsError || ''")
                if error:
                    raise RuntimeError(f"{kind} error {error}")
                if kind == "recaptcha_v2":
                    if self._recaptcha_image_challenge(page):
                        raise RuntimeError("recaptcha_v2: image challenge shown (not solved automatically)")
                    if clicked < 2 and time.time() >= next_click and self._click_recaptcha_checkbox(page):
                        clicked += 1
                        next_click = time.time() + 6
                # Managed / interactive Turnstile widgets show a checkbox; click it a few times at most.
                elif clicked < 4 and time.time() >= next_click and self._click_checkbox(page):
                    clicked += 1
                    next_click = time.time() + 6
                page.wait_for_timeout(1000)
            try:
                page.screenshot(path="/tmp/last-fail.png")  # docker cp turnstile-solver:/tmp/last-fail.png .
            except Exception:  # noqa: BLE001
                pass
            raise TimeoutError(f"no token within {SOLVE_TIMEOUT}s")
        finally:
            context.close()

    def _solve_click(self, page_url, selector, proxy="", cookies="", user_agent=""):
        options = {"viewport": {"width": 1200, "height": 900}, "proxy": proxy_option(proxy)}
        if user_agent:
            options["user_agent"] = user_agent
        context = self.browser.new_context(**options)
        if cookies:
            context.add_cookies(parse_cookies(cookies, page_url))
        # Closed by the worker after the reply: the token must reach the caller without that delay.
        self.closing.append(context)
        deadline = time.time() + SOLVE_TIMEOUT  # one budget for every step: slow sites must not stack timeouts

        def left_ms():
            return max(int((deadline - time.time()) * 1000), 1)

        # No request interception here: a route handler firing while the context closes deadlocks the
        # sync API (seen as the worker hanging on context.close()). The form is disarmed in the page instead.
        page = context.new_page()
        page.goto(page_url, wait_until="domcontentloaded", timeout=left_ms())
        button = page.locator(selector).first
        # Themes may hide the form's real submit button behind a styled one that only forwards the click
        # (WHMCS Lagom checkout: visible #checkout -> hidden #submit-checkout); attached is enough.
        button.wait_for(state="attached", timeout=left_ms())
        # The site's widget must be rendered before the click, or the form goes out without a token.
        page.locator('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare"]').first.wait_for(state="attached", timeout=left_ms())
        if not button.evaluate(PREPARE_FORM):
            raise RuntimeError(f"click: {selector} is not inside a form")
        user_agent = page.evaluate("navigator.userAgent")
        if button.is_visible():
            button.click(timeout=left_ms())
        else:
            button.evaluate("b => b.click()")  # fires the same widget handler the forwarding button would
        next_check = time.time() + 1
        while time.time() < deadline:
            token = page.evaluate(READ_RESPONSE, list(RESPONSE_FIELDS))
            if token:
                return {"token": token, "user_agent": user_agent}
            if time.time() >= next_check:  # slow check: keep it off the token's path
                next_check = time.time() + 1
                if self._recaptcha_image_challenge(page):
                    raise RuntimeError("recaptcha_v2: image challenge shown (not solved automatically)")
            page.wait_for_timeout(50)
        raise TimeoutError(f"click: no token within {SOLVE_TIMEOUT}s")

    @staticmethod
    def _recaptcha_image_challenge(page):
        """The image challenge lives in the bframe iframe, which becomes visible (tall) when shown."""
        for frame in page.locator('iframe[src*="recaptcha"][src*="bframe"]').all():
            box = frame.bounding_box()
            if box and box["height"] > 100:
                return True
        return False

    @staticmethod
    def _click_recaptcha_checkbox(page):
        """Checkbox mode only: the anchor iframe is in the normal DOM."""
        if page.evaluate("document.body.dataset.rcMode || ''") != "checkbox":
            return False
        anchor = page.frame_locator('iframe[src*="recaptcha"][src*="anchor"]').locator("#recaptcha-anchor")
        try:
            anchor.click(timeout=3000, delay=80)
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _click_checkbox(page):
        """Click the widget's checkbox by coordinates.

        The challenge iframe lives in a closed shadow root, so it is not reachable through
        page.frames; the outer #ts container is. The checkbox sits ~22px from its left edge,
        vertically centred (widget is 300x65)."""
        box = page.locator("#ts").bounding_box()
        if not box or box["height"] < 40:
            return False  # widget not rendered yet (or invisible mode)
        page.mouse.move(box["x"] + 120, box["y"] + 10, steps=8)
        page.mouse.click(box["x"] + 22, box["y"] + box["height"] / 2, delay=80)
        return True


BROWSER = Browser()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _reply(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/healthz":
            self._reply(200, {"ok": True, "browser": BROWSER.browser is not None, "queued": BROWSER.jobs.qsize()})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/solve":
            return self._reply(404, {"error": "not found"})
        if TOKEN and self.headers.get("Authorization", "") != f"Bearer {TOKEN}":
            return self._reply(401, {"error": "unauthorized"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
        except ValueError:
            return self._reply(400, {"error": "bad json"})
        kind, site_key, page_url = req.get("kind", "turnstile"), req.get("site_key", ""), req.get("page_url", "")
        if kind not in KINDS:
            return self._reply(400, {"error": f"unsupported kind {kind}"})
        if kind == "image":
            return self._solve_image(req, page_url)
        if not site_key or not page_url.startswith(("https://", "http://")):
            return self._reply(400, {"error": "site_key and page_url are required"})
        started = time.time()
        try:
            proxy_option(req.get("proxy", ""))  # reject a bad proxy before queueing
            result = BROWSER.solve(kind, site_key, page_url, req.get("action", ""), req.get("cdata", ""), req.get("proxy", ""), req.get("click", ""),
                                   req.get("cookies", ""), req.get("user_agent", ""))
        except Exception as exc:  # noqa: BLE001 - report every failure to the caller
            log.warning("solve %s failed after %.1fs: %s", urlsplit(page_url).netloc, time.time() - started, exc)
            return self._reply(200, {"error": str(exc)})
        via = urlsplit(req.get("proxy", "")).port or "direct"
        mode = " (click)" if req.get("click") else ""
        log.info("solved %s%s %s via %s in %.1fs", kind, mode, urlsplit(page_url).netloc, via, time.time() - started)
        self._reply(200, result)

    def _solve_image(self, req, page_url):
        try:
            data = base64.b64decode(req.get("image", ""), validate=True)
        except ValueError:
            return self._reply(400, {"error": "image must be base64"})
        if not data:
            return self._reply(400, {"error": "image is required"})
        host = urlsplit(page_url).netloc
        started = time.time()
        try:
            answer = READER.read(data)
        except Exception as exc:  # noqa: BLE001
            log.warning("image %s ocr failed: %s", host, exc)
            return self._reply(200, {"error": f"ocr: {exc}"})
        sample = save_sample(data, host, answer)
        log.info("solved image %s -> %r in %.0fms (%d bytes, sample %s)", host, answer, (time.time() - started) * 1000, len(data), sample)
        if not answer:
            return self._reply(200, {"error": "ocr: empty answer"})
        self._reply(200, {"token": answer})


def main():
    faulthandler.register(signal.SIGUSR1)  # docker exec turnstile-solver kill -USR1 <pid>: dump thread stacks
    if not TOKEN:
        log.warning("SOLVER_TOKEN is empty: /solve is unauthenticated")
    host, port = LISTEN.rsplit(":", 1)
    server = ThreadingHTTPServer((host, int(port)), Handler)
    log.info("listening on %s", LISTEN)
    server.serve_forever()


if __name__ == "__main__":
    main()
