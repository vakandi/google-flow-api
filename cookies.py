"""Cookie acquisition and session validation for google-flow-api.

The Flow RPCs authenticate with the ordinary `.google.com` browser session, so
"relogin" means: read the cookie jar straight out of the browser the machine
already uses, store it where the client expects it, and prove the session opens
a Flow project page (instead of the Google sign-in screen).

Everything here is read-only with respect to the browser: we copy cookies, we
never write to the browser's profile.
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import plistlib
import re
import time
from pathlib import Path
from typing import Any

import browser_cookie3
import requests

from flow_api.client import (
    DEFAULT_PROJECT_ID,
    PAGE_URL,
    FlowError,
    parse_wiz,
)

CONFIG_HOME = Path(
    os.environ.get("GOOGLE_FLOW_API_HOME", Path.home() / ".config" / "google-flow-api")
).expanduser()
COOKIE_FILE = CONFIG_HOME / "cookies.json"
WIZ_FILE = CONFIG_HOME / "wiz.json"

LAUNCHSERVICES_PLIST = (
    Path.home()
    / "Library/Preferences/com.apple.LaunchServices/com.apple.launchservices.secure.plist"
)

# bundle id -> (human label, browser_cookie3 loader)
BROWSERS: dict[str, tuple[str, Any]] = {
    "com.google.chrome": ("Chrome", browser_cookie3.chrome),
    "com.microsoft.edgemac": ("Edge", browser_cookie3.edge),
    "com.brave.Browser": ("Brave", browser_cookie3.brave),
    "company.thebrowser.Browser": ("Arc", browser_cookie3.arc),
    "org.mozilla.firefox": ("Firefox", browser_cookie3.firefox),
    "com.apple.Safari": ("Safari", browser_cookie3.safari),
    "com.operasoftware.Opera": ("Opera", browser_cookie3.opera),
    "com.vivaldi.Vivaldi": ("Vivaldi", browser_cookie3.vivaldi),
    "org.chromium.Chromium": ("Chromium", browser_cookie3.chromium),
}

# Cookies that only exist on a real signed-in Google session.
AUTH_COOKIES = ("SID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID", "HSID", "SSID")


def default_browser_bundle() -> str | None:
    """Bundle id handling https:// per macOS LaunchServices."""
    try:
        with LAUNCHSERVICES_PLIST.open("rb") as fh:
            handlers = plistlib.load(fh).get("LSHandlers", [])
    except (OSError, plistlib.InvalidFileException):
        return None
    for handler in handlers:
        if (
            handler.get("LSHandlerURLScheme") == "https"
            and handler.get("LSHandlerRoleAll")
        ):
            return str(handler["LSHandlerRoleAll"]).lower()
    return None


def default_browser_label() -> str:
    bundle = default_browser_bundle()
    if bundle and bundle in BROWSERS:
        return BROWSERS[bundle][0]
    return "unknown"


def _cookie_dicts(jar: http.cookiejar.CookieJar) -> list[dict[str, Any]]:
    now = time.time()
    out: list[dict[str, Any]] = []
    for c in jar:
        if not c.name:
            continue
        if c.expires and c.expires < now:
            continue
        rest = getattr(c, "_rest", {}) or {}
        same_site = str(rest.get("SameSite", "Lax") or "Lax").capitalize()
        if same_site not in ("Strict", "Lax", "None"):
            same_site = "Lax"
        out.append(
            {
                "name": c.name,
                "value": c.value or "",
                "domain": c.domain or ".google.com",
                "path": c.path or "/",
                "expires": c.expires if c.expires else -1,
                "httpOnly": bool(c._rest.get("HTTPOnly")) if getattr(c, "_rest", None) else False,
                "secure": bool(c.secure),
                "sameSite": same_site,
            }
        )
    return out


def extract_google_cookies(
    browser: str | None = None,
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Read `.google.com` cookies from the requested browser, else every browser.

    Returns (label, cookies, tried_labels). Raises FlowError if no signed-in
    Google jar is found anywhere.
    """
    tries: list[tuple[str, Any]] = []
    if browser:
        wanted = browser.lower()
        for label, loader in BROWSERS.values():
            if label.lower() == wanted:
                tries.append((label, loader))
    else:
        bundle = default_browser_bundle()
        if bundle and bundle in BROWSERS:
            tries.append(BROWSERS[bundle])
        for label, loader in BROWSERS.values():
            if (label, loader) not in tries:
                tries.append((label, loader))

    tried: list[str] = []
    errors: list[str] = []
    for label, loader in tries:
        tried.append(label)
        try:
            jar = loader(domain_name="google.com")
            cookies = _cookie_dicts(jar)
        except Exception as exc:  # browser not installed, locked DB, keychain denied...
            errors.append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        names = {c["name"] for c in cookies}
        if names & set(AUTH_COOKIES):
            return label, cookies, tried
        errors.append(f"{label}: {len(cookies)} google cookies, none of {AUTH_COOKIES}")
    raise FlowError(
        "no signed-in Google cookie jar found; tried "
        + ", ".join(tried)
        + ". Close the browser if its cookie DB is locked. Details: "
        + " | ".join(errors[:4])
    )


def save_cookies(cookies: list[dict[str, Any]], path: Path = COOKIE_FILE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cookies, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def validate_session(
    cookies: list[dict[str, Any]], project: str | None = None
) -> dict[str, Any]:
    """Prove the jar opens a Flow project page and harvest the RPC tokens."""
    project = project or os.environ.get("FLOW_PROJECT_ID") or DEFAULT_PROJECT_ID
    session = requests.Session()
    session.headers.update(
        {
            "user-agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/140.0.0.0 Safari/537.36"
            ),
            "accept": "text/html,application/xhtml+xml",
        }
    )
    for c in cookies:
        session.cookies.set(
            c["name"],
            c.get("value", ""),
            domain=c.get("domain") or ".google.com",
            path=c.get("path") or "/",
        )
    url = PAGE_URL.format(project=project)
    resp = session.get(url, timeout=45, allow_redirects=True)
    final = resp.url
    if "accounts.google.com" in final or "/signin" in final:
        raise FlowError(
            "cookies are not signed in to Google (project page redirected to sign-in)"
        )
    if resp.status_code != 200:
        raise FlowError(f"project page returned HTTP {resp.status_code}")
    wiz = parse_wiz(resp.text)
    email = _scrape_email(resp.text)
    return {
        "project": project,
        "final_url": final,
        "title": _title(resp.text),
        "email": email,
        "at_prefix": wiz["at"][:18] + "…",
        "bl": wiz["bl"],
        "fsid": wiz["fsid"],
        "_wiz": wiz,
    }


def _title(html_text: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.S | re.I)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _scrape_email(html_text: str) -> str | None:
    for pattern in (r'"oPEP7c"\s*:\s*"([^"@]+@[^"]+)"', r'([\w.+-]+@gmail\.com)'):
        m = re.search(pattern, html_text)
        if m:
            return m.group(1)
    return None


def relogin(browser: str | None = None, project: str | None = None) -> dict[str, Any]:
    """Extract fresh cookies from the machine's browser and validate them.

    This is the tool to run when generation starts failing with sign-in/HTML,
    or on a fresh machine after logging into Google Flow in the browser.
    """
    bundle = default_browser_bundle()
    label, cookies, tried = extract_google_cookies(browser)
    path = save_cookies(cookies)
    account = validate_session(cookies, project)
    wiz_path = CONFIG_HOME / "wiz.json"
    wiz_path.write_text(json.dumps(account["_wiz"], indent=1))
    os.chmod(wiz_path, 0o600)
    account.pop("_wiz", None)
    return {
        "ok": True,
        "browser": label,
        "default_browser": BROWSERS.get(bundle or "", ("unknown",))[0] if bundle else "unknown",
        "browsers_tried": tried,
        "cookies": len(cookies),
        "cookie_file": str(path),
        "wiz_file": str(wiz_path),
        "account": account,
    }
