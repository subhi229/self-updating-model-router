# Usage sources

How the router learns how much of each subscription is left. It has two sources, and uses both when it has both:

- **Its own readers.** Codex's and Cursor's need no login. The others open a login saved on your computer, so each works only once [you allow it](#permission-to-open-a-login). From then on it is used whether or not the host supplies a reading too.
- **Readings from the host:** small files that other programs keep up to date ([format](#readings-from-the-host)). With one, a plan can be balanced while its login stays off.

| Subscription | Own reader | It opens | Network |
|---|---|---|---|
| `claude` | once allowed | Claude Code's saved login | `api.anthropic.com` |
| `codex` | yes | local Codex session logs, no login | none |
| `opencode-go` | once allowed | your OpenCode Go key | `opencode.ai` |
| `antigravity` (two pools) | once allowed | T3 Code's Antigravity sign-in | `googleapis.com` |
| `cursor` | in T3 Code | the limits T3 Code saved, no login | none |

With neither, usage is `unknown`. The subscription then counts as evenly paced (pace 1.0) and the pick warns and says why, or it is left out if you [chose that](../README.md#when-usage-is-unknown).

- Each reader has a 5 second timeout, and the results are cached for 15 minutes in `data/usage.json`. A pool with `max_age_s` in `routes.json`'s `pools` block is read again, with the rest of its subscription, once its own reading is older than that; the other pools keep their cached readings.
- A read that fails resets nothing. A plan last seen near its limit still counts as near it until that limit resets, even while its usage is `unknown`.
- A figure more than an hour old is shown with its age, in the usage table and in picks.
- A route's own `pool` (a second account) is read from [what T3 Code saved](#t3-code) for the route's `provider`. A pool whose routes use several provider instances has no reader: it is `unknown` (`no usage reader`), unless the host supplies it.

## Permission to open a login

```bash
cd ~/.agents/skills/model-router
python3 setup_router.py usage                  # what each login is, where it is sent, and whether it is allowed
python3 setup_router.py usage --allow claude
python3 setup_router.py usage --deny claude
```

The choice is saved in `routes.json` as `usage.logins`. All the code that opens a login is in `mrouter/login_usage.py`, which isn't even loaded while nothing is allowed. A login is used for the usage request and nothing else: the router never prints it, saves it or passes it on.

This limits what the router does. It doesn't keep your logins from your agents: an agent that can run commands as you can read any file you can. If that matters on your computer, run agents as another user or in a sandbox.

## Readings from the host

A program that already knows how much of a plan is left can tell the router, which then needs no login for that plan. Save a file with any name ending in `.json` in the skill's `data/host-usage/` folder:

```json
{
  "version": 1,
  "pools": {
    "claude": {
      "observed_at": "2026-12-28T09:30:00Z",
      "confidence": "exact",
      "windows": [
        {"remaining": 0.88, "window_minutes": 300, "resets_at": "2026-12-28T12:00:00Z"},
        {"remaining": 0.59, "window_minutes": 10080, "resets_at": "2026-12-31T00:00:00Z"},
        {"remaining": 0.25, "window_minutes": 10080, "resets_at": "2026-12-31T00:00:00Z", "model": "fable"}
      ]
    }
  }
}
```

| Field | Meaning |
|---|---|
| `pools` | One entry per pool: `claude`, `codex`, `cursor`, `opencode-go`, `antigravity-gemini`, `antigravity-claude-gpt`, or a `pool` your `routes.json` names. Any other name is ignored |
| `observed_at` | When the provider gave these figures, not when the file was written. ISO time (UTC if it names no zone) or epoch seconds |
| `confidence` | `exact`: the provider's own figures. `estimated`: worked out by the host, from token counts for example. Counts as `estimated` when left out |
| `windows` | Every limit on the plan. At least one must cover the whole plan (no `model`) |
| `remaining` | The share left, from 0 to 1 |
| `window_minutes` | How long the window is: 300 for 5 hours, 10080 for a week |
| `resets_at` | When it resets, in either time format. May be left out only when `remaining` is 1 |
| `model` | Optional, for a limit on some models only: a part of their model ids, such as `fable` |

- **Run `usage.py` to check it.** A row that uses the file says `host reading`, or `partly host reading` when some of its figures come from elsewhere. A reading that can't be right (no date, dated ahead, a share above 1, a reset further off than the window is long) is refused, and the row says why.
- **It goes stale after 15 minutes**, or the pool's `max_age_s` in `routes.json`, which may be longer here. After that it no longer makes the plan's usage known, but a limit it saw nearly used up still counts until that limit resets.
- **It adds to what the router reads itself**, from Codex's logs or with a login you allowed. A limit only one of them gives is kept until it resets. Where both give it, the later figure counts, but an estimate never lowers an exact one. The file doesn't decide which logins are opened: to keep one closed, leave it off.
- **An estimate is balanced like any other figure**, and the table and picks say that it is one. If you chose to [skip unknown usage](../README.md#when-usage-is-unknown), a plan with nothing but an estimate counts as unknown.
- **One file per program.** Several files add up the same way. Write to a name that doesn't end in `.json` first, then rename it, so the router never sees half a file.

### Claude Code's status line

Claude Code gives its status line command the plan's limits: 5-hour, weekly, or both. `claude_statusline.py` saves them as a reading for the router and shows how much is used, as in `Opus 5.5  5h 24%  weekly 41%`. Add it to `~/.claude/settings.json`:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 ~/.agents/skills/model-router/claude_statusline.py"
  }
}
```

If you already have a status line, keep it and let both read the same input:

```json
"command": "in=$(cat); printf '%s' \"$in\" | python3 ~/.agents/skills/model-router/claude_statusline.py >/dev/null; printf '%s' \"$in\" | YOUR-COMMAND"
```

- It needs a Claude plan and Claude Code's terminal app, and starts with a session's first reply.
- The figures are as old as your last reply there, so they go stale 15 minutes after you stop. To accept them for an hour, set `"pools": {"claude": {"max_age_s": 3600}}` in `routes.json`.
- They leave out caps on a single model, such as Fable's. The router's own Claude reader has those, so if you use Fable, allow Claude's login as well: the router then uses both.

### T3 Code

T3 Code reads each provider's limits for its own window and saves the last ones in `~/.t3/caches/INSTANCE.json`, where `INSTANCE` is the provider instance's id. The router reads that file for what it can't read itself: `cursor`, and each second account (a `pool` in `routes.json`). There is nothing to set up. The code is in `mrouter/t3_usage.py`.

- It uses `usageLimits` and nothing else in the file. The file holds no login, and nothing is sent.
- The figures are as old as T3 Code's last check, which it repeats every few minutes while it runs. An older one stands until its limits reset, and is shown with its age.
- A limit on some models only counts for those models: Claude's cap on one model, and Cursor's separate allowances for its own models (Grok, Composer) and for the others.
- The file is T3 Code's own and undocumented, so it may change. Without it the plan is `unknown`.

**A ChatGPT account connected inside T3 Code has no limits to read:** OpenAI doesn't report them for that kind of connection, and T3 Code shows none either. The row says `T3 Code can't read this account's limits`. To make them readable, sign that account in with the Codex command line, in a folder of its own:

```bash
mkdir -p ~/.codex-second && CODEX_HOME=~/.codex-second codex login
```

Then set that folder as the Codex home of the account's provider instance in T3 Code, using the existing command-line login. Keep it apart from `~/.codex`: two accounts that share a folder mix their session logs, and the [codex](#codex) reader would take one account's figures for the other's.

## claude

Opens a login, so [allow it](#permission-to-open-a-login) first.

1. Reads Claude Code's login.
   - **macOS:** the Keychain item `Claude Code-credentials`. The first read may show a Keychain access prompt.
   - **Other systems, or macOS when the Keychain item is missing:** `~/.claude/.credentials.json`, or `$CLAUDE_CONFIG_DIR/.credentials.json` if that variable is set.
2. Takes `claudeAiOauth.accessToken` from that JSON. If `claudeAiOauth.expiresAt` has passed, the reader reports `unknown`; it never refreshes the token.
3. Calls `GET https://api.anthropic.com/api/oauth/usage` with `Authorization: Bearer <token>` and `anthropic-beta: oauth-2025-04-20`.
4. Uses `five_hour` (a 5 hour session window) and `seven_day` (a weekly window). Each holds `utilization` (0–100) and `resets_at`, and is `null` while inactive.
5. Also reads per-model caps from `limits`: each entry with a `scope_key` and `group` `weekly` (Fable's weekly cap: `kind` `weekly_scoped`, `scope_key` `fable`). `percent_precise` (else `percent`) is the share of that model's own cap, not of the plan. These count only for Claude routes whose model id contains the scope key, so the cap moves Fable's picks and leaves Opus and the others on the plan's figure. An entry it can't read is skipped without affecting the plan's reading.

This endpoint is undocumented and may change. If it fails, Claude's usage is unknown.

## codex

- Reads the session logs (`*.jsonl`) changed in the last 14 days under `~/.codex/sessions` and `~/.codex/archived_sessions`, or under `$CODEX_HOME` when that is set. T3 Code moves a finished delegate's session to `archived_sessions`.
- Takes the newest line that contains `rate_limits`, by the line's own `timestamp` (the file's change time when it has none). The newest reading is not always in the newest file: an old session that is written to again holds an old reading.
- Uses `rate_limits.primary` and `rate_limits.secondary`. Each holds `used_percent` (0–100), `window_minutes` and `resets_at` (epoch seconds).
- The value is as fresh as your last Codex turn on this computer. Once every window in it has reset, the plan counts as unused, unless a reading from the host has seen it since.

## opencode-go

Opens a key, so [allow it](#permission-to-open-a-login) first.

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

Opens a login, so [allow it](#permission-to-open-a-login) first.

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

Read from [what T3 Code saved](#t3-code) for its `cursor` provider. Without T3 Code there is no reader, because Cursor gives plan usage only to a signed-in client: the host can [supply it](#readings-from-the-host).

## Adding a reader

Write a function `read_<name>(now) -> SubscriptionUsage` in `mrouter/usage_sources.py` that returns windows with:
- `name` (a short label shown in the usage table, such as `5h` or `weekly`)
- `used_fraction` (0–1)
- `window_seconds`
- `resets_at` (epoch seconds)

Register it in `default_readers()`, and add a test with a fixture of made-up values. A reader that opens a login or key goes in `mrouter/login_usage.py` instead, so that it needs the user's permission: add it to `READERS` there, its name to `LOGIN_SUBSCRIPTIONS` in `mrouter/routes.py`, and what it opens and where that is sent to `LOGIN_USE` in `setup_router.py`. A subscription with several quota pools returns `{pool: SubscriptionUsage}` from one reader, lists its pools in `POOLS_OF`, and says which pool each route draws from in `pool_of()` in `mrouter/routes.py`.
