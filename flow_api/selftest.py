"""Offline self-test for flow_api — validates de-framing, parsing and request
shapes against the captured fixtures. No network, no cookies, no tokens used.

    python3 -m flow_api.selftest
    python3 flow_api/selftest.py
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from flow_api.client import (  # noqa: E402
    IMAGE_MODEL,
    IMAGE_RPC,
    MEDIA_FETCH_RPC,
    VIDEO_MODEL,
    VIDEO_RPC,
    VIDEO_STATUS_RPC,
    asb_download_url,
    build_image_inner,
    build_video_inner,
    collect_urls,
    deframe,
    pick_download_url,
    slugify,
    sniff_extension,
    wrb_payloads,
)

FIXTURES = HERE.parent / ".team-mode" / "teams" / "flow-api" / "fixtures"
PROJECT = "f73a2a1b-0904-4cec-8c9e-22ff6c858592"
TOKEN = "0cAFcWeA-selftest-token"

RESULTS: list[tuple[bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    RESULTS.append((bool(condition), name))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))


def load_responses() -> list[dict]:
    rows: list[dict] = []
    for name in ("bx_resps.json", "bx_resps2.json"):
        path = FIXTURES / name
        if path.exists():
            rows.extend(json.loads(path.read_text()))
    return rows


def rpc_of(row: dict) -> str | None:
    match = re.search(r"rpcids=([^&]+)", row.get("u", ""))
    return match.group(1) if match else None


def test_deframe(rows: list[dict]) -> None:
    for row in rows:
        rpc = rpc_of(row)
        body = row.get("body", "")
        check(f"deframe {rpc} ({row.get('s')})", bool(deframe(body)))
    # length line includes the trailing newline -> raw_decode, not json.loads
    sample = rows[0]["body"]
    frames = deframe(sample)
    check("deframe handles trailing newline in length", isinstance(frames[0], list))
    check("deframe blank input", deframe("") == [])


def test_wrb(rows: list[dict]) -> None:
    for row in rows:
        rpc = rpc_of(row)
        if not rpc:
            continue
        payloads = wrb_payloads(row["body"], rpc)
        check(f"wrb payload for {rpc}", len(payloads) == 1 and payloads[0] is not None)


def test_image(rows: list[dict]) -> None:
    row = next(r for r in rows if rpc_of(r) == IMAGE_RPC)
    payload = wrb_payloads(row["body"], IMAGE_RPC)[0]
    urls = collect_urls(payload)
    url = pick_download_url(urls, "image")
    check("image: signed flow-content URL found", bool(url and "flow-content.google/image/" in url))
    check("image: URL keeps Expires+Signature", "Expires=" in (url or "") and "Signature=" in (url or ""))
    check("image: media id parsed", payload[0][0][0] == "d4a70767-1b92-4b73-9932-a9d41ef3d11c")
    check("image: size [1024,1024]", payload[0][0][6][2] == [1024, 1024], str(payload[0][0][6][2]))

    inner = build_image_inner("a blue mug", PROJECT, TOKEN, seed=123, u1="U-1", u2="U-2")
    gen = inner[1][0]
    check("image inner: seed/model", gen[3] == 123 and gen[5] == IMAGE_MODEL)
    check("image inner: prompt nesting", gen[8] == [[["a blue mug"]]])
    check("image inner: project in both ctx", inner[3][5] == PROJECT and gen[7][5] == PROJECT)
    check(
        "image inner: recaptcha in both ctx",
        inner[3][10] == [TOKEN, 1] and gen[7][10] == [TOKEN, 1],
    )
    check("image inner: uuids", gen[12] == "U-1" and gen[13] == "U-2")
    freq = json.dumps([[[IMAGE_RPC, json.dumps(inner), None, "generic"]]], separators=(",", ":"))
    check("image f.req envelope", freq.startswith('[[["ogiZ0b","'))


def test_video(rows: list[dict]) -> None:
    row = next(r for r in rows if rpc_of(r) == VIDEO_RPC)
    payload = wrb_payloads(row["body"], VIDEO_RPC)[0]
    entry = payload[2][0]
    check("video submit: job id", entry[0] == "a3fcae13-0671-44d3-9d89-c8487f895312")
    check("video submit: poll media id", entry[3][4] == "f5922d4a-89c3-453b-94af-1f5d195ff68f")
    urls = collect_urls(payload)
    check("video submit: no download URL yet", pick_download_url(urls, "video") is None)

    polls = [r for r in rows if rpc_of(r) == VIDEO_STATUS_RPC]
    check("video poll: two frames captured", len(polls) == 2)
    statuses = []
    for poll in polls:
        body = wrb_payloads(poll["body"], VIDEO_STATUS_RPC)[0]
        statuses.append(body[2][0][5][8])
    check("video poll: status array present", statuses == [[2], [2]], str(statuses))

    inner = build_video_inner("a paper plane", PROJECT, TOKEN, u1="U-1", u2="U-2")
    check("video inner: model key", inner[0][0][0][3] == VIDEO_MODEL)
    check("video inner: prompt nesting", inner[0][0][0][2] == [[["a paper plane"]]])
    check("video inner: project ctx", inner[1][5] == PROJECT and inner[1][10] == [TOKEN, 1])
    check("video inner: uuids", inner[0][0][0][6][4] == "U-1" and inner[2][0] == "U-1")


def test_media_fetch(rows: list[dict]) -> None:
    row = next(r for r in rows if rpc_of(r) == MEDIA_FETCH_RPC)
    payload = wrb_payloads(row["body"], MEDIA_FETCH_RPC)[0]
    urls = collect_urls(payload)
    lh3 = [u for u in urls if "googleusercontent.com/asb/" in u]
    check("as29s: lh3 asb URL found", bool(lh3))
    check("as29s: content type jpeg", "image/jpeg" in json.dumps(payload))
    proxy = asb_download_url(lh3[0]) if lh3 else None
    check(
        "as29s: asb rewrite to flow.google.com proxy",
        proxy is not None
        and proxy.startswith("https://flow.google.com/asb/")
        and proxy.endswith("=mm,22,15")
        and "googleusercontent" not in proxy,
        proxy or "",
    )
    check("asb rewrite rejects non-asb urls", asb_download_url("https://example.com/x") is None)
    inner = [payload[0], None, [1]]
    check("as29s: request inner shape", inner[1] is None and inner[2] == [1])


def test_helpers() -> None:
    check("sniff jpeg", sniff_extension(Path(FIXTURES / "pear_proof.jpg").read_bytes()[:16]) == ".jpg")
    check("sniff png", sniff_extension(b"\x89PNG\r\n\x1a\n" + b"\0" * 8) == ".png")
    check("sniff mp4", sniff_extension(b"\0\0\0\x18ftypmp42") == ".mp4")
    check("sniff html", sniff_extension(b"<!DOCTYPE html>") is None)
    check("slug", slugify("A blue mug, soft light!") == "a-blue-mug-soft-light")

    with tempfile.TemporaryDirectory() as tmp:
        from flow_api.client import load_recaptcha_token

        folder = Path(tmp)
        (folder / "old.json").write_text(json.dumps({"action": "IMAGE_GENERATION", "token": "old", "ts": 1}))
        (folder / "new.json").write_text(json.dumps({"action": "IMAGE_GENERATION", "token": "new", "ts": 2}))
        (folder / "video.json").write_text(json.dumps({"action": "VIDEO_GENERATION", "token": "vid", "ts": 3}))
        check("token dir: newest image token", load_recaptcha_token(folder, "IMAGE_GENERATION") == "new")
        check("token dir: action filter", load_recaptcha_token(folder, "VIDEO_GENERATION") == "vid")
        (folder / "plain.txt").write_text("raw-token\n")
        check("token file: raw text", load_recaptcha_token(folder / "plain.txt", "IMAGE_GENERATION") == "raw-token")


def main() -> int:
    if not FIXTURES.exists():
        print(f"fixtures not found at {FIXTURES}", file=sys.stderr)
        return 2
    rows = load_responses()
    check("fixtures loaded", len(rows) >= 10, f"{len(rows)} captured responses")
    test_deframe(rows)
    test_wrb(rows)
    test_image(rows)
    test_video(rows)
    test_media_fetch(rows)
    test_helpers()
    failed = [name for ok, name in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("failed: " + ", ".join(failed), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
