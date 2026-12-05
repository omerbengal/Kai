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
MFA_VALUES = {"sms": "OneWaySMS", "call": "TwoWayVoiceMobile", "app": "PhoneAppOTP"}   # app = authenticator code
PASSWORD_TILE = "שימוש בסיסמה שלי"   # the method-picker tile (he-IL locale)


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

    def ensure_login(self, get_code, method="sms", timeout_s=600):
        """Open the platform; if Microsoft asks to sign in, do it. get_code(method) -> code or None.

        Flow seen live on 05/12/2026: email -> a passkey prompt ("פנים, טביעת אצבע...") that falls back after
        ~10-60s to a method picker -> "שימוש בסיסמה שלי" -> password -> second-factor picker (data-value
        OneWaySMS / TwoWayVoiceMobile / PhoneAppOTP / CompanionAppsNotification / FidoKey) -> code (otc) ->
        "stay signed in?". The SMS code is valid only a few minutes."""
        page = self.page()
        if not getattr(self, "_no_passkey", False):
            # Headless has no passkey UI: Microsoft's "פנים, טביעת אצבע..." prompt then hangs forever (seen
            # 05/12/2026 after the account picker). Reject WebAuthn at once so it falls back to the method picker.
            page.context.add_init_script(
                "try{if(navigator.credentials){navigator.credentials.get=()=>Promise.reject("
                "new DOMException('no passkey','NotAllowedError'));}}catch(e){}")
            self._no_passkey = True
        page.goto(self.cfg["url"], wait_until="domcontentloaded", timeout=60000)
        try:
            page.wait_for_load_state("networkidle", timeout=30000)
        except Exception:
            pass
        if not self.on_login_page(page):
            return page
        self.log("login: microsoft page")
        deadline = time.time() + timeout_s
        done = set()
        last_dbg = time.time()
        while time.time() < deadline:
            page.wait_for_timeout(1500)
            if time.time() - last_dbg > 25:   # stuck? leave a trace (url + screenshot, never a filled password)
                last_dbg = time.time()
                self.log(f"login: still on {page.url[:70]} done={sorted(done)}")
                if "pw" not in done or "otc" in done or "mfa" in done:
                    self.shot(page, "login_wait")
            if not self.on_login_page(page):
                self.log("login: done")
                return page

            def vis(sel):
                loc = page.locator(sel)
                return loc.count() and loc.first.is_visible()
            # an empty-field hint ("הזן את הסיסמה שלך") also uses #passwordError, so it counts only after we typed
            if ("pw" in done and vis("#passwordError")) or ("user" in done and vis("#usernameError"))                     or "שגויים" in (page.inner_text("body") or ""):
                self.shot(page, "login_rejected")
                raise LoginFailed("microsoft rejected the user or password")
            if vis("input[name=loginfmt]") and "user" not in done:
                page.fill("input[name=loginfmt]", golink_secrets.credentials()[0])
                page.keyboard.press("Enter")
                done.add("user")
                continue
            # "בחר חשבון" (account picker, shown once the profile remembers the user): pick the bot's account
            acct = page.locator("#tilesHolder [role=button], #tilesHolder .tile").filter(
                has_text=golink_secrets.credentials()[0].split("@")[0])
            if acct.count() and acct.first.is_visible() and "acct" not in done:
                self.log("login: account picker")
                acct.first.click()
                done.add("acct")
                continue
            pw_tile = page.get_by_role("button", name=PASSWORD_TILE)
            if pw_tile.count() and pw_tile.first.is_visible() and "tile" not in done:
                pw_tile.first.click()
                done.add("tile")
                continue
            if vis("input[name=passwd]") and "pw" not in done:
                page.fill("input[name=passwd]", golink_secrets.credentials()[1])
                page.keyboard.press("Enter")
                done.add("pw")
                continue
            val = MFA_VALUES.get(method, "OneWaySMS")
            if vis(f"div[data-value='{val}']") and "mfa" not in done:
                self.log(f"login: choosing {method}")
                page.locator(f"div[data-value='{val}']").first.click()
                done.add("mfa")
                continue
            if vis("input[name=otc]") and "otc" not in done:
                code = get_code(method)
                if not code:
                    raise LoginFailed("no code from Omer in time")
                page.fill("input[name=otc]", code)
                page.keyboard.press("Enter")
                done.add("otc")
                continue
            if "otc" in done and vis("input[name=otc]") and vis(".has-error, #idSpan_SAOTCC_Error_OTC"):
                self.shot(page, "otc_rejected")
                raise LoginFailed("the code was not accepted (expired or wrong)")
            # "stay signed in?" - yes, so the session lasts and Omer is asked for codes rarely
            if vis("#KmsiCheckboxField, input[name=DontShowAgain]"):
                try:
                    page.locator("#KmsiCheckboxField, input[name=DontShowAgain]").first.check()
                except Exception:
                    pass
                page.locator("#idSIButton9").first.click()
                continue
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
    {"upload": sel} | {"click": sel} | {"wait": sel, "state"?: "attached"} | {"read": sel, "attr": "value"|"text"|"href"}].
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
            page.wait_for_selector(step["wait"], timeout=step.get("timeout", 60000), state=step.get("state", "visible"))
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
