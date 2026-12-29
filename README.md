# Self-Updating Model Router

**An agent skill that picks the best model and effort for every subagent, using live [Artificial Analysis](https://artificialanalysis.ai) rankings, and spreads the work across all your AI subscriptions so no single one runs out first.**

The rankings update themselves, and so does the model list. When a model overtakes the field on one kind of work, those tasks move to it, with no prompt to edit. When a new model ships, the router ranks it within a day of Artificial Analysis scoring it, and your agent adds the routes your subscriptions offer for it, checks that they answer, and starts routing to it, all without being asked.

![Rankings: self-updating](https://img.shields.io/badge/rankings-self--updating-2ea44f)
![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB)
![Dependencies: none](https://img.shields.io/badge/dependencies-none-lightgrey)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

Works with **Claude Code**, **T3 Code**, **Codex**, and any agent that loads `SKILL.md` skills.

---

## Why

Rules like "use Opus for hard work and Haiku for quick jobs" go stale within weeks. New models ship, prices change, and one subscription hits its weekly cap while another sits unused.

This router hard-codes no winner. It reads benchmark data, scores every model you can reach for the kind of task at hand, and picks:

- **the top scorer** for hard and critical work,
- **the cheapest model that's close enough** for routine work,
- and, among near-equals, **the subscription that's furthest behind its usage schedule**, so all your plans burn down at roughly the same rate.

## How it works

```mermaid
flowchart TD
    task(["Your agent is about to<br/>start a subagent"]) --> classify["Classify the task<br/>type: coding, research, legal, …<br/>difficulty: quick → critical"]
    classify --> pick{{"pick.py"}}
    scores[("Artificial Analysis scores<br/>refreshed automatically")] --> pick
    catalog[("routes.json<br/>models you can reach,<br/>verified by a ping")] --> pick
    usage[("Live usage<br/>for each subscription")] --> pick
    pick --> filter["Keep models that fit:<br/>vision, context size, premium rules"]
    filter --> band["Score each model at the effort it would run at<br/>hard: within 3 points of the best<br/>routine: within 5 · critical: the best"]
    band --> balance["Prefer the least-used subscription<br/>for this point in its window,<br/>then the cheaper model"]
    balance --> result["Pick: model, provider, effort"]
    result --> run["Delegate<br/>T3 Code: delegate_task<br/>Claude Code: Agent tool"]
    run -. "if it fails" .-> retry["Retry one effort level up,<br/>then try the next subscription"]
```

### How the rankings stay current

```mermaid
flowchart LR
    every(["Every pick"]) --> age{"Saved scores<br/>a day old?"}
    age -->|no| use["Use the saved scores"]
    age -->|yes| fetch["Fetch fresh rankings<br/>from Artificial Analysis<br/>(4 API requests)"]
    fetch --> out["scorecard.md and changelog.md:<br/>pick changes and newly<br/>released models"]
    fetch --> found{"A new model<br/>in the rankings?"}
    found -->|yes| add["Add the routes your<br/>subscriptions offer for it"]
    add --> ping["Ping the new routes,<br/>mark each ok or failed"]
```

- **Automatic:** each pick checks how old the saved scores are. Once they are 24 hours old it fetches fresh rankings first, so one pick a day takes a few seconds longer. Picks started at the same moment share that one fetch. That costs 4 requests of the free tier's 100 a day, and it retries at most every 6 hours when you're offline.
- **New models, also automatic:** when the rankings list a model from a vendor you use that your catalog lacks, the next pick says so. In T3 Code your agent then asks your providers which of them offer it, adds those routes and pings them. It does this right after starting the task in hand, without being asked. A model no provider offers yet is looked up again each week. Other hosts can't list what their providers offer, so there the scorecard names the new models.
- **Full refresh:** "refresh the router" does all of that in one go, pings every model again, and says whether the skill itself has an [update](#updating). Schedule it weekly, or say it whenever you like; neither is needed for new models to arrive.
- **Safety net:** if scores are more than 14 days old (say the refresh keeps failing), every pick carries a warning.

## What it picks

| Difficulty | Candidates | Order | Effort |
|---|---|---|---|
| `quick` | overall score of 25 or more | lowest pace, then cheapest | low or medium |
| `routine` | within 5 points of the best task score at medium effort | lowest pace, then cheapest | medium or high |
| `hard` | within 3 points of the best at high effort | lowest pace, then cheapest | medium or high |
| `critical` | every model, premium ones included | best score | xhigh |

*Pace* is explained under [Balancing your subscriptions](#balancing-your-subscriptions). Effort is explained [below](#effort).

- **Premium models** (marked `premium` in `routes.json`, such as the most expensive frontier tier) are used only for critical work, or when you name them.
- **Scarce models** (small quotas) are used only for hard and critical work.
- **`--count N`** spreads N parallel subagents across different subscriptions. Antigravity's two quota pools count as two.
- **`--council`** picks the top model from each of three vendors to review the same work.
- **Named models skip ranking.** "Use Gemini" goes to the best-scoring Gemini you can reach. A named model that's unavailable stops the task rather than switching to another model.

### Effort

Artificial Analysis scores most models at several effort levels, and a model's score can fall by 20 points or more between its highest and lowest effort. How far it falls differs from model to model. So each model is scored at the effort it would actually run at, not at its best.

- **Cheapest effort that qualifies.** A model runs at the effort with the lowest cost per task that keeps it in the difficulty's band: quick work at low or medium, routine and hard work at medium or high. The band is measured at the difficulty's own effort, by what each route actually sends: a route that sends less counts at its lower effort, one that sends more doesn't count (a model scored at only one effort counts with that score). When Artificial Analysis scored no candidate there, the range's other effort sets it. That is usually the lowest qualifying effort. Where a lower effort costs more per task, the cheaper higher one wins. Models that qualify at neither are left out.
- **Low is for quick work only.** At low effort a model often needs retries and follow-ups that cost more than it saved.
- **Critical runs at xhigh** and takes the best score there.
- **The range counts what the provider is sent.** Where a provider has no setting for a level and the route maps it to another one (high to xhigh, or medium to low), the pick uses the range's other level, or skips the route. A route that tops out below critical's xhigh still runs critical work at its best.
- **Max is never picked by itself.** It typically costs far more than xhigh for a few points at most. Ask for it by naming the model: `pick.py --type coding --difficulty critical --model opus-5.5 --effort max`.
- **Skipped efforts.** Where Artificial Analysis didn't score an effort, a model is scored there with its next lower effort's score and its next higher effort's cost. With no lower effort scored, it is left out at that effort.
- **Models scored at only one effort** use that score at every effort and run at the difficulty's own effort: low, medium, high or xhigh. That row is often their highest effort, so they can look stronger at lower efforts than they are.
- **Councils** run every member at the council's effort (high, or xhigh at critical) and rank members by their score there. Named models run at the difficulty's own effort unless you pass `--effort`.

Each task type is scored from a different part of the Artificial Analysis data:

| Task type | Free tier score | With a Pro key, also |
|---|---|---|
| `coding` | overall intelligence index | Terminal-Bench, FrontierCode |
| `research` | overall | HLE, GPQA Diamond, hallucination rate |
| `science` | healthcare + engineering indexes | GPQA Diamond, HealthBench, SciCode |
| `writing` | strategy and operations index | GDPval, IFBench |
| `analysis` | finance + strategy + economics indexes | GDPval |
| `legal` | legal index | none |
| `long-docs` | overall | AA-LCR |
| `visual` | overall (vision models only) | MMMU-Pro |
| `quick` | overall, as a floor only | none |

The Pro columns apply once you run `python3 refresh.py --tier pro` with a Pro key. Later refreshes, including the automatic ones, keep using that tier.

### Speed, on request

The router weighs how well a model scores on the kind of task first, then usage and cost. It never gives up score for speed by itself. Speed is the third thing it can weigh, and you turn it on by asking: say you need the work fast, or give a deadline minutes away, and your agent passes `--faster`.

- **What changes.** The router works out the usual pick, then takes the best-scoring model and effort that is at least 1.5 times faster than it (with estimated times, the usual pick's own model at a lower effort goes first; see below). It gives up at most 10 points on routine work, 6 on hard or critical work and 5 on quick work. Often the faster pick is the same model one or two effort levels down.
- **Efforts.** From medium up to the difficulty's top effort, so critical work may run below xhigh. Low stays for quick work only, and max is never picked.
- **The pick says what it traded** (numbers made up):

  ```text
  coding/critical → GPT-6.2 Astra via codex (gpt-6.2-astra) options {"reasoningEffort": "high"} — score 70 (overall, at high); 2.1x faster than Claude Opus 5.5 at xhigh, 3 points lower; codex pace 0.45
  ```

- **Equal scores** go to the subscription with the lower pace, then to the faster model.
- **When nothing qualifies,** the usual pick stands and a warning says why: no model is that much faster within the point limit, or the usual pick has no timing.
- **Near a usage limit.** A faster option on a subscription near its usage limit is left out while another qualifies. When none does, the best of them is picked and a warning says it is near its limit.
- **Where the times come from.** Artificial Analysis times each model on its own test tasks, and the times arrive with the scores, in the same API requests. Pro-tier data (`refresh.py --tier pro`) carries the time per task, and the router reads it. The free data leaves it out, so the router estimates it from three figures the free data has: what a task costs, the output price and the output speed. The estimate counts the whole cost of a task as output, so it runs long. Only the ratio between two estimates is used, the pick says `about 2.1x faster … (estimated)`, and an estimate is never compared with an exact time. With the free data, a model with no published task cost (mostly older ones) has no time.
- **With estimated times, the same model comes first.** The estimate runs long by a factor that differs from one model to the next. Between two efforts of one model that factor is much the same, so the ratio is far more reliable. Between two models it is not, and a pick shown as about 1.5x faster may be closer to even. So the router first takes the usual pick's own model at a lower effort, when that is fast enough and within the point limit, and moves to another model only when it is not. With exact times the best score wins, whichever model it belongs to.
- **A time counts only at the effort it was measured at.** A model timed at high and at max has no known time at xhigh, and a route that sets no effort has none for a model timed at several efforts. A model with no time can't be the faster option, and when the usual pick has none it stands. A model timed once, with no effort named, keeps that time at any effort.
- **No finish time is promised.** The times are for Artificial Analysis's tasks, not yours. They show which model is faster, not when your task will be done.
- **Not for councils or named models.** A model you name runs as named. Ask for a lower effort (`--effort`) if you want it quicker.

## Balancing your subscriptions

For each subscription the router computes a **pace**: the fraction of the quota used, divided by the fraction of the window that has passed. A pace of 1.0 is on track, 0.5 is under-used and 2.0 is burning too fast. Among models of similar quality, it picks the one on the lowest-paced subscription. A subscription at 90% or more of any window is skipped while others can take the work.

Some plans also cap a single model. Claude's usage includes a weekly cap for Fable alone, a share of the plan's allowance, so Fable can run out while the plan still has room. The router counts that cap for Fable's Claude routes only: when it nears 90%, ranked picks move to the next model and a pick that names Fable warns. Other Claude models keep using the plan.

A small pool can run dry mid-task before it reaches 90%. Set its own threshold, and how old its cached reading may be, in `routes.json` ([Your catalog](#your-catalog-routesjson)).

| Subscription | Usage readable | How |
|---|---|---|
| Claude | once you allow it, with any per-model cap (Fable's) | your Claude Code login (Keychain on macOS, `~/.claude/.credentials.json` elsewhere). With no login: [Claude Code's status line](docs/usage-sources.md#claude-codes-status-line), without per-model caps |
| Codex | yes | local Codex session logs, no login and no network |
| OpenCode Go | once you allow it | OpenCode's usage endpoint, with your API key; [where the key is read from](docs/usage-sources.md#opencode-go) |
| Antigravity | once you allow it, as two pools | T3 Code's Antigravity sign-in. Gemini models and Claude/GPT models have separate quotas, so they are balanced separately as `antigravity-gemini` and `antigravity-claude-gpt` |
| Cursor | in T3 Code | the limits T3 Code saves for its own window, no login opened. Elsewhere it is counted as neutral (pace 1.0) |
| A second account | when T3 Code can show its limits | its own pool; see [T3 Code](docs/usage-sources.md#t3-code). Otherwise counted as neutral (pace 1.0) |

### Your logins stay closed until you allow them

Reading Claude, OpenCode Go or Antigravity usage opens a login saved on your computer, so each one is off until you allow it. Setup asks you. **Balancing a plan depends on this:** while its usage is unknown, the router can't tell that it is under-used, or move work away when it runs low. To see what each login is and where it is sent, or to change your mind:

```bash
python3 ~/.agents/skills/model-router/setup_router.py usage
python3 ~/.agents/skills/model-router/setup_router.py usage --allow claude     # or --deny claude
```

A program that already knows how much of a plan is left can supply it instead, in a small JSON file, and the login can stay off: [file format](docs/usage-sources.md#readings-from-the-host).

### When usage is unknown

The router may not know how much of a plan is left: you haven't allowed its login, a read failed, or the last reading is too old. It then counts the plan as evenly paced and the pick says so. A plan last seen near its limit still counts as near it until that limit resets.

If you would rather send no work to a plan it can't check, for example because yours bills for use past its limit, run:

```bash
python3 ~/.agents/skills/model-router/setup_router.py usage --unknown skip
```

Picks then use only plans with a figure from the provider itself, not an estimate, for a limit that hasn't reset since. Codex's figure is from its last session on this computer, so it can be days old if you haven't used Codex there; the pick shows its age. When none of those can take the task, `pick.py` refuses (exit 7) and your agent tells you, rather than trying another model.

More on each source, and how to add a reader: [docs/usage-sources.md](docs/usage-sources.md).

## Supported hosts

| Host | Routes across | Runs the pick with |
|---|---|---|
| **T3 Code** | every provider T3 connects: Claude, Codex, Cursor, OpenCode, Antigravity | `delegate_task` (`--env t3`, the default) |
| **Claude Code** | Claude models | the Agent tool (`--env claude-code`) |
| **Codex, Cursor, OpenCode, Antigravity** | that host's own models | the host's subagent tool (`--env codex`, …) |
| **Anything else** | any catalog | run `pick.py` and use its answer |

T3 Code gets the most out of it, because one session can delegate to every subscription you have.

## Install

```bash
git clone https://github.com/subhi229/self-updating-model-router.git ~/.agents/skills/model-router
```

Link it wherever your agent looks for skills:

```bash
# Claude Code (and T3 Code's Claude sessions)
mkdir -p ~/.claude/skills && ln -s ~/.agents/skills/model-router ~/.claude/skills/model-router

# Codex, if your version reads ~/.codex/skills rather than ~/.agents/skills
mkdir -p ~/.codex/skills && ln -s ~/.agents/skills/model-router ~/.codex/skills/model-router
```

Optional, so your agent routes every subagent without being asked: add this line to your global instructions (`~/.claude/CLAUDE.md` for Claude Code, `~/.codex/AGENTS.md` for Codex):

```text
Before choosing a model or effort for any subagent or delegate, use the model-router skill.
```

Requirements: Python 3.9 or newer, with no packages to install.

## Setup

Allow about five minutes. You need a free Artificial Analysis API key, and you verify which models you can actually reach.

### 1. Get a free Artificial Analysis API key

Sign in at **[artificialanalysis.ai/api-key-management-redirect](https://artificialanalysis.ai/api-key-management-redirect)** and create a key. The free tier allows 100 requests a day; the router uses about 4 of them.

### 2. Store the key (pick one)

Don't paste it into a chat with your agent.

```bash
# macOS Keychain (prompts for the key, so it stays out of your shell history)
security add-generic-password -U -a "$USER" -s artificialanalysis-api-key -w

# Any OS: a private file (paste the key, press Enter, then Ctrl-D)
mkdir -p ~/.config/model-router && (umask 077; cat > ~/.config/model-router/aa-api-key)

# Or an environment variable in your shell profile
export AA_API_KEY="your-key"
```

The router looks in `AA_API_KEY` first, then the file, then the Keychain. If you set `$XDG_CONFIG_HOME`, the file lives at `$XDG_CONFIG_HOME/model-router/aa-api-key` instead.

### 3. Let your agent finish setup

In Claude Code, T3 Code or Codex, say:

> **Set up the model router.**

Or paste this setup prompt:

```text
Set up the model-router skill: run `python3 ~/.agents/skills/model-router/setup_router.py check`,
then follow the skill's Setup section until check prints "ready". Only include providers this
session can reach, ping every route before marking it ok, ask me which saved logins it may open,
and never ask me to paste an API key into the chat. Finish by showing the usage table and one
sample pick.
```

The agent will:

1. create your own `routes.json` from the example catalog, keeping only the providers you have;
2. ping every model with a one-line connectivity check, and mark each one `ok` or `failed`;
3. fetch the rankings (4 API requests) and build `scorecard.md`;
4. show which saved logins the router could open to read your usage, and ask which to allow;
5. offer a weekly "refresh the router" job. Picks refresh old scores and add new models on their own; the weekly job also pings every model again and says when the skill itself has an update (see [Updating](#updating)).

If you allow Claude, macOS may ask on the first read whether `python3` can use the **Claude Code-credentials** Keychain item. Choose *Always Allow*, or *Deny* to leave Claude's usage unknown.

<details>
<summary>Setting up by hand, without an agent</summary>

```bash
cd ~/.agents/skills/model-router
python3 setup_router.py init --providers claudeAgent codex     # the providers you have
python3 setup_router.py list                                   # every route and its model id
python3 setup_router.py mark claudeAgent claude-opus-5-5 ok    # repeat for each model you can use
python3 refresh.py                                             # fetch the rankings
python3 setup_router.py usage --allow claude                   # or --deny: may it open this login to read usage?
python3 setup_router.py check                                  # prints "ready" when done
```

</details>

## Usage

**Automatically.** With the global-instructions line in place, your agent classifies each subagent's task, runs the router and announces the pick before delegating:

```text
Routing: coding/hard → GPT-6.2 Astra via codex (gpt-6.2-astra) options {"reasoningEffort": "medium"} — score 69 (overall, at medium); within 3 of top 71; codex pace 0.45
```

**By asking.**

| Say | What happens |
|---|---|
| `$model-router` | usage table, scorecard date and the current picks for every task type |
| `$model-router review this supplier contract` | shows the pick, alternates and usage, then asks whether to run it |
| `$model-router review this contract and do it` | picks and delegates straight away |
| "…and I need it in ten minutes" | your agent asks for a [faster pick](#speed-on-request) and tells you what it gave up |
| "refresh the router" | fresh scores, adds new models, pings every model, reports changes and any update to the skill |
| "update the model router" | shows what the new version changes, then installs it if you agree |
| "set up the model router" | the setup above |

**From the command line.** Example output (scores and usage made up):

```console
$ python3 pick.py --type legal --difficulty hard --env t3
legal/hard → Gemini 4 Neon via antigravity (gemini-4-neon) options {"thought_level": "high"} — score 71 (capabilities, at high); top score; antigravity-gemini pace 0.60
alternates: Claude Opus 5.5 via claudeAgent; GPT-6.2 Astra via codex

$ python3 pick.py --type analysis --difficulty hard --council
analysis/hard → Claude Opus 5.5 via claudeAgent (claude-opus-5-5) options {"fastMode": false, "effort": "high"} — score 68 (capabilities, at high); top anthropic score; claude pace 0.80
analysis/hard → GPT-6.2 Astra via codex (gpt-6.2-astra) options {"reasoningEffort": "high"} — score 70 (capabilities, at high); top openai score; codex pace 0.45
analysis/hard → Gemini 4 Neon via antigravity (gemini-4-neon) options {"thought_level": "high"} — score 71 (capabilities, at high); top google score; antigravity-gemini pace 0.60

$ python3 usage.py
claude                 ok       pace 0.80  5h 10% (resets 2026-12-09)  weekly 40% (resets 2026-12-12)
codex                  ok       pace 0.45  weekly 15% (resets 2026-12-14)
cursor                 ok       pace 0.50  weekly 30% (resets 2026-12-11)
opencode-go            unknown  off: needs your saved login, see setup_router.py usage
antigravity-gemini     ok       pace 0.60  5h 20% (resets 2026-12-09)  weekly 25% (resets 2026-12-14)
antigravity-claude-gpt ok       pace 0.10  5h 0% (resets 2026-12-10)  weekly 5% (resets 2026-12-12)
```

## Command reference

### `pick.py`

| Flag | Meaning |
|---|---|
| `--type` | `coding`, `research`, `science`, `writing`, `analysis`, `legal`, `long-docs`, `visual`, `quick` |
| `--difficulty` | `quick`, `routine`, `hard`, `critical` |
| `--env` | `t3` (default), `claude-code`, `codex`, `cursor`, `opencode`, `antigravity` |
| `--count N` | N parallel subagents, spread across subscriptions |
| `--council` | the top model from each of three vendors |
| `--model NAME` | a named model: key, family (`Gemini`), model id, or `provider:model` |
| `--effort LEVEL` | with `--model`: run at `low`, `medium`, `high`, `xhigh` or `max` instead of the difficulty's effort |
| `--vision` | must see images |
| `--min-context TOKENS` | needs a large context window |
| `--faster` | the user asked for speed: the best-scoring model and effort at least 1.5 times faster than the usual pick, its own model at a lower effort first when the times are estimates ([Speed, on request](#speed-on-request)). Not with `--council` or `--model` |
| `--exclude-subscription S` | skip `claude`, `codex`, `cursor`, `opencode-go`, `antigravity` (both pools), `antigravity-gemini`, `antigravity-claude-gpt`, or a pool a route names in `routes.json` |
| `--json` | machine-readable output |
| `--no-auto-refresh` | never fetch scores during this pick (or set `MODEL_ROUTER_NO_AUTO_REFRESH=1`) |

Exit codes:

| Code | Meaning |
|---|---|
| 0 | success |
| 3 | named model unavailable or ambiguous |
| 4 | no ranking data |
| 5 | no eligible model |
| 6 | not set up |
| 7 | refused: `routes.json` [skips unknown usage](#when-usage-is-unknown) and nothing else can take the task. No other model should stand in |

In `--json`, `faster` says whether `--faster` was passed, and a faster pick carries `speedup` (how many times faster than the usual pick) and `speed_estimated`.

With `--env t3`, a pick ends with `new models: NAME, …` when the rankings list models your catalog lacks that nobody has looked up in the last 7 days (`new_models` in `--json`). Your agent adds them; see [How the rankings stay current](#how-the-rankings-stay-current).

### Other scripts

| Script | Does |
|---|---|
| `refresh.py` | Fetches rankings and writes `data/`, `scorecard.md` and `changelog.md`. The changelog gets an entry on days when a pick changes, and `data/` keeps each day's copy of the rankings and picks for 30 days. `--input FILE` re-scores saved data without an API request; `--tier pro` uses a Pro key's benchmarks. |
| `usage.py` | Prints the pace of each subscription, and of any per-model cap on its own line (`claude (fable)`), or why its usage is unknown. `--refresh` skips the 15-minute cache. Exit 6 before setup; it reads nothing then. |
| `claude_statusline.py` | A status line for Claude Code that also gives the router Claude's usage, with no login; see [its setup](docs/usage-sources.md#claude-codes-status-line). |
| `setup_router.py` | `check`, `init`, `list` and `mark`; see Setup. `usage` shows and changes which saved logins the router may open, and what picks do when usage is unknown. `new` lists released models your `routes.json` lacks. `map [FILE…]` adds the routes T3 Code offers for them, read from saved `orchestrator_capabilities` results, and records a new Artificial Analysis name for a model already in the catalog (with no files it does only that). It never changes existing routes and backs up `routes.json` to `data/` first. Each run notes the new models it found no route for in `data/new-models.json`, so picks leave them alone for a week. |
| `update.py` | Reports new commits on the git remote you cloned from, and applies them, fast-forward only, up to the one you name with `--apply COMMIT`; see [Updating](#updating). `--check` only reports, even with automatic updates on. Exit 0 up to date or updated, 7 update available but not applied (or stopped partway; the message says which), 8 can't check. |

Every script that reads `routes.json` stops with exit 1 and one line naming the model and route at fault when it is invalid.

## Your catalog: `routes.json`

`routes.example.json` lists about 50 models across five providers, superseded ones included, since an older model can still be the cheapest that's good enough. Setup copies it to `routes.json`, which stays on your machine. Each model looks like this:

```json
{
  "key": "opus-5.5",
  "name": "Claude Opus 5.5",
  "vendor": "anthropic",
  "aa_names": ["claude opus 5.5"],
  "vision": true,
  "context_tokens": 1000000,
  "premium": false,
  "scarce": false,
  "routes": [{
    "provider": "claudeAgent",
    "model": "claude-opus-5-5",
    "effort_option": "effort",
    "effort_values": {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"},
    "max_level": "max",
    "fixed_options": {"fastMode": false},
    "status": "ok",
    "checked": "2026-12-09",
    "note": ""
  }]
}
```

- **`aa_names`** ties the entry to Artificial Analysis's model name, lowercased and without the effort suffix.
- **`effort_values`** maps the router's effort levels to the values the provider accepts. A provider without xhigh maps it to its high value. A route that tops out below max maps max to its top value and sets `max_level` to that level.
- **`routes`** lists every way to reach the model, such as Claude through Claude Code or through Antigravity. The router chooses between them by usage.
- **`status`** is set by pinging. Only `ok` routes are used.
- **Never-route settings can't be switched on here.** A route for a model the router never uses (Cursor Auto, an orchestrator, a pay-as-you-go or free model), with `fastMode` or `ultracode` set to `true`, or sending `ultra` or `ultrathink`, counts as `blocked` whatever its `status` says. `setup_router.py list` leaves it out and `mark` refuses it. The next change to the catalog saves it as `blocked`, with the reason in its `note`. A second account follows its provider's rules.
- **A mistake in the file is named, not guessed at.** A missing or misspelt field, a value of the wrong kind or a key used by two models stops every script with one line saying which model and route is wrong, and `setup_router.py check` lists it. Changes are written to a temporary file first, so a failed write leaves your catalog as it was.
- **`pool`** (optional) gives a route its own usage pool. Use it for a second account on a provider, reached through its own T3 provider instance: set `provider` to the instance id and `pool` to a name such as `codex-personal`. The router balances that pool separately from the provider's own. Its usage is known when [T3 Code can show its limits](docs/usage-sources.md#t3-code), else it counts as neutral; `--exclude-subscription` takes its name.
- **`pools`** (optional, at the top level) sets per-pool limits. `near_limit` is the share of a window that counts as near the limit (default 0.9). `max_age_s` is how old a cached usage reading may be before a pick reads that pool again (default 900, the most: no reading is kept longer than 15 minutes). For a pool that one job can drain:

  ```json
  "pools": {"antigravity-claude-gpt": {"near_limit": 0.6, "max_age_s": 60}}
  ```

  `setup_router.py check` notes a name here that matches no pool. For [readings from the host](docs/usage-sources.md#readings-from-the-host), `max_age_s` is how old one may be, and it may be longer than 900.
- **`usage`** (optional, at the top level) holds what `setup_router.py usage` sets. `logins` lists the subscriptions whose saved login the router may open to read usage: `claude`, `opencode-go`, `antigravity`, or none, the default. `unknown` says what picks do with a subscription whose usage isn't known: `neutral`, the default, or `skip`.

  ```json
  "usage": {"logins": ["claude"], "unknown": "neutral"}
  ```
- **New models are added for you** in T3 Code. When a new model ships, the next score refresh ranks it and the next pick names it on a `new models:` line. Your agent then asks T3 Code which of your providers offer it, adds an entry with a route for each, and pings them, which marks each route ok or failed. The entry takes vision and context from the model's family, or from the vendor's newest model when the family is new, and is premium only if its family is. When every route of a model is relabelled as a newer version of it (a dated DeepSeek release, say), the entry switches to that version. A model no provider offers yet stays in `scorecard.md`, marked "not in routes.json", and is looked up again each week until one does. Mapping never removes or changes routes: to keep a model out, mark its routes `blocked` instead of deleting its entry. On other hosts, or to add a model yourself, copy an entry and change its fields.

## Privacy and network calls

| Destination | When | What is sent |
|---|---|---|
| `artificialanalysis.ai` | refresh: 4 requests, about daily | your AA API key |
| `api.anthropic.com` | usage check, cached 15 min, only once you allow Claude's login | your Claude Code login token, read locally |
| `opencode.ai` | usage check, only once you allow OpenCode Go's key and one is found | that key, from OpenCode's `auth.json`, `OPENCODE_API_KEY`, T3 Code's settings or the Keychain |
| `daily-cloudcode-pa.googleapis.com` (consumer sign-ins) or `cloudcode-pa.googleapis.com` | usage check, only once you allow Antigravity's sign-in and T3 Code has one | the access token and project id from T3 Code's Antigravity sign-in files |
| `oauth2.googleapis.com` | only when that access token has expired | the sign-in's refresh token, to get a new access token (nothing is written back) |
| `github.com`, or wherever you cloned from | `update.py`, which a full refresh runs | a `git fetch` of this repository; nothing about your setup |

- Nothing else is contacted, and there is no telemetry.
- A login is opened only for a subscription you [allowed](#your-logins-stay-closed-until-you-allow-them) that also has working routes in your `routes.json`. It is used for that usage check alone, and never printed or saved.
- That limits the router, not your agents. An agent that can run commands as you can read any file you can, with or without this skill.
- Codex usage is read from local files.
- Keys are never written into this folder.
- `routes.json`, `data/`, `scorecard.md` and `changelog.md` are git-ignored, so your catalog and usage stay local.

## Updating

Rankings and models are data, and arrive by themselves. A new version of the skill is code that will run on your computer, so it is installed only when you say so.

Say **"update the model router"**. Your agent shows you what the new version changes and installs it if you agree. Or do it yourself:

```bash
python3 ~/.agents/skills/model-router/update.py
```

This lists the new commits and prints two commands. `Review:` shows every changed line. `Apply:` installs exactly the version you reviewed, even if a newer one has come out since. A full refresh tells you when an update is waiting, but doesn't apply it.

If you have edited or committed files in the folder, nothing is applied: the message says why, and how to merge by hand.

**Automatic updates.** To have `update.py` install new versions as soon as it finds them, which makes the weekly refresh keep the skill up to date, create this file. New code then runs on your computer before you have read it. Delete the file to go back.

```bash
mkdir -p "${XDG_CONFIG_HOME:-$HOME/.config}/model-router" && touch "${XDG_CONFIG_HOME:-$HOME/.config}/model-router/auto-update"
```

**Installed before 2026-12-28?** Earlier versions read your usage with saved logins and updated themselves without asking. After the update to this version both are off until you allow them. To get back the balancing you had, allow the logins: `python3 ~/.agents/skills/model-router/setup_router.py usage --allow claude opencode-go antigravity`. For automatic updates, create the file above. A copy from before 2026-12-17 has no `update.py`, so update it once with git:

```bash
git -C ~/.agents/skills/model-router pull --ff-only
```

If git says it can't fast-forward, your copy has commits of its own: merge or rebase them yourself.

Updates never touch your `routes.json` or data, which git ignores. In T3 Code your agent adds new models to `routes.json` itself. Elsewhere, copy new entries from `routes.example.json`, or rerun `setup_router.py init --force`, which keeps your usage and pool settings, and ping again.

A `routes.json` from before the xhigh effort level still works, but most of its routes run critical work at their `high` value (routes whose max value is `xhigh` send `xhigh`), and `setup_router.py check` notes how many. Say "refresh the router" to have your agent add the values, or copy each route's `effort_values` from `routes.example.json`. Where a route's max value was `xhigh`, also set its `max_level` to `xhigh`.

## Development

```bash
cd ~/.agents/skills/model-router
python3 -m unittest discover -s tests -t .
```

Standard library only. The tests use made-up fixtures and never touch the network.

## Data and attribution

Rankings data comes from **[Artificial Analysis](https://artificialanalysis.ai)**. Their free API requires attribution and allows internal use only. For that reason this repository contains no Artificial Analysis data: each install fetches its own with its own free key. Please don't publish your `scorecard.md` or `data/` folder.

This project is not affiliated with Artificial Analysis, Anthropic, OpenAI, Google or T3. Model names belong to their owners.

## License

[MIT](LICENSE)
