"""The shortener platform, driven with Playwright in the bot's own persistent browser profile (05/12/2026).

Login is a Microsoft (Entra ID) account: email -> password -> second factor (SMS by default, Omer msg 23516;
`/mfa call|app` in the bot's DM switches) -> "stay signed in". The second factor's code comes from Omer
through the `get_code` callback (the bot tags him and waits for his DM). The password is read from DPAPI
at the moment it is typed and never logged, printed or screenshotted.

The platform's own pages (where to paste a link / upload a file, where the short link appears) are filled in
`config/golink.json` -> "platform" after the first live exploration with Omer; until then shorten_* raise
PlatformNotReady and the bot tells Omer instead of guessing.
"""
import os
import time

import golink_secrets

PROFILE_DIR = os.environ.get("GOLINK_PROFILE_DIR", "D:/KaiBots/golink/browser_profile")
SHOT_DIR = "D:/KaiBots/golink/logs/shots"

MS_HOST = "login.microsoftonline.com"
MFA_VALUES = {"sms": "OneWaySMS", "call": "TwoWayVoiceMobile", "app": "PhoneAppNotification"}


class PlatformNotReady(Exception):
    pass


class LoginFailed(Exception):
    pass


class Platform:
    def __init__(self, cfg, log=print, headless=True):
        self.cfg = cfg
        self.log = log
        self.headless = headless
        self._pw = None
        self.ctx = None

    # -------------------------------------------------------------- browser
    def open(self):
        if self.ctx:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(PROFILE_DIR, headless=self.headless,
                                                               locale="he-IL", accept_downloads=True)

    def close(self):
        try:
            if self.ctx:
                self.ctx.close()
            if self._pw:
                self._pw.stop()
        finally:
            self.ctx = self._pw = None

    def page(self):
        self.open()
        return self.ctx.pages[0] if self.ctx.pages else self.ctx.new_page()

    def shot(self, page, name):
        """Screenshot for debugging - only on pages that never show the password field filled."""
        os.makedirs(SHOT_DIR, exist_ok=True)
        p = os.path.join(SHOT_DIR, f"{time.strftime('%Y%m%d_%H%M%S')}_{name}.png")
        try:
            page.screenshot(path=p)
        except Exception:
            return None
        return p

    # -------------------------------------------------------------- login
    def on_login_page(self, page):
        return MS_HOST in (page.url or "")

    def ensure_login(self, get_code, method="sms", timeout_s=300):
        """Open the platform; if Microsoft asks to sign in, do it. get_code(prompt) -> code or None."""
        page = self.page()
        page.goto(self.cfg["url"], wait_until="domcontentloaded", timeout=60000)
        page.wait_for_load_state("networkidle", timeout=30000)
        if not self.on_login_page(page):
            return page
        user, password = golink_secrets.credentials()
        self.log("login: microsoft page")
        page.fill("input[name=loginfmt]", user)
        page.click("#idSIButton9")
        page.wait_for_selector("input[name=passwd]", timeout=30000)
        page.fill("input[name=passwd]", password)
        del password
        page.click("#idSIButton9")
        deadline = time.time() + timeout_s
        asked = False
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            if not self.on_login_page(page):
                self.log("login: done")
                return page
            if page.locator("#passwordError, #usernameError").count():
                raise LoginFailed("microsoft rejected the user or password")
            # second-factor method picker
            val = MFA_VALUES.get(method, "OneWaySMS")
            opt = page.locator(f"div[data-value='{val}']")
            if opt.count() and opt.first.is_visible():
                self.log(f"login: choosing {method}")
                opt.first.click()
                continue
            # code entry
            if page.locator("input[name=otc]").count() and page.locator("input[name=otc]").first.is_visible():
                if asked:
                    raise LoginFailed("the code was not accepted")
                code = get_code("sms" if method == "sms" else method)
                if not code:
                    raise LoginFailed("no code from Omer in time")
                page.fill("input[name=otc]", code)
                page.click("#idSubmit_SAOTCC_Continue")
                asked = True
                continue
            # "stay signed in?" - yes, so the session lasts and Omer is asked for codes rarely
            kmsi = page.locator("#KmsiCheckboxField, input[name=DontShowAgain]")
            if kmsi.count():
                try:
                    kmsi.first.check()
                except Exception:
                    pass
                page.click("#idSIButton9")
                continue
            # app approval: nothing to type, Omer approves on his phone
            if method == "app" and not asked:
                get_code("app")
                asked = True
        self.shot(page, "login_timeout")
        raise LoginFailed("login did not finish in time")

    # -------------------------------------------------------------- shorten (filled after exploration)
    def _flow(self, name):
        flow = (self.cfg.get("platform") or {}).get(name)
        if not flow:
            raise PlatformNotReady(name)
        return flow

    def shorten_url(self, url, get_code, method="sms"):
        flow = self._flow("url")
        page = self.ensure_login(get_code, method)
        return run_flow(page, flow, {"url": url})

    def shorten_file(self, path, get_code, method="sms"):
        flow = self._flow("file")
        page = self.ensure_login(get_code, method)
        return run_flow(page, flow, {"file": path})


def run_flow(page, flow, values):
    """A small declarative flow from config: [{"goto": url} | {"fill": sel, "value": "{url}"} |
    {"upload": sel} | {"click": sel} | {"wait": sel} | {"read": sel, "attr": "value"|"text"|"href"}].
    Returns the text of the last 'read' step (the short link)."""
    out = None
    for step in flow:
        if "goto" in step:
            page.goto(step["goto"], wait_until="domcontentloaded", timeout=60000)
        elif "fill" in step:
            page.fill(step["fill"], step.get("value", "").format(**values))
        elif "upload" in step:
            page.set_input_files(step["upload"], values["file"])
        elif "click" in step:
            page.click(step["click"], timeout=step.get("timeout", 30000))
        elif "wait" in step:
            page.wait_for_selector(step["wait"], timeout=step.get("timeout", 60000))
        elif "read" in step:
            loc = page.locator(step["read"]).first
            loc.wait_for(timeout=step.get("timeout", 60000))
            attr = step.get("attr", "text")
            out = (loc.input_value() if attr == "value" else loc.inner_text() if attr == "text"
                   else loc.get_attribute(attr))
        if step.get("pause_ms"):
            page.wait_for_timeout(step["pause_ms"])
    if not out or not out.strip():
        raise RuntimeError("no short link on the page")
    return out.strip()
