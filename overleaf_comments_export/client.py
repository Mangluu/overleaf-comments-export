from __future__ import annotations

import html
import json
import logging
import os
import re
import ssl
import sys
import time
from typing import Any, Optional
from urllib.parse import unquote, urlparse

import requests

from .filenames import name_from_disposition

logger = logging.getLogger(__name__)


def _ensure_ca_bundle() -> None:
    """Give Python a set of root certificates when it has none.

    `requests` carries its own, so our HTTP calls always work whatever the
    system store holds. The one that does not is the socket.io connection
    pyoverleaf opens for the file tree: `websocket.create_connection` goes
    through Python's `ssl` module and therefore the system store. On a Mac
    where Python was installed without running "Install Certificates.command"
    that store is empty, so the connection fails to verify, the file tree
    never arrives, and exported files end up named after a document id
    instead of `main.tex`.

    This sets an environment variable, which every library in the process
    reads, and that is deliberate rather than careless. The failing call is
    inside a dependency and takes no bundle argument, so pointing our own
    session at certifi would not reach it. It is also only ever done when the
    store is genuinely empty, which means nothing in the process was verifying
    successfully in the first place, so this cannot break something that
    worked. A machine behind a corporate proxy has its own roots loaded and is
    left alone, as is anyone who set SSL_CERT_FILE themselves.
    """
    if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return
    try:
        if ssl.create_default_context().cert_store_stats()["x509_ca"] > 0:
            return
        import certifi
    except Exception:
        return
    os.environ["SSL_CERT_FILE"] = certifi.where()
    logger.info("No root certificates were installed; using certifi's.")

OVERLEAF_BASE = "https://www.overleaf.com"

PROJECT_URL_RE = re.compile(r"/project/(?P<id>[0-9a-fA-F]{24})")

RETRY_STATUSES = (429, 500, 502, 503, 504)

# overleaf.com uses the first. Self-hosted Community Edition and Server Pro use
# `overleaf.sid`, and older self-hosted installs still use the ShareLaTeX name.
SESSION_COOKIE_NAMES = ("overleaf_session2", "overleaf.sid", "sharelatex.sid")

# A self-hosted Overleaf names its session cookie after the instance, so a
# university running it as "ifftex" has `ifftex.sid`. There is no list of those
# to keep, and there never will be, so match the shape instead. Anyone whose
# cookie does not fit can name it with --cookie-name.
SESSION_COOKIE_SUFFIX = ".sid"

def is_session_cookie(name: str, override: str | None = None) -> bool:
    """Whether a cookie of this name could be an Overleaf session."""
    if override:
        return name == override
    return name in SESSION_COOKIE_NAMES or name.endswith(SESSION_COOKIE_SUFFIX)


def _pick_session_cookie(names, override: str | None = None):
    """The most likely session cookie among these names.

    Exact known names win over the suffix guess, so a server that has both
    `overleaf_session2` and some other `.sid` cookie still picks the right one.
    """
    names = list(names)
    if override:
        return next((n for n in names if n == override), None)
    for known in SESSION_COOKIE_NAMES:
        if known in names:
            return known
    return next((n for n in names if n.endswith(SESSION_COOKIE_SUFFIX)), None)


# Where Firefox keeps profiles on Linux that browser-cookie3 0.20 does not look.
# Firefox 147, January 2026, puts new profiles under the XDG config directory,
# and the Flatpak build has always lived under ~/.var/app. browser-cookie3
# checks only ~/.mozilla and the Snap location, so a fresh Linux install, or any
# Flatpak Firefox, read as "not installed" while signed in.
def _linux_firefox_dirs() -> list[str]:
    config = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    flatpak = os.path.expanduser("~/.var/app/org.mozilla.firefox")
    return [os.path.join(config, "mozilla", "firefox"),
            os.path.join(flatpak, "config", "mozilla", "firefox"),
            os.path.join(flatpak, ".mozilla", "firefox")]


def _linux_firefox_cookie_file() -> str | None:
    """cookies.sqlite of the default Firefox profile in those places, if any."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import browser_cookie3  # type: ignore
        default_profile = browser_cookie3.FirefoxBased.get_default_profile
    except Exception:
        return None
    import glob
    for root in _linux_firefox_dirs():
        if not os.path.isdir(root):
            continue
        found = glob.glob(os.path.join(default_profile(root), "cookies.sqlite"))
        if found:
            return found[0]
    return None


# pyoverleaf reads the file tree over a socket with no timeout at all, in a
# loop that waits for one particular message. If Overleaf never sends it, the
# export would wait for ever, and the Stop button cannot reach inside it.
PYOVERLEAF_SECONDS = 20


def _within(seconds: float, fn, *args):
    """fn(*args), or TimeoutError if it has not returned in time."""
    import threading
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = fn(*args)
        except BaseException as e:      # handed back to the caller below
            outcome["error"] = e

    # ponytail: on a timeout the thread is left blocked on its socket until the
    # process ends. Closing pyoverleaf's socket from here would need its handle.
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        raise TimeoutError(f"no answer within {seconds} seconds")
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


class _NoSessionInBrowser(Exception):
    """A browser's cookies were read, and none of them is an Overleaf session."""

    def __init__(self, found: list[str]):
        super().__init__("no session")
        self.found = found


def _why_unreadable(error: Exception) -> str:
    """A few words on why one browser was skipped, for the auto-detect report."""
    text = str(error)
    if re.search(r"(?i)\b(fail(ed)? to find|could not find|can ?not find)\b", text):
        return "not installed"
    # On a Mac browser-cookie3 reports the refusal in its own words.
    if (isinstance(error, PermissionError) or "Operation not permitted" in text
            or sys.platform == "darwin" and "Unable to read database file" in text):
        return "no permission to read its cookies"
    first = text.splitlines()[0][:120] if text else ""
    return f"could not read its cookies ({type(error).__name__}{': ' + first if first else ''})"


# Read in the window and on the command line alike, so it has to serve both.
_HOW_TO_PASTE = (
    "In the window, choose \"I will paste it myself\" and press How? for the steps. "
    "On the command line, use --cookie, with the steps at "
    "https://github.com/Mangluu/overleaf-comments-export#pasting-the-cookie")


def _cookie_read_failed(browser: str) -> str:
    """Why a browser's cookie store could not be read, and what to do instead.

    On a Mac every browser's cookies sit behind Full Disk Access, Safari very
    much included. The old wording blamed Chrome, which sent Safari users
    looking for a problem they did not have. Granting Full Disk Access to a
    downloaded app is also a lot to ask, so the options that need no permission
    at all come first.
    """

    lines = [f"Could not read the Overleaf cookie from {browser}.", ""]
    if sys.platform == "darwin":
        lines += [
            "macOS keeps every browser's cookies behind Full Disk Access, so "
            "nothing can read them until you allow it. There are three ways "
            "round this, easiest first.",
            "",
            "1. Paste the cookie instead. Nothing needs permission and it works "
            f"on every browser. {_HOW_TO_PASTE}",
            "",
            "2. Use the browser extension, which reads the Overleaf tab you "
            "already have open and never touches the cookie:",
            "   https://github.com/Mangluu/overleaf-comments-export/tree/main/browser-extension",
            "",
            "3. Grant Full Disk Access to the app you run this from, which is "
            "Terminal if you typed a command there. Open System Settings, go to "
            "Privacy & Security, then Full Disk Access, press +, and choose it. "
            f"Then quit it and open it again. {browser.capitalize()} must also be "
            "signed in to Overleaf.",
        ]
    else:
        lines += [
            f"Check that {browser} is installed and signed in to Overleaf.",
            "",
            "If it is, its cookie store cannot be read on this computer. That "
            "happens with Chrome 127 and newer on Windows, and with browsers "
            "installed from Snap on Linux. Use the browser extension, which "
            f"needs no cookie at all, or paste the cookie. {_HOW_TO_PASTE}",
        ]
    return "\n".join(lines)


def _cookie_domain_for(host: str) -> str:
    """The domain to look cookies up under.

    For overleaf.com we want the registrable domain so www. and api. both
    match. For a self-hosted host we want that host exactly.
    """
    if host.endswith("overleaf.com"):
        return "overleaf.com"
    return host


class UserFacingError(RuntimeError):
    """An error with a message written for a non-technical user.

    The GUI/CLI print these verbatim without a traceback; anything else is
    treated as an unexpected bug and shown with full detail.
    """


def _network_hint(exc: Exception) -> str:
    """Plain-English explanation for a requests connection failure."""
    text = str(exc)
    if (
        "NameResolution" in text
        or "Failed to resolve" in text
        or "nodename nor servname" in text
        or "Name or service not known" in text
        or "getaddrinfo" in text
    ):
        return (
            "Could not look up www.overleaf.com.\n\n"
            "This is a network problem on this computer, not a problem with your "
            "Overleaf project. Check that you are online, then try again. If you "
            "are on a VPN or a work/university network, try turning the VPN off "
            "or switching networks."
        )
    if isinstance(exc, requests.exceptions.SSLError):
        return (
            "The secure connection to Overleaf could not be verified.\n\n"
            "This usually means a VPN, antivirus, or corporate proxy is "
            "intercepting traffic. Try again on a different network."
        )
    if isinstance(exc, requests.exceptions.Timeout):
        return (
            "Overleaf did not respond in time.\n\n"
            "The connection may be slow or Overleaf may be busy. Wait a moment "
            "and try again."
        )
    return (
        "Could not reach Overleaf.\n\n"
        "Check that you are online and that https://www.overleaf.com opens in "
        "your browser, then try again."
    )


# overleaf.com's own addresses, which all mean the canonical one. Following a
# bare overleaf.com link literally would put every request through a redirect.
_OVERLEAF_HOSTS = {"overleaf.com", "www.overleaf.com"}


def base_url_for(project_url: str | None) -> str:
    """The server a project link points at, which is where its API lives.

    A self-hosted link already names its server, so asking for --base-url as
    well sent every request to overleaf.com whenever it was left out, where
    the project does not exist. Overleaf only runs at the root of a domain
    (overleaf/overleaf#1399), so the scheme and host are the whole answer.
    """
    link = (project_url or "").strip()
    parsed = urlparse(link if "://" in link else f"https://{link}")
    host = (parsed.hostname or "").lower()
    # Only a real project link says where a project lives.
    if (parsed.scheme not in ("http", "https") or not host or host in _OVERLEAF_HOSTS
            or not PROJECT_URL_RE.search(parsed.path)):
        return OVERLEAF_BASE
    return f"{parsed.scheme}://{parsed.netloc}"


class NotAProjectLink(UserFacingError, ValueError):
    """A link that does not name a project.

    A ValueError too, so callers that checked for one still work. It used to be
    a plain ValueError, which the command line reports as a bug, traceback and
    all, for what is nearly always a link-sharing link from a co-author.
    """


# Overleaf's link-sharing addresses: /read/<letters> for view-only, and digits
# then letters for edit access.
_SHARE_LINK_RE = re.compile(r"^/(read/[a-z]{8,}|\d{6,}[a-z]{6,})/?$", re.I)


def parse_project_id(project_url: str) -> str:
    parsed = urlparse(project_url if "://" in (project_url or "") else f"https://{project_url}")
    m = PROJECT_URL_RE.search(parsed.path)
    if not m:
        if _SHARE_LINK_RE.match(parsed.path or ""):
            raise NotAProjectLink(
                "That is a link-sharing link, not the project's own address.\n\n"
                "Open it in your browser, join the project if asked, and once the "
                "editor is open, copy the address from the address bar. It "
                "contains /project/ followed by a 24-character code."
            )
        raise NotAProjectLink(
            f"That does not look like an Overleaf project link: {project_url!r}\n\n"
            "Open the project in your browser and copy the address from the "
            "address bar. It looks like https://www.overleaf.com/project/ "
            "followed by a 24-character code."
        )
    return m.group("id")


class OverleafClient:
    """Thin wrapper around pyoverleaf for cookie auth + a few extra endpoints
    (threads, ranges, plain-text doc download, file tree)."""

    def __init__(self, base_url: str = OVERLEAF_BASE,
                 cookie_name: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        # Set when a server names its session cookie something we cannot guess.
        self.cookie_name = cookie_name or None
        # Set by run_export. Checked between retry attempts, so a stop takes
        # effect during the waiting rather than only after it.
        self.should_cancel = None
        self._api = None
        self._session: Optional[requests.Session] = None
        # Which browser the session came from, once connect() has found one.
        self.browser_used: str | None = None

    SUPPORTED_BROWSERS = (
        "safari", "firefox", "auto", "chrome", "chromium", "edge", "brave", "manual",
    )
    # Browsers that don't trigger macOS Keychain or password prompts:
    PRIVACY_FRIENDLY_BROWSERS = ("safari", "firefox")

    def connect(self, browser: str = "auto", cookie_value: str | None = None) -> None:
        """Authenticate as the user.

        `cookie_value` (or browser="manual") uses a session cookie pasted by the
        user — this works identically on every OS and browser, and is the
        fallback when a browser's cookie store can't be read (Chrome 127+ on
        Windows, snap-packaged browsers on Linux, locked-down macOS).
        Otherwise cookies are read from the named browser, or auto-detected.
        """
        _ensure_ca_bundle()
        browser = (browser or "auto").lower()
        if browser not in self.SUPPORTED_BROWSERS:
            raise ValueError(
                f"Unsupported browser {browser!r}. Choose one of: "
                + ", ".join(self.SUPPORTED_BROWSERS)
            )

        if cookie_value:
            session = self._connect_via_cookie_value(cookie_value)
        elif browser == "manual":
            raise UserFacingError(
                "No session cookie was provided.\n\n"
                "Paste the value of your Overleaf 'overleaf_session2' cookie, or "
                "choose a browser to read it from automatically."
            )
        elif browser == "auto":
            session = self._connect_auto()
        else:
            session = self._connect_via_browser_cookie3(browser)

        # Assign, don't setdefault: requests.Session pre-fills User-Agent with
        # "python-requests/x.y", which setdefault would leave in place.
        session.headers["User-Agent"] = (
            f"overleaf-comments-export/{_tool_version()} (Mozilla/5.0 compatible)"
        )
        session.headers.setdefault("Accept", "application/json, text/plain, */*")
        session.headers.setdefault("Referer", f"{self.base_url}/")
        self._session = session

    def _connect_via_cookie_value(self, pasted: str) -> requests.Session:
        """Build a session from a cookie the user pasted.

        Accepts a bare value, `overleaf_session2=<value>`, or a whole
        `document.cookie` dump — whatever the user actually managed to copy.
        """
        pairs = _parse_cookie_string(pasted)
        if not pairs:
            raise UserFacingError(
                "That does not look like an Overleaf session cookie.\n\n"
                "In your browser open Overleaf, press F12, go to "
                "Application → Cookies → https://www.overleaf.com, and copy the "
                "Value of the row named 'overleaf_session2'."
            )
        if not _pick_session_cookie(pairs, self.cookie_name):
            raise UserFacingError(
                "The pasted cookie does not contain an Overleaf session.\n\n"
                "Copy the Value of the cookie named 'overleaf_session2' on "
                "overleaf.com. A self-hosted Overleaf names it after itself, so "
                "it ends in '.sid', for example 'overleaf.sid' or 'ifftex.sid'. "
                "Look under Application, then Cookies, in your browser's "
                "developer tools.\n\n"
                "What you pasted contained: " + ", ".join(sorted(pairs)[:15])
            )

        session = requests.Session()
        domain = urlparse(self.base_url).hostname or "www.overleaf.com"
        # Registrable domain for overleaf.com so www. and api. both match; the
        # exact host for anything self-hosted.
        cookie_domain = ".overleaf.com" if domain.endswith("overleaf.com") else domain
        for name, value in pairs.items():
            session.cookies.set(name, value, domain=cookie_domain, path="/")
        self._api = None  # no pyoverleaf; file tree comes from the HTML scrape
        return session

    # Tried in this order by --browser auto. The two that read without a
    # Keychain prompt on a Mac come first, and the search stops at the first
    # browser signed in to Overleaf, so no more prompts appear than needed.
    AUTO_BROWSERS = ("firefox", "safari", "chrome", "edge", "brave", "chromium")

    def _connect_auto(self) -> requests.Session:
        """The session from the first browser on this computer signed in to Overleaf.

        This used to be pyoverleaf's login_from_browser, which calls
        browser_cookie3.load(). That reads every browser browser_cookie3 knows
        and gives up on all of them if any one raises anything but its own
        error type. On Linux its Arc reader raises TypeError, Arc having only a
        macOS path, so Firefox was never reached (issue #15). And pyoverleaf
        keeps no session to hand back, so even a successful read failed when
        _extract_session went looking for one. Auto has never worked; this
        tries each browser on its own and lets none of them stop the search.
        """
        host = urlparse(self.base_url).hostname or "www.overleaf.com"
        tried: list[str] = []
        for browser in self.AUTO_BROWSERS:
            try:
                jar = self._read_session_jar(browser)
            except _NoSessionInBrowser:
                tried.append(f"{browser}: not signed in to {host}")
                continue
            except Exception as e:  # one browser's failure must not end the search
                tried.append(f"{browser}: {_why_unreadable(e)}")
                continue
            # A browser used once, months ago, still holds a session cookie
            # the server has long forgotten. Firefox is tried first, so that
            # stale cookie used to beat the browser actually in use.
            if self._session_is_live(jar) is False:
                tried.append(f"{browser}: signed out, its saved session has expired")
                continue
            logger.info("Using the Overleaf session from %s.", browser)
            self.browser_used = browser
            return self._session_from(jar)
        blocked = sys.platform == "darwin" and any("no permission" in t for t in tried)
        raise UserFacingError(
            f"No browser on this computer is signed in to {host}.\n\n"
            "Tried:\n  " + "\n  ".join(tried) + "\n\n"
            + ("macOS would not let this read some of them. To allow it, open "
               "System Settings, Privacy & Security, Full Disk Access, and turn on "
               "the app you run this from, such as Terminal. Then quit that app and "
               "open it again.\n\n" if blocked else "") +
            f"Sign in to Overleaf in one of them and run this again. Or name the "
            f"browser, with --browser firefox on the command line or the Sign in "
            f"using list in the window. Or paste the session cookie with --cookie, "
            f"which is also read from the OVERLEAF_SESSION environment variable."
        )

    def _session_is_live(self, jar) -> bool | None:
        """Whether the server still accepts this session. None when unsure.

        A signed-out request for the project list is sent to the login page.
        Anything that is not a clear answer counts as unsure, so a network
        problem is left for the export itself to report, in its own words.
        """
        probe = requests.Session()
        probe.cookies.update(jar)
        probe.headers["User-Agent"] = (
            f"overleaf-comments-export/{_tool_version()} (Mozilla/5.0 compatible)")
        try:
            r = probe.get(f"{self.base_url}/project", timeout=15, allow_redirects=False)
        except Exception as e:
            logger.info("Could not check the session with %s: %s", self.base_url, e)
            return None
        if r.status_code in (401, 403) or (
                r.is_redirect and "login" in r.headers.get("Location", "").lower()):
            return False
        return True if r.ok else None

    def _read_session_jar(self, browser: str):
        """One browser's cookies for this server, if they hold a session.

        Raises _NoSessionInBrowser when the cookies were read but none of them
        is the session, and whatever browser_cookie3 raised when they could not
        be read at all.
        """
        import browser_cookie3  # type: ignore

        loader = getattr(browser_cookie3, browser, None)
        if loader is None:
            raise RuntimeError(f"browser-cookie3 has no loader for {browser!r}")
        # Derive the domain from base_url. Hardcoding overleaf.com means a
        # self-hosted instance returns no cookies at all.
        host = urlparse(self.base_url).hostname or "overleaf.com"
        domain_name = _cookie_domain_for(host)
        def holds_session(jar) -> bool:
            return bool(_pick_session_cookie((c.name for c in jar), self.cookie_name))

        # ponytail: an older profile with an expired session still wins over a
        # newer one elsewhere. Check each with _session_is_live if that is reported.
        jar = error = None
        try:
            jar = loader(domain_name=domain_name)
        except Exception as e:
            error = e
        if browser == "firefox" and (jar is None or not holds_session(jar)):
            # Not there, or there but left over from a Firefox no longer used.
            cookie_file = _linux_firefox_cookie_file()
            if cookie_file:
                logger.info("Reading Firefox's cookies from %s instead.", cookie_file)
                jar = loader(cookie_file=cookie_file, domain_name=domain_name)
        if jar is None:
            raise error
        if not holds_session(jar):
            raise _NoSessionInBrowser(sorted({c.name for c in jar}))
        return jar

    def _session_from(self, jar) -> requests.Session:
        session = requests.Session()
        session.cookies.update(jar)
        # pyoverleaf can read the file tree over its socket. It is handed these
        # cookies rather than told to find its own, which would read every
        # browser again: more Keychain prompts on a Mac, and on Linux the same
        # crash as above.
        try:
            import pyoverleaf  # type: ignore
            api = pyoverleaf.Api(host=urlparse(self.base_url).hostname or "www.overleaf.com")
            api.login_from_cookies(jar)
            self._api = api
        except Exception as e:
            logger.warning("pyoverleaf could not be set up, so the file tree comes "
                           "from elsewhere: %s", e)
            self._api = None
        return session

    def _connect_via_browser_cookie3(self, browser: str) -> requests.Session:
        try:
            import browser_cookie3  # type: ignore  # noqa: F401
        except ImportError as e:
            raise RuntimeError(
                f"browser-cookie3 could not be imported by this Python "
                f"({sys.executable}). Underlying error: {e}. "
                "If this is the bundled .app, try quitting and relaunching it — "
                "the launcher will reinstall dependencies on the next start."
            ) from e

        host = urlparse(self.base_url).hostname or "overleaf.com"
        try:
            jar = self._read_session_jar(browser)
        except _NoSessionInBrowser as e:
            found = e.found
            # Name what was actually there. A self-hosted server can call its
            # session anything, and without this the user has no way to find out
            # what to pass to --cookie-name.
            listing = (
                "\n\nCookies found for that address:\n  " + "\n  ".join(found[:25])
                + "\n\nIf one of those is the session, pass it with "
                  "--cookie-name, or type it into the window under the "
                  "self-hosted options."
            ) if found else ""
            raise UserFacingError(
                f"No Overleaf session was found in {browser} for {host}."
                + ("" if self.cookie_name else "\n\nLooked for "
                   + ", ".join(SESSION_COOKIE_NAMES) + f", and anything ending in "
                   f"{SESSION_COOKIE_SUFFIX}.")
                + (f"\n\nLooked for a cookie named {self.cookie_name!r}."
                   if self.cookie_name else "")
                + f"\n\nOpen {self.base_url} in {browser}, sign in, and try again."
                + listing
            ) from e
        except Exception as e:
            raise UserFacingError(_cookie_read_failed(browser)) from e
        self.browser_used = browser
        return self._session_from(jar)

    @property
    def session(self) -> requests.Session:
        if self._session is None:
            raise RuntimeError("call connect() before using the client")
        return self._session

    def _request(
        self, url: str, *, attempts: int = 3, method: str = "GET", timeout: int = 30,
        **kwargs: Any,
    ) -> requests.Response:
        """One request with retry on transient failures, and plain-English errors.

        Retries connection errors, timeouts, and 429/5xx (honouring Retry-After).
        Never retries 4xx other than 429 — those won't fix themselves.
        """
        last_exc: Exception | None = None
        for attempt in range(attempts):
            if self.should_cancel is not None and self.should_cancel():
                from .export import ExportCancelled
                raise ExportCancelled()
            try:
                r = self.session.request(method, url, timeout=timeout, **kwargs)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                last_exc = e
                if attempt == attempts - 1:
                    raise UserFacingError(_network_hint(e)) from e
                self._sleep(2**attempt)
                continue
            if r.status_code in RETRY_STATUSES and attempt < attempts - 1:
                wait = r.headers.get("Retry-After")
                try:
                    delay = min(float(wait), 30.0) if wait else 2**attempt
                except ValueError:
                    delay = 2**attempt
                logger.warning(
                    "%s returned %s — retrying in %.0fs", url, r.status_code, delay
                )
                self._sleep(delay)
                continue
            return r
        raise UserFacingError(_network_hint(last_exc or Exception()))  # pragma: no cover

    def _sleep(self, seconds: float) -> None:
        """Wait, but in short steps so a cancel is noticed while waiting."""
        waited = 0.0
        while waited < seconds:
            if self.should_cancel is not None and self.should_cancel():
                from .export import ExportCancelled
                raise ExportCancelled()
            time.sleep(min(0.25, seconds - waited))
            waited += 0.25

    def _get(self, path: str, expect_json: bool = True) -> Any:
        r = self._checked(path)
        if not expect_json:
            return r.text
        ctype = r.headers.get("Content-Type", "")
        if "application/json" not in ctype:
            raise UserFacingError(
                "Overleaf returned a web page instead of data.\n\n"
                "This usually means you were signed out. Open Overleaf in your "
                "browser, sign in, and try again. If you are already signed in, "
                "Overleaf may have changed its internal API — please report this "
                "at https://github.com/Mangluu/overleaf-comments-export/issues"
            )
        return r.json()

    def _checked(self, path: str):
        """A GET that has passed the checks every caller needs."""
        url = f"{self.base_url}{path}"
        r = self._request(url)
        if r.status_code in (401, 403):
            # It said www.overleaf.com whatever the server, and "your browser"
            # whichever one the session came from.
            where = self.browser_used.capitalize() if self.browser_used else "your browser"
            raise UserFacingError(
                "Overleaf refused the request (not signed in).\n\n"
                f"The session has expired, or this account cannot see the "
                f"project. Open {self.base_url} in {where}, make sure you are "
                "signed in and can see this project, then run the export again."
            )
        if r.status_code == 404:
            raise UserFacingError(
                "Overleaf could not find that project.\n\n"
                "Check the project link is correct and that this account has "
                "access to it. Open the project in your browser and copy the "
                "address from the address bar."
            )
        r.raise_for_status()
        return r

    def get_threads(self, project_id: str) -> dict[str, Any]:
        """GET /project/:id/threads -> dict keyed by thread_id."""
        data = self._get(f"/project/{project_id}/threads")
        if not isinstance(data, dict):
            raise RuntimeError(f"Unexpected /threads response shape: {type(data).__name__}")
        return data

    def get_resolved_thread_ids(self, project_id: str) -> list[str]:
        """Ids of resolved threads, if this server offers that endpoint.

        A second opinion, not the source of truth: the thread list already says
        which threads are resolved. Some Overleaf versions do not have this
        route at all, so a 404 here means nothing is wrong.
        """
        try:
            data = self._get(f"/project/{project_id}/resolved-thread-ids")
        except Exception as e:
            logger.info(
                "This Overleaf has no resolved-thread-ids endpoint (%s). "
                "Resolved state is being read from the thread list instead.",
                type(e).__name__,
            )
            return []
        if isinstance(data, dict) and "resolvedThreadIds" in data:
            return list(data["resolvedThreadIds"])
        if isinstance(data, list):
            return list(data)
        return []

    def get_project_ranges(self, project_id: str) -> Optional[dict[str, Any]]:
        """GET /project/:id/ranges -> { docs: [{ id, ranges: { comments, changes } }] }.
        Returns None if the endpoint isn't accessible (e.g. 404 on older deployments)."""
        try:
            return self._get(f"/project/{project_id}/ranges")
        except UserFacingError:
            raise  # auth/network problems are fatal, not "no ranges"
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                logger.warning(
                    "/project/%s/ranges returned 404 — anchors and tracked changes "
                    "will be omitted from the export.",
                    project_id,
                )
                return None
            raise
        except RuntimeError as e:
            logger.warning("ranges fetch failed: %s", e)
            return None

    def download_doc(self, project_id: str, doc_id: str) -> tuple[str, str | None]:
        """A document's text, and the file name Overleaf sends with it.

        DocumentUpdaterController.getDoc names the file in Content-Disposition,
        and has since that download route was added, so wherever this works at
        all the name comes with it.
        """
        r = self._checked(f"/Project/{project_id}/doc/{doc_id}/download")
        return r.text, name_from_disposition(r.headers.get("Content-Disposition"))

    def download_doc_text(self, project_id: str, doc_id: str) -> str:
        """GET /Project/:id/doc/:doc_id/download -> plain text body."""
        return self.download_doc(project_id, doc_id)[0]

    def get_doc_paths(self, project_id: str) -> list[str]:
        """Every document's path in the project, from /project/:id/entities.

        The list names no ids, which is why it is only used to put folders on
        names the downloads already gave. Empty when it cannot be had, which
        costs the folders and nothing else.
        """
        try:
            r = self._request(f"{self.base_url}/project/{project_id}/entities")
            if not r.ok:
                return []
            return [str(e["path"]).lstrip("/") for e in r.json().get("entities", [])
                    if isinstance(e, dict) and e.get("type") == "doc" and e.get("path")]
        except UserFacingError:
            raise
        except Exception as e:
            logger.warning("Could not list the project's paths: %s", e)
            return []

    def get_history(self, project_id: str) -> list[dict[str, Any]]:
        """Every edit in the project's history, oldest first.

        Only asked for when a comment has lost its text. Anything short of the
        whole of it is still worth having, so a failure ends the list here
        rather than the export.
        """
        changes: list[dict[str, Any]] = []
        give_up_at = time.monotonic() + 60
        try:
            while time.monotonic() < give_up_at:
                page = self._get(f"/project/{project_id}/changes"
                                 f"?since={len(changes)}&paginated=true")
                batch = page if isinstance(page, list) else page.get("changes") or []
                changes += batch
                if isinstance(page, list) or not page.get("hasMore") or not batch:
                    break
        except (UserFacingError, requests.RequestException, ValueError, AttributeError) as e:
            logger.warning("Could not read all of the project's history: %s", e)
        return changes

    def get_blob(self, project_id: str, blob_hash: str) -> str | None:
        """A file as the history stored it, or None if it cannot be had."""
        try:
            r = self._checked(f"/project/{project_id}/blob/{blob_hash}")
            # Not r.text, which guesses when the server names no encoding.
            return r.content.decode("utf-8")
        except (UserFacingError, requests.RequestException, ValueError) as e:
            logger.warning("Could not read %s from the history: %s", blob_hash, e)
            return None

    def download_compiled_pdf(
        self, project_id: str, root_doc_id: str | None = None,
        root_path: str | None = None,
    ) -> bytes | None:
        """The PDF Overleaf itself built, or None if it cannot be had.

        Tries the last build first, from Overleaf's build cache, because that
        costs nothing and is what the user is looking at in their browser. Only
        if there is none does it ask for a compile, which is slow and uses
        their compile time.

        The first try used to ask for /project/<id>/output/output.pdf, which is
        not a route Overleaf has, so it always came back 404 and every export
        compiled. The cache route answers in the same shape a compile does.
        Self-hosted servers have no cache, so there it simply compiles.

        The last build may be a draft, with empty boxes for figures, or of
        another file that was open at the time. The editor uses it only if
        both match what it would compile itself, and so does this.
        """
        try:
            r = self._request(f"{self.base_url}/project/{project_id}/output/cached/output.overleaf.json")
            cached = r.json() if r.ok and "json" in r.headers.get("Content-Type", "") else {}
        except UserFacingError:
            raise
        except Exception as e:
            logger.info("No cached build (%s).", type(e).__name__)
            cached = {}
        built = cached.get("options") or {}
        if (cached.get("status") == "success" and not built.get("draft")
                and root_path and built.get("rootResourcePath") == root_path):
            pdf = self._pdf_from(cached)
            if pdf:
                logger.info("Using the PDF from the last build (%d KB).", len(pdf) // 1024)
                return pdf
        logger.info("No usable cached build, so asking Overleaf to compile.")

        token = self._csrf_token(project_id)
        if not token:
            logger.warning("No CSRF token on the project page, cannot ask for a compile.")
            return None
        payload: dict[str, Any] = {"check": "silent", "draft": False,
                                   "incrementalCompilesEnabled": True}
        if root_doc_id:
            payload["rootDoc_id"] = root_doc_id
        try:
            # A cold compile of a real paper takes a while, so this waits far
            # longer than an ordinary request.
            r = self._request(
                f"{self.base_url}/project/{project_id}/compile",
                method="POST", timeout=240, attempts=1, json=payload,
                headers={"x-csrf-token": token, "Accept": "application/json"},
            )
            logger.info("Compile request returned %s.", r.status_code)
            data = r.json() if r.ok else {}
        except Exception as e:
            logger.warning("Compile request failed: %s", e)
            return None

        if data.get("status") != "success":
            logger.warning("Overleaf did not compile the project: %s", data.get("status"))
            return None
        pdf = self._pdf_from(data)
        if pdf:
            logger.info("Compiled the project (%d KB).", len(pdf) // 1024)
        return pdf

    def _pdf_from(self, build: dict[str, Any]) -> bytes | None:
        """output.pdf from a build, whether a compile or the cache reported it."""
        files = build.get("outputFiles") or []
        entry = next((f for f in files if f.get("path") == "output.pdf"), None)
        if entry is None:
            logger.warning("The build produced no output.pdf. It made: %s",
                           ", ".join(str(f.get("path")) for f in files) or "nothing")
            return None
        # A cached build gives a download address on the site itself. Its plain
        # url points at a compile server that may no longer hold that build.
        # Only ever a path. Joined to the site without its slash, "@elsewhere/x"
        # would name another host.
        cached = str(entry.get("downloadURL") or "")
        url = (self.base_url + cached if cached.startswith("/")
               else self._output_url(entry.get("url") or "", build))
        try:
            r = self._request(url)
        except (UserFacingError, requests.RequestException) as e:
            logger.warning("The built PDF could not be downloaded from %s: %s", url, e)
            return None
        if r.ok and r.content[:4] == b"%PDF":
            return r.content
        logger.warning("The built PDF could not be downloaded: %s returned %s.",
                       url, r.status_code)
        return None

    def _output_url(self, path: str, compile_response: dict[str, Any]) -> str:
        """Where a freshly built file actually lives.

        The build does not sit on the main site. It stays on the machine that
        did the compiling, and the compile reply says which one that was, so
        the address has to be assembled from both. Asking the main site for it
        gets a 404, which reads exactly like "there is no PDF" and is not.
        """
        if path.startswith("http"):
            url = path if self._same_site(path) else self.base_url + _path_of(path)
        else:
            domain = str(compile_response.get("pdfDownloadDomain") or "")
            if not domain or not self._same_site(domain):
                if domain:
                    logger.warning(
                        "The compile named %s as the download host, which is not "
                        "part of %s, so it was ignored.", domain, self.base_url)
                domain = self.base_url
            url = f"{domain.rstrip('/')}{path}"
        server = compile_response.get("clsiServerId")
        if server:
            url += ("&" if "?" in url else "?") + f"clsiserverid={server}"
        return url

    def _same_site(self, url: str) -> bool:
        """Is this the Overleaf we are signed in to, or somewhere else?

        The compile reply decides which host the built PDF is fetched from,
        and it is the only value in any response that does. Overleaf really
        does answer with a different host, since the build stays on the
        machine that made it, but that host is always part of the same site.
        Anything else is not followed.

        Compared against the site rather than the exact host, because the real
        answer is a sibling of www and not a child of it: signed in to
        www.overleaf.com, the build comes back on clsi-a1b2.overleaf.com. A
        check against the full host would reject every genuine PDF.
        """
        try:
            here = urlparse(self.base_url).hostname or ""
            there = urlparse(url if "//" in url else f"//{url}").hostname or ""
        except ValueError:
            return False
        if not there:
            return False
        here, there = here.lower().rstrip("."), there.lower().rstrip(".")
        if here.startswith("www."):
            here = here[4:]
        # The suffix always carries its dot. Without it, overleaf.com.evil.example
        # would pass for being part of overleaf.com.
        return there == here or there.endswith("." + here)

    def _csrf_token(self, project_id: str) -> str | None:
        meta = self.scrape_project_html(project_id)
        for key in ("ol-csrfToken", "ol-csrf-token"):
            if meta.get(key):
                return str(meta[key])
        return None

    def get_project_metadata(self, project_id: str) -> dict[str, Any]:
        """Best-effort fetch of project name + file tree.

        Tries (in order): pyoverleaf socket call, then an HTML scrape of the
        project editor page (parses <meta name="ol-*"> tags). The two paths
        return different shapes; we merge them.
        """
        result: dict[str, Any] = {"files": None, "name": None, "rootDocId": None, "raw_meta": {}}

        api = self._api
        if api is not None:
            for method_name in ("project_get_files", "get_project_files", "get_files"):
                method = getattr(api, method_name, None)
                if callable(method):
                    try:
                        files = _within(PYOVERLEAF_SECONDS, method, project_id)
                        if files:
                            result["files"] = files
                            logger.info("pyoverleaf.%s returned file tree", method_name)
                        break
                    except Exception as e:
                        logger.warning("pyoverleaf.%s failed: %s", method_name, e)

        # HTML fallback — works even when the socket path fails.
        try:
            meta = self.scrape_project_html(project_id)
            result["raw_meta"] = meta
            if meta.get("ol-project"):
                proj = meta["ol-project"]
                if isinstance(proj, dict):
                    if not result["files"] and proj.get("rootFolder"):
                        result["files"] = proj["rootFolder"]
                    result["name"] = result["name"] or proj.get("name")
                    result["rootDocId"] = result["rootDocId"] or proj.get("rootDoc_id")
            for key in ("ol-projectName", "ol-project-name"):
                if meta.get(key) and not result["name"]:
                    result["name"] = meta[key]
            for key in ("ol-rootDocId", "ol-root-doc-id"):
                if meta.get(key) and not result["rootDocId"]:
                    result["rootDocId"] = meta[key]
        except Exception as e:
            logger.warning("HTML scrape of project page failed: %s", e)

        return result

    def scrape_project_html(self, project_id: str) -> dict[str, Any]:
        """GET /project/:id and parse <meta name="ol-*" content="..."> tags.

        Values are HTML-entity-decoded and JSON-parsed when possible.
        Returns a dict { 'ol-<key>': decoded_value }.
        """
        path = f"/project/{project_id}"
        url = f"{self.base_url}{path}"
        r = self._request(url, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("Location", "")
            if "login" in loc.lower():
                raise RuntimeError(
                    "Overleaf redirected the project page to a login URL. "
                    "Your session cookie is missing or expired."
                )
        if r.status_code in (401, 403):
            raise RuntimeError(
                f"Overleaf returned {r.status_code} for {path}. Session likely expired."
            )
        r.raise_for_status()
        body = r.text

        # Match <meta name="ol-*" content="..." /> with attributes in either order.
        meta_re = re.compile(
            r"<meta\b[^>]*\bname\s*=\s*\"(?P<name>ol-[^\"]+)\"[^>]*\bcontent\s*=\s*\"(?P<content>[^\"]*)\"",
            re.IGNORECASE,
        )
        meta_re_alt = re.compile(
            r"<meta\b[^>]*\bcontent\s*=\s*\"(?P<content>[^\"]*)\"[^>]*\bname\s*=\s*\"(?P<name>ol-[^\"]+)\"",
            re.IGNORECASE,
        )

        found: dict[str, Any] = {}
        for regex in (meta_re, meta_re_alt):
            for m in regex.finditer(body):
                name = m.group("name")
                if name in found:
                    continue
                raw = m.group("content")
                found[name] = _decode_meta_content(raw)

        if not found:
            logger.warning(
                "Project HTML at %s contained no <meta name=\"ol-*\"> tags — "
                "the editor may not have been rendered (login wall? error page?).",
                path,
            )
        else:
            logger.info("HTML scrape found %d ol-meta attributes", len(found))
        return found

    def flatten_files(self, files_root: Any, debug_logger=None) -> list[dict[str, str]]:
        """Walk a project file tree and return a flat list of
        {doc_id, pathname} for each editable doc.

        Handles three shapes:
          1. pyoverleaf.ProjectFolder dataclass (`id`, `name`, `children` of
             ProjectFolder/ProjectFile, type=="doc"/"file"/"folder")
          2. dict with `docs` / `folders` keys (raw Overleaf rootFolder JSON)
          3. dict with `_id` / `name` / `type` (single entity)
        """
        out: list[dict[str, str]] = []

        def walk_pyo(node: Any, parent: str) -> None:
            # pyoverleaf ProjectFolder / ProjectFile
            node_type = getattr(node, "type", None)
            if node_type == "folder":
                name = getattr(node, "name", "") or ""
                new_parent = (
                    f"{parent}{name}/" if name and name != "rootFolder" else parent
                )
                for child in getattr(node, "children", []) or []:
                    walk_pyo(child, new_parent)
                return
            if node_type == "doc":
                node_id = getattr(node, "id", None)
                name = getattr(node, "name", None)
                if node_id and name:
                    out.append({"doc_id": str(node_id), "pathname": f"{parent}{name}"})
                return
            # Skip type=="file" (binary attachments — figures, etc.)
            if node_type == "file":
                return
            # Fall through to dict/list walkers
            walk_any(node, parent)

        def walk_dict(node: dict[str, Any], parent: str) -> None:
            for doc in node.get("docs", []) or []:
                doc_id = doc.get("_id") or doc.get("id")
                name = doc.get("name") or ""
                if doc_id and name:
                    out.append({"doc_id": str(doc_id), "pathname": f"{parent}{name}"})
            for folder in node.get("folders", []) or []:
                fname = folder.get("name") or ""
                new_parent = (
                    f"{parent}{fname}/" if fname and fname != "rootFolder" else parent
                )
                walk_dict(folder, new_parent)

        def walk_any(node: Any, parent: str) -> None:
            if hasattr(node, "type") and hasattr(node, "name"):
                walk_pyo(node, parent)
                return
            if isinstance(node, dict):
                if "docs" in node or "folders" in node:
                    walk_dict(node, parent)
                    return
                doc_id = node.get("_id") or node.get("id") or node.get("doc_id")
                name = node.get("name")
                kind = node.get("type") or node.get("kind")
                if doc_id and name and kind in (None, "doc", "file"):
                    out.append({"doc_id": str(doc_id), "pathname": f"{parent}{name}"})
                    return
            if isinstance(node, list):
                for item in node:
                    walk_any(item, parent)

        if hasattr(files_root, "type") and hasattr(files_root, "name"):
            walk_pyo(files_root, "")
        elif isinstance(files_root, list):
            for entry in files_root:
                walk_any(entry, "")
        else:
            walk_any(files_root, "")

        if debug_logger is not None and not out:
            try:
                preview = json.dumps(files_root, default=str)[:1200]
            except Exception:
                preview = repr(files_root)[:1200]
            debug_logger(
                "flatten_files returned 0 entries. Raw shape (truncated): %s",
                preview,
            )
        return out


def _path_of(url: str) -> str:
    """The path and query of a URL, for putting back on a host we trust."""
    parts = urlparse(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _tool_version() -> str:
    from . import __version__

    return __version__


def _parse_cookie_string(pasted: str) -> dict[str, str]:
    """Parse whatever the user pasted into {cookie_name: value}.

    Handles a bare cookie value, `name=value`, and a full `document.cookie`
    dump. Falls back to treating the whole string as the session value.
    """
    s = (pasted or "").strip().strip('"').strip("'")
    if not s:
        return {}
    out: dict[str, str] = {}
    for part in s.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name, value = name.strip(), value.strip().strip('"')
        if name and value:
            out[name] = value
    return out or {"overleaf_session2": s}


def _decode_meta_content(raw: str) -> Any:
    """Best-effort decode of a <meta content="..."> value.

    Overleaf URL-encodes JSON values in meta content. We try (in order):
    HTML entity unescape, URL-decode, then JSON parse. If JSON parse fails,
    return the unescaped string.
    """
    s = html.unescape(raw)
    if "%" in s:
        try:
            s_decoded = unquote(s)
            if s_decoded != s:
                s = s_decoded
        except Exception:
            pass
    if not s:
        return s
    if s[0] in "{[" or s in ("true", "false", "null") or (s and s[0].isdigit()):
        try:
            return json.loads(s)
        except Exception:
            return s
    return s
