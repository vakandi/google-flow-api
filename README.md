# google-flow-api-mcp

MCP server for **Google Flow** (`flow.google.com`): generate images with **Nano Banana Pro**
(`GEM_PIX_2`) and videos with **Omni 1.2 Flash** (`macaron_cookie_t2v_8s`) through the real
Flow `batchexecute` RPCs — no browser automation on the generation path, no UI clicking.

It also ships a **re-login tool** that pulls a fresh `.google.com` cookie jar straight out of the
machine's default browser (macOS LaunchServices: Chrome, Edge, Brave, Arc, Safari, Firefox, Opera,
Vivaldi, Chromium), validates it against Flow, and caches the RPC tokens.

## Tools

- `flow_relogin` — read the browser's Google cookies, write `~/.config/google-flow-api/cookies.json`,
  open the Flow project page, scrape `at/bl/fsid`, return the signed-in email.
- `flow_health` — config paths, cookie freshness, live session check.
- `flow_generate_image` — prompt → 1024×1024 JPEG (≈0.5–1.1 MB) in `~/Downloads/google-flow-api/`.
- `flow_generate_video` — prompt → 8 s, 1280×720 H.264 + AAC MP4, polls until the render finishes.
- `flow_video_status` — status/URL of an existing video job.
- `flow_download` — fetch an existing media id (image or video) without spending a generation.

Generation needs a single-use reCAPTCHA Enterprise token. The server mints it on demand in a
headless Chromium (Playwright, ~0.2 s) using the cookie jar — that is why login is a one-click step.

## Install

```bash
npx google-flow-api-mcp
# or
npm install -g google-flow-api-mcp
google-flow-api
```

Requirements: Node 18+, Python 3.10+, and a Google account already logged into
<https://flow.google.com> in a local browser. Python deps (`mcp`, `requests`, `browser_cookie3`,
`playwright`) are installed by the postinstall script. Without Playwright's bundled Chromium the
token minter falls back to the system Google Chrome.

## MCP client config

### Cursor / Windsurf / VS Code / Claude Code

```json
{
  "mcpServers": {
    "google-flow-api": {
      "command": "npx",
      "args": ["-y", "google-flow-api-mcp"]
    }
  }
}
```

### Claude Code CLI

```bash
claude mcp add google-flow-api --scope user -- npx -y google-flow-api-mcp
```

## First run

1. Log into <https://flow.google.com> in your browser.
2. Call `flow_relogin` once (or run `google-flow-api` and call it through your client).
3. Call `flow_generate_image` with a prompt.

```text
flow_relogin()
flow_generate_image(prompt="a blue ceramic mug on a wooden desk, soft morning light")
flow_download(media_id="4a7ecd4b-f310-4cd8-89b7-831d39119d32", kind="video")
```

## Config

- `~/.config/google-flow-api/cookies.json` — cookie jar (mode 0600)
- `~/.config/google-flow-api/wiz.json` — `at` / `bl` / `f.sid`
- `~/.config/google-flow-api/tokens/` — minted reCAPTCHA tokens
- `GOOGLE_FLOW_API_HOME` — override the config dir
- `GOOGLE_FLOW_API_OUT` — override the output dir (default `~/Downloads/google-flow-api`)
- `FLOW_PROJECT_ID` — Flow project id (defaults to a working public project)

## Notes and limits

- A **new** video generation consumes the account's Flow video quota; when it is exhausted the RPC
  returns `PUBLIC_ERROR_USER_QUOTA_REACHED`. `flow_download` and `flow_video_status` never spend quota.
- reCAPTCHA tokens are single-use and action-scoped (`IMAGE_GENERATION` / `VIDEO_GENERATION`);
  bursts of mints can trip a score flag (`PUBLIC_ERROR_UNUSUAL_ACTIVITY`). The client re-mints with
  5 s → 15 s → 30 s backoff.
- Cookie extraction is read-only: the browser profile is never modified. macOS may ask for Keychain
  access the first time Chrome cookies are decrypted.

MIT licensed. Not affiliated with Google.
