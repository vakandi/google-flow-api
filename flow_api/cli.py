"""Command line interface for flow_api.

Usage::

    python3 -m flow_api image "a blue ceramic mug on a wooden desk"
    python3 -m flow_api video "a paper airplane gliding over a desk" --timeout 600
    python3 -m flow_api wiz --project <id>        # validate cookies + dump tokens
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .client import (
    DEFAULT_FIXTURES,
    DEFAULT_OUT_DIR,
    DEFAULT_PROJECT_ID,
    FlowClient,
    FlowError,
    RecaptchaRejected,
)


def _default_wiz() -> str | None:
    candidate = DEFAULT_FIXTURES / "wiz.json"
    return str(candidate) if candidate.exists() else None


def _default_cookies() -> str | None:
    candidate = DEFAULT_FIXTURES / "cookies.json"
    return str(candidate) if candidate.exists() else None


def _default_tokens() -> str | None:
    candidate = DEFAULT_FIXTURES / "tokens"
    return str(candidate) if candidate.exists() else None


def build_client(args: argparse.Namespace) -> FlowClient:
    cookies = args.cookies or _default_cookies()
    if not cookies:
        raise FlowError(
            "no cookie jar: pass --cookies fixtures/flow_cookies.json or export one"
        )
    client = FlowClient(
        project_id=args.project or os.environ.get("FLOW_PROJECT_ID") or DEFAULT_PROJECT_ID,
        cookie_file=cookies,
        wiz_file=args.wiz if args.wiz is not None else _default_wiz(),
        token_file=args.token_file if args.token_file is not None else _default_tokens(),
        timeout=args.http_timeout,
        out_dir=args.out_dir or DEFAULT_OUT_DIR,
        verbose=not args.quiet,
    )
    client.auto_mint = not args.no_mint
    return client


def cmd_image(args: argparse.Namespace) -> int:
    client = build_client(args)
    result = client.generate_image(
        args.prompt,
        out=args.out,
        recaptcha_token=args.recaptcha_token,
        download=not args.no_download,
    )
    _report(result, args)
    return 0


def cmd_video(args: argparse.Namespace) -> int:
    if not args.prompt and not args.media_id:
        raise FlowError("video: give a prompt or --media-id")
    client = build_client(args)
    result = client.generate_video(
        args.prompt or "",
        out=args.out,
        recaptcha_token=args.recaptcha_token,
        timeout=args.timeout,
        poll_interval=args.poll,
        download=not args.no_download,
        media_id=args.media_id,
    )
    _report(result, args)
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    client = build_client(args)
    url = client.fetch_media_url(args.media_id, kind=args.kind)
    if not url:
        raise FlowError(f"as29s returned no {args.kind} URL for media {args.media_id}")
    result = client.download(
        url,
        prompt=args.prompt or f"media {args.media_id}",
        kind=args.kind,
        out=args.out,
    )
    result.update(
        {"kind": args.kind, "model": "media", "prompt": args.prompt or "", "media_id": args.media_id, "url": url}
    )
    _report(result, args)
    return 0


def cmd_wiz(args: argparse.Namespace) -> int:
    client = build_client(args)
    wiz = client.refresh_wiz()
    info = {
        "project": client.project_id,
        "cookies": client.cookie_count,
        "at_prefix": wiz["at"][:20] + "…",
        "bl": wiz["bl"],
        "fsid": wiz["fsid"],
    }
    print(json.dumps(info, indent=2))
    return 0


def _report(result: dict, args: argparse.Namespace) -> None:
    payload = {k: v for k, v in result.items()}
    if args.json:
        print(json.dumps(payload, indent=2))
        return
    path = payload.get("path")
    print(f"OK {payload['kind']} model={payload['model']}")
    if payload.get("url"):
        print(f"url: {payload['url'][:140]}")
    if path:
        size = payload.get("bytes", 0)
        print(f"file: {path} ({size} bytes, {payload.get('via', '?')})")
    else:
        print(json.dumps(payload, indent=2))


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--cookies", help="cookie JSON exported from the browser")
    parser.add_argument("--wiz", help="JSON with at/bl/fsid (skips the page scrape)")
    parser.add_argument("--project", help=f"Flow project id (default {DEFAULT_PROJECT_ID})")
    parser.add_argument("--token-file", help="reCAPTCHA token JSON file or directory")
    parser.add_argument("--recaptcha-token", help="reCAPTCHA token, inline")
    parser.add_argument("--out", help="explicit output file path")
    parser.add_argument("--out-dir", help=f"output directory (default {DEFAULT_OUT_DIR})")
    parser.add_argument("--http-timeout", type=int, default=60)
    parser.add_argument("--no-mint", action="store_true", help="never auto-mint a reCAPTCHA token")
    parser.add_argument("--no-download", action="store_true")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--quiet", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="flow_api", description="Google Flow client")
    sub = parser.add_subparsers(dest="command", required=True)

    image = sub.add_parser("image", help="generate one image (Nano Banana Pro / GEM_PIX_2)")
    image.add_argument("prompt")
    add_common(image)
    image.set_defaults(func=cmd_image)

    video = sub.add_parser("video", help="generate one video (Omni 1.2 Flash)")
    video.add_argument("prompt", nargs="?", default=None)
    add_common(video)
    video.add_argument("--timeout", type=int, default=600)
    video.add_argument("--poll", type=float, default=5.0)
    video.add_argument("--media-id", help="resume polling an already submitted media id")
    video.set_defaults(func=cmd_video)

    download = sub.add_parser(
        "download", help="download an existing media id (no generation, no reCAPTCHA)"
    )
    download.add_argument("media_id")
    download.add_argument("--kind", choices=("video", "image"), default="video")
    download.add_argument("--prompt", help="label used for the output filename slug")
    add_common(download)
    download.set_defaults(func=cmd_download)

    wiz = sub.add_parser("wiz", help="validate cookies and dump at/bl/fsid")
    add_common(wiz)
    wiz.set_defaults(func=cmd_wiz)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RecaptchaRejected as exc:
        print(f"RECAPTCHA: {exc}", file=sys.stderr)
        return 3
    except FlowError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 4
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
