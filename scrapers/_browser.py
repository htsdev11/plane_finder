# """
# Cloudflare-aware Chrome session for planefinder.net.
#
# Standalone version of the logic in ``browser_manager.py`` +
# ``plane_finder_scraper.py`` (single browser instead of a pool, no Django/Redis).
#
# Flow (same as the API):
#   1. Start undetected Chrome (seleniumbase ``uc=True``) with a persistent profile
#   2. Re-use saved cookies if they still pass Cloudflare, otherwise open the
#      home page, wait for the challenge, click Turnstile if needed
#   3. Warm up the target page (e.g. /airport/JFK) so it sets its own cookies
#   4. Call the JSON API with the browser's own ``fetch()`` — this goes through
#      Chrome's real TLS stack, which is what gets past Cloudflare
#   5. On HTTP 403, re-run the bypass and retry
#
# Usage:
#     with PlaneFinderBrowser(headless=False) as browser:
#         browser.warmup("https://planefinder.net/airport/JFK")
#         resp = browser.fetch("https://planefinder.net/api/airport/times/JFK",
#                              referer="https://planefinder.net/airport/JFK")
# """
#
# import json
# import logging
# import pickle
# import shutil
# import time
# from pathlib import Path
#
# logger = logging.getLogger(__name__)
#
# try:
#     from ._common import ScraperError
# except ImportError:  # run as a plain script
#     from _common import ScraperError
#
#
# HOME_URL = "https://planefinder.net/"
#
# CF_WAIT_TIMEOUT = 30
# RECONNECT_TIME = 5
# TURNSTILE_MAX_RETRIES = 4
# TURNSTILE_RETRY_DELAY = 3
#
# CHALLENGE_TITLE_MARKERS = (
#     "just a moment",
#     "checking your browser",
#     "verify you are human",
#     "attention required",
#     "please wait",
#     "access denied",
# )
#
# STATE_DIR = Path(__file__).parent / ".browser_state"
# PROFILE_DIR = Path.home() / ".planefinder_chrome_profile_standalone"
# COOKIE_FILE = STATE_DIR / "cf_cookies.pkl"
#
# _FETCH_JS = """
# const callback = arguments[arguments.length - 1];
# fetch(arguments[0], {
#     method: 'GET',
#     credentials: 'include',
#     headers: {'accept': 'application/json', 'referer': arguments[1] || ''}
# })
# .then(r => r.text().then(body => callback(JSON.stringify({status: r.status, ok: r.ok, body: body}))))
# .catch(e => callback(JSON.stringify({status: 0, ok: false, body: e.message})));
# """
#
#
# def _chrome_available() -> bool:
#     return any(shutil.which(b) for b in (
#         "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"))
#
#
# class PlaneFinderBrowser:
#     def __init__(self, headless: bool = False):
#         self.headless = headless
#         self.driver = None
#         self._warmed: set[str] = set()
#         # True once this session has got past Cloudflare. After that, plain
#         # navigation is enough and the uc reconnect dance is avoided.
#         self._cleared = False
#
#     # ── lifecycle ─────────────────────────────────────────────────────────
#     def __enter__(self):
#         self.start()
#         return self
#
#     def __exit__(self, *exc):
#         self.close()
#
#     def start(self):
#         if self.driver is not None:
#             return
#         self._launch()
#         if not self._load_cookies():
#             self.open(HOME_URL)
#             if not self.is_blocked():
#                 self._save_cookies()
#
#     def _launch(self):
#         """Build the Chrome session only — no cookie replay, so restart() can
#         reuse it without recursing back through _load_cookies()."""
#         if not _chrome_available():
#             raise RuntimeError("Chrome/Chromium not found in PATH — install Google Chrome first.")
#         from seleniumbase import Driver  # imported lazily so HTTP-only scrapers don't need it
#
#         PROFILE_DIR.mkdir(parents=True, exist_ok=True)
#         STATE_DIR.mkdir(parents=True, exist_ok=True)
#         for lock in ("SingletonCookie", "SingletonLock", "SingletonSocket"):
#             (PROFILE_DIR / lock).unlink(missing_ok=True)
#
#         logger.info("Starting Chrome (headless=%s)", self.headless)
#         self.driver = Driver(
#             uc=True,
#             headless2=self.headless,
#             user_data_dir=str(PROFILE_DIR),
#             chromium_arg="--no-sandbox,--disable-dev-shm-usage,--disable-gpu,--disable-software-rasterizer",
#         )
#         self.driver.set_page_load_timeout(300)
#         self._cleared = False
#
#     def close(self):
#         if self.driver is not None:
#             try:
#                 self.driver.quit()
#             except Exception as exc:
#                 logger.debug("Error closing Chrome: %s", exc)
#             self.driver = None
#
#     def _session_ok(self) -> bool:
#         """A cheap round-trip to chromedriver, with no recovery attempt."""
#         if self.driver is None:
#             return False
#         try:
#             self.driver.current_window_handle
#             return True
#         except Exception as exc:
#             logger.debug("Session check failed: %s", exc)
#             return False
#
#     def ensure_connected(self) -> bool:
#         """
#         Make sure chromedriver is actually attached before using it.
#
#         uc-mode **stops the chromedriver service** while Cloudflare inspects the
#         page (``disconnect()``), and only ``connect()`` restarts it. Any driver
#         call made in between fails with "Connection refused" to the driver's
#         port, which looks like a crashed browser but is just a detached one.
#         """
#         if self._session_ok():
#             return True
#         self._reconnect()
#         return self._session_ok()
#
#     def is_alive(self) -> bool:
#         """Usable session, reconnecting first if uc-mode left it detached."""
#         return self._session_ok() or self.ensure_connected()
#
#     def restart(self):
#         """Throw away a dead session and launch a fresh one."""
#         logger.warning("Restarting Chrome")
#         self.close()
#         self._warmed.clear()
#         self._cleared = False
#         self._launch()
#
#     def ensure_alive(self):
#         """Restart only if the session has actually died."""
#         if not self.is_alive():
#             self.restart()
#
#     # ── Cloudflare handling ───────────────────────────────────────────────
#     def is_blocked(self) -> bool:
#         try:
#             title = (self.driver.title or "").lower()
#         except Exception:
#             return False
#         return any(m in title for m in CHALLENGE_TITLE_MARKERS)
#
#     def _navigate(self, url: str, allow_restart: bool = True):
#         """
#         Go to ``url``, using the uc reconnect dance only while it is needed.
#
#         ``uc_open_with_reconnect`` stops and restarts the chromedriver service
#         on every call. Calling it repeatedly in one session (cookie check, home
#         page, then each warmup) eventually leaves the service dead for good —
#         seleniumbase's ``connect()`` suppresses its own failures, so nothing
#         reports it and the next driver call fails with "Connection refused".
#
#         So it is used once, to clear Cloudflare; after that this session holds
#         the clearance cookie and a plain ``get()`` is enough. If the session has
#         died anyway, Chrome is relaunched once and the navigation retried.
#         """
#         try:
#             if self._cleared:
#                 self.driver.get(url)
#             else:
#                 self.driver.uc_open_with_reconnect(url, reconnect_time=RECONNECT_TIME)
#                 # The helper can leave chromedriver detached; re-attach before
#                 # anything else touches it.
#                 self.ensure_connected()
#             return
#         except Exception as exc:
#             if not allow_restart:
#                 raise
#             logger.warning("Navigation to %s failed (%s)", url, exc)
#             if self._session_ok():
#                 raise  # the session is fine, so this is a real page error
#             self.restart()
#             self._navigate(url, allow_restart=False)
#
#     def open(self, url: str, timeout: int = CF_WAIT_TIMEOUT):
#         """Open a page and get past the Cloudflare challenge."""
#         logger.info("Opening %s", url)
#         self._navigate(url)
#
#         start = time.time()
#         while self.is_blocked() and time.time() - start < timeout:
#             time.sleep(1)
#
#         if self.is_blocked():
#             self._click_turnstile()
#
#         try:
#             from selenium.webdriver.support.ui import WebDriverWait
#             WebDriverWait(self.driver, 10).until(
#                 lambda d: d.execute_script("return document.readyState") in ("complete", "interactive"))
#         except Exception:
#             pass
#
#         blocked = self.is_blocked()
#         if not blocked:
#             # Clearance held: later navigation needs no reconnect dance.
#             self._cleared = True
#         logger.info("Page ready: %r (blocked=%s)", self.driver.title, blocked)
#
#     def _click_turnstile(self) -> bool:
#         try:
#             import tkinter  # noqa: F401  (pyautogui needs it for the GUI click)
#         except ImportError:
#             logger.error("Cloudflare still blocking and the Turnstile click needs tkinter — "
#                          "install it: sudo apt-get install python3-tk python3-dev")
#             return False
#         logger.warning("Still blocked — clicking Turnstile (up to %d tries)", TURNSTILE_MAX_RETRIES)
#         for attempt in range(1, TURNSTILE_MAX_RETRIES + 1):
#             try:
#                 self.driver.uc_gui_click_captcha()
#             except SystemExit:
#                 # pyautogui/mouseinfo calls sys.exit() when tkinter is missing
#                 logger.error("Turnstile click needs tkinter: sudo apt-get install python3-tk python3-dev")
#                 self._reconnect()
#                 return False
#             except Exception as exc:
#                 logger.debug("Turnstile click %d failed: %s", attempt, exc)
#             time.sleep(TURNSTILE_RETRY_DELAY)
#             if any(c["name"] == "cf_clearance" for c in self.driver.get_cookies()):
#                 logger.info("cf_clearance obtained on attempt %d", attempt)
#                 return True
#             try:
#                 self.driver.maximize_window()
#             except Exception:
#                 pass
#             time.sleep(2)
#         logger.warning("No cf_clearance after %d attempts — API calls may 403", TURNSTILE_MAX_RETRIES)
#         return False
#
#     def _reconnect(self):
#         """uc-mode click helpers detach chromedriver; make sure it's attached again."""
#         try:
#             self.driver.connect()
#         except Exception as exc:
#             logger.debug("Reconnect failed: %s", exc)
#
#     def recover(self) -> bool:
#         """Re-run the bypass after a 403."""
#         logger.warning("Cloudflare 403 — re-running bypass")
#         try:
#             self.open(HOME_URL)
#             self._warmed.clear()
#             if not self.is_blocked():
#                 self._save_cookies()
#                 return True
#         except Exception as exc:
#             logger.error("Recovery failed: %s", exc)
#         return False
#
#     # ── cookies ───────────────────────────────────────────────────────────
#     def _save_cookies(self):
#         try:
#             with open(COOKIE_FILE, "wb") as f:
#                 pickle.dump(self.driver.get_cookies(), f)
#         except Exception as exc:
#             logger.debug("Could not save cookies: %s", exc)
#
#     def _load_cookies(self) -> bool:
#         """
#         Try to reuse a previous Cloudflare clearance.
#
#         The persistent Chrome profile already carries cookies between runs, so
#         the first job is simply to check whether they still pass; the saved
#         pickle is a fallback for when the profile has been cleared.
#
#         Cookies are replayed with Selenium's own ``add_cookie``. The previous
#         version used ``execute_cdp_cmd("Network.setCookie", …)``, and a CDP call
#         on an undetected-Chrome session takes the whole session down — which is
#         what left chromedriver unreachable on every run after the first (once a
#         cookie file existed, this branch always ran).
#         """
#         try:
#             self._navigate(HOME_URL)
#         except Exception as exc:
#             logger.debug("Profile check navigation failed: %s", exc)
#             return False
#         if not self.is_blocked():
#             logger.info("Chrome profile still passes Cloudflare")
#             self._cleared = True
#             return True
#
#         if not COOKIE_FILE.exists():
#             return False
#         try:
#             with open(COOKIE_FILE, "rb") as f:
#                 cookies = pickle.load(f)
#         except Exception as exc:
#             logger.debug("Could not read saved cookies: %s", exc)
#             return False
#
#         added = 0
#         for c in cookies:
#             if not (c.get("name") and c.get("value")):
#                 continue
#             cookie = {"name": c["name"], "value": c["value"], "path": c.get("path", "/")}
#             if domain := c.get("domain"):
#                 cookie["domain"] = domain
#             for optional in ("secure", "httpOnly", "expiry"):
#                 if optional in c:
#                     cookie[optional] = c[optional]
#             try:
#                 self.driver.add_cookie(cookie)
#                 added += 1
#             except Exception as exc:
#                 logger.debug("Could not restore cookie %s: %s", cookie["name"], exc)
#
#         logger.info("Restored %d of %d saved cookies", added, len(cookies))
#         if not added:
#             return False
#
#         try:
#             self._navigate(HOME_URL)
#         except Exception as exc:
#             logger.debug("Reload after restoring cookies failed: %s", exc)
#             return False
#         ok = not self.is_blocked()
#         self._cleared = self._cleared or ok
#         logger.info("Saved cookies %s", "still valid" if ok else "expired")
#         return ok
#
#     # ── fetching ──────────────────────────────────────────────────────────
#     def warmup(self, page_url: str):
#         """Visit the HTML page the API call belongs to (once per session)."""
#         if page_url in self._warmed:
#             return
#         self.open(page_url)
#         self._warmed.add(page_url)
#
#     def fetch(self, url: str, referer: str = "", max_attempts: int = 3, delay: int = 2) -> dict:
#         """GET ``url`` with the browser's fetch(). Returns {"status", "ok", "body"}."""
#         last = {"status": 0, "ok": False, "body": "no attempt"}
#         for attempt in range(1, max_attempts + 1):
#             if not self.ensure_connected():
#                 # Reconnecting did not help, so the browser really is gone.
#                 logger.warning("Chrome session unusable before fetch — restarting")
#                 self.restart()
#                 if referer:
#                     self.warmup(referer)
#             raw = self.driver.execute_async_script(_FETCH_JS, url, referer)
#             try:
#                 last = json.loads(raw)
#             except (TypeError, json.JSONDecodeError):
#                 last = {"status": 0, "ok": False, "body": str(raw)}
#
#             logger.info("fetch %s -> HTTP %s (attempt %d)", url, last["status"], attempt)
#             if last["status"] == 200:
#                 return last
#             if last["status"] == 403:
#                 self.recover()
#                 if referer:
#                     self.warmup(referer)
#             if attempt < max_attempts:
#                 time.sleep(delay)
#         return last
#
#     def fetch_json(self, url: str, referer: str = ""):
#         """fetch() and decode JSON. Raises ScraperError on non-200 / bad JSON."""
#         resp = self.fetch(url, referer)
#         if resp["status"] != 200:
#             raise ScraperError(f"{url} returned HTTP {resp['status']}: {resp['body'][:200]}")
#         try:
#             return json.loads(resp["body"])
#         except json.JSONDecodeError as exc:
#             raise ScraperError(f"{url} returned invalid JSON: {exc}") from exc



"""
Headless-by-default browser session for permitted
PlaneFinder access.
"""

import json
import logging
import shutil

from datetime import datetime
from pathlib import Path
from uuid import uuid4


logger = logging.getLogger(__name__)


try:
    from ._common import ScraperError
except ImportError:
    from _common import ScraperError


# =========================================================
# Configuration
# =========================================================

HOME_URL = "https://planefinder.net/"

PAGE_LOAD_TIMEOUT = 30
SCRIPT_TIMEOUT = 25

DEBUG_DIR = (
    Path(__file__).resolve().parent.parent
    / "logs"
    / "browser_debug"
)


CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "checking your browser",
    "verify you are human",
    "performing security verification",
    "please wait",
)


ACCESS_DENIED_MARKERS = (
    "access denied",
    "403 forbidden",
)


# =========================================================
# JavaScript Fetch
# =========================================================

_FETCH_JS = """
const callback = arguments[arguments.length - 1];

fetch(arguments[0], {
    method: 'GET',
    credentials: 'same-origin',
    headers: {
        'accept': 'application/json'
    }
})
.then(response => response.text().then(body => {
    callback(JSON.stringify({
        status: response.status,
        ok: response.ok,
        body: body
    }));
}))
.catch(error => {
    callback(JSON.stringify({
        status: 0,
        ok: false,
        body: error.message
    }));
});
"""


# =========================================================
# Chrome Availability
# =========================================================

def _chrome_available():

    return any(
        shutil.which(binary)
        for binary in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "chrome",
        )
    )


# =========================================================
# Browser Manager
# =========================================================

class PlaneFinderBrowser:

    def __init__(self, headless: bool = True):

        self.headless = headless
        self.driver = None
        self._warmed = set()

    # -----------------------------------------------------
    # Context Manager
    # -----------------------------------------------------

    def __enter__(self):

        try:
            self.start()
            return self

        except BaseException:
            self.close()
            raise

    def __exit__(
        self,
        exc_type,
        exc_value,
        traceback
    ):

        self.close()

        return False

    # -----------------------------------------------------
    # Start Browser
    # -----------------------------------------------------

    def start(self):

        if self.driver is not None:
            return

        if not _chrome_available():

            raise ScraperError(
                "Chrome/Chromium not found in PATH"
            )

        from seleniumbase import Driver

        logger.info(
            "Starting Chrome (headless=%s)",
            self.headless
        )

        try:

            self.driver = Driver(
                headless2=self.headless
            )

            self.driver.set_page_load_timeout(
                PAGE_LOAD_TIMEOUT
            )

            self.driver.set_script_timeout(
                SCRIPT_TIMEOUT
            )

            logger.info(
                "Chrome started successfully"
            )

            self.open(HOME_URL)

        except BaseException:

            self.close()

            raise

    # -----------------------------------------------------
    # Close Browser
    # -----------------------------------------------------

    def close(self):

        driver = self.driver

        self.driver = None
        self._warmed.clear()

        if driver is None:
            return

        try:

            driver.quit()

            logger.info(
                "Chrome closed successfully"
            )

        except Exception:

            logger.warning(
                "Chrome cleanup failed",
                exc_info=True
            )

    # -----------------------------------------------------
    # Browser Health
    # -----------------------------------------------------

    def is_alive(self):

        try:

            return (
                self.driver is not None
                and bool(
                    self.driver.current_window_handle
                )
            )

        except Exception:

            return False

    def ensure_connected(self):

        return self.is_alive()

    def ensure_alive(self):

        if not self.is_alive():

            raise ScraperError(
                "Chrome session is unavailable; "
                "stopping this run"
            )

    # -----------------------------------------------------
    # Page Status
    # -----------------------------------------------------

    def get_page_status(self):

        self.ensure_alive()

        title = (
            self.driver.title or ""
        ).strip().lower()

        if any(
            marker in title
            for marker in ACCESS_DENIED_MARKERS
        ):

            return "access_denied"

        if any(
            marker in title
            for marker in CHALLENGE_TITLE_MARKERS
        ):

            return "verification_required"

        if "attention required" in title:

            return "security_interstitial"

        return "ready"

    def is_blocked(self):

        return self.get_page_status() != "ready"

    # -----------------------------------------------------
    # Debug Files
    # -----------------------------------------------------

    def save_debug(self, reason="browser_error"):

        if self.driver is None:
            return None

        timestamp = datetime.now().strftime(
            "%Y%m%d_%H%M%S"
        )

        session_id = uuid4().hex[:8]

        folder = DEBUG_DIR / (
            f"{timestamp}_{session_id}"
        )

        try:

            folder.mkdir(
                parents=True,
                exist_ok=True,
                mode=0o700
            )

        except Exception:

            logger.exception(
                "Could not create browser debug directory"
            )

            return None

        metadata = {
            "reason": reason,
            "headless": self.headless,
            "timestamp": (
                datetime.now()
                .astimezone()
                .isoformat()
            ),
            "url": None,
            "title": None,
            "page_status": None,
        }

        # Read current URL.

        try:

            metadata["url"] = self.driver.current_url

            logger.error(
                "Browser URL: %s",
                metadata["url"]
            )

        except Exception:

            logger.warning(
                "Could not read current URL"
            )

        # Read current title.

        try:

            metadata["title"] = self.driver.title

            logger.error(
                "Browser title: %s",
                metadata["title"]
            )

        except Exception:

            logger.warning(
                "Could not read browser title"
            )

        # Record page status.

        try:

            metadata["page_status"] = (
                self.get_page_status()
            )

        except Exception:

            metadata["page_status"] = "unavailable"

        # Save screenshot.

        try:

            screenshot_path = folder / "screenshot.png"

            if self.driver.save_screenshot(
                str(screenshot_path)
            ):

                logger.info(
                    "Screenshot saved: %s",
                    screenshot_path
                )

            else:

                logger.warning(
                    "Screenshot could not be saved"
                )

        except Exception:

            logger.exception(
                "Screenshot generation failed"
            )

        # Save HTML.

        try:

            html_path = folder / "page.html"

            html_path.write_text(
                self.driver.page_source,
                encoding="utf-8"
            )

            logger.info(
                "HTML saved: %s",
                html_path
            )

        except Exception:

            logger.exception(
                "HTML generation failed"
            )

        # Save metadata.

        try:

            metadata_path = folder / "metadata.json"

            metadata_path.write_text(
                json.dumps(
                    metadata,
                    indent=4,
                    ensure_ascii=False
                ),
                encoding="utf-8"
            )

        except Exception:

            logger.exception(
                "Metadata generation failed"
            )

        logger.info(
            "Browser debug directory: %s",
            folder
        )

        return folder

    # -----------------------------------------------------
    # Security Status Handling
    # -----------------------------------------------------

    def check_page_access(self):

        page_status = self.get_page_status()

        if page_status == "ready":

            return

        messages = {
            "verification_required": (
                "Upstream security verification required"
            ),
            "access_denied": (
                "Upstream explicitly denied access"
            ),
            "security_interstitial": (
                "Upstream security interstitial detected"
            ),
        }

        message = messages.get(
            page_status,
            "Upstream page unavailable"
        )

        logger.warning(
            "Page status: %s",
            page_status
        )

        debug_path = self.save_debug(
            reason=page_status
        )

        if debug_path is not None:

            message += f". Debug files: {debug_path}"

        raise ScraperError(message)

    # -----------------------------------------------------
    # Open Page
    # -----------------------------------------------------

    def open(
        self,
        url,
        timeout=PAGE_LOAD_TIMEOUT
    ):

        self.ensure_alive()

        logger.info(
            "Opening URL: %s",
            url
        )

        try:

            self.driver.set_page_load_timeout(
                min(timeout, PAGE_LOAD_TIMEOUT)
            )

            self.driver.get(url)

            logger.info(
                "Page title: %s",
                self.driver.title
            )

            self.check_page_access()

            logger.info(
                "Page loaded successfully"
            )

        except ScraperError:

            raise

        except Exception as exc:

            self.save_debug(
                reason="navigation_failed"
            )

            raise ScraperError(
                f"Navigation failed: {exc}"
            ) from exc

        finally:

            if self.driver is not None:

                try:

                    self.driver.set_page_load_timeout(
                        PAGE_LOAD_TIMEOUT
                    )

                except Exception:

                    logger.debug(
                        "Could not reset navigation timeout",
                        exc_info=True
                    )

    # -----------------------------------------------------
    # Warmup Page
    # -----------------------------------------------------

    def warmup(self, page_url):

        self.ensure_alive()
        self.check_page_access()

        if page_url in self._warmed:

            logger.debug(
                "Page already visited: %s",
                page_url
            )

            return

        self.open(page_url)

        self._warmed.add(page_url)

    # -----------------------------------------------------
    # Browser Fetch
    # -----------------------------------------------------

    def fetch(
        self,
        url,
        referer="",
        max_attempts=1,
        delay=2
    ):

        # Previous signature retained for compatibility.
        # Access restrictions are not automatically retried.

        self.ensure_alive()

        self.check_page_access()

        logger.info(
            "Fetching URL: %s",
            url
        )

        try:

            raw = self.driver.execute_async_script(
                _FETCH_JS,
                url
            )

            result = json.loads(raw)

        except Exception as exc:

            self.save_debug(
                reason="browser_fetch_failed"
            )

            raise ScraperError(
                f"Browser fetch failed: {exc}"
            ) from exc

        if (
            not isinstance(result, dict)
            or "status" not in result
        ):

            self.save_debug(
                reason="unexpected_response"
            )

            raise ScraperError(
                "Unexpected browser response"
            )

        response_status = result["status"]

        logger.info(
            "Fetch returned HTTP %s",
            response_status
        )

        if response_status in (401, 403):

            self.save_debug(
                reason=f"http_{response_status}"
            )

            raise ScraperError(
                f"Upstream access denied "
                f"(HTTP {response_status})"
            )

        if response_status == 429:

            raise ScraperError(
                "Upstream rate limit reached "
                "(HTTP 429)"
            )

        if response_status == 0:

            raise ScraperError(
                "Browser network request failed"
            )

        return result

    # -----------------------------------------------------
    # Fetch JSON
    # -----------------------------------------------------

    def fetch_json(self, url, referer=""):

        response = self.fetch(
            url,
            referer
        )

        if response["status"] != 200:

            raise ScraperError(
                f"Upstream returned HTTP "
                f"{response['status']}"
            )

        try:

            return json.loads(
                response["body"]
            )

        except (KeyError, TypeError, ValueError) as exc:

            self.save_debug(
                reason="invalid_json_response"
            )

            raise ScraperError(
                "Upstream returned invalid JSON"
            ) from exc
