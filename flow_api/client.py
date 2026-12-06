"""Core client for Google Flow (flow.google.com).

Reverse-engineered from live traffic; see TEAM.md / NOTES.md for the provenance
of every constant. Pure `requests` — no browser required, except that the caller
must supply a logged-in `.google.com` cookie jar and a single-use reCAPTCHA
Enterprise token minted in that same session.
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import requests

# --------------------------------------------------------------------------
# Constants (verified against captured traffic in fixtures/)
# --------------------------------------------------------------------------

BASE = "https://flow.google.com"
PAGE_URL = BASE + "/project/{project}"
BATCHEXECUTE = BASE + "/_/AiSandboxAngularFrontend/data/batchexecute"

IMAGE_RPC = "ogiZ0b"
IMAGE_MODEL = "GEM_PIX_2"  # Nano Banana Pro

VIDEO_RPC = "YhhmEf"
VIDEO_MODEL = "macaron_cookie_t2v_8s"  # Omni 1.2 Flash, 8s
VIDEO_STATUS_RPC = "jwpduf"
MEDIA_FETCH_RPC = "as29s"

RECAPTCHA_SITE_KEY = "6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV"
RECAPTCHA_ACTION_IMAGE = "IMAGE_GENERATION"
RECAPTCHA_ACTION_VIDEO = "VIDEO_GENERATION"

DEFAULT_PROJECT_ID = "f73a2a1b-0904-4cec-8c9e-22ff6c858592"

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
DEFAULT_FIXTURES = Path(
    os.environ.get("GOOGLE_FLOW_API_HOME", Path.home() / ".config" / "google-flow-api")
).expanduser()
DEFAULT_OUT_DIR = Path(
    os.environ.get(
        "GOOGLE_FLOW_API_OUT",
        os.environ.get("FLOW_OUT_DIR", Path.home() / "Downloads" / "google-flow-api"),
    )
).expanduser()
MINT_SCRIPT = REPO_ROOT / "auth_lab" / "mint_token.py"
# A reCAPTCHA score flag needs breathing room; retrying in 1.5s re-hits the same flag.
RETRY_DELAYS_S = (5.0, 15.0, 30.0)

IMAGE_EXTS = (".jpg", ".png", ".webp")
VIDEO_EXTS = (".mp4", ".webm", ".mov")

_URL_RE = re.compile(r"https://(?:flow-content\.google|[a-z0-9.-]*googleusercontent\.com)[^\"\\\s]+")
_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I
)


class FlowError(RuntimeError):
    """Any non-recoverable failure talking to Flow."""


class RecaptchaRejected(FlowError):
    """The generation RPC refused the reCAPTCHA token (single-use / stale)."""


# --------------------------------------------------------------------------
# Response de-framing
# --------------------------------------------------------------------------

_DECODER = json.JSONDecoder()


def deframe(body: str) -> list[Any]:
    """Split a batchexecute response into its JSON frames.

    Wire format::

        )]}'
        \\n
        <len>
        <json array>\\n
        <len>
        <json array>\\n

    `<len>` counts the JSON payload *including* its trailing newline, so we
    bound the slice and let ``raw_decode`` consume exactly one JSON value.
    """
    if not body:
        return []
    if body.startswith(")]}'"):
        body = body[4:]
    frames: list[Any] = []
    i, n = 0, len(body)
    while i < n:
        while i < n and body[i] in "\r\n\t ":
            i += 1
        if i >= n:
            break
        j = i
        while j < n and body[j].isdigit():
            j += 1
        if j == i:  # not a length line -> give up on the remainder
            break
        length = int(body[i:j])
        k = j
        while k < n and body[k] in "\r\n":
            k += 1
        window = body[k : k + length + 2]
        try:
            value, consumed = _DECODER.raw_decode(window)
        except ValueError as exc:
            raise FlowError(f"cannot parse batchexecute frame: {exc}") from exc
        frames.append(value)
        i = k + consumed
    return frames


def wrb_payloads(body: str, rpcid: str) -> list[Any]:
    """Return the decoded inner JSON of every ``wrb.fr`` frame for ``rpcid``."""
    out: list[Any] = []
    for frame in deframe(body):
        if not isinstance(frame, list):
            continue
        for item in frame:
            if not isinstance(item, list) or len(item) < 3:
                continue
            if item[0] == "wrb.fr" and item[1] == rpcid:
                raw = item[2]
                if raw is None or raw == "":
                    out.append(None)
                else:
                    out.append(json.loads(raw))
            elif item[0] == "er":
                raise FlowError(f"batchexecute error frame: {json.dumps(item)[:500]}")
    return out


def collect_urls(node: Any) -> list[str]:
    """Depth-first collection of https URLs, order preserved, deduped."""
    urls: list[str] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, str):
            if obj.startswith("https://") and obj not in urls:
                urls.append(obj)
            else:
                for match in _URL_RE.finditer(obj):
                    url = unescape_url(match.group(0))
                    if url not in urls:
                        urls.append(url)
        elif isinstance(obj, list):
            for child in obj:
                walk(child)
        elif isinstance(obj, dict):
            for child in obj.values():
                walk(child)

    walk(node)
    return urls


def unescape_url(url: str) -> str:
    return html.unescape(url.replace("\\u003d", "=").replace("\\u0026", "&"))


def asb_download_url(url: str) -> str | None:
    """Rewrite an lh3 ``/asb/<TOKEN>`` URL to Flow's same-origin proxy URL.

    ``https://lh3.googleusercontent.com/asb/<TOKEN>`` is not downloadable
    (bounces to Google sign-in). The UI's own player uses
    ``https://flow.google.com/asb/<TOKEN>=mm,22,15`` with the session cookies.
    """
    match = re.search(r"/asb/([A-Za-z0-9_\-]+)", url)
    if not match:
        return None
    return f"{BASE}/asb/{match.group(1)}=mm,22,15"


def asb_image_url(url: str) -> str | None:
    """Rewrite an lh3 ``/asb/<TOKEN>`` URL to the cookie-authed image variant."""
    match = re.search(r"/asb/([A-Za-z0-9_\-]+)", url)
    if not match:
        return None
    return f"{BASE}/asb/{match.group(1)}=s512-rw"


def pick_download_url(urls: Iterable[str], kind: str) -> str | None:
    urls = list(urls)
    if kind == "image":
        for url in urls:
            if "flow-content.google/image/" in url:
                return url
        for url in urls:
            if re.search(r"\.(jpe?g|png|webp)(\?|$)", url):
                return url
        return None
    for url in urls:
        if "flow-content.google/video/" in url:
            return url
    for url in urls:
        if re.search(r"\.(mp4|webm|mov)(\?|$)", url) or "/video/" in url:
            return url
    for url in urls:
        if "googleusercontent.com" in url:
            return url
    return None


# --------------------------------------------------------------------------
# Token / cookie loading helpers
# --------------------------------------------------------------------------

def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:limit].rstrip("-") or "output")


def timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def sniff_extension(blob: bytes) -> str | None:
    if blob[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return ".webp"
    if blob[4:8] == b"ftyp":
        return ".mp4"
    if blob[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    return None


def load_cookie_json(path: str | Path) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict) and "cookies" in data:
        data = data["cookies"]
    if not isinstance(data, list):
        raise FlowError(f"cookie file {path} is not a JSON array of cookies")
    return data


def load_wiz_json(path: str | Path) -> dict[str, str]:
    data = json.loads(Path(path).read_text())
    out = {}
    for key in ("at", "bl", "fsid"):
        if data.get(key):
            out[key] = str(data[key])
    return out


def parse_wiz(html_text: str) -> dict[str, str]:
    """Extract SNlM0e / cfb2h / FdrFJe from the project page HTML."""
    mapping = {"at": "SNlM0e", "bl": "cfb2h", "fsid": "FdrFJe"}
    out: dict[str, str] = {}
    for alias, key in mapping.items():
        match = re.search(
            r'"' + re.escape(key) + r'"\s*:\s*"((?:[^"\\]|\\.)+)"', html_text
        )
        if match:
            raw = match.group(0).split(":", 1)[1].strip()
            try:
                out[alias] = json.loads(raw)
            except ValueError:
                out[alias] = match.group(1)
    missing = [alias for alias in mapping if alias not in out]
    if missing:
        raise FlowError(f"WIZ_global_data missing {missing} on project page")
    return out


TOKEN_MAX_AGE_S = 90.0


def load_recaptcha_token(
    path: str | Path | None, action: str, max_age_s: float | None = None
) -> str | None:
    """Read a token from a JSON file, a directory of JSON files, or raw text.

    For a directory, tokens older than ``max_age_s`` (their ``ts``, epoch ms) are
    skipped: reCAPTCHA Enterprise tokens are single-use and die in ~2 minutes, so
    a stale file must lose to a fresh mint.
    """
    if path is None:
        return None
    p = Path(path).expanduser()
    if not p.exists():
        return None
    if p.is_dir():
        now_ms = time.time() * 1000
        candidates = sorted(
            p.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True
        )
        for candidate in candidates:
            try:
                meta = json.loads(candidate.read_text())
            except ValueError:
                meta = None
            if isinstance(meta, dict) and max_age_s is not None and meta.get("ts"):
                age = (now_ms - float(meta["ts"])) / 1000.0
                if age > max_age_s:
                    continue
            token = load_recaptcha_token(candidate, action)
            if token:
                return token
        return None
    text = p.read_text().strip()
    try:
        data = json.loads(text)
    except ValueError:
        return text or None
    if isinstance(data, str):
        return data or None
    if isinstance(data, dict):
        token_action = str(data.get("action", "")).upper()
        if token_action and token_action != action.upper():
            return None
        token = data.get("token") or data.get("recaptcha_token")
        return str(token) if token else None
    return None


# --------------------------------------------------------------------------
# Request builders (pure, used by the client and by selftest)
# --------------------------------------------------------------------------

def build_image_inner(
    prompt: str,
    project_id: str,
    token: str,
    seed: int | None = None,
    u1: str | None = None,
    u2: str | None = None,
) -> list[Any]:
    seed = random.randint(1, 2**31 - 1) if seed is None else seed
    u1 = u1 or str(uuid.uuid4()).upper()
    u2 = u2 or str(uuid.uuid4()).upper()
    ctx = [None, 22, None, None, None, project_id, None, None, None, None, [token, 1]]
    return [
        None,
        [
            [
                None,
                None,
                None,
                seed,
                1,
                IMAGE_MODEL,
                None,
                list(ctx),
                [[[prompt]]],
                None,
                None,
                None,
                u1,
                u2,
            ]
        ],
        1,
        list(ctx),
    ]


def build_video_inner(
    prompt: str,
    project_id: str,
    token: str,
    u1: str | None = None,
    u2: str | None = None,
) -> list[Any]:
    u1 = u1 or str(uuid.uuid4()).upper()
    u2 = u2 or str(uuid.uuid4()).upper()
    ctx = [None, 22, None, None, None, project_id, None, None, None, None, [token, 1]]
    return [
        [
            [
                [None, None, [[[prompt]]], VIDEO_MODEL, 2, None, [None, None, None, None, u1, u2]]
            ]
        ],
        list(ctx),
        [u1, 1],
    ]


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------

class FlowClient:
    def __init__(
        self,
        project_id: str = DEFAULT_PROJECT_ID,
        cookie_file: str | Path | None = None,
        wiz_file: str | Path | None = None,
        token_file: str | Path | None = None,
        timeout: int = 60,
        out_dir: str | Path | None = None,
        verbose: bool = True,
    ) -> None:
        self.project_id = project_id
        self.timeout = timeout
        self.out_dir = Path(out_dir) if out_dir else DEFAULT_OUT_DIR
        self.verbose = verbose
        self._token_file = token_file
        self.cookie_file = str(cookie_file) if cookie_file else None
        self.auto_mint = True
        self._wiz: dict[str, str] = {}
        self._reqid = random.randint(100000, 9000000)
        self.last_response = ""

        self.session = requests.Session()
        self.session.headers.update(
            {
                "accept": "*/*",
                "accept-language": "en-US,en;q=0.9",
                "origin": BASE,
                "referer": PAGE_URL.format(project=project_id),
                "user-agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/140.0.0.0 Safari/537.36"
                ),
            }
        )
        if cookie_file:
            for cookie in load_cookie_json(cookie_file):
                self.session.cookies.set(
                    cookie["name"],
                    cookie.get("value", ""),
                    domain=cookie.get("domain") or ".google.com",
                    path=cookie.get("path") or "/",
                )
        if wiz_file:
            self._wiz = load_wiz_json(wiz_file)

    # -- diagnostics -------------------------------------------------------
    def log(self, message: str) -> None:
        if self.verbose:
            import sys

            print(f"[flow_api] {message}", file=sys.stderr, flush=True)

    @property
    def cookie_count(self) -> int:
        return len(self.session.cookies)

    # -- tokens ------------------------------------------------------------
    def refresh_wiz(self) -> dict[str, str]:
        url = PAGE_URL.format(project=self.project_id)
        resp = self.session.get(url, timeout=self.timeout, allow_redirects=True)
        if resp.status_code != 200:
            raise FlowError(
                f"cannot load project page ({resp.status_code}) — cookies expired?"
            )
        final = resp.url
        if "accounts.google.com" in final or "/signin" in final:
            raise FlowError("project page redirected to Google sign-in — cookies expired")
        self._wiz = parse_wiz(resp.text)
        self.log(f"WIZ loaded: at={self._wiz['at'][:18]}… bl={self._wiz['bl']}")
        return self._wiz

    def wiz(self, refresh: bool = False) -> dict[str, str]:
        if refresh or not self._wiz:
            return self.refresh_wiz()
        return self._wiz

    def _next_reqid(self) -> int:
        self._reqid += 100000
        return self._reqid

    # -- batchexecute ------------------------------------------------------
    def batchexecute(self, rpcid: str, inner: Any, retry_auth: bool = True) -> list[Any]:
        """POST one RPC; return the decoded inner values for ``rpcid``."""
        if isinstance(inner, (list, dict)):
            inner_json = json.dumps(inner, separators=(",", ":"))
        else:
            inner_json = str(inner)
        freq = json.dumps([[[rpcid, inner_json, None, "generic"]]], separators=(",", ":"))
        wiz = self.wiz()
        params = {
            "rpcids": rpcid,
            "source-path": f"/project/{self.project_id}",
            "bl": wiz["bl"],
            "f.sid": wiz["fsid"],
            "hl": "en",
            "_reqid": str(self._next_reqid()),
            "rt": "c",
        }
        body = requests.utils.quote(freq, safe="") 
        data = f"f.req={body}&at={requests.utils.quote(wiz['at'], safe='')}"
        headers = {
            "content-type": "application/x-www-form-urlencoded;charset=utf-8",
            "x-same-domain": "1",
        }
        resp = self.session.post(
            BATCHEXECUTE, params=params, data=data, headers=headers, timeout=self.timeout
        )
        self.log(f"POST {rpcid} -> {resp.status_code} ({len(resp.content)} bytes)")
        if resp.status_code in (400, 401, 403) and retry_auth:
            self.log(f"{rpcid} {resp.status_code}; refreshing WIZ tokens and retrying")
            self.refresh_wiz()
            return self.batchexecute(rpcid, inner, retry_auth=False)
        if resp.status_code != 200:
            raise FlowError(
                f"{rpcid} HTTP {resp.status_code}: {resp.text[:400]!r}"
            )
        text = resp.text
        self.last_response = text[:4000]
        self._raise_if_recaptcha(text, rpcid)
        return wrb_payloads(text, rpcid)

    @staticmethod
    def _raise_if_recaptcha(text: str, rpcid: str) -> None:
        if "PUBLIC_ERROR_UNUSUAL_ACTIVITY" in text or "UNUSUAL_ACTIVITY" in text:
            raise RecaptchaRejected(
                "recaptcha token rejected (need fresh token) "
                f"[{rpcid}: PUBLIC_ERROR_UNUSUAL_ACTIVITY]"
            )
        if "recaptcha" in text.lower() and "error" in text.lower():
            raise RecaptchaRejected(
                f"recaptcha token rejected (need fresh token) [{rpcid}: {text[:200]}]"
            )

    # -- reCAPTCHA ---------------------------------------------------------
    def recaptcha_token(self, action: str, explicit: str | None = None) -> str:
        if explicit:
            return explicit
        env = os.environ.get("FLOW_RECAPTCHA_TOKEN")
        if env:
            return env
        token = load_recaptcha_token(self._token_file, action, max_age_s=TOKEN_MAX_AGE_S)
        if token:
            return token
        if self.auto_mint:
            return self.mint_recaptcha_token(action)
        raise FlowError(
            "no reCAPTCHA token: pass --recaptcha-token, --token-file, "
            "FLOW_RECAPTCHA_TOKEN, or drop a JSON file in fixtures/tokens/"
        )

    def mint_recaptcha_token(self, action: str) -> str:
        """Mint a token at call time via auth_lab/mint_token.py (headless Chromium).

        Tokens are single-use and expire in ~2 min, so we mint and use immediately.
        """
        script = REPO_ROOT / "auth_lab" / "mint_token.py"
        if not script.exists():
            raise FlowError(f"cannot mint token: {script} missing")
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token.txt"
            cmd = [
                sys.executable,
                str(script),
                "--action",
                action,
                "--out",
                str(token_path),
                "--project",
                self.project_id,
                "--json",
            ]
            if self.cookie_file:
                cmd += ["--cookies", self.cookie_file]
            self.log(f"minting {action} token via {script.name}")
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
            if proc.returncode != 0 or not token_path.exists():
                raise FlowError(
                    f"token mint failed (exit {proc.returncode}): "
                    f"{(proc.stderr or proc.stdout)[-500:]}"
                )
            token = token_path.read_text().strip()
            minted = {}
            try:
                minted = json.loads(proc.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                minted = {}
        if not token:
            raise FlowError("token mint produced an empty token")
        if all(minted.get(k) for k in ("at", "bl", "fsid")):
            self._wiz = {"at": minted["at"], "bl": minted["bl"], "fsid": minted["fsid"]}
        self.log(f"minted {action} token ({len(token)} chars)")
        return token

    # -- image -------------------------------------------------------------
    def generate_image(
        self,
        prompt: str,
        out: str | Path | None = None,
        recaptcha_token: str | None = None,
        download: bool = True,
    ) -> dict[str, Any]:
        payloads = None
        last_exc: RecaptchaRejected | None = None
        for attempt in range(3):
            if attempt == 0:
                token = self.recaptcha_token(RECAPTCHA_ACTION_IMAGE, recaptcha_token)
            else:
                token = self.mint_recaptcha_token(RECAPTCHA_ACTION_IMAGE)
            try:
                payloads = self.batchexecute(
                    IMAGE_RPC, build_image_inner(prompt, self.project_id, token)
                )
                break
            except RecaptchaRejected as exc:
                last_exc = exc
                if not self.auto_mint or recaptcha_token:
                    raise
                self.log(
                    f"image token rejected (attempt {attempt + 1}/3); minting a fresh one"
                )
                time.sleep(RETRY_DELAYS_S[attempt])
        if payloads is None:
            raise last_exc or FlowError("image generation failed: no response")
        if not payloads:
            raise FlowError("ogiZ0b returned no wrb.fr payload")
        payload = payloads[0]
        urls = collect_urls(payload)
        media_id = None
        try:
            media_id = payload[0][0][0]
        except (IndexError, TypeError):
            uuids = _UUID_RE.findall(json.dumps(payload))
            media_id = uuids[0] if uuids else None
        url = pick_download_url(urls, "image")
        if not url and media_id:
            url = self.fetch_media_url(media_id, kind="image")
        if not url:
            raise FlowError(
                "no image URL in ogiZ0b response: " + json.dumps(payload)[:600]
            )
        result = {
            "kind": "image",
            "model": IMAGE_MODEL,
            "prompt": prompt,
            "media_id": media_id,
            "url": url,
        }
        if download:
            result.update(self.download(url, prompt, "image", out=out))
        return result

    # -- video -------------------------------------------------------------
    def generate_video(
        self,
        prompt: str,
        out: str | Path | None = None,
        recaptcha_token: str | None = None,
        timeout: int = 600,
        poll_interval: float = 5.0,
        download: bool = True,
        media_id: str | None = None,
    ) -> dict[str, Any]:
        job_id = None
        if media_id:
            self.log(f"resuming existing video media {media_id}")
        else:
            payloads = None
            last_exc: RecaptchaRejected | None = None
            for attempt in range(3):
                if attempt == 0:
                    token = self.recaptcha_token(RECAPTCHA_ACTION_VIDEO, recaptcha_token)
                else:
                    token = self.mint_recaptcha_token(RECAPTCHA_ACTION_VIDEO)
                try:
                    payloads = self.batchexecute(
                        VIDEO_RPC, build_video_inner(prompt, self.project_id, token)
                    )
                    break
                except RecaptchaRejected as exc:
                    last_exc = exc
                    if not self.auto_mint or recaptcha_token:
                        raise
                    self.log(
                        f"video token rejected (attempt {attempt + 1}/3); minting a fresh one"
                    )
                    time.sleep(RETRY_DELAYS_S[attempt])
            if payloads is None:
                raise last_exc or FlowError("video generation failed: no response")
            if not payloads:
                raise FlowError("YhhmEf returned no wrb.fr payload")
            payload = payloads[0]
            job_id, media_id = self._parse_video_submit(payload)
            self.log(f"video submitted: job={job_id} media={media_id}")
        result = {
            "kind": "video",
            "model": VIDEO_MODEL,
            "prompt": prompt,
            "job_id": job_id,
            "media_id": media_id,
        }
        if not download:
            return result

        deadline = time.time() + timeout
        last_status: Any = None
        while True:
            urls, status = self.video_status(media_id)
            if status != last_status:
                self.log(f"video status {status!r} (media {media_id})")
                last_status = status
            url = pick_download_url(urls, "video")
            if not url and (status is None or status != 2):
                # rendering reported done: ask as29s for the media token
                url = self.fetch_media_url(media_id, kind="video")
            if url:
                try:
                    result["url"] = url
                    result.update(self.download(url, prompt, "video", out=out))
                    return result
                except FlowError as exc:
                    self.log(f"media not downloadable yet: {exc}")
            if self._video_failed(status):
                raise FlowError(f"video job failed, status={status!r}")
            if time.time() >= deadline:
                raise FlowError(
                    f"video polling timed out after {timeout}s, last status={status!r}"
                )
            time.sleep(poll_interval)

    @staticmethod
    def _parse_video_submit(payload: Any) -> tuple[str | None, str | None]:
        job_id = media_id = None
        try:
            entry = payload[2][0]
            job_id = entry[0]
            media_id = entry[3][4]  # poll id sits in the prompt/ids tuple
        except (IndexError, TypeError, KeyError):
            pass
        uuids = _UUID_RE.findall(json.dumps(payload))
        if not job_id and uuids:
            job_id = uuids[0]
        if not media_id:
            media_id = uuids[1] if len(uuids) > 1 else job_id
        return job_id, media_id

    @staticmethod
    def _video_status_value(entry: Any) -> Any:
        """Status is read from the media entry. Two verified slots depending on
        the capture: jwpduf -> entry[5][8] == [2], and the progress int that the
        lead observed at entry[7][0][16]. 2 = rendering; 3 = ready (not a
        failure)."""
        if not isinstance(entry, list):
            return None
        try:
            status = entry[5][8]
            if isinstance(status, list) and status:
                return status[0]
            if isinstance(status, int):
                return status
        except (IndexError, TypeError):
            pass
        try:
            meta = entry[7][0]
            if isinstance(meta, list) and len(meta) > 16 and isinstance(meta[16], int):
                return meta[16]
        except (IndexError, TypeError):
            pass
        return None

    @staticmethod
    def _video_failed(status: Any) -> bool:
        return isinstance(status, int) and status < 0

    def video_status(self, media_id: str) -> tuple[list[str], Any]:
        payloads = self.batchexecute(VIDEO_STATUS_RPC, [None, None, [[media_id]]])
        if not payloads:
            return [], None
        payload = payloads[0]
        urls = collect_urls(payload)
        status = None
        try:
            status = self._video_status_value(payload[2][0])
        except (IndexError, TypeError):
            pass
        return urls, status

    def fetch_media_url(self, media_id: str, kind: str = "image") -> str | None:
        try:
            payloads = self.batchexecute(MEDIA_FETCH_RPC, [media_id, None, [1]])
        except FlowError as exc:
            self.log(f"as29s failed: {exc}")
            return None
        if not payloads:
            return None
        url = pick_download_url(collect_urls(payloads[0]), kind)
        if url and kind == "video" and "/asb/" in url:
            return asb_download_url(url) or url
        return url

    # -- download ----------------------------------------------------------
    def download_media(
        self, media_id: str, kind: str = "video", out: str | Path | None = None
    ) -> dict[str, Any]:
        """Download an existing media id without generating anything."""
        url = self.fetch_media_url(media_id, kind=kind)
        if not url:
            raise FlowError(f"as29s returned no {kind} URL for media {media_id}")
        result = self.download(url, prompt=f"media {media_id}", kind=kind, out=out)
        result.update(
            {
                "kind": kind,
                "model": "media",
                "prompt": "",
                "media_id": media_id,
                "url": url,
            }
        )
        return result

    def download(
        self,
        url: str,
        prompt: str,
        kind: str,
        out: str | Path | None = None,
    ) -> dict[str, Any]:
        candidates = [url]
        if "/asb/" in url:
            proxy = asb_download_url(url) if kind == "video" else asb_image_url(url)
            if proxy:
                candidates = [proxy] + [u for u in candidates if u != proxy]
        last_error = ""
        for candidate in candidates:
            fresh = requests.Session()
            if candidate.startswith(BASE):
                ordered = [("cookies", self.session), ("cookieless", fresh)]
            else:
                ordered = [("cookieless", fresh), ("cookies", self.session)]
            for label, session in ordered:
                headers = {"accept": "*/*"}
                if label == "cookies":
                    headers["referer"] = PAGE_URL.format(project=self.project_id)
                try:
                    resp = session.get(
                        candidate,
                        headers=headers,
                        timeout=self.timeout,
                        allow_redirects=True,
                    )
                except requests.RequestException as exc:
                    last_error = f"{label} {candidate[:80]}: {exc}"
                    continue
                ctype = resp.headers.get("content-type", "")
                ext = sniff_extension(resp.content)
                wanted = IMAGE_EXTS if kind == "image" else VIDEO_EXTS
                if resp.status_code == 200 and ext in wanted and "html" not in ctype:
                    target = self._target_path(prompt, ext, out)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(resp.content)
                    self.log(
                        f"downloaded {kind} ({len(resp.content)} bytes) via {label} -> {target}"
                    )
                    return {"path": str(target), "bytes": len(resp.content), "via": label}
                last_error = (
                    f"{label} {candidate[:80]}: HTTP {resp.status_code} {ctype!r} "
                    f"final={resp.url[:120]} first_bytes={resp.content[:16]!r}"
                )
                self.log(f"download attempt failed — {last_error}")
        raise FlowError(f"could not download {kind}: {last_error}")

    def _target_path(self, prompt: str, ext: str, out: str | Path | None) -> Path:
        if out:
            return Path(out).expanduser()
        return self.out_dir / f"{timestamp()}_{slugify(prompt)}{ext}"
