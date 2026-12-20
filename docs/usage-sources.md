# Usage sources

How `usage.py` reads each subscription's live usage. A subscription it can't read is reported as `unknown` and treated as neutral (pace 1.0), so routing still works, just without balancing that subscription.

Each reader has a 5 second timeout, and the results are cached for 15 minutes in `data/usage.json`. A pool with `max_age_s` in `routes.json`'s `pools` block is read again, with the rest of its subscription, once its own reading is older than that; the other pools keep their cached readings.

A route's own `pool` (a second account) has no reader: it is reported as `unknown` with the detail `no usage reader`, and cached like the others.

| Subscription | Readable | Source | Network |
|---|---|---|---|
| `claude` | yes | Claude Code's saved login | `api.anthropic.com` |
| `codex` | yes | local Codex session logs | none |
| `opencode-go` | with an API key | OpenCode Go usage endpoint | `opencode.ai` |
| `cursor` | not yet | — | — |
| `antigravity` (two pools) | with T3 Code's Antigravity sign-in | Antigravity quota summary | `googleapis.com` |

## claude

1. Reads Claude Code's login.
   - **macOS:** the Keychain item `Claude Code-credentials`. The first read may show a Keychain access prompt.
   - **Other systems, or macOS when the Keychain item is missing:** `~/.claude/.credentials.json`, or `$CLAUDE_CONFIG_DIR/.credentials.json` if that variable is set.
2. Takes `claudeAiOauth.accessToken` from that JSON. If `claudeAiOauth.expiresAt` has passed, the reader reports `unknown`; it never refreshes the token.
3. Calls `GET https://api.anthropic.com/api/oauth/usage` with `Authorization: Bearer <token>` and `anthropic-beta: oauth-2025-04-20`.
4. Uses `five_hour` (a 5 hour session window) and `seven_day` (a weekly window). Each holds `utilization` (0–100) and `resets_at`, and is `null` while inactive.
5. Also reads per-model caps from `limits`: each entry with a `scope_key` and `group` `weekly` (Fable's weekly cap: `kind` `weekly_scoped`, `scope_key` `fable`). `percent_precise` (else `percent`) is the share of that model's own cap, not of the plan. These count only for Claude routes whose model id contains the scope key, so the cap moves Fable's picks and leaves Opus and the others on the plan's figure. An entry it can't read is skipped without affecting the plan's reading.

This endpoint is undocumented and may change. If it fails, Claude counts as neutral.

## codex

- Reads the session logs (`*.jsonl`) changed in the last 14 days under `~/.codex/sessions` and `~/.codex/archived_sessions`, or under `$CODEX_HOME` when that is set. T3 Code moves a finished delegate's session to `archived_sessions`.
- Takes the newest line that contains `rate_limits`, by the line's own `timestamp` (the file's change time when it has none). The newest reading is not always in the newest file: an old session that is written to again holds an old reading.
- Uses `rate_limits.primary` and `rate_limits.secondary`. Each holds `used_percent` (0–100), `window_minutes` and `resets_at` (epoch seconds).
- The value is as fresh as your last Codex turn.

## opencode-go

- Calls `GET https://opencode.ai/zen/go/v1/usage` with `Authorization: Bearer <key>`.
- Uses `usage.rolling` (5 h), `usage.weekly` and `usage.monthly`. Each holds `percent` (0–100) and `resetsAt` (ISO).
- The key comes from the first of these that has one:
  1. `~/.local/share/opencode/auth.json` → `["opencode-go"].key`
  2. the `OPENCODE_API_KEY` environment variable
  3. the `OPENCODE_API_KEY` entry in T3 Code's `~/.t3/userdata/settings.json`, when the value is stored there. Newer T3 Code versions keep the value in their own secret store, which is not read.
  4. the macOS Keychain item `opencode-go-api-key`
- The request names its client (`User-Agent: model-router`). The site answers 403 to Python's default client name, whatever the key.
- A 401 response means the key was rejected, and OpenCode Go is reported as `unknown` (`not supported: OpenCode Go key rejected`). Any other HTTP error is reported as `unknown` with its status, such as `HTTP 403`.
- With no key, OpenCode Go is reported as `unknown` (`no OpenCode Go API key`). To store one on macOS, run this and paste the key at the prompt; don't paste it into a chat with your agent:

  ```bash
  security add-generic-password -U -a "$USER" -s opencode-go-api-key -w
  ```

## antigravity

Antigravity meters two quota pools that don't draw on each other, each with a 5 hour and a weekly window. The router reads and balances them as two subscriptions:

- `antigravity-gemini`: bucket ids `gemini-*`, used by routes whose model id starts with `gemini`.
- `antigravity-claude-gpt`: bucket ids `3p-*`, used by every other Antigravity route (Claude, and GPT models if Antigravity offers them).

`--exclude-subscription antigravity` skips both pools; a pool name skips only that pool.

1. Finds T3 Code's newest Antigravity sign-in folder, `~/.t3/userdata/providers/antigravity/*/antigravity-acp/`.
2. Uses the access token in `antigravity-oauth-token` while it has more than a minute left. Otherwise it gets a new one from `POST https://oauth2.googleapis.com/token` with the refresh token, client id and client secret in `acp_token.json`. The project id also comes from `acp_token.json`. Nothing is written back.
3. Calls `POST <endpoint>/v1internal:retrieveUserQuotaSummary` with body `{"project": <project id>}` and `Authorization: Bearer <token>`. The endpoint is `https://daily-cloudcode-pa.googleapis.com` for consumer sign-ins (`auth_method` `consumer`), else `https://cloudcode-pa.googleapis.com`. For consumer accounts the other endpoint answers with full, unused buckets, so only one is called.
4. Reads each bucket in `groups[].buckets[]` (and any top-level `buckets[]`): `bucketId`, `window` (`5h` or `weekly`), `remainingFraction` (0–1) and `resetTime` (ISO). Used = 1 − `remainingFraction`. A bucket without `resetTime` hasn't started, so it is read as a window starting now. Disabled buckets and other windows are skipped.

No sign-in, a 401 or 403, or any other failure reports both pools as `unknown`. Only T3 Code's Antigravity sign-in is read. This endpoint is undocumented and may change.

## cursor

There is no reader yet. Cursor exposes plan usage only to an authenticated client. Pull requests are welcome.

## Adding a reader

Write a function `read_<name>(now) -> SubscriptionUsage` in `mrouter/usage_sources.py` that returns windows with:
- `name` (a short label shown in the usage table, such as `5h` or `weekly`)
- `used_fraction` (0–1)
- `window_seconds`
- `resets_at` (epoch seconds)

Register it in `_default_readers()`, and add a test with a fixture of made-up values. A subscription with several quota pools returns `{pool: SubscriptionUsage}` from one reader, lists its pools in `POOLS_OF`, and says which pool each route draws from in `pool_of()` in `mrouter/routes.py`.
