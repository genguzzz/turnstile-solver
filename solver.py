"""Captcha token solver for restockd's external-solver contract (Turnstile, reCAPTCHA v2).

POST /solve   Authorization: Bearer <SOLVER_TOKEN>
  request  {"kind":"turnstile"|"recaptcha_v2","site_key":"...","page_url":"https://shop.example/cart","action":"","cdata":""}
  response {"token":"...","user_agent":"..."} | {"error":"..."}
GET  /healthz -> ok

How: a headful Chromium (patchright, under Xvfb) opens page_url, but that one request is
fulfilled locally with a minimal page that only renders the widget. The widget therefore runs
on the right hostname (tokens are bound to it) without touching the shop's real page. The
browser starts on demand and closes after IDLE_SEC without requests.

reCAPTCHA v2 is rendered invisible and executed (WHMCS uses invisible keys); a checkbox key
falls back to the checkbox. An image challenge is not solved: the request fails instead.
"""

import json
import logging
import os
import queue
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from patchright.sync_api import sync_playwright

LISTEN = os.environ.get("SOLVER_LISTEN", "127.0.0.1:8192")
TOKEN = os.environ.get("SOLVER_TOKEN", "")
CHROMIUM = os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium")
IDLE_SEC = int(os.environ.get("IDLE_SEC", "300"))
SOLVE_TIMEOUT = int(os.environ.get("SOLVE_TIMEOUT_SEC", "60"))

log = logging.getLogger("turnstile-solver")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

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

KINDS = ("turnstile", "recaptcha_v2")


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
        threading.Thread(target=self._worker, daemon=True).start()

    def solve(self, kind, site_key, page_url, action="", cdata=""):
        done = Future()
        self.jobs.put((done, (kind, site_key, page_url, action, cdata)))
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

    def _solve(self, kind, site_key, page_url, action, cdata):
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
        context = self.browser.new_context(viewport={"width": 800, "height": 600})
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
        if not site_key or not page_url.startswith(("https://", "http://")):
            return self._reply(400, {"error": "site_key and page_url are required"})
        started = time.time()
        try:
            result = BROWSER.solve(kind, site_key, page_url, req.get("action", ""), req.get("cdata", ""))
        except Exception as exc:  # noqa: BLE001 - report every failure to the caller
            log.warning("solve %s failed after %.1fs: %s", urlsplit(page_url).netloc, time.time() - started, exc)
            return self._reply(200, {"error": str(exc)})
        log.info("solved %s %s in %.1fs", kind, urlsplit(page_url).netloc, time.time() - started)
        self._reply(200, result)


def main():
    if not TOKEN:
        log.warning("SOLVER_TOKEN is empty: /solve is unauthenticated")
    host, port = LISTEN.rsplit(":", 1)
    server = ThreadingHTTPServer((host, int(port)), Handler)
    log.info("listening on %s", LISTEN)
    server.serve_forever()


if __name__ == "__main__":
    main()
