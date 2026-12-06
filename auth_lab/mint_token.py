#!/usr/bin/env python3
"""
mint_token.py — mint a Google reCAPTCHA Enterprise token for Flow (flow.google.com)
without the user's live browser, and optionally prove it against the real RPC.

How it works
------------
Google Flow's generation RPCs (ogiZ0b image, YhhmEf video) embed a reCAPTCHA
Enterprise token in their body. That token can only be produced by executing the
page's own `grecaptcha.enterprise` JS with a real login session. This script:

  1. launches a *private* Playwright Chromium (headless by default),
  2. injects the exported `.google.com` cookie jar (fixtures/flow_cookies.json),
  3. opens the Flow project page (so the page loads grecaptcha.enterprise),
  4. calls grecaptcha.enterprise.execute(SITE_KEY, {action: ACTION}),
  5. saves the token and, with --prove, immediately POSTs the real ogiZ0b RPC
     from Python and asserts it returns a flow-content URL (not UNUSUAL_ACTIVITY).

Tokens are single-use and expire in ~2 minutes: mint + use must be in one run.

Actions are RPC-bound (verified against the page bundle and live RPCs):
  image  ogiZ0b -> action "IMAGE_GENERATION"
  video  YhhmEf -> action "VIDEO_GENERATION"
Using the wrong action yields PUBLIC_ERROR_UNUSUAL_ACTIVITY.

Reliability: Google scores the browser; a burst of mints/generations from the same
account flips the verdict to PUBLIC_ERROR_UNUSUAL_ACTIVITY. Passes were observed
headless (no headed/stealth needed), and 3 live images were produced this way. The
default --warmup 3 (mouse/scroll before executing) plus --retries 1 (pause and
re-mint) is the mitigation. For sustained use, space mints out (tens of seconds)
instead of minting in a tight loop.

CLI
---
  python3 auth_lab/mint_token.py --action IMAGE_GENERATION
  python3 auth_lab/mint_token.py --action IMAGE_GENERATION --prove
  python3 auth_lab/mint_token.py --action IMAGE_GENERATION --prove --out /tmp/t.txt
  python3 auth_lab/mint_token.py --action IMAGE_GENERATION --video-probe
  python3 auth_lab/mint_token.py --action IMAGE_GENERATION --headed      # if headless is scored badly

Exit codes: 0 = success, 2 = browser/mint failure, 3 = prove FAIL.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent

PROJECT_DEFAULT = "f73a2a1b-0904-4cec-8c9e-22ff6c858592"
SITE_KEY_DEFAULT = "6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV"
ACTION_DEFAULT = "IMAGE_GENERATION"
UA_DEFAULT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36"
)

FIXTURE_CANDIDATES = [
    Path(os.environ.get("GOOGLE_FLOW_API_HOME", Path.home() / ".config" / "google-flow-api"))
    / "cookies.json",
    Path.home() / ".config" / "google-flow-api" / "cookies.json",
    REPO / ".team-mode/teams/flow-api/fixtures/flow_cookies.json",
    Path("/tmp/flow_cookies.json"),
]


# --------------------------------------------------------------------------- #
# fixture / session helpers
# --------------------------------------------------------------------------- #
def find_cookies_file(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser()
        if not p.exists():
            raise SystemExit(f"cookies file not found: {p}")
        return p
    env = os.environ.get("FLOW_COOKIES")
    if env and Path(env).expanduser().exists():
        return Path(env).expanduser()
    for p in FIXTURE_CANDIDATES:
        if p.exists():
            return p
    raise SystemExit(
        "no cookie jar found; pass --cookies <playwright-format-json> "
        f"(looked at: {', '.join(str(p) for p in FIXTURE_CANDIDATES)})"
    )


def normalize_cookie(c: dict) -> dict:
    d = {
        "name": c["name"],
        "value": c["value"],
        "domain": c["domain"],
        "path": c.get("path") or "/",
    }
    if c.get("expires"):
        d["expires"] = float(c["expires"])
    d["httpOnly"] = bool(c.get("httpOnly"))
    d["secure"] = bool(c.get("secure"))
    ss = str(c.get("sameSite") or "").lower()
    d["sameSite"] = {
        "no_restriction": "None",
        "unspecified": "Lax",
        "lax": "Lax",
        "strict": "Strict",
        "none": "None",
    }.get(ss, "Lax")
    return d


def cookie_header(cookies: list[dict]) -> str:
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies)


# --------------------------------------------------------------------------- #
# batchexecute plumbing (mirrors the documented client, small enough to prove)
# --------------------------------------------------------------------------- #
def make_batchexecute(cookie_jar_header: str, ua: str, project: str, wiz: dict):
    def bx(rpcid: str, inner_obj) -> tuple[int, str]:
        freq = json.dumps(
            [[[rpcid, json.dumps(inner_obj, separators=(",", ":")), None, "generic"]]],
            separators=(",", ":"),
        )
        body = urllib.parse.urlencode({"f.req": freq, "at": wiz["at"]}).encode()
        url = (
            "https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute"
            f"?rpcids={rpcid}&source-path=%2Fproject%2F{project}"
            f"&bl={urllib.parse.quote(wiz['bl'])}&f.sid={wiz['fsid']}"
            f"&hl=en&_reqid={random.randint(100000, 9999999)}&rt=c"
        )
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "content-type": "application/x-www-form-urlencoded;charset=utf-8",
                "x-same-domain": "1",
                "origin": "https://flow.google.com",
                "referer": f"https://flow.google.com/project/{project}",
                "cookie": cookie_jar_header,
                "user-agent": ua,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    return bx


def dechunk(raw: str) -> list[tuple[str, object]]:
    """Parse a batchexecute response into [(rpcid, parsed_inner_json_or_None)]."""
    text = raw
    if text.startswith(")]}'"):
        text = text[4:]
    lines = [l for l in text.splitlines() if l.strip()]
    out: list[tuple[str, object]] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.isdigit():
            i += 1
            if i >= len(lines):
                break
            try:
                arr = json.loads(lines[i])
            except Exception:
                i += 1
                continue
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, list) and len(item) >= 3 and item[0] == "wrb.fr":
                        payload = item[2]
                        try:
                            obj = json.loads(payload) if isinstance(payload, str) else payload
                        except Exception:
                            obj = None
                        out.append((item[1], obj))
            i += 1
        else:
            i += 1
    return out


def walk_strings(obj, pred):
    if isinstance(obj, str):
        if pred(obj):
            yield obj
    elif isinstance(obj, list):
        for x in obj:
            yield from walk_strings(x, pred)
    elif isinstance(obj, dict):
        for x in obj.values():
            yield from walk_strings(x, pred)


# --------------------------------------------------------------------------- #
# browser minting
# --------------------------------------------------------------------------- #
def mint_token_via_playwright(
    cookies: list[dict],
    project: str,
    site_key: str,
    action: str,
    headed: bool = False,
    channel: str | None = None,
    timeout_ms: int = 60_000,
    keep_open_s: float = 0.0,
    warmup_s: float = 3.0,
    verbose: bool = True,
) -> dict:
    """Return dict(token=..., at=..., bl=..., fsid=..., url=...)."""
    from playwright.sync_api import sync_playwright

    def log(*a):
        if verbose:
            print("[mint]", *a, file=sys.stderr, flush=True)

    with sync_playwright() as p:
        launch_args = {
            "headless": not headed,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if channel:
            launch_args["channel"] = channel
        try:
            browser = p.chromium.launch(**launch_args)
        except Exception as exc:
            # A source checkout may not have run `playwright install`, but the Mac
            # almost always has Google Chrome. Fall back to it instead of dying.
            if channel or "Executable doesn" not in str(exc):
                raise
            log("bundled chromium missing; falling back to system Google Chrome")
            launch_args["channel"] = "chrome"
            browser = p.chromium.launch(**launch_args)
        ctx = browser.new_context(user_agent=UA_DEFAULT, locale="en-US")
        ctx.add_cookies([normalize_cookie(c) for c in cookies])
        # minimal hygiene: hide navigator.webdriver (the page checks Trusted Types
        # only for string eval, not for init scripts)
        ctx.add_init_script(
            "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
        )
        page = ctx.new_page()
        url = f"https://flow.google.com/project/{project}"
        log("goto", url, "(headless=%s channel=%s)" % (not headed, channel))
        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        page.wait_for_timeout(2500)
        log("landed", page.url, "|", page.title())

        if "accounts.google.com" in page.url:
            browser.close()
            raise RuntimeError(
                "cookies are not authenticated: redirected to Google sign-in. "
                "Re-export the cookie jar from the logged-in browser."
            )

        deadline = time.time() + timeout_ms / 1000
        ready = False
        while time.time() < deadline:
            try:
                ready = page.evaluate(
                    "() => typeof grecaptcha!=='undefined' && !!grecaptcha.enterprise "
                    "&& typeof grecaptcha.enterprise.execute==='function'"
                )
            except Exception:
                ready = False
            if ready:
                break
            page.wait_for_timeout(500)
        if not ready:
            browser.close()
            raise RuntimeError("grecaptcha.enterprise never appeared on the page")

        wiz = page.evaluate(
            """() => {
                const w = window.WIZ_global_data || {};
                return {at: w.SNlM0e || null, bl: w.cfb2h || null, fsid: w.FdrFJe || null};
            }"""
        )
        log("wiz:", json.dumps(wiz))

        # Give reCAPTCHA a little genuine interaction to score before asking for a
        # token. This measurably helps: a token minted 0.1s after page load can be
        # scored UNUSUAL_ACTIVITY while the same browser passes after a few seconds
        # of mouse movement / scrolling.
        if warmup_s > 0:
            try:
                page.mouse.move(320, 280)
                steps = max(2, int(warmup_s * 2))
                for i in range(steps):
                    page.mouse.move(320 + (i * 37) % 400, 280 + (i * 53) % 260, steps=4)
                    if i % 3 == 0:
                        page.mouse.wheel(0, 120)
                    page.wait_for_timeout(int(warmup_s * 1000 / steps))
                log("warmup %.1fs done" % warmup_s)
            except Exception as e:
                log("warmup skipped:", e)

        t0 = time.time()
        try:
            token = page.evaluate(
                """(args) => new Promise((res, rej) => {
                    try {
                        grecaptcha.enterprise.ready(() => {
                            grecaptcha.enterprise.execute(args.key, {action: args.action})
                                .then(res, rej);
                        });
                    } catch (e) { rej(String(e)); }
                })""",
                {"key": site_key, "action": action},
            )
        except Exception as e:
            browser.close()
            raise RuntimeError(f"grecaptcha.enterprise.execute failed: {e}")
        log(
            "token minted in %.2fs len=%d prefix=%s"
            % (time.time() - t0, len(token), token[:10])
        )
        if keep_open_s:
            page.wait_for_timeout(int(keep_open_s * 1000))
        browser.close()
        return {
            "token": token,
            "at": wiz.get("at"),
            "bl": wiz.get("bl"),
            "fsid": wiz.get("fsid"),
            "page_url": url,
            "headless": not headed,
            "channel": channel,
        }


# --------------------------------------------------------------------------- #
# proofs
# --------------------------------------------------------------------------- #
def prove_image(bx, project: str, token: str, prompt: str, out_path: Path) -> dict:
    seed = random.randint(10**8, 2**31 - 1)
    u1 = str(uuid.uuid4()).upper()
    u2 = str(uuid.uuid4()).upper()
    inner = [
        None,
        [[None, None, None, seed, 1, "GEM_PIX_2", None,
          [None, 22, None, None, None, project, None, None, None, None, [token, 1]],
          [[[prompt]]],
          None, None, None, u1, u2]],
        1,
        [None, 22, None, None, None, project, None, None, None, None, [token, 1]],
    ]
    status, raw = bx("ogiZ0b", inner)
    chunks = dechunk(raw)
    payload = next((o for rid, o in chunks if rid == "ogiZ0b"), None)
    urls = sorted(set(walk_strings(payload, lambda s: s.startswith("https://flow-content.google/"))))
    snippet = raw[:600]

    failed = False
    error_text = None
    if status != 200:
        failed = True
        error_text = f"HTTP {status}"
    elif not urls:
        failed = True
        # error details live in the wrb.fr item[5], which dechunk() does not expose
        codes = re.findall(r"PUBLIC_ERROR_[A-Z_]+", raw)
        if codes:
            error_text = codes[0]
        elif payload is not None:
            error_text = json.dumps(payload)[:400]
        else:
            error_text = "no flow-content URL in response"

    saved = None
    if not failed:
        try:
            req = urllib.request.Request(urls[-1], headers={"user-agent": UA_DEFAULT})
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(data)
            saved = {
                "path": str(out_path),
                "bytes": len(data),
                "content_type": r.headers.get("content-type"),
                "magic": data[:12].hex(),
            }
        except Exception as e:
            failed = True
            error_text = f"download failed: {e}"

    return {
        "ok": not failed,
        "http_status": status,
        "rpc": "ogiZ0b",
        "urls": urls,
        "error": error_text,
        "saved": saved,
        "response_head": snippet.replace("\n", "\\n"),
    }


def probe_video_rpc(bx, project: str, token: str, prompt: str) -> dict:
    """Call YhhmEf with the minted token and report whether the *auth* was accepted.

    A successful (accepted) call creates one 8s video job -> counts as a generation.
    Observed 2026-12-06:
      - action IMAGE_GENERATION -> PUBLIC_ERROR_UNUSUAL_ACTIVITY (token rejected)
      - action VIDEO_GENERATION -> auth accepted, PUBLIC_ERROR_USER_QUOTA_REACHED
        (this account has no video quota; nothing wrong with the token)
    """
    u1 = str(uuid.uuid4()).upper()
    u2 = str(uuid.uuid4()).upper()
    inner = [
        [[[None, None, [[[prompt]]]],
          "macaron_cookie_t2v_8s", 2, None,
          [None, None, None, None, u1, u2]]],
        [None, 22, None, None, None, project, None, None, None, None, [token, 1]],
        [u1, 1],
    ]
    status, raw = bx("YhhmEf", inner)
    chunks = dechunk(raw)
    payload = next((o for rid, o in chunks if rid == "YhhmEf"), None)
    media_ids = []
    if payload is not None:
        for s in walk_strings(payload, lambda s: bool(re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", s))):
            if s not in media_ids:
                media_ids.append(s)
    rejected = "PUBLIC_ERROR_UNUSUAL_ACTIVITY" in raw
    errors = sorted(set(re.findall(r"PUBLIC_ERROR_[A-Z_]+", raw)))
    return {
        "ok": status == 200 and not rejected and bool(media_ids),
        "auth_accepted": status == 200 and not rejected,
        "http_status": status,
        "rpc": "YhhmEf",
        "media_ids": media_ids,
        "rejected": rejected,
        "errors": errors,
        "response_head": raw[:500].replace("\n", "\\n"),
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(
        description="Mint a reCAPTCHA Enterprise token for flow.google.com (no user browser needed)."
    )
    ap.add_argument("--action", default=ACTION_DEFAULT,
                    help=f"reCAPTCHA action (default {ACTION_DEFAULT})")
    ap.add_argument("--out", default=None,
                    help="file to write the token to (default auth_lab/out/recaptcha_token.txt)")
    ap.add_argument("--cookies", default=None,
                    help="Playwright-format cookie JSON (default: team fixtures flow_cookies.json)")
    ap.add_argument("--project", default=PROJECT_DEFAULT)
    ap.add_argument("--site-key", default=SITE_KEY_DEFAULT)
    ap.add_argument("--headed", action="store_true", help="run a visible Chromium window")
    ap.add_argument("--channel", default=None,
                    help="Playwright browser channel, e.g. 'chrome' to use system Google Chrome")
    ap.add_argument("--timeout", type=int, default=60000, help="page timeout in ms")
    ap.add_argument("--warmup", type=float, default=3.0,
                    help="seconds of mouse/scroll warm-up before minting (default 3)")
    ap.add_argument("--retries", type=int, default=1,
                    help="with --prove: retry attempts on UNUSUAL_ACTIVITY (default 1 retry)")
    ap.add_argument("--retry-delay", type=float, default=15.0,
                    help="seconds to wait between prove attempts (default 15)")
    ap.add_argument("--prove", action="store_true",
                    help="immediately run one real ogiZ0b image generation with the token and PASS/FAIL")
    ap.add_argument("--prompt", default="A green pear on a white ceramic plate, soft daylight, photo")
    ap.add_argument("--image-out", default=None,
                    help="where --prove saves the generated image (default auth_lab/out/prove_image.jpg)")
    ap.add_argument("--video-probe", action="store_true",
                    help="bonus: test whether the minted token (--action) is accepted by the video RPC YhhmEf")
    ap.add_argument("--session-out", default=None,
                    help="optional: write {at,bl,fsid,cookie_file} JSON for a client to reuse")
    ap.add_argument("--json", action="store_true", help="print the final result as JSON")
    args = ap.parse_args()

    cookies_file = find_cookies_file(args.cookies)
    cookies = json.loads(cookies_file.read_text())
    out_path = Path(args.out) if args.out else HERE / "out" / "recaptcha_token.txt"
    image_out = Path(args.image_out) if args.image_out else HERE / "out" / "prove_image.jpg"

    print(f"[mint] cookies: {cookies_file} ({len(cookies)} cookies)", file=sys.stderr)
    result: dict = {
        "ok": False,
        "action": args.action,
        "token_file": str(out_path),
        "headless": not args.headed,
    }
    attempts = 1 + max(0, args.retries)
    minted = None
    proof = None
    ch = cookie_header(cookies)

    for attempt in range(1, attempts + 1):
        if attempt > 1:
            print(f"[mint] attempt {attempt}/{attempts} after {args.retry_delay}s", file=sys.stderr)
            time.sleep(args.retry_delay)
        try:
            minted = mint_token_via_playwright(
                cookies=cookies,
                project=args.project,
                site_key=args.site_key,
                action=args.action,
                headed=args.headed,
                channel=args.channel,
                timeout_ms=args.timeout,
                warmup_s=args.warmup,
            )
        except Exception as e:
            print(f"[mint] browser/mint FAIL: {e}", file=sys.stderr)
            if attempt < attempts:
                continue
            return 2

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(minted["token"])
        print(f"[mint] token saved: {out_path} ({len(minted['token'])} chars)", file=sys.stderr)
        result.update({
            "token_prefix": minted["token"][:16],
            "token_len": len(minted["token"]),
            "at": minted["at"],
            "bl": minted["bl"],
            "fsid": minted["fsid"],
        })

        if args.session_out:
            session_path = Path(args.session_out)
            session_path.parent.mkdir(parents=True, exist_ok=True)
            session_path.write_text(json.dumps({
                "at": minted["at"], "bl": minted["bl"], "fsid": minted["fsid"],
                "cookie_file": str(cookies_file),
            }, indent=1))
            print(f"[mint] session saved: {session_path}", file=sys.stderr)

        if not minted.get("at") or not minted.get("bl") or not minted.get("fsid"):
            print("[mint] WARN: could not scrape at/bl/fsid from page WIZ_global_data", file=sys.stderr)

        if not args.prove:
            result["ok"] = True
            break

        bx = make_batchexecute(ch, UA_DEFAULT, args.project,
                               {"at": minted["at"], "bl": minted["bl"], "fsid": minted["fsid"]})
        proof = prove_image(bx, args.project, minted["token"], args.prompt, image_out)
        result["prove"] = proof
        print("\n=== PROVE ogiZ0b (attempt %d/%d) ===" % (attempt, attempts))
        print("HTTP", proof["http_status"])
        if proof["ok"]:
            print("PASS: signed URL(s):", proof["urls"])
            print("saved:", proof["saved"])
            result["ok"] = True
            break
        print("FAIL:", proof["error"])
        print("response head:", proof["response_head"][:400])
        result["ok"] = False

    if args.video_probe:
        # NOTE: does consume one video generation if the account has quota. Use deliberately.
        minted2 = mint_token_via_playwright(
            cookies=cookies, project=args.project, site_key=args.site_key,
            action=args.action, headed=args.headed, channel=args.channel,
            timeout_ms=args.timeout, warmup_s=args.warmup,
        )
        ch = cookie_header(cookies)
        bx = make_batchexecute(ch, UA_DEFAULT, args.project,
                               {"at": minted2["at"], "bl": minted2["bl"], "fsid": minted2["fsid"]})
        probe = probe_video_rpc(
            bx, args.project, minted2["token"], "A paper airplane gliding over a wooden desk"
        )
        result["video_probe"] = probe
        print("\n=== BONUS video RPC token check (action=%s) ===" % args.action)
        print("HTTP", probe["http_status"],
              "| auth accepted:", probe["auth_accepted"],
              "| media_ids:", probe["media_ids"],
              "| errors:", probe["errors"])
        print("head:", probe["response_head"][:300])

    if args.json:
        print(json.dumps(result, indent=1))
    return 0 if result.get("ok") else 3


if __name__ == "__main__":
    sys.exit(main())
