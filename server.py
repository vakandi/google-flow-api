#!/usr/bin/env python3
"""google-flow-api — MCP server for Google Flow (flow.google.com).

Exposes the reverse-engineered Flow RPCs as MCP tools:

  flow_relogin        pull a fresh .google.com cookie jar from the machine's default
                      browser (macOS) and validate it against Flow
  flow_health         config, cookies and session state
  flow_generate_image Nano Banana Pro (GEM_PIX_2) -> 1024x1024 JPEG
  flow_generate_video Omni 1.2 Flash (macaron_cookie_t2v_8s) -> 1280x720 H.264 MP4
  flow_video_status   poll an existing video job
  flow_download       fetch an existing media id (image or video), no generation

No browser tab is driven for generation: the RPCs are plain HTTP. A headless
Chromium is launched only to mint the single-use reCAPTCHA token.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

import cookies as cookie_lib
from flow_api import FlowClient, FlowError, RecaptchaRejected
from flow_api.client import DEFAULT_OUT_DIR, DEFAULT_PROJECT_ID

mcp = FastMCP("google-flow-api")


def _client(project: str | None = None) -> FlowClient:
    if not cookie_lib.COOKIE_FILE.exists():
        raise FlowError(
            f"no cookie jar at {cookie_lib.COOKIE_FILE}; run flow_relogin first"
        )
    tokens_dir = cookie_lib.CONFIG_HOME / "tokens"
    tokens_dir.mkdir(parents=True, exist_ok=True)
    return FlowClient(
        project_id=project
        or os.environ.get("FLOW_PROJECT_ID")
        or DEFAULT_PROJECT_ID,
        cookie_file=str(cookie_lib.COOKIE_FILE),
        wiz_file=str(cookie_lib.WIZ_FILE) if cookie_lib.WIZ_FILE.exists() else None,
        token_file=str(cookie_lib.CONFIG_HOME / "tokens"),
        out_dir=os.environ.get("GOOGLE_FLOW_API_OUT", str(DEFAULT_OUT_DIR)),
    )


def _fail(exc: Exception) -> dict[str, Any]:
    return {
        "ok": False,
        "error": str(exc),
        "error_type": type(exc).__name__,
        "hint": (
            "reCAPTCHA rejected: re-run flow_generate_* (auto-mint retries), or flow_relogin "
            "if cookies are stale"
            if isinstance(exc, RecaptchaRejected)
            else "run flow_relogin if the message mentions sign-in or cookies"
        ),
    }


@mcp.tool()
def flow_relogin(browser: str | None = None, project: str | None = None) -> dict[str, Any]:
    """Re-login by copying the .google.com cookies from this Mac's browser.

    Detects the default browser via macOS LaunchServices (Chrome, Edge, Brave, Arc,
    Safari, Firefox, Opera, Vivaldi, Chromium), reads its Google cookie jar, writes
    it to ~/.config/google-flow-api/cookies.json (mode 0600), then proves the session
    by opening the Flow project page and scraping at/bl/fsid.

    Args:
        browser: optional browser name to force (e.g. "Chrome", "Edge", "Safari").
        project: optional Flow project id to validate against.
    """
    try:
        return cookie_lib.relogin(browser=browser, project=project)
    except Exception as exc:
        return _fail(exc)


@mcp.tool()
def flow_health() -> dict[str, Any]:
    """Report config paths, cookie jar freshness and whether the Flow session is alive."""
    info: dict[str, Any] = {
        "ok": True,
        "config_home": str(cookie_lib.CONFIG_HOME),
        "cookie_file": str(cookie_lib.COOKIE_FILE),
        "cookie_file_exists": cookie_lib.COOKIE_FILE.exists(),
        "wiz_file_exists": cookie_lib.WIZ_FILE.exists(),
        "out_dir": os.environ.get("GOOGLE_FLOW_API_OUT", str(DEFAULT_OUT_DIR)),
        "project": os.environ.get("FLOW_PROJECT_ID") or DEFAULT_PROJECT_ID,
        "default_browser": cookie_lib.default_browser_label(),
    }
    try:
        client = _client()
        wiz = client.refresh_wiz()
        info["session"] = "ok"
        info["at_prefix"] = wiz["at"][:18] + "…"
        info["cookies"] = client.cookie_count
    except Exception as exc:
        info["session"] = "dead"
        info["session_error"] = str(exc)
        info["hint"] = "run flow_relogin"
    return info


@mcp.tool()
def flow_generate_image(
    prompt: str,
    out: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Generate one image with Nano Banana Pro and download the JPEG.

    Args:
        prompt: the image prompt.
        out: optional absolute output path; defaults to
             ~/Downloads/google-flow-api/<timestamp>_<slug>.jpg
        project: optional Flow project id.
    """
    try:
        return {"ok": True, **_client(project).generate_image(prompt, out=out)}
    except Exception as exc:
        return _fail(exc)


@mcp.tool()
def flow_generate_video(
    prompt: str,
    out: str | None = None,
    project: str | None = None,
    timeout: int = 600,
    poll: float = 5.0,
) -> dict[str, Any]:
    """Generate one 8s 720p video with Omni 1.2 Flash, wait for the render, download the MP4.

    Args:
        prompt: the video prompt.
        out: optional absolute output path.
        project: optional Flow project id.
        timeout: seconds to wait for the render before giving up.
        poll: seconds between status polls.
    """
    try:
        return {
            "ok": True,
            **_client(project).generate_video(
                prompt, out=out, timeout=timeout, poll_interval=poll
            ),
        }
    except Exception as exc:
        return _fail(exc)


@mcp.tool()
def flow_video_status(media_id: str, project: str | None = None) -> dict[str, Any]:
    """Poll one video job: return its status codes and any download URL.

    Args:
        media_id: the media/job id returned by flow_generate_video.
    """
    try:
        client = _client(project)
        urls, status = client.video_status(media_id)
        return {"ok": True, "media_id": media_id, "status": status, "urls": urls}
    except Exception as exc:
        return _fail(exc)


@mcp.tool()
def flow_download(
    media_id: str,
    kind: str = "video",
    out: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Download an existing Flow media id (no generation, no reCAPTCHA, spends nothing).

    Args:
        media_id: image or video media id.
        kind: "video" or "image".
        out: optional absolute output path.
        project: optional Flow project id.
    """
    if kind not in ("video", "image"):
        return {"ok": False, "error": "kind must be 'video' or 'image'"}
    try:
        client = _client(project)
        result = client.download_media(media_id, kind=kind, out=out)
        return {"ok": True, "media_id": media_id, **result}
    except Exception as exc:
        return _fail(exc)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
