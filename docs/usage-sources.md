# Usage sources

How `usage.py` reads each subscription's live usage. A subscription it can't read is reported as `unknown` and treated as neutral (pace 1.0), so routing still works, just without balancing that subscription.

Each reader has a 5 second timeout, and the results are cached for 15 minutes in `data/usage.json`.

| Subscription | Readable | Source | Network |
|---|---|---|---|
| `claude` | yes | Claude Code's saved login | `api.anthropic.com` |
| `codex` | yes | local Codex session logs | none |
| `opencode-go` | with an API key | OpenCode Go usage endpoint | `opencode.ai` |
| `cursor` | not yet | — | — |
| `antigravity` | not yet | — | — |

## claude

1. Reads Claude Code's login.
   - **macOS:** the Keychain item `Claude Code-credentials`. The first read may show a Keychain access prompt.
   - **Other systems, or macOS when the Keychain item is missing:** `~/.claude/.credentials.json`, or `$CLAUDE_CONFIG_DIR/.credentials.json` if that variable is set.
2. Takes `claudeAiOauth.accessToken` from that JSON. If `claudeAiOauth.expiresAt` has passed, the reader reports `unknown`; it never refreshes the token.
3. Calls `GET https://api.anthropic.com/api/oauth/usage` with `Authorization: Bearer <token>` and `anthropic-beta: oauth-2025-04-20`.
4. Uses `five_hour` (a 5 hour session window) and `seven_day` (a weekly window). Each holds `utilization` (0–100) and `resets_at`, and is `null` while inactive.

This endpoint is undocumented and may change. If it fails, Claude counts as neutral.

## codex

- Reads the newest `~/.codex/sessions/**/*.jsonl` changed in the last 14 days, and takes the last line that contains `rate_limits`.
- Uses `rate_limits.primary` and `rate_limits.secondary`. Each holds `used_percent` (0–100), `window_minutes` and `resets_at` (epoch seconds).
- The value is as fresh as your last Codex turn.

## opencode-go

- Calls `GET https://opencode.ai/zen/go/v1/usage` with `Authorization: Bearer <key>`.
- Uses `usage.rolling` (5 h), `usage.weekly` and `usage.monthly`. Each holds `percent` (0–100) and `resetsAt` (ISO).
- The key comes from the first of these that has one:
  1. `~/.local/share/opencode/auth.json` → `["opencode-go"].key`
  2. the `OPENCODE_API_KEY` environment variable
  3. the `OPENCODE_API_KEY` entry in T3 Code's `~/.t3/userdata/settings.json`
  4. the macOS Keychain item `opencode-go-api-key`
- A 401 or 403 response means the key was rejected, and OpenCode Go is reported as `unknown`.

## cursor and antigravity

There is no reader yet. Cursor exposes plan usage only to an authenticated client. Antigravity keeps local token counts but not quota or reset times. Pull requests are welcome.

## Adding a reader

Write a function `read_<name>(now) -> SubscriptionUsage` in `mrouter/usage_sources.py` that returns windows with:
- `used_fraction` (0–1)
- `window_seconds`
- `resets_at` (epoch seconds)

Register it in `_default_readers()`, and add a test with a fixture of made-up values.
