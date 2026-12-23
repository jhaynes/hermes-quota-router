# quota-router

Host-level quota awareness for `anthropic` and `openai-codex`.

- **Observed blocks:** `api_request_error` records a hard quota error, and the next successful request from that provider clears it (`post_api_request`).
- **Usage tiers:** `/usage` snapshots are sorted into ok, tight or exhausted, with hysteresis. Thresholds are 85/75 for tight and 97/90 for exhausted, with a 15-minute dwell. A window that resets within 30 minutes can't escalate a tier.
- **Window scope:** account-wide windows use Hermes's explicit `scope: "account"`, or a null/empty scope in older cached data. Only those windows feed account tiers, block expiry, history/forecasts, throttle policy and banked-reset eligibility. `scope: "model"`, model-name scopes and unknown scopes are display/alert only; the wire scope is preserved in state and JSON status.
- **Mode:** normal, shift (one provider constrained) or internal (both constrained).
- **Alerts:** at 75% and 90%, once per window per reset cycle.
- **Alert queue:** only `hermes quota-router refresh` (the cron path) **drains** and delivers pending alert/transition lines. A manual refresh (`/quota refresh`, `hermes quota-router status --refresh`) folds fresh usage in and enqueues any new lines, but leaves the queue for the next cron run to deliver — it no longer swallows them. Delivery is **at-most-once**: drained lines are removed from state immediately, so if the cron script's delivery step then fails, those lines are lost, not retried.
- **Surfaces:** `hermes quota-router status [--refresh] | refresh | path | export [--since <unix-ts>] | throttle <apply|status|hold|disable>`, `/quota [refresh]`.
- **Cache efficiency:** 24h/7d prompt-cache hit rates per provider and source, the top-burner sessions, and low-hit alerts, all from this host's `state.db` (see below).

State lives at `<root HERMES_HOME>/cache/quota-router/state.json` and is shared by every profile on the host.

- **Usage history:** every refresh appends `[fetched_at, used_pct, resets_at]` per account-wide window to `history[provider][label]`. Earlier reset cycles are kept (a `resets_at` move of more than 10 minutes, or null ↔ value, starts a new cycle); points are pruned by age (7 days) and count (2,500 per window). Malformed history is dropped, never fatal.
- **Fetch-outcome ring:** every core fetch appends `[t, provider, outcome]` (`ok`, `fetch_error`, `unavailable`, `no_data`) to `fetch_log`, capped at 24 h / 1,000 entries.
- Both keys are additive under `version: 1`; older plugin versions ignore them.

## Fetch failures

Every `refresh()` records each provider's fetch outcome per slot (`core`: the standard `/usage` fetch; `scoped`: the Anthropic model-scoped `limits[]` fetch). A failure preserves the incident's first-failure timestamp even if the error `kind` changes mid-incident. For the `core` slot only, a failing incident that has lasted the 15-minute cron's 30–60 minute window (`stale_after_s`) queues one `quota-router: <provider> usage unavailable for <mins>m+ (<kind>: <message>)` alert, and a following success queues one `quota-router: <provider> usage fetch recovered` line. The `scoped` slot is display-only and never alerts. Kinds: `fetch_error` (an exception reached the plugin), `unavailable` (core returned an `unavailable_reason`), `no_data` (core returned nothing; core swallows its own fetch exceptions and returns `None`, so most real network/auth failures land here). For Anthropic, a `no_data` result is retried once through Hermes's own Anthropic fetcher, which raises: a transient miss recovers in the same refresh instead of ageing the snapshot toward `stale_after_s`, and a real failure is recorded as `fetch_error` with a credential-free description (`HTTP 429 (retry-after 30s)`, `HTTP 503`, or the exception type such as `ReadTimeout`). On a Hermes whose `fetch_account_usage` takes `on_error`, the native failure is known up front: a native 429, a 401 (after Hermes's own refresh attempt, where one applies) or a 403 is recorded without a second request, and a `None` with no error (no credential) is not retried. A process that cannot read the credential at all (a multiplexed Hermes gateway running a plugin hook outside any profile's secret scope, which Hermes reports as `UnscopedSecretError`) skips the Anthropic refresh without recording anything, so it cannot trip the fetch backoff; the scheduled `hermes quota-router refresh` (a separate CLI process, never multiplexed) reads the credential and fetches. Without that cron, a multiplexed gateway never refreshes Anthropic usage, and `status` shows it as missing or stale; nothing new is recorded, so any error line from an earlier failed fetch remains. An Anthropic result stays `no_data` only when no credential resolves or the helper is absent on an older Hermes. `hermes quota-router status` shows the current error, if any, under each provider. This never changes tier logic: a stale snapshot still fails open to `ok` regardless of fetch health.

## Anthropic model-scoped weekly limits

Anthropic's `/api/oauth/usage` response includes a `limits[]` list with per-model weekly caps (`kind: "weekly_scoped"`, e.g. a "Fable" window). Core (`agent/account_usage.py`) does not surface these, so the plugin makes its own GET using the same OAuth token and headers core uses, throttled to at most once per 300 seconds per host. This fetch is a **permanent** part of the plugin (there is no plan to upstream it into core).

- **Display and alert only.** A model-scoped window shows up under a `model limits:` sub-heading in `status` and triggers the normal 75/90% alerts, but it can **never** change a provider's tier, `mode`, or an observed block's expiry. This also applies to core's `scope: "model"` Opus/Sonnet windows. Only account-wide windows count toward the account tier.
- **Fail-open with carry-forward.** If the scoped fetch fails or is throttled, the last good scoped windows are kept in state and shown in `status`/`--json` with a `stale` marker, until they are older than `stale_after_s`, at which point they drop from the snapshot.
- A scoped failure never blocks or delays the core `anthropic` fetch, and is recorded independently under the `scoped` fetch slot (never alerts).

## Cache efficiency

`refresh()` (the 15-minute cron and any manual refresh, never a request hook) also reads this host's `<root HERMES_HOME>/state.db` and summarises how well prompt caching is working. The query is **read-only**: the DB is opened with a `file:…?mode=ro` URI and a 0.5 s busy timeout, and a missing file is never created.

- **Metric:** `hit = cache_read / (input + cache_read + cache_write)`, over trailing **24h** and **7d** windows. `input` is uncached input.
- **Breakdowns:** per provider (`anthropic`, `openai-codex`, and `other` for every other `billing_provider`), then per `source` (desktop, kanban, cron, tui, …) within each provider. It also lists the **top 5 burners**: sessions ranked by uncached input plus cache writes over 24h, with id, title, source, model, hit % and tokens.
- **Attribution caveat:** session token totals in `state.db` are cumulative, and windows filter on `last_activity_at` (falling back to `started_at`). A long session's **whole** total is attributed to the window it was last active in. A week-old session that was active an hour ago counts in full towards 24h.
- **Host-local:** each host reports only its own root `state.db`. The payload's `host` says which host. Profile-local `state.db` files (`profiles/<name>/state.db`) are not read.
- **State:** only the latest aggregates and top-5 list are kept (`state.json` → `cache`), with no per-run history.
- **Failures:** a missing, locked or unreadable DB records a `cache` fetch outcome (`missing` / `locked` / `db_error`) with the incident's first-failure time. The last good aggregates stay on display, and the failure is shown under the `cache:` block. It is display-only and never alerts, and it never changes tier, mode or blocks.

**Alerts** go through the normal queue, so like every other alert they are delivered only on the cron path. Each condition fires at most once per 24h:

| key | default | fires when |
|---|---|---|
| `cache_alert_below` | `80` | a provider's 24h hit % is below this … |
| `cache_alert_min_tokens` | `20000000` | … **and** its 24h input (cached + uncached + writes) is at least this, so low-volume noise stays quiet |
| `cache_write_alert_tokens` | `10000000` | a single session wrote at least this many tokens to cache in 24h … |
| `cache_write_alert_below` | `50` | … at a hit % below this |

Set them under `plugins.entries.quota-router` in `config.yaml`, like the other thresholds:

```yaml
plugins:
  entries:
    quota-router:
      cache_alert_below: 85
      cache_alert_min_tokens: 50000000
```

**Surfaces:** `hermes quota-router status` and `/quota` add a `cache:` block showing 24h/7d hit % per provider and source, plus the top burners. `status --json` adds a `cache` object (see below). The desktop widget shows 24h hit % per provider in the chip's hover card, and 24h/7d hit % plus the top-burner list in the Quota pane.

## `status --json`

`hermes quota-router status --json [--refresh]` prints exactly one `QRJSON <payload>` line to stdout (nothing else on stdout; logging goes to stderr) for the desktop widget or any other machine reader. `--refresh --json` fetches fresh data but does **not** drain the pending-alert queue — only `hermes quota-router refresh` (the cron path) does that.

The payload (`v: 1`) has `host`, `now`, `mode`/`mode_since`, and per-provider `tier`, `fetched_at`, `stale`, `plan`, `windows` (each with `affects_tier: bool` — `true` for account-wide windows and `false` for model-scoped windows — and `forecast`), `block`, `fetch.core`/`fetch.scoped` outcomes, and `details`; plus top-level `recent_errors` (last 5) and `pending_count`.

## export

`hermes quota-router export [--since <unix-ts>] [--json]` prints exactly one `QRJSON <payload>` line to stdout for downstream consumers (e.g. a cross-provider usage telemetry push). It is **read-only**: it reads the shared state file lock-free and never fetches live usage, drains the alert queue or writes state. `--json` is accepted for symmetry; the output is the same line either way.

The payload (`v: 1`) carries `host` and a `samples` list, one sample per retained, well-formed history point: `{"ts": fetched_at, "provider": <provider key>, "window": <history label>, "used_pct": used, "resets_at": <number|null>}`. `--since` keeps only points with `ts > since` (strict); omitted means every retained point.

Only **account-wide** windows are exported: a history label is kept only if the provider's *current* snapshot has a window with that label whose scope is account (`scope: "account"`, or null/empty in older data). Model-scoped windows (`Opus week`, `Sonnet week`, model-name scopes like `Fable`) and labels no longer present in the snapshot are excluded — fail closed, so a provider with history but no snapshot exports nothing. There is no snapshot-age staleness filter: history already contains only the non-stale points accepted at write time, and points from a snapshot older than `stale_after_s` are still exported so a downstream watermark cannot skip points withheld during a fetch outage.

## TUI widget

`tui/quota.mjs` is the ambient `/quota [provider]` widget. Install it at
`$HERMES_HOME/tui-widgets/quota.mjs` (default `~/.hermes/tui-widgets/quota.mjs`).
The TUI hot-loads it and docks it above the status bar. It reads the existing shared
quota-router cache immediately and every 60 seconds, without network calls, displaying
account-wide usage bars, percentages, reset countdowns and snapshot age. Model-only
caps remain available in the detailed plugin status but do not enter the ambient account bars.
Run `node --test tui/tests/quota.test.mjs` for the widget's on-disk regression fixtures.

## Forecast

For each window in `forecast_windows` (default: Anthropic `Current session` as `session`, `Current week` and `Opus week` as `weekly`; since 0.4.0 also OpenAI Codex `Session`, its 5 h primary window, as `session` and `Weekly` as `weekly`), `status` and `status --json` show a forecast computed from the current reset cycle's history:

- `rate_pct_h` (`r_long`): `session` uses the least-squares slope over the whole current cycle; `weekly` uses the cycle average (used ÷ elapsed cycle time), so quiet nights count.
- `r_short`: least-squares slope over the last 30 minutes (`session`) or 6 hours (`weekly`).
- `projected_at_reset = used + max(r_long, 0) × hours_to_reset`, clamped to [used, 200]; `projected_short` uses `r_short` over `min(hours_to_reset, forecast_short_horizon_s / 3600)` (24 h by default), with the same clamp. The cap avoids projecting a short trend across the entire multi-day tail. A horizon of zero makes the short projection equal current usage; a horizon longer than the remaining tail restores the full-tail projection. `accel = r_short − r_long`. `confidence` is the number of points.
- `status: "unknown"` (with a `reason`) when there is no reset time, fewer than 4 points, a span under 40 minutes, or `used` under 20%.

Scoped (model) windows get `forecast: null`. The forecast doesn't change tiers or mode.

Since 0.3.0 it also carries `cache`: `collected_at`, `stale` (older than `stale_after_s`, or never collected), `alert_below`, `providers.<anthropic|openai-codex|other>.<24h|7d>` (`sessions`, `input`, `cache_read`, `cache_write`, `output`, `hit` — `null` with no input — and `sources.<source>` with the same fields minus `sources`), `top` (up to 5 × `id`, `title`, `source`, `model`, `provider`, `input`, `cache_read`, `cache_write`, `output`, `burn`, `hit`), and `fetch` (`last_ok_at`, `error`). The field is additive, so `v` stays `1`.

## Throttle policy

A separate, host-local decision over an ordered **ladder** of levels. Every provider that gates a level (a **gate provider**, `anthropic` or `openai-codex`) has its own `ok`/`constrained` state, decided from its own `forecast_windows` by the rules below, with its own dwell timer and reasons. The **selected level is normally the first whose gate providers are all `ok`**; `prefer_short_windows` optionally ranks eligible levels by replenishing session capacity (below). The last level has no gate, so there is always a floor. The throttle doesn't change tiers or mode. Config lives under `plugins.entries.quota-router.throttle`. The thresholds default as below and apply to every gate provider. The level specs (`provider`, `model`, `fallback: [{provider, model}]`, optional `max_in_progress`) have **no code defaults**.

Per gate provider, over that provider's forecast windows:

- **Enter `constrained`** on any window: (a) **both** `projected_at_reset` and `projected_short` are `≥ enter_projected` (95); (b) `used ≥ enter_used` (85); (c) `r_long > 0`, `r_short ≥ 1.5 × r_long` and `projected_at_reset ≥ early_projected` (85). A window resetting within `ignore_reset_within_s` (30 min) can't escalate.
- Rule (a) requires recent-rate confirmation of the long trend: after an early-week burst subsides, the cycle-average forecast can remain high while the short projection permits recovery. Using the long projection alone would repeatedly re-enter immediately after leaving. Forecast values remain unchanged; this correction applies to both ladder and legacy configurations.
- `projected_short` is horizon-capped (`forecast_short_horizon_s`, 24 h by default): extrapolating a short lookback (30 min / 6 h) across a multi-day tail can prevent recovery even at low current usage. The cap is a policy horizon, not a prediction that every burst ends within 24 h. Rule (b) on raw `used`, rule (c) on acceleration, and the cycle-average `projected_at_reset` are unaffected. Default session windows (5 h) have tails shorter than the default cap and are unchanged; custom horizons can also change their short projections.
- **Leave** (back to `ok`) when every window has `projected_short ≤ leave_projected` (80; an unknown forecast counts as satisfied) and `used < leave_used` (75), no window is still accelerating at `leave_accel_ratio` (1.25; rule-hold `hold_accel`), after `min_dwell_s` (30 min) in `constrained`.
- **Rule (c) hysteresis:** rule (c) enters on acceleration, which the projection and `used` checks above never see, so it used to leave on the same data that entered it and re-enter at the next refresh (on 2026-10-09: six level changes in 2.5 h, each a full uncached context on the new model). Leaving now also requires every window to fail rule (c)'s condition at `leave_accel_ratio` instead of `accel_ratio`: `r_short < leave_accel_ratio × r_long`, or `projected_at_reset < early_projected` (with the short-projection clause under a banked allowance, as on entry). Windows resetting within `ignore_reset_within_s` are skipped, as on entry. A `leave_accel_ratio` above `accel_ratio` is treated as `accel_ratio`. This applies to both ladder and legacy `levels:` configurations; forecast values are unchanged. Replaying the retained week, it changes only that episode (9 → 3 level changes, +0.6 h constrained).
- **Banked weekly headroom (auto-reset opt-in only):** for Codex `Weekly`, a fresh account snapshot reporting a banked reset, enabled `auto_reset` with a reachable threshold, and a free trailing-week redemption slot admits **one** additional weekly allowance (100 percentage points) to the projection thresholds above. Rules (a) and `hold_projected` compare against their thresholds plus 100; rule (c) additionally requires the short projection to reach its budgeted early threshold. This prevents a high early-week cycle average/acceleration from vetoing usable headroom when recent projected burn fits within a refill. The forecast values, raw `used` guards, session-window rules, dwell, stale/block precedence and actual redemption gate are unchanged. Planning never reserves or spends a credit. Settled successes and in-flight claims consume the cap; an unavailable/stale/invalid snapshot admits no credit. At most one refill is counted even if more are banked or the cap is larger, because forecasts are display-clamped at 200%. Decision-window JSON/log records include `projection_allowance: 100` only when admitted. Without eligible auto-reset, decisions and record shapes remain unchanged. Another provider's approaching reset does not waive Codex's guards: it affects routing only when that provider is actually selectable in the configured ladder.
- **Stale data** (snapshot older than `stale_after_s`): hold the state. Older than `stale_hold_s` (60 min): `constrained` if any last-known window was at or above `leave_used` (one `stale usage data` alert per incident), otherwise `ok`.
- An observed hard block on that provider makes it `constrained` until the block ends.

**Precedence:** `hold` > `disable` > observed block > policy (including the stale rules). A hold or disable forces a level. Its gate providers become `ok`, and each earlier level is made unselectable by marking its other gate providers `constrained`. The gate providers of the forced level and of every level before it are frozen until the hold or disable ends; the other gate providers keep following the policy. When it ends, each frozen provider resumes from the forced state, with the dwell counted from when it was forced. A hold or disable naming a level the ladder doesn't have is ignored, with one alert.

**Validation** (B1, generalised): a provider that gates **any** level may appear in a level's chain (primary or fallback) **only if it also gates that level**. Otherwise a saturated level could fail over onto a provider that is known to be capped. Provider names, in chains and gates, are compared as Hermes' fallback routing resolves them. Case and surrounding spaces are ignored, `claude` and `claude-code` mean `anthropic`, `codex`, `chatgpt` and `chatgpt-codex` mean `openai-codex`, a `custom:` prefix is dropped, and a `main` fallback means the level's own primary. The built-in map carries the `chatgpt` spellings, so the check fails closed standalone too (outside Hermes the normaliser is not there to do it). Inside Hermes, Hermes' own normaliser is applied as well. Also: at least two levels, unique `name`s, the last level has no `gate`, no other level is ungated, and no level's gate includes every gate provider of an earlier level (either of those would make a level unreachable). Gate providers are tracked (`anthropic`, `openai-codex`) and have `forecast_windows`, and a level has only the keys `name`, `gate`, `provider`, `model`, `fallback` and `max_in_progress`. An invalid config is refused with one alert, and nothing is written.

**Legacy `levels`:** `levels: {fast, constrained}` with `protected_provider` (default `anthropic`) still works. It is the two-level ladder `[fast gated by protected_provider, constrained]`, and it retains 0.3.0's decisions, logs and alerts except for rule (a)'s recent-rate confirmation and rule (c)'s hysteresis described above. Its validation is the 0.3.0 check (the constrained chain must not contain the protected provider). That is the rule above for that ladder, with one difference: like 0.3.0, it compares provider names as written, ignoring only case and surrounding spaces. So an alias such as `claude`, `claude-code` or `codex` in a `levels:` chain is not caught. Review r1 Q2 settled the consequence as warn, not reject: the cron logs one `throttle warning:` line naming the alias and its canonical provider (the forecast windows are keyed by the canonical name, so the alias never throttles), and decisions and log records stay byte-identical with 0.3.0 where rule (a)'s and rule (c)'s corrections do not change the outcome. The warning fires once per distinct config text. Write the canonical names there, or use `ladder:`. The recorded level stays the source of truth for the protected provider. A 0.3.0 state file migrates on the first decision, keeping its dwell, the hold, the disable and the stale-alert dedupe. Editing `protected_provider` on a live config hands the level and its dwell to the new provider, as in 0.3.0. Reverting a `ladder:` config to `levels:` keeps the protected provider's own state, so it stays constrained if it was. The move off the ladder level is alerted as `<old> → <new> (<old> is not a level of this config)`, and so is the reverse switch. The same alert fires for any recorded level the config doesn't have, including a hand-edited one. This deliberately differs from 0.3.0, which silently read such a level as `fast`. Set `ladder` or `levels`, not both.

- **Alerts:** with one gate provider (the legacy config), one `quota-router: throttle [(shadow)] <from> → <to> (<why>)` line per level change, as before. With several gate providers, one `quota-router: throttle [(shadow)] <provider> ok → constrained (<why>)` line per provider state change, and one `quota-router: throttle [(shadow)] <from> → <to> (<provider> <state>, ...)` line per level change. A stale-data escalation alert (`stale usage data [for <provider>] ...`) replaces that provider's own line. Every decision is appended to `throttle.log` in state (per-window used, projected, `r_long`, `r_short`, rule; per provider when there are several) for the shadow report.

## Throttle apply

### Prefer replenishing short windows (opt-in)

Set `throttle.prefer_short_windows: true` to spend usable session capacity before
weekly-only headroom. For example, with the ladder below, fresh Anthropic session
capacity selects Claude even when Codex's weekly-only allowance is healthy. When
both providers have usable session capacity (or neither does), ladder order breaks
the tie. This does not create a second allowance: session usage also consumes the
provider's weekly budget.

- Eligibility is checked **before** preference: account weekly/session forecasts,
  raw usage thresholds, observed blocks, stale-data policy and provider recovery
  dwell still apply. Hold and disable always win; the ungated floor is never promoted.
- Preference requires a fresh available snapshot and a non-stale, account-wide
  window mapped to `session` in `forecast_windows`, with usage below `enter_used`
  and a future reset compatible with the configured session duration (at most 5 h,
  allowing `cycle_tolerance_s` drift). An explicit zero-usage idle session without a
  reset qualifies; missing windows or unknown running resets do not. Only the
  primary's window counts, not a fallback's.
- `min_dwell_s` also damps preference-only switches between eligible gated levels.
  A newly constrained current provider switches immediately; reaching/leaving the
  floor is governed by provider policy, not this extra preference dwell.
- This opt-in also gates Anthropic on caps applicable to model families used in its
  ladder chains (Opus, Sonnet, Haiku or Fable), instead of treating those caps as
  display-only. For example, `claude-opus-5-5` observes `Opus week`, but not a Sonnet
  cap. Decision runs retain fresh model-cap history for forecasts when its label
  has a configured forecast kind. Raw usage guards still work without a forecast.
  With the option off, model caps remain display-only and existing decision shapes
  and static preference are unchanged. Account tiers/mode are unchanged either way.
- Decisions/logs identify `source: preference` with `rule: short_window` or
  `preference_dwell`; level-change alerts name the preferred short window.

The option defaults to **false**, preserving static ladder behavior. Add the
Anthropic rung explicitly; the policy cannot route to an unconfigured provider.

A codex → claude → internal ladder: codex while Codex has room, Claude while Codex is nearly out and Claude isn't, internal when both are:

```yaml
plugins:
  entries:
    quota-router:
      throttle:
        enabled: false            # shadow mode (default): decide + log, never write
        prefer_short_windows: false # opt in to the window-aware preference above
        stamp_resume: false       # opt in to "Resumed sessions" below
        profiles: [worker-a, worker-b]
        ladder:                   # highest preference first
          - name: codex
            gate: [openai-codex]  # selectable while openai-codex is ok
            provider: openai-codex
            model: codex-model
            fallback: [{provider: "custom:internal", model: internal-model}]
          - name: claude
            gate: [anthropic]     # selectable while anthropic is ok
            provider: anthropic
            model: claude-model
            fallback: [{provider: "custom:internal", model: internal-model}]
          - name: internal        # no gate: the floor
            provider: "custom:internal"
            model: internal-model
            fallback: [{provider: backup, model: backup-model}]
```

The validation rule means the `codex` level can't fall back to `anthropic`: `anthropic` gates `claude`, and it may be capped while `codex` is selected. To let the codex level fall back to Claude, gate it on both (`gate: [openai-codex, anthropic]`). It is then selected only while both have room.

The legacy two-level form, unchanged:

```yaml
      throttle:
        enabled: false
        profiles: [worker-a, worker-b]
        levels:
          fast:        {provider: primary-provider, model: fast-model,
                        fallback: [{provider: "custom:internal", model: internal-model}, {provider: backup, model: backup-model}],
                        max_in_progress: 64}          # optional; both levels or neither
          constrained: {provider: "custom:internal", model: internal-model,
                        fallback: [{provider: backup, model: backup-model}],
                        max_in_progress: 24}
```

- `hermes quota-router throttle apply` decides the level (above) and, when `enabled: true`, reconciles **every run** (not only on a level change) each listed profile by running `hermes -p <profile> quota-router throttle apply-one <level> ...`. The child reads its own raw `config.yaml`, compares the **parsed** `model.provider`, `model.default` and `fallback_providers` with every level spec, and makes at most one `hermes_cli.config.atomic_config_write` call:
  - matches the desired level → no-op;
  - matches another level → backup to `<root>/backups/quota-throttle/<profile>-<ts>.yaml`, one atomic write, re-read to verify. If the throttle had already applied this level there, it alerts once: `re-applied <level> to <profile> after external overwrite`;
  - matches no level → a hand edit: skipped, never overwritten, one alert per (profile, level);
  - a `model:` block carrying its own route (`base_url`, `api_mode`, ...) is skipped with an alert.
- When every level sets `max_in_progress`, the root config's `kanban.max_in_progress` is reconciled the same way (`hermes -p default`). Otherwise the key is never touched. A partial set (some levels, not all) is a validation error since review r1: `max_in_progress` applies to all levels or none, and a partial set would silently stop the kanban key being managed.
- A config failing validation (above) is refused with one alert, and nothing is written. The child validates the specs it is given too.
- Running workers are never touched; the next spawn reads the new config.
- `throttle status [--json]`: the selected level, source/rule, hold/disable, per-window numbers from the last decision, per-profile results, and the leak count. With several gate providers it also shows the ladder and each provider's state, reasons and windows. The leak count is per gate provider: sessions a throttled profile started on that provider since it became `constrained`, read-only from the profile's `state.db`. No selectable level routes to a constrained gate provider, so each of those sessions leaked. `--json` adds `ladder`, `providers` and per-profile `leaked_by_provider`. Fixed in 0.4.0: the text line used to say `leak N anthropic sessions` whatever `protected_provider` was. It now names the provider it counted. With the default `protected_provider: anthropic` the line is unchanged.
- `throttle hold <level> --for 2h` / `throttle hold --clear`; `throttle disable [--level <level>]` (default: the first level, `fast` for `levels:`) / `throttle disable --clear`. Level names are the ladder's. Each applies at once.
- Rollback: `throttle disable`, check `throttle status` shows every profile at the first level, then downgrade the plugin. Restoring a backup is the last resort.
- Downgrading to 0.3.0 with a `levels:` config: 0.4.0 keeps every throttle field 0.3.0 reads exactly as 0.3.0 writes it. Those are `level`, `since`, `source`, `rule`, `decided_at`, `hold`, `disabled`, the stale-alert dedupe (`stale_alerted_for`), `log`, `applied` and `config_error`. So 0.3.0 carries on with the same level, dwell, hold and disable, and doesn't send a stale alert again. It ignores `throttle.providers`. When 0.4.0 runs again, it re-derives the protected provider's state from what 0.3.0 recorded.
- Downgrading with a `ladder:` config preserves nothing useful. 0.3.0 doesn't know the `ladder` key, so it sees no `levels`, refuses to apply (`throttle.levels.fast needs provider and model`) and decides for `anthropic` only. A stored ladder level reads as `fast`, and a hold or disable naming a ladder level is taken literally. Switch the config back to `levels:` and clear any hold or disable first.

### Resumed sessions (opt-in `stamp_resume`)

A throttle flip rewrites profile configs, but a TUI/desktop chat that is **resumed** keeps the route it was saved with. Hermes (as of October 2026) restores the stored model/provider on resume, and that restore becomes a session pin the per-turn config sync never moves. So without help, a chat resumed after a flip stays on the old route (for example, on Claude after the router moved the profile off it).

Hermes already resumes one kind of row onto the profile's current config: rows whose `model_config` carries `follow_profile_config: true` (the Bot Chat contract). `throttle.stamp_resume: true` makes the cron add that marker to the throttled profiles' TUI/desktop session rows, so their next resume follows the router. The cron script runs `hermes quota-router throttle stamp-resume` after `throttle apply`. It does nothing unless both `enabled` and `stamp_resume` are true. `--dry-run` reports what it would mark and writes nothing, whatever the switches (an invalid throttle config is still reported as an error; with no `throttle` block at all it reports `off`, as without `--dry-run`); `--json` prints exactly one `QRSTAMP` line: the scan result, or `{"off": <reason>}` / `{"error": <reason>}` when it does not scan.

What gets marked, per throttled profile's `state.db` (the root profile's is `<root>/state.db`):

- Only rows with `source` `tui` or `desktop`. Cron, kanban, messaging-gateway and subagent rows are never touched.
- Only rows whose stored model/provider is a route the ladder configures (any level's primary or fallback). A bare `custom` provider (how the agent names any custom endpoint) matches a non-tracked ladder route serving the same model. A row on any other route is assumed to be an explicit `/model` pick and left alone.
- Left alone too: rows already following config (marked, or titled `Bot Chat`), rows carrying `composer_override_profile` (an explicit pick Hermes recorded), room plumbing and hidden rows, rows with no model, and rows whose `model_config` isn't a JSON object. The rest of `model_config` (provider, `base_url`, reasoning config, ...) is kept.
- Before the first write the plugin asks Hermes' own resume reader (as published by `tui_gateway.server`) whether a marked row follows config and restores no stored route. It asks again for every row it marks. If the reader is missing or answers no, nothing is written anywhere and the cron delivers one `resume stamp refused` line. A row the reader rejects is left alone and counted under `contract`.
- Candidates are re-read and written in one `BEGIN IMMEDIATE` transaction, and each update also compares the old `model_config`. So a concurrent Hermes write is never overwritten; that row is counted under `raced` and retried next run. A locked database (5 s busy timeout) fails that profile for this run; the other profiles still run, and the cron delivers the failure once until it changes.
- Re-running is a no-op for rows already marked. Each run's counts are kept in the state file under `throttle.resume_stamp.last`.

Caveats:

- **This is a workaround.** The proper fix belongs in Hermes core: a resumed session should follow config changes unless someone explicitly picked its model. Once your Hermes does that, turn `stamp_resume` off; the marker is then redundant but harmless.
- **It changes how marked chats treat explicit picks.** An explicit `/model` pick made in a marked chat survives a resume only until the profile config next changes. The next throttle flip drops it and the chat follows the new route.
- **An earlier explicit pick of a ladder route can't be told apart from a resume pin.** Ordinary TUI chats don't record pick provenance, so a chat where you picked, say, the Claude rung by hand looks the same as one the router put there. It gets marked, and its next resume follows the profile config instead of your pick. Picks of routes outside the ladder are safe.
- **Open chats are not moved.** A chat that is open now keeps its in-memory pin until it is next resumed. Use a session-scoped `/model` switch to move it immediately.
- **There is a short race window.** If Hermes persists an open chat's runtime between reading its row and writing it back, that write can drop a mark made in between. The next cron run marks the row again, but a resume inside that gap still restores the stored route.
- **Not every resume path reads the marker.** `hermes -r` (CLI resume) restores the stored route unconditionally, and messaging-gateway sessions are not marked.
- **Only throttled profiles are marked.** Other profiles' chats are never touched, even if they share a route.
- **There is no undo command.** Marked rows look like Hermes' own profile-following rows, and the plugin doesn't keep a list of the rows it marked. To undo it by hand, remove `follow_profile_config` from `model_config` for the rows concerned. Doing that to every row would also unmark rows Hermes marked itself.
- **The first run marks almost everything.** It marks most of a profile's TUI/desktop history at once: most chats run on the configured route, which is a ladder route. Run `--dry-run` first.

## Auto-redeem banked Codex reset credits

A banked Codex reset restores the **full** 5h + weekly allowance instantly, so its value is realised the moment it is redeemed — but the weekly window is the scarce one (it does not self-heal for days), while a dead 5h window empties itself in hours. The feature therefore redeems **only on weekly exhaustion**; a dead 5h window alone never spends a credit (the throttle ladder covers that case on the fallback rung).

Off by default. Enable it in the plugin config (`plugins.entries.quota-router`):

```yaml
auto_reset:
  weekly_threshold: 97.0   # redeem when the Weekly window is at/above this percent
```

Safety layers, in order:

1. **Weekly-only gate** — the decision reads the fresh core snapshot's `Weekly` window; the 5h `Session` window never triggers a redeem.
2. **Banked check** — the snapshot must report banked credits (`You have N resets banked`).
3. **No force** — the redeem never passes `force`, so the runtime client-side guard (`account_usage._codex_reset_guard`) refuses unless the busiest window is at 100% (`nothing_to_reset` from the backend is a third layer). The plugin's weekly gate is what keeps the dead-5h-window case out entirely; the claim's `resets_at` check keeps a freshly rolled-over (already refilled) week out.
4. **Rate cap with atomic claim** — the decision and the cap-slot reservation are one step under the state lock (`claim_auto_redeem`), so overlapping refreshes cannot double-redeem; the slot is settled after the redeem and rolled back if the attempt did not succeed, so a refused attempt never burns `auto_reset_max_redeems_per_week` (default 1).
5. **Stale snapshot** — snapshots older than `stale_after_s` are ignored.

Every attempt is recorded in state (`auto_reset.last`, `auto_reset.redeems`) and queued as one `⚠️` alert line (`quota-router: auto-redeemed a banked codex reset credit (...)` or `auto-redeem not done (<outcome>)`), so outcomes are visible in `/quota`. A successful redemption lifts the runtime credential-pool cooldowns, and the next refresh cycle confirms the windows dropped.

### Credit expiry

Each banked credit expires: on the live account, 30 days after it was granted. Usage gives only a count, so on a live refresh that reached Codex, the plugin also fetches `GET <codex backend>/rate-limit-reset-credits`. That endpoint lists every credit with `expires_at`, and the plugin re-fetches it every `reset_credits_refresh_s` (default 1 h) and after any redemption attempt. The list is stored as `providers.openai-codex.reset_credits`, holding available credits only, soonest-expiring first. `/quota` shows `reset credits: N available; next expires …`, and `status --json` carries the expiry times without credit ids.

Weekly exhaustion is capped at one redemption per week and may not recur before a credit expires. So when `auto_reset` is enabled, a credit that would otherwise lapse is spent anyway, by **expiry-driven redemption** (`claim_expiry_redeem`):

```yaml
auto_reset:
  weekly_threshold: 97.0
  expiry_min_used: 10.0     # ... if Weekly is at least this percent used
  # expiry_lead_s: 86400    # optional cap: never redeem more than this long before expiry
```

- **When it fires:** as soon as the soonest unexpired credit expires no later than the current Weekly reset and Weekly is at least `expiry_min_used` used. Inside this window the credit is lost either way, so spending it early loses nothing and returns the fresh allowance with the whole remaining window to use it. Waiting until close to expiry only shortens the throttle-free time. If the credit outlives the reset, the router waits: it is still spendable after the reset and can be used at exhaustion then. Set `expiry_lead_s` (e.g. 86400 for the earlier 24-hour-lead behaviour) to cap how early it may fire, or a positive value with `expiry_min_used` to keep a deliberate buffer.
- **Inputs it requires:** a fresh snapshot and a credit list fetched after the latest redemption or in-flight claim. An older list may still show a credit that was just spent.
- **How it redeems:** it targets the credit by id (`credit_id` on the consume POST, as the Codex CLI does) and without the exhaustion guard. The redemption is deliberate, and an untargeted redeem could spend a later credit and still let this one lapse.
- **Accounting:** these redemptions do not count toward `auto_reset_max_redeems_per_week`. A failed attempt (including a backend `nothing_to_reset`) retries after 30 minutes against a re-fetched list. One claim can be in flight at a time.
- **Effect on planning:** banked Weekly headroom is counted only if at least one listed credit expires after the Weekly reset. When the list is unavailable, the count-based behaviour above applies.

## Deliberately out of scope

- **Error classification override.** Hermes already switches to fallback immediately on rate-limit and billing errors when the credential pool can't rotate (`agent/turn_recovery.py::route_classified_error`).
- **Routing before a session starts.** There is no hook for it yet. Actual routing comes from the `fallback_providers` chains in root and worker profiles. Routing before start needs an upstream `resolve_session_route`-style hook (not yet proposed).

## Install on a host

```
hermes plugins install jhaynes/hermes-quota-router --enable
# optional: share with named profiles (one host-level state file either way)
for p in <profiles>; do mkdir -p ~/.hermes/profiles/$p/plugins; ln -sfn ~/.hermes/plugins/<installed-dir> ~/.hermes/profiles/$p/plugins/quota-router; hermes -p $p plugins enable quota-router; done
cp scripts/quota-router-refresh.py ~/.hermes/scripts/
hermes cron create "every 15m" --name "Quota router: usage refresh + alerts" --script quota-router-refresh.py --no-agent --deliver local
```

### Cron script and cadence

`scripts/quota-router-refresh.py` runs `hermes quota-router refresh`, then `hermes quota-router throttle apply`, then `hermes quota-router throttle stamp-resume` (a no-op unless `stamp_resume: true`; see "Resumed sessions"). Set `QR_HERMES_BIN` to use another binary. Each step runs even if an earlier one failed. So `throttle apply` runs even if `refresh` failed, timed out (`QR_STEP_TIMEOUT`, default 300 s per step; a non-numeric or non-finite value warns and falls back to 300 s) or could not start, so holds expire and the stale-data rules run. On a host without a `throttle` block it's a silent no-op; with `enabled: false` (shadow) it decides and logs only. Only `⚠️`/`quota-router:` lines reach stdout.

The refresh may run every 5 minutes (`hermes cron edit <id> --schedule "every 5m"`). Run shadow mode at 15 minutes first, then 5 minutes. A built-in backoff keeps a failing endpoint from being hammered: after 3 non-ok core fetches for a provider within an hour (from the `fetch_log` ring) with no success since, that provider is fetched at most every 15 minutes, with one `quota-router: <provider> usage fetch backing off to 15m (...)` alert per incident. The next success clears it.

### Startup refresh

In addition to the cron, the plugin registers an `on_session_start` hook: when a session starts on this host, providers that have no successful core usage fetch younger than 10 minutes are refreshed immediately, so `/quota` has live data on a host without the cron (or between cron runs). Design points:

- **Per-provider throttle.** Due-ness is judged per provider, not globally: a permanently broken credential (revoked, not configured) never forces repeated fetches of the healthy provider — the broken one is attempted alone, and only its own backoff applies.
- **Single flight, per process.** Concurrent session starts in one Hermes process (subagent fan-out — `delegate_task` children run in-process) share one refresh: the first wins a non-blocking in-process lock and fetches, the rest skip without spawning. The worker re-reads due-ness under the lock, so a refresh completed by the cron in between is not duplicated. Sessions in *separate* processes (several CLI instances, kanban workers, the gateway) each hold their own lock; they are still bounded by the 10-minute throttle, and the plugin's existing per-provider fetch backoff (core.fetch_due) still applies inside refresh().
- **Never blocks session start.** The refresh runs on a daemon thread and every failure path is swallowed (`logger.debug` in the hook and worker; a usage-fetch exception inside refresh() logs at WARNING but is practically unreachable because core's `fetch_account_usage` swallows its own exceptions); the hook cannot raise into the session-start caller.
- **Cron owns the alert queue.** The startup refresh runs with `drain=False` (only the cron drains, see "Alert queue").
- A provider inside its failure backoff window (see the backoff paragraph above) is skipped and simply waits for the cron or a later session start — expected and quiet.

## Evaluation (read-only)

- `python eval/outcomes.py --state-db <profile>/state.db --kanban-db <board>/kanban.db [...] [--days 7] [--json]` groups a profile's top-level kanban worker sessions by `provider/model`: sessions, cards, card outcomes (task status), review rejects (`changes_requested` events) and turns. Both databases are opened read-only. Model is confounded with task, so it's a first signal, not a benchmark.
- `python eval/backtest.py --state <root>/cache/quota-router/state.json [--throttle-json '{...}'] [--json]` replays recorded history through the throttle policy for the current thresholds and a ±5-point grid (`enter_projected` 85–100, `leave_projected` 70–90, leave < enter). It reports constrained hours, misses (a window reached 97% or a block happened while the throttle was `fast` in the hour before) and false alarms (constrained periods whose window's cycle ended below 85%). The proposal minimises misses, then constrained time. Tightening is proposed automatically; any loosening is labelled Justin's judgement and needs 3 weeks of history. It skips until 7 days of history exist (a full retention window, within an hour), and it says that it's biased by constrained periods and by other hosts' usage. Nothing is applied. With a `ladder` in `--throttle-json`, each gate provider is back-tested on its own (its state follows exactly the policy of a legacy throttle protecting it, so `fast` reads as `ok`); `--json` then maps provider → report. Hold and disable are not replayed.

## Tests

```
~/.hermes/hermes-agent/venv/bin/python -m pytest -q -p no:cacheprovider tests/   # policy
~/.hermes/hermes-agent/venv/bin/python tests/e2e_live.py                          # real hooks + real anthropic call; restores state
```

If the managed venv has no pytest, run it ephemerally with uv. The throttle-apply tests import `hermes_cli` (for the real `atomic_config_write`), so put the agent checkout on `PYTHONPATH`:

```
PYTHONPATH=~/.hermes/hermes-agent uv run --no-project --python ~/.hermes/hermes-agent/venv/bin/python \
  --with pytest pytest -q -p no:cacheprovider tests/
```

Every test uses a temp `HERMES_HOME`. The B3 round-trip test edits a **copy** of a real profile config (`QR_REAL_PROFILE_CONFIG`, default `~/.hermes/profiles/builder/config.yaml`; skipped if absent). The live test runs the real `hermes -p <profile>` CLI (`QR_HERMES_BIN`) against the temp home; `QR_SKIP_LIVE=1` skips it.

## Desktop widget

The desktop half of this package (`desktop/plugin.js`) ships alongside the
Python plugin but stays **off by default** — enable it in **Capabilities → Plugins** by turning on the **Desktop** switch on the
`quota-router` row (the **Agent** switch is the separate Python half). It loads
immediately; run **⌘K → Reload desktop plugins** only if it doesn't appear.

Hovering the chip shows a stacked card per provider: each window's remaining %
(green > 30%, amber 11–30%, red ≤ 10%) and time to reset, model limits under
their own heading, blocks and fetch errors, and when the snapshot was fetched.

Once enabled it adds:

- **Status-bar chip** — lowest remaining % for each configured provider
  (`A 55% left · C 0% left`), plus the lowest remaining scoped/model window
  if one exists (`· Fable 100%`). The dot tone follows the router's mode
  (normal/shift/internal). Hover for a full breakdown of every window, any
  active block, and fetch errors; click to open the Quota pane/route.
  A failed fetch is retried with a capped backoff (2s, 4s, 8s, 15s, 30s), so
  a backend restart doesn't flash an error; the last good snapshot stays on
  screen meanwhile. Once retries run out, the chip is a red dot: hover for
  the error, click to force a sync (`status --refresh`). It spins while
  syncing and turns back into the summary on success.
- **Quota pane** (right dock) and **`/quota` route** — one card per
  provider: tier badge, a bar per usage window with remaining % and reset
  countdown, a "Model limits" section for scoped windows, a block banner
  and fetch-error line when present, and a footer showing host, fetch
  time, snapshot age, and the 120s poll cadence, with a manual Refresh
  button.

Requires the backend `hermes quota-router status --json` (≥0.2.0) on the
same host; an outdated or missing backend surfaces as an in-widget error
with a `hermes plugins enable quota-router` hint rather than failing
silently.

## Rollback

`hermes plugins disable quota-router` (root and each profile), `hermes cron remove <id>`, then delete `cache/quota-router/`.
