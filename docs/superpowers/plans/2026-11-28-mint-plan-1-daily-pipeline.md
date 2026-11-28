# Mint Plan 1 — Daily Pipeline on AWS (Track A + Holdings + Email) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every NSE session day at 19:00 IST, a Fargate task in Sydney downloads NSE's end-of-day file, screens the whole market, checks the owner's holdings, and emails an HTML report via SES.

**Architecture:** One Python package (`mint`) run as a single container command (`mint run`). Pure, tested functions for parsing, history, indicators, screening and holding verdicts; thin adapters for NSE archives, GitHub (owner inputs), S3 (state) and SES (email). Terraform in `infra/` provisions a self-contained AWS stack in `ap-southeast-2` with no NAT Gateway.

**Tech Stack:** Python 3.12, pandas, pyarrow, httpx, PyYAML, Jinja2, boto3, click; pytest, moto, ruff; Docker (linux/amd64); Terraform ≥ 1.11 with AWS provider.

**Spec:** `docs/superpowers/specs/2026-11-28-nse-stock-advisor-design.md` (revised after the review in `docs/superpowers/reviews/2026-11-28-nse-daily-pipeline-review.md`; spec §6.1, §6.2, §7.4 stop rules, §9 alerts and §9.1 run safety are binding here)

**Scope of this plan.** The spec is delivered in three plans, each shippable:
- **Plan 1 (this):** AWS stack, NSE data, price history, Track A (§7.1–7.4), holdings verdicts, email report, failure alerts.
- **Plan 2:** scorecard + backtest (§10), yfinance fallback when the bhavcopy is unavailable (§6).
- **Plan 3:** Track B deep research, focus list + `watchlist.csv`, announcements/events (BSE fallback), Track A/B combination (§7.5, §8), events penalty in §7.2.

## Global Constraints

- AWS region `ap-southeast-2`; schedule `cron(0 19 * * ? *)` (every day) in `Asia/Kolkata`; the app decides whether it is a session.
- **No NAT Gateway**, no EFS, no load balancer, no Secrets Manager. Secrets in SSM Parameter Store SecureString.
- Mint is self-contained: nothing references `ryandam9/stocks-public` resources. Patterns may be copied.
- Personal use only. Committed sample inputs are synthetic; real holdings only after the repo is verified private (Task 12). Never commit account IDs, domains or emails (they go in gitignored `infra/terraform.tfvars`).
- Every network call has a 30 s timeout; a watchdog kills the process at `hard_deadline_ist`.
- Production state changes only through the run protocol in Task 11 (lock → snapshot → pointer); nothing else writes `current.json`.
- Every source except the bhavcopy is optional; failures become report warnings, never crashes.
- Invalid owner input rows are reported in the email, never crash the run.
- Track A is deterministic: same inputs → same output.
- NSE requests: browser-like `User-Agent` and `Referer: https://www.nseindia.com/`, ≥ 0.3 s between requests, host `nsearchives.nseindia.com` only (the `www.nseindia.com` site/API is blocked from cloud IPs).
- All thresholds come from `config.yaml`; no magic numbers in rule code.
- Exit codes: `0` success or holiday, `1` error, `2` bhavcopy not available by the deadline.

## Review Focus

1. **Split/bonus after the owner bought** — history is adjusted but the owner's `buy_price` is raw; without adjustment a 1:2 split shows −50% and a false EXIT. Expected: confirmed share-count changes adjust buy price, stop and quantity; unexplained adjustments mark the holding CHECK, never EXIT. *(Tests in Tasks 5, 7, 8.)*
2. **Holding with no row today** (typo, suspended, delisted, symbol change) — expected: listed under holdings as "no price today — check symbol", run continues. *(Test in Task 8.)*
3. **Holding with short history** (new listing, < 14 days, ATR undefined) — expected: verdict from the signals that can be computed; stop = owner stop, else `buy_price × (1 − max_loss_pct)`. *(Test in Task 8.)*
4. **Same day run twice, or two runs at once** — expected: no duplicate rows, one email (unless the first send was ambiguous), verdict changes compared with the previous session, a crash mid-run leaves the previous snapshot in force. *(Tests in Task 5 and Task 11.)*
5. **`holdings.csv` edited on a phone** — BOM, CRLF, trailing blank lines, header-only, extra spaces, lowercase symbols. Expected: parses cleanly; empty file = no holdings section, not an error. *(Test in Task 7.)*

---

## File Structure

```
pyproject.toml                 package, deps, `mint` entry point, ruff/pytest config
config.yaml                    default thresholds (owner-tunable copy also read from GitHub)
holdings.csv                   header-only template the owner fills in
.github/workflows/ci.yml       ruff + pytest + terraform fmt/validate
Dockerfile, .dockerignore
scripts/deploy.sh              build linux/amd64 image, push to ECR, print tag
src/mint/
  config.py                    Config dataclasses + load_config()
  calendar.py                  session calendar (holidays + extra_sessions from config)
  models.py                    shared dataclasses (Lot, Position, Signal, HoldingVerdict, BuyIdea, ...)
  nse.py                       NseArchive HTTP client + parsers for bhavcopy / index / industry list
  store.py                     Store protocol, LocalStore, S3Store
  history.py                   price history append, split/bonus adjustment, backfill
  indicators.py                ema, rsi, atr (pure Series functions)
  features.py                  per-symbol latest-day feature table
  screen.py                    universe filter, buy-setup score, trade levels, unusual scan, market overview
  inputs.py                    holdings parsing/aggregation, GitHub fetch with S3 fallback
  holdings.py                  holding signals + verdicts
  state.py                     holding state (verdicts, ratcheted stops) carried between sessions
  report.py + templates/report.html.j2   subject, HTML, text
  notify.py                    SES send
  runs.py                      lock, snapshot pointer, email record (run safety protocol)
  pipeline.py                  run_daily orchestration, polling, watchdog
  cli.py                       `mint run | backfill | probe`
tests/                         one test module per src module + fixtures/
infra/                         Terraform (bootstrap/ for state bucket, root module for stack)
infra/lambda/check_delivery.py missed-report check (stdlib + boto3 only)
```

---

### Task 1: Project scaffold, config, CI

**Files:**
- Create: `pyproject.toml`, `config.yaml`, `holdings.csv`, `.gitignore`, `src/mint/__init__.py`, `src/mint/config.py`, `src/mint/calendar.py`, `.github/workflows/ci.yml`
- Test: `tests/test_config.py`, `tests/test_calendar.py`

**Interfaces:**
- Produces:
  - `load_config(text: str) -> Config`; `Config` frozen dataclass with sections `universe: UniverseConfig`, `scoring: ScoringConfig`, `unusual: UnusualConfig`, `holdings: HoldingsConfig`, `run: RunConfig`, `holidays: frozenset[date]`. Field names = the keys in `config.yaml` below.
  - `default_config() -> Config` (loads the packaged `config.yaml`, shipped as package data).
  - `Calendar(holidays: frozenset[date], extra_sessions: frozenset[date])` with `is_session(d) -> bool` (weekday not in holidays, or in extra_sessions), `previous_session(d) -> date`, `sessions_between(start, end) -> list[date]`, `has_year(y: int) -> bool` (any holiday listed for that year), `to_json() -> str` (for the check Lambda).

`config.yaml` (spec §7 defaults; weights are this plan's starting call):

```yaml
universe:
  series: [EQ]
  min_close: 20
  min_avg_turnover_lacs: 200      # ₹2 crore, 20-day average
  min_history_days: 60
  long_history_days: 200
scoring:
  top_n_ideas: 5
  top_n_report: 20
  weights: {trend: 30, momentum: 15, relative_strength: 25, breakout: 20, accumulation: 10}
  rsi_healthy: [50, 70]
  rsi_overbought: 75
  breakout_lookbacks: [20, 55]
  breakout_volume_multiple: 1.5
  chase_gain_pct: 8
  chase_penalty: 15
  max_atr_pct: 6
  atr_penalty: 10
  stop_atr_multiple: 2.0
  entry_atr_band: 0.5
  target_risk_multiple: 2.0
unusual:
  volume_multiple: 3.0
  min_deliv_pct: 50
  top_n: 3
holdings:
  trailing_atr_multiple: 2.5
  initial_atr_multiple: 2.0
  max_loss_pct: 8
  trend_ema: 50
  short_ema: 20
  short_ema_min_days_above: 10
  distribution_volume_multiple: 1.5
  consecutive_down_days: 2
  weak_vs_market_pts: 5
  overextended_rsi: 80
  overextended_above_ema20_pct: 15
run:
  history_trading_days: 400
  poll_interval_minutes: 15
  poll_until_ist: "21:30"
  hard_deadline_ist: "23:00"
  surveillance_url: null   # ASM/GSM list URL on nsearchives; set in Task 12
  http_timeout_s: 30
holidays: []        # NSE trading holidays, YYYY-MM-DD; owner updates yearly from NSE circulars
extra_sessions: []  # special sessions (e.g. Saturday sessions, Muhurat trading)
```

`holdings.csv` = header only: `symbol,buy_date,buy_price,quantity,stop_loss,notes` (synthetic examples live only in `tests/fixtures/`).

- [ ] **Step 1: Write failing tests**
  - `test_default_config_loads`: `default_config().universe.min_avg_turnover_lacs == 200`, `.scoring.weights["trend"] == 30`, `sum(weights.values()) == 100`.
  - `test_override_partial`: `load_config("holdings:\n  max_loss_pct: 5\n").holdings.max_loss_pct == 5` and every other field equals the default (overrides merge over defaults).
  - `test_unknown_key_rejected`: `load_config("holdings:\n  max_loss: 5\n")` raises `ValueError` naming `holdings.max_loss`.
  - `test_holidays_parsed`: `holidays: [2026-12-25]` → `date(2026,12,25) in cfg.holidays`.
  - `test_sessions`: Sat 2026-11-28 not a session; Fri 2026-11-27 is; holiday 2026-11-27 → `previous_session(date(2026,11,30)) == date(2026,11,26)`; `extra_sessions` Sat 2026-11-28 → is a session and `previous_session(date(2026,11,30)) == date(2026,11,28)`.
  - `test_has_year`: holidays only in 2026 → `has_year(2027) is False`.
- [ ] **Step 2: Run** `uv run pytest tests/test_config.py tests/test_calendar.py -v` → FAIL (module not found).
- [ ] **Step 3: Implement** `config.py` (merge user YAML over packaged defaults, reject unknown keys with dotted path) and `calendar.py`. `pyproject.toml`: `requires-python = ">=3.12"`, deps from Tech Stack, `[project.scripts] mint = "mint.cli:main"`, ruff line-length 100. CI workflow: on push/PR → `uv sync`, `uv run ruff check`, `uv run ruff format --check`, `uv run pytest`, then `terraform fmt -check -recursive infra` and `terraform -chdir=infra init -backend=false && terraform -chdir=infra validate` (skip infra steps if `infra/` absent).
- [ ] **Step 4: Run** tests → PASS; `uv run ruff check` clean.
- [ ] **Step 5: Commit** `feat: project scaffold, config and calendar`.

---

### Task 2: NSE archive client, parsers, `mint probe`

**Files:**
- Create: `src/mint/nse.py`, `src/mint/cli.py` (probe only for now), `tests/fixtures/sec_bhavdata_full_27112026_head.csv`, `tests/fixtures/ind_close_all_27112026_head.csv`, `tests/fixtures/ind_niftytotalmarket_list_head.csv`
- Test: `tests/test_nse.py`

Fixtures: the first ~10 data rows of the real files (download once; they are public data), plus hand-added rows for `INFY`, `RELIANCE`, `TATAPOWER` and one `BE` row with `-` delivery fields.

**Interfaces:**
- Produces:
  - `class NseArchive(client: httpx.Client | None = None, base_url: str = "https://nsearchives.nseindia.com", min_interval_s: float = 0.3)` with methods returning `bytes | None` (None on 404; raises `NseUnavailable` on other HTTP errors/timeouts after 3 attempts with backoff; per-request timeout `http_timeout_s`):
    - `bhavcopy(d: date)` → `/products/content/sec_bhavdata_full_{DDMMYYYY}.csv`
    - `index_close(d: date)` → `/content/indices/ind_close_all_{DDMMYYYY}.csv`
    - `industry_list()` → `/content/indices/ind_niftytotalmarket_list.csv`
    - `surveillance()` → URL from `run.surveillance_url` config if set, else returns None (correct ASM/GSM URL not yet known; see Task 12).
  - `parse_bhavcopy(data: bytes) -> pd.DataFrame` columns `symbol, series, date, prev_close, open, high, low, close, volume, turnover_lacs, trades, deliv_qty, deliv_pct` (strip whitespace in headers and cells; `-` → NaN; `date` as `datetime64[ns]`).
  - `parse_index_close(data: bytes) -> pd.DataFrame` columns `index_name, date, close, pct_change`.
  - `parse_industry_list(data: bytes) -> dict[str, str]` symbol → industry.
  - CLI `mint probe [--date D]`: fetches the four resources for the last session and prints one line each: `name status bytes seconds rows`. Exit 0 if bhavcopy OK else 2.

- [ ] **Step 1: Write failing tests**
  - `test_parse_bhavcopy_real_header`: fixture parses; `INFY` row has `close == 1151.30`, `deliv_pct == 58.83`, `volume == 10015114`, `series == "EQ"`; the BE row has `deliv_pct` NaN.
  - `test_parse_index_close`: `Nifty 50` close `25607.2`, pct_change `-1.07`.
  - `test_parse_industry_list`: `360ONE → "Financial Services"`.
  - `test_bhavcopy_404_returns_none` / `test_bhavcopy_url_format`: using `httpx.MockTransport`, a request for `date(2026,11,27)` hits path `/products/content/sec_bhavdata_full_27112026.csv` with the UA and Referer headers; 404 → `None`; 503 three times → `NseUnavailable`.
- [ ] **Step 2: Run** `uv run pytest tests/test_nse.py -v` → FAIL.
- [ ] **Step 3: Implement** `nse.py` and the `probe` click command.
- [ ] **Step 4: Run** tests → PASS. Then live: `uv run mint probe --date 2026-11-27` → bhavcopy `200`, ~3,500 rows.
- [ ] **Step 5: Commit** `feat: NSE archive client, parsers and probe command`.

---

### Task 3: Docker image, Terraform stack, deploy script

**Files:**
- Create: `Dockerfile`, `.dockerignore`, `scripts/deploy.sh`, `infra/bootstrap/main.tf`, `infra/{versions,variables,main,network,ecr,storage,ecs,iam,ses,schedule,alerts,outputs}.tf`, `infra/terraform.tfvars.example`, `infra/README.md`
- Modify: `.gitignore` (add `infra/terraform.tfvars`, `.terraform/`, `*.tfstate*`)

Reference for patterns (copy, don't link): `ryandam9/stocks-public/infra/`.

**Resources (all `ap-southeast-2`, all named `mint-*`):**
- `bootstrap/`: S3 state bucket (versioned, public access blocked). Root module backend `s3` with `use_lockfile = true`.
- **network.tf:** VPC `10.30.0.0/16`, 2 public subnets in 2 AZs, IGW, route table, **S3 gateway endpoint**, security group with **egress 443 only, no ingress**. No NAT.
- **ecr.tf:** repo `mint`, scan on push, lifecycle keep last 10 images.
- **storage.tf:** bucket `var.data_bucket` (created here), versioning on, noncurrent-version expiry 30 days, public access blocked, SSE-S3.
- **ecs.tf:** cluster `mint`; log group `/ecs/mint` retention 30 days; task definition `mint`: Fargate, `X86_64`, cpu 512, memory 2048, image `${ecr_url}:${var.image_tag}`, command `["run"]`; env `MINT_BUCKET`, `MINT_REGION`, `MINT_EMAIL_FROM` (`Mint <mint@${var.notify_domain}>`), `MINT_EMAIL_TO`, `MINT_GITHUB_REPO` (`var.github_repo`), `MINT_GITHUB_REF` (`var.github_ref`), `TZ=UTC`; secret `MINT_GITHUB_TOKEN` from SSM `/mint/github_token` (parameter created by the owner by hand — never in Terraform state; `/mint/anthropic_api_key` is added in Plan 3, since a referenced-but-missing parameter stops the task from starting).
- **iam.tf:** execution role (ECR pull, logs, `ssm:GetParameters` on `/mint/*`, `kms:Decrypt` for the AWS-managed SSM key); task role (`s3:GetObject/PutObject/ListBucket` on the data bucket, `ses:SendEmail`/`ses:SendRawEmail` on the domain identity); scheduler role (`ecs:RunTask` on the task family, `iam:PassRole` on both task roles).
- **ses.tf:** domain identity `var.notify_domain` with Easy DKIM, 3 DKIM CNAMEs in Route 53 zone looked up by `var.hosted_zone_name`; email identity for `var.report_email` (sandbox).
- **schedule.tf:** EventBridge Scheduler `mint-daily`, `cron(0 19 * * ? *)` (every day; the app skips non-sessions), tz `Asia/Kolkata`, flexible window off, `state = var.schedule_enabled ? "ENABLED" : "DISABLED"` (default **false**), public IP assigned, retry 2, DLQ SQS `mint-scheduler-dlq`.
- **alerts.tf:** SNS topic `mint-alerts` + email subscription `var.alert_email`; EventBridge rule on `ECS Task State Change` for the cluster with `lastStatus = STOPPED` matching **either** `containers.exitCode` anything-but 0 **or** `stopCode = TaskFailedToStart` (no exit code) → SNS with input transformer naming task, exit code, stopCode and stoppedReason; one CloudWatch alarm on the DLQ's `ApproximateNumberOfMessagesVisible > 0` → SNS.
- **check.tf:** Lambda `mint-check-delivery` (Python 3.12, zip of `infra/lambda/check_delivery.py` via `archive_file`, 128 MB, 30 s), invoked by Scheduler `mint-check` at `cron(30 22 * * ? *)` `Asia/Kolkata`. Role: `s3:GetObject` on `runs/*` and `ref/calendar.json`, `sns:Publish` on `mint-alerts`. `handler(event, context)`: date = today IST; reads `ref/calendar.json` (written by every completed run); missing → treat weekdays as sessions and add "calendar missing" to the alert; on a session day, if `runs/{date}/email.json` is absent or its `status != "accepted"`, publish to SNS `"Mint: no report delivered for {date}"`. Non-session → return quietly. Errors in the Lambda itself → its own `Errors` alarm is **not** added (cost); a failing check shows in its logs.
- **variables.tf:** `region` (default `ap-southeast-2`), `data_bucket`, `image_tag`, `notify_domain`, `hosted_zone_name`, `report_email`, `alert_email`, `github_repo` (no default), `github_ref` (no default), `schedule_enabled` (bool, default false).
- **storage.tf** also: lifecycle rule expiring `snapshots/` objects after 14 days (the `current` pointer always references a recent one).
- **outputs.tf:** ECR URL, cluster name, task family, subnet IDs, SG ID, and a ready-to-paste `aws ecs run-task` command for one-off runs (`probe`, `backfill`).

`Dockerfile`: `python:3.12-slim`, install with uv from lock, `ENTRYPOINT ["mint"]`, non-root user. `scripts/deploy.sh`: `docker build --platform linux/amd64`, tag with `git rev-parse --short HEAD` (refuse dirty tree unless `--allow-dirty`), ECR login, push, print tag.

`infra/README.md`: runbook — bootstrap, create SSM parameters (`aws ssm put-parameter --type SecureString`), `terraform apply`, confirm SNS email, verify SES recipient, deploy image, one-off run, enable schedule. Cost table showing ≈ < $2/month (Fargate ~10 min/day, 1 alarm, logs, S3).

- [ ] **Step 1: Write** the Terraform and Dockerfile.
- [ ] **Step 2: Verify** `terraform fmt -check -recursive infra` and `terraform -chdir=infra init -backend=false && terraform -chdir=infra validate` → `Success! The configuration is valid.`
- [ ] **Step 3: Verify** `docker build --platform linux/amd64 -t mint:dev .` then `docker run --rm mint:dev probe --date 2026-11-27` → bhavcopy 200 (skip with a note if Docker is unavailable in the build environment; Task 4 repeats it on Fargate).
- [ ] **Step 4: Verify** `grep -rE '[0-9]{12}|@' infra/*.tf` finds no account IDs or email addresses.
- [ ] **Step 4b: Test the check Lambda** (`tests/test_check_delivery.py`, moto S3 + SNS, frozen clock): session day with `email.json` status `accepted` → no publish; session day with no record → one publish naming the date; record `sending` → publish; Sunday not in `extra_sessions` → no publish; missing `ref/calendar.json` on a weekday → publish mentioning "calendar missing".
- [ ] **Step 5: Commit** `feat: Dockerfile, Terraform stack and deploy script`.

---

### Task 4: OWNER CHECKPOINT A — apply and probe from Fargate

Owner actions (the builder prepares commands; the owner runs them with their AWS credentials):

- [ ] **Step 1:** Owner follows `infra/README.md` through `terraform apply` with `schedule_enabled = false`, confirms the SNS subscription email, verifies SES recipient.
- [ ] **Step 2:** Owner runs `scripts/deploy.sh`, then the output one-off `run-task` command with command override `["probe"]`.
- [ ] **Step 3:** Check CloudWatch log `/ecs/mint`: expected bhavcopy `200` with ~3,500 rows from Sydney.
  - If **not 200**: stop. Per spec §6 the hosting choice goes back to the owner. Do not continue to Task 5's backfill on AWS.
- [ ] **Step 4:** Record the result (date, status, latency) in `infra/README.md` and commit `docs: record Fargate NSE probe result`.

---

### Task 5: Storage and price history (with split/bonus adjustment, backfill)

**Files:**
- Create: `src/mint/store.py`, `src/mint/history.py`
- Modify: `src/mint/cli.py` (add `backfill`)
- Test: `tests/test_store.py`, `tests/test_history.py`

**Interfaces:**
- Consumes: `NseArchive.bhavcopy`, `NseArchive.index_close`, `parse_bhavcopy`, `parse_index_close`, `Calendar`.
- Produces:
  - `class Store(Protocol)`: `read_bytes(key: str) -> bytes | None`, `write_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> None`. Implementations `LocalStore(root: Path)` and `S3Store(bucket: str, client=None)`.
  - `HISTORY_KEY = "history/prices.parquet"`, `ADJUSTMENTS_KEY = "history/adjustments.parquet"`.
  - `@dataclass Adjustment(symbol: str, ex_date: date, factor: float, kind: Literal["share_count", "other"])`; `@dataclass DataIssue(symbol: str, day: date, message: str)`.
  - `INDEX_HISTORY_KEY`: Nifty 50 closes (`date, close`), appended each run and backfilled with prices; `nifty_return(index_history, as_of, sessions=21) -> float | None` (None when the last value is > 2 sessions older than `as_of`).
  - `append_day(history: pd.DataFrame, day: pd.DataFrame, keep_days: int, gap_symbols: set[str], min_factor_dev: float = 0.02) -> tuple[pd.DataFrame, list[Adjustment], list[DataIssue]]` — `gap_symbols` = symbols whose comparison spans an unfilled session.
  - `fill_gaps(history, archive, calendar, upto: date, keep_days) -> tuple[pd.DataFrame, list[Adjustment], list[DataIssue], list[date]]` (last item = sessions that could not be fetched).
  - `load_history(store) -> pd.DataFrame` (empty frame with bhavcopy columns if absent); `save_history(store, df)`; `load_adjustments(store) -> list[Adjustment]`; `save_adjustments(store, list)`.
  - `backfill(archive: NseArchive, end: date, trading_days: int, calendar: Calendar) -> tuple[pd.DataFrame, list[Adjustment], pd.DataFrame]` (last = Nifty index history) — walks `calendar` sessions backwards, skips 404s (logged), then appends oldest → newest through `append_day`. The CLI writes the result as the first snapshot + `current.json` (Task 11's `runs.py`; until Task 11 exists, write the three files to `snapshots/{end}/backfill/` and the pointer directly).
  - CLI `mint backfill [--days 400] [--end D] [--local-store PATH]` (default store = S3 from env).

**Adjustment rule (spec §6.1 — decides correctness for every indicator and for the owner's lots):**
- Before appending day D, the history must contain every session between its last date and D (`Calendar.sessions_between`). `fill_gaps(history, archive, calendar, upto)` fetches missing sessions oldest → newest; a session the archive can't supply is recorded in `gaps`.
- For each symbol in `day`: `factor = day.prev_close / last stored close`. If `abs(factor − 1) ≤ min_factor_dev` → nothing. If a gap sits between the symbol's last stored date and D → **no inference**; emit `DataIssue(symbol, D, "price discontinuity across missing session")`.
- Otherwise `kind = "share_count"` if `factor` is within 1% of one of `SHARE_COUNT_FACTORS = {1/2, 1/5, 1/10, 2/5, 1/3, 2/3, 1/4, 4/5, 2, 5, 10}` (splits, bonuses 1:1/1:2/2:1/3:1/1:4, consolidations), else `kind = "other"`. Both kinds adjust stored `open, high, low, close, prev_close` × factor and `volume, deliv_qty` ÷ factor; only `share_count` adjusts owner lots later.
- `adjustments` are append-only and never trimmed.

- [ ] **Step 1: Write failing tests**
  - `test_local_store_roundtrip` and `test_s3_store_roundtrip` (moto): write then read returns same bytes; missing key → None.
  - `test_append_day_adds_rows`: history with 2 days for `AAA`, append day 3 → 3 rows, sorted by `(symbol, date)`.
  - `test_append_day_idempotent`: appending the same day twice → no duplicate `(symbol, date)` rows, values from the second call.
  - `test_split_adjusts_history`: stored `AAA` closes `[1000, 1010]`, volume `[100, 100]`; day 3 `prev_close = 505` (1:2 split) → stored closes `[500, 505]`, volumes `[200, 200]`, returns `[Adjustment("AAA", day3, 0.5, "share_count")]`.
  - `test_small_gap_not_adjusted`: `prev_close = 1005` vs stored `1010` (0.5%) → no adjustment.
  - `test_missing_session_no_inference`: stored up to Tue, Wed unfetchable, Thu `prev_close` = Wed's close (12% above Tue's) with `AAA in gap_symbols` → history unchanged, one `DataIssue`, no `Adjustment`.
  - `test_fill_gaps_fetches_missing`: stored up to Tue, archive has Wed → Wed appended before Thu, no issue.
  - `test_cash_dividend_no_change`: `prev_close` equals stored close on ex-dividend day → nothing.
  - `test_non_ratio_adjustment_is_other`: factor 0.93 with no gap → history adjusted, `kind == "other"`.
  - `test_rerun_after_split_idempotent`: append split day twice (second call on the already-adjusted history) → closes still `[500, 505, …]`, exactly one `Adjustment` recorded (dedupe on `(symbol, ex_date)`).
  - `test_nifty_return`: 22 closes ending 110 from 100 → `0.10`; last value 3 sessions stale → None.
  - `test_keep_days_trims`: `keep_days=3` with 5 dates → only the latest 3 dates remain.
  - `test_backfill_skips_404s`: fake archive returns None for one weekday → result has the other days, no error.
- [ ] **Step 2: Run** `uv run pytest tests/test_store.py tests/test_history.py -v` → FAIL.
- [ ] **Step 3: Implement** `store.py`, `history.py`, `backfill` command (Parquet via pyarrow).
- [ ] **Step 4: Run** tests → PASS. Live: `uv run mint backfill --days 30 --end 2026-11-27 --local-store ./data` → ~30 dates, ~2,800 EQ symbols. Print any adjustments found and spot-check one against public news of a split/bonus.
- [ ] **Step 5: Commit** `feat: store abstraction and adjusted price history with backfill`.

---

### Task 6: Indicators and feature table

**Files:**
- Create: `src/mint/indicators.py`, `src/mint/features.py`
- Test: `tests/test_indicators.py`, `tests/test_features.py`

**Interfaces:**
- Produces:
  - `ema(s: pd.Series, span: int) -> pd.Series` (`ewm(span, adjust=False)`); `rsi(close: pd.Series, n: int = 14) -> pd.Series` (Wilder, `ewm(alpha=1/n, adjust=False)`); `atr(high, low, close, n: int = 14) -> pd.Series` (Wilder on true range).
  - `compute_features(history: pd.DataFrame, as_of: date, industries: dict[str, str]) -> pd.DataFrame` indexed by `symbol`, one row per symbol that has a row on `as_of`, columns:
    `series, close, prev_close, pct_change, ema20, ema50, ema200, rsi14, atr14, atr_pct, vol_avg20, vol_multiple, deliv_pct, deliv_avg20, turnover_avg20_lacs, high20_prior, high55_prior, ret_1m, ret_3m, days_history, days_above_ema20, down_streak, industry`.
    Definitions: averages over the 20 sessions **before** `as_of` (so today's spike isn't in its own baseline); `high20_prior`/`high55_prior` = max high of the prior 20/55 sessions; `ret_1m` = close / close 21 sessions ago − 1, `ret_3m` 63 sessions; `ema200` NaN when `days_history < 200`; `days_above_ema20` = consecutive sessions **before** today with close > ema20; `down_streak` = consecutive sessions ending today with close < prev_close; `industry` from the dict, default `"Other"`.

- [ ] **Step 1: Write failing tests**
  - `test_ema_constant_series`: constant 100 → ema 100.
  - `test_rsi_all_up_is_100_all_down_is_0` (after warm-up).
  - `test_atr_known_values`: a 3-bar hand-computed example (state the TR values in the test).
  - `test_features_breakout_baseline_excludes_today`: 20 days volume 100, today 400 → `vol_avg20 == 100`, `vol_multiple == 4`.
  - `test_features_down_streak`: closes `…, 105, 103, 101` → `down_streak == 2`.
  - `test_features_short_history`: 50 sessions → `ema200` NaN, `days_history == 50`, `ret_3m` NaN.
  - `test_features_only_symbols_trading_today`: symbol absent on `as_of` is not in the index.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement** (vectorised groupby; must run on 2,800 × 400 rows in < 30 s). **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: indicators and per-symbol feature table`.

---

### Task 7: Owner inputs — holdings parsing, split adjustment, GitHub fetch

**Files:**
- Create: `src/mint/models.py`, `src/mint/inputs.py`
- Test: `tests/test_inputs.py`

**Interfaces:**
- Produces (`models.py`):
  - `Lot(symbol: str, buy_date: date, buy_price: float, quantity: int, stop_loss: float | None, notes: str)`
  - `Position(symbol: str, quantity: int, avg_price: float, first_buy_date: date, stop_loss: float | None, notes: str)`
  - `InputIssue(file: str, line: int, message: str)`
- Produces (`inputs.py`):
  - `parse_holdings(text: str, known_symbols: set[str]) -> tuple[list[Lot], list[InputIssue]]` — tolerates BOM, CRLF, blank lines, surrounding spaces, lowercase symbols (uppercased); `stop_loss`/`notes` optional; issues for unknown symbol, bad number/date, quantity ≤ 0, buy_date in the future.
  - `adjust_lots(lots: list[Lot], adjustments: list[Adjustment]) -> tuple[list[Lot], set[str]]` — for each lot, multiply `buy_price` and `stop_loss` by the product of `share_count` factors for that symbol with `ex_date > buy_date`; quantity ÷ product (rounded to int). Returns the symbols with an `other`-kind adjustment after a lot's buy date **on the latest session** (these become CHECK in Task 8).
  - `aggregate(lots: list[Lot]) -> list[Position]` — weighted-average price, summed quantity, earliest buy date, the **highest (tightest)** non-null owner stop (owner's decision), notes joined with `; `. `Position` also carries `lots_key: frozenset[tuple[date, float, int]]` (each lot's buy_date, adjusted price, quantity) and `latest_buy_date: date`.
  - `class GithubFiles(repo: str, ref: str, token: str, client: httpx.Client | None = None)` with `get(path: str) -> str | None` (GET `https://api.github.com/repos/{repo}/contents/{path}?ref={ref}`, `Accept: application/vnd.github.raw`).
  - `fetch_input(name: str, github: GithubFiles | None, store: Store, local_dir: Path | None) -> tuple[str | None, str]` returning `(text, source)` where source ∈ `"github" | "local" | "cache" | "missing"`. On GitHub success, writes `inputs/{name}` to the store as the last-good copy; on failure, reads that cache.

- [ ] **Step 1: Write failing tests**
  - `test_parse_phone_edited_file`: `"﻿symbol,buy_date,buy_price,quantity,stop_loss,notes\r\n tatapower ,2026-11-20,410.5,50,,results play\r\n\r\n"` → one Lot `TATAPOWER`, stop None, no issues.
  - `test_parse_header_only` → `([], [])`.
  - `test_parse_reports_bad_rows`: unknown symbol `TATAPOWR`, price `abc`, quantity `0` → 3 issues with correct line numbers, valid rows still returned.
  - `test_adjust_lots_after_split`: lot bought 2026-10-01 at 1000 × 10, stop 900; `share_count` factor 0.5 on 2026-11-01 → price 500, stop 450, quantity 20. Adjustment dated before buy_date → unchanged. An `other` adjustment → lot unchanged, symbol in the returned CHECK set.
  - `test_aggregate_tightest_owner_stop`: lots with stops 380 and 395 → position stop 395.
  - `test_aggregate_two_lots`: 10 @ 100 and 30 @ 200 → quantity 40, avg 175, first_buy_date = earlier.
  - `test_fetch_input_falls_back_to_cache`: GitHub mock 500 with cached `inputs/holdings.csv` in a LocalStore → returns cached text, source `"cache"`; GitHub success → source `"github"` and cache written.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: owner holdings input with split adjustment and GitHub fetch`.

---

### Task 8: Holding signals and verdicts, run state

**Files:**
- Create: `src/mint/holdings.py`, `src/mint/state.py`
- Modify: `src/mint/models.py`
- Test: `tests/test_holdings.py`, `tests/test_state.py`

**Interfaces:**
- Consumes: `Position`, feature row (Task 6), symbol's adjusted history slice.
- Produces:
  - `Signal(name: str, strength: Literal["exit", "strong", "warning", "partial"], reason: str)`
  - `HoldingVerdict(symbol: str, verdict: Literal["EXIT", "WATCH", "BOOK PARTIAL", "HOLD", "NO DATA", "CHECK"], signals: list[Signal], close: float | None, pnl_pct: float | None, stop: float | None, quantity: int, avg_price: float, previous_verdict: str | None)`
  - `holding_signals(pos: Position, f: pd.Series, sym_history: pd.DataFrame, nifty_ret_1m: float, industry_ret_1m: float, cfg: HoldingsConfig) -> tuple[list[Signal], float]` (returns signals and the stop used).
  - `decide(signals: list[Signal]) -> str` — `EXIT` if any `exit` or ≥ 2 `strong`; else `WATCH` if 1 `strong` or any `warning`; else `BOOK PARTIAL` if any `partial`; else `HOLD`. (WATCH outranks BOOK PARTIAL; the partial signal still shows in the reasons.)
  - This ordering is what satisfies the spec's anti-flip-flop rule: warnings alone can never produce EXIT, while a stop hit or 2 strong signals always does, the same day.
  - `evaluate_holdings(positions, features, history, nifty_ret_1m: float | None, industry_ret_1m: dict[str, float], cfg, previous: HoldingState | None, check_symbols: set[str], as_of: date) -> tuple[list[HoldingVerdict], HoldingState]` (`nifty_ret_1m` None → weak-vs-market skipped) — position missing from `features` → `NO DATA` with reason `"no price today — check the symbol"`.
  - `StopState(stop: float, anchor_date: date, lots_key: frozenset)`; `HoldingState(as_of: date, verdicts: dict[str, str], stops: dict[str, StopState])`; `HoldingState.to_json()/from_json()` — stored inside the run snapshot by Task 11 (no separate `state/latest.json`).
  - `ratchet_stop(pos: Position, computed: float, prev: StopState | None) -> StopState` — owner stop set → `StopState(owner_stop, …)` as is; no `prev` → computed with anchor = `first_buy_date`; `pos.lots_key` has a lot not in `prev.lots_key` (lot **added**) → reset: computed fresh with anchor = `pos.latest_buy_date`; lots only removed/reduced or unchanged → `max(prev.stop, computed)` keeping `prev.anchor_date`.
  - CHECK symbols from Task 7: verdict `CHECK` with reason `"price adjusted by NSE (not a split/bonus) — verify your lot"`; stop/max-loss signals suppressed that session, other signals still listed.

Signals (spec §7.4, thresholds from `HoldingsConfig`):
- **Stop** (`exit`): computed = `max(initial, trailing)` where initial = `avg_price − initial_atr_multiple × ATR on anchor_date` (or earliest available ATR) and trailing = `highest close since anchor_date − trailing_atr_multiple × atr14`; no ATR → `avg_price × (1 − max_loss_pct/100)`. The stop used = `ratchet_stop(...)`. Fires when `close < stop`.
- **Max loss** (`strong`): `pnl_pct ≤ −max_loss_pct`.
- **Trend break** (`strong`): `close < ema50`, or `close < ema20` and `days_above_ema20 ≥ short_ema_min_days_above`.
- **Distribution** (`strong`): `pct_change < 0`, `vol_multiple ≥ distribution_volume_multiple`, `deliv_pct > deliv_avg20` (skipped when delivery is NaN).
- **Consecutive falls** (`warning`): `down_streak ≥ consecutive_down_days`.
- **Weak vs market** (`warning`): `ret_1m` trails both Nifty and industry median by ≥ `weak_vs_market_pts` points.
- **Overextended** (`partial`): `rsi14 > overextended_rsi` or close > ema20 × (1 + `overextended_above_ema20_pct`/100).
- Each reason is a short sentence with the numbers, e.g. `"Closed ₹1,151.30, below its 50-day average ₹1,182.40"`.

- [ ] **Step 1: Write failing tests** (build feature rows by hand)
  - `test_stop_hit_is_exit` · `test_two_strong_is_exit` · `test_one_strong_is_watch` · `test_two_down_days_only_is_watch` (owner's rule) · `test_overextended_is_partial` · `test_watch_outranks_partial` · `test_healthy_is_hold`.
  - `test_owner_stop_overrides_computed`.
  - `test_trailing_stop_computed`: highest close 500, ATR 10 → trailing 475; initial 430 → computed 475.
  - `test_stop_never_moves_down_when_atr_rises`: prev stop 475, same high, ATR 20 → computed 460 → stop stays 475.
  - `test_new_lot_resets_anchor`: peak 600 on 2026-10-10, new lot bought 2026-11-20 at 520, highest since then 530, ATR 10 → stop reset to 505 (not 575), anchor 2026-11-20.
  - `test_selling_lot_keeps_stop`: lots_key shrinks → prev stop kept.
  - `test_check_verdict_suppresses_stop`: symbol in CHECK set with close below stop → verdict CHECK, not EXIT.
  - `test_short_history_fallback_stop`: ATR NaN, avg 100, max_loss 8 → stop 92.0; verdict still computed.
  - `test_missing_today_is_no_data`.
  - `test_delivery_nan_skips_distribution`.
  - `test_previous_verdict_carried`: previous `{"INFY": "WATCH"}` → `previous_verdict == "WATCH"`.
  - `test_holding_state_json_roundtrip`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: holding sell-signal checks and verdicts`.

---

### Task 9: Market screen — universe, buy setups, unusual activity, overview

**Files:**
- Create: `src/mint/screen.py`
- Modify: `src/mint/models.py`
- Test: `tests/test_screen.py`

**Interfaces:**
- Produces:
  - `filter_universe(features, cfg: UniverseConfig, surveillance: set[str]) -> pd.DataFrame` — series in `cfg.series`, `close ≥ min_close`, `turnover_avg20_lacs ≥ min_avg_turnover_lacs`, not in surveillance, `days_history ≥ min_history_days`.
  - `score_buy_setups(universe: pd.DataFrame, cfg: ScoringConfig) -> pd.DataFrame` — adds `score` (0–100, clipped) and `reasons` (list[str]); sorted by score desc then symbol asc (deterministic ties).
    - trend = `weights.trend × satisfied/available` over {close>ema20, close>ema50, close>ema200, ema50>ema200}; the two 200-day checks are *unavailable* (not failed) when `ema200` is NaN.
    - momentum = full weight if RSI in `rsi_healthy`, half if between `rsi_healthy[1]` and `rsi_overbought`, else 0.
    - relative strength = weight × mean(pct-rank of `ret_1m`, pct-rank of `ret_3m`, pct-rank of `ret_1m − industry median ret_1m`) within the universe (ranks NaN → 0). Industry median = sector comparison (stands in for the spec's sector index: avoids a hand-kept industry→index map; peers come from NSE's own industry list).
    - breakout = full weight if `close > high20_prior or close > high55_prior` and `vol_multiple ≥ breakout_volume_multiple`; 40% of weight on price breakout without volume.
    - accumulation = full weight if `deliv_pct > deliv_avg20`.
    - penalties: `pct_change > chase_gain_pct` → −`chase_penalty`; `atr_pct > max_atr_pct` → −`atr_penalty`.
  - `trade_levels(close: float, atr: float, cfg) -> tuple[float, float, float, float]` → `(entry_low=close, entry_high=close + entry_atr_band×atr, stop=close − stop_atr_multiple×atr, target=close + target_risk_multiple×(close − stop))`, all rounded to ₹0.05.
  - `BuyIdea(symbol, score, close, entry_low, entry_high, stop, target, reasons: list[str], industry)`; `top_buy_ideas(scored, n, cfg) -> list[BuyIdea]`.
  - `UnusualActivity(symbol, volume_multiple, deliv_pct, pct_change, industry)`; `scan_unusual(universe, cfg: UnusualConfig) -> list[UnusualActivity]` — `vol_multiple ≥ volume_multiple`, `deliv_pct ≥ min_deliv_pct`, `deliv_pct > deliv_avg20`; top `top_n` by volume multiple.
  - `MarketOverview(as_of, nifty_close, nifty_pct, advances, declines, strong_industries: list[str], weak_industries: list[str])`; `market_overview(features, universe, index_close: pd.DataFrame | None, as_of) -> MarketOverview` — advances/declines over EQ symbols; industries ranked by median `pct_change` (≥ 5 members, excluding `"Other"`), top 2 / bottom 2; Nifty fields None if index file missing.
  - `industry_returns(universe) -> dict[str, float]` (median `ret_1m`), used by holdings.

- [ ] **Step 1: Write failing tests**
  - `test_universe_filters_each_rule` (one excluded symbol per rule, one survivor).
  - `test_perfect_setup_scores_high`: all trend true, RSI 60, top ranks, breakout on volume, accumulation → score ≥ 95.
  - `test_chasing_penalised`: same with pct_change 9 → score lower by 15.
  - `test_short_history_trend_not_penalised`: ema200 NaN, close above ema20 & ema50 → trend component = full weight.
  - `test_ranking_deterministic_ties`: equal scores sort by symbol.
  - `test_trade_levels`: close 500, ATR 10 → `(500.0, 505.0, 480.0, 540.0)`.
  - `test_unusual_requires_delivery`: 4× volume with deliv 30% excluded; 4× with 60% above its avg included.
  - `test_market_overview_counts`: 3 up, 1 down → advances 3, declines 1; missing index → nifty fields None.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: universe filter, buy-setup scoring, unusual activity and market overview`.

---

### Task 10: Report and email

**Files:**
- Create: `src/mint/report.py`, `src/mint/templates/report.html.j2`, `src/mint/notify.py`
- Modify: `src/mint/models.py`
- Test: `tests/test_report.py`, `tests/test_notify.py`

**Interfaces:**
- Produces:
  - `DailyResult(as_of: date, market: MarketOverview, holdings: list[HoldingVerdict], buy_ideas: list[BuyIdea], top_setups: list[BuyIdea], unusual: list[UnusualActivity], warnings: list[str], input_issues: list[InputIssue])`
  - `subject_line(r: DailyResult) -> str` — `"Mint · Fri 27 Nov · 1 EXIT · 1 WATCH · 3 buy ideas"`; zero-count verdicts omitted; no holdings and no ideas → `"Mint · Fri 27 Nov · no actions"`.
  - `render(r: DailyResult) -> tuple[str, str, str]` → `(subject, html, text)`.
  - `send_email(subject, html, text, sender: str, recipient: str, client=None) -> str` (SES v2 `send_email`, returns MessageId).

Layout (spec §9): summary block first (≈40 lines on a phone): market line; YOUR HOLDINGS sorted EXIT, WATCH, NO DATA, BOOK PARTIAL, HOLD, each `verdict symbol pnl% first-reason` (+ `was WATCH` when changed); BUY IDEAS 1–5 with entry/SL/target; warnings. Then the full report: each holding with all signals, stop, qty, avg price; top 20 setups table with reasons; unusual activity; input issues; data warnings. Inline CSS only (email clients), colour-coded verdict badges, `₹` with Indian digit grouping (`₹1,15,130.00` style via a `inr(x)` helper). Footer: "Advisory only — for personal use. You make every decision."

- [ ] **Step 1: Write failing tests**
  - `test_subject_counts` (1 EXIT, 1 WATCH, 3 ideas) and `test_subject_no_actions`.
  - `test_html_summary_order`: EXIT holding appears before HOLD holding in HTML.
  - `test_verdict_change_shown`: previous WATCH → EXIT renders `was WATCH`.
  - `test_input_issues_rendered`: an InputIssue line number and message appear in both HTML and text.
  - `test_inr_format`: `inr(115130) == "₹1,15,130.00"`.
  - `test_send_email_ses` (moto SES v2 with verified identity) returns a MessageId.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS; also write a sample to `out/sample.html` and open it in Playwright at phone width (390 px) — summary readable, no horizontal scroll.
- [ ] **Step 5: Commit** `feat: HTML/text daily report and SES sender`.

---

### Task 11: Daily pipeline, polling, CLI `run`, end-to-end test

**Files:**
- Create: `src/mint/runs.py`, `src/mint/pipeline.py`
- Modify: `src/mint/cli.py`
- Test: `tests/test_runs.py`, `tests/test_pipeline.py`, `tests/fixtures/e2e/` (≈ 70 days of synthetic bhavcopies for 6 symbols, an index file, an industry list, a holdings.csv)

**Interfaces:**
- Consumes: everything above.
- Produces:
  - `@dataclass Deps(store: Store, archive: NseArchive, github: GithubFiles | None, local_inputs: Path | None, email: Callable[[str, str, str], str] | None, now: Callable[[], datetime], sleep: Callable[[float], None])`
  - `runs.py` (spec §9.1), on top of `Store` plus `create_if_absent(key, data) -> bool` and `put_if_match(key, data, etag: str | None) -> bool` (S3: `IfNoneMatch="*"` / `IfMatch`; LocalStore: `os.open(O_EXCL)` / compare-and-rename) — add both to `Store` in `store.py`:
    - `acquire_lock(store, as_of, run_id) -> bool` → `runs/{date}/lock.json`; False → exit 0 with log "another run holds the lock". `release_lock`. `--force-unlock` CLI flag deletes a stale lock.
    - `Pointer(date: date, prefix: str, previous_date: date | None, previous_prefix: str | None)`; `read_pointer(store) -> tuple[Pointer | None, str | None]` (with ETag) from `current.json`; `base_snapshot(pointer, as_of) -> str | None` = `pointer.prefix` if `pointer.date < as_of`, `pointer.previous_prefix` if `pointer.date == as_of` (rerun), error if `pointer.date > as_of`.
    - Snapshot `snapshots/{date}/{run_id}/` holds `history.parquet`, `adjustments.parquet`, `index_history.parquet`, `holding_state.json`; `publish_pointer(store, new: Pointer, etag) -> bool` (conditional; False → exit 1 "concurrent update").
    - `EmailRecord(status: Literal["sending", "accepted"], message_id: str | None, at: datetime)` at `runs/{date}/email.json`; `should_send(record, force) -> bool` = no record, or `sending` (ambiguous → resend), or `force`.
    - Also writes `ref/calendar.json` (`Calendar.to_json()`) at publish time.
  - `start_watchdog(deadline: datetime, now) -> threading.Timer` — at the deadline logs "hard deadline reached" and calls `os._exit(1)`.
  - `wait_for_bhavcopy(archive, as_of, poll_until: datetime, interval_s: float, now, sleep) -> bytes | None`
  - `run_daily(as_of: date, deps: Deps, base_cfg: Config) -> int` (exit code).
  - CLI `mint run [--date D] [--local-store PATH] [--local-inputs DIR] [--no-email] [--out FILE] [--write] [--resend] [--force-unlock]`; default date = today in `Asia/Kolkata`; env vars as in Task 3. **Diagnostic mode:** when `--date` ≠ today IST against the S3 store and `--write` is absent, the run is read-only — no lock, snapshot, pointer, email record or `ref/calendar.json`; report saved under `diagnostics/{date}-{run_id}.html`; email only with `--resend`, subject prefixed `[DIAGNOSTIC]`.

Flow: start watchdog → load config (GitHub `config.yaml` → cache → packaged default; invalid YAML → default + warning) → not a session: log, return 0 (no lock, no writes) → `acquire_lock` (False → return 0) → if `not calendar.has_year(as_of.year)`: warning "holiday list missing for {year}" → wait for bhavcopy until `poll_until_ist`; none → return 2 → read pointer; load base snapshot → `fill_gaps` + `append_day` (+ index history) → fetch industry list (cache `ref/industries.csv`), index close, surveillance; every failure → warning per spec §6.2 table → features → universe, scoring, unusual, overview → holdings: fetch/parse/`adjust_lots`/aggregate/evaluate against the base snapshot's `HoldingState` (the previous **session**) → render → write snapshot → save `reports/{date}.html` → email: `should_send` → write `sending` → SES → write `accepted` + message id (skip with `--no-email`) → `publish_pointer` → release lock → return 0. Any exception → log traceback, release lock, return 1 (pointer untouched).

- [ ] **Step 1: Write failing tests**
  - `test_e2e_local_run`: LocalStore + local inputs + fake archive over the fixtures, `email` captured → returns 0; captured subject starts with `"Mint · "`; `reports/<date>.html` exists; holdings section contains the fixture's holding.
  - `test_rerun_same_day_idempotent`: run twice → history row count unchanged; one report file; **one** email sent (second run sees `accepted`); second run's `previous_verdict` comes from the previous session, not the first run.
  - `test_concurrent_start_second_exits`: lock pre-created → returns 0, no fetch, no email.
  - `test_crash_between_writes_keeps_pointer`: fake store raises after the snapshot write, before `publish_pointer` → returns 1; `current.json` still points at the previous snapshot; the next run builds from it.
  - `test_ambiguous_send_resends_once`: `email.json` = `sending`, no id → rerun sends, record becomes `accepted`.
  - `test_ses_failure_records_no_acceptance`: SES raises → return 1, record stays `sending`, pointer not published.
  - `test_diagnostic_run_is_read_only`: `--date` in the past against S3 without `--write` → store keys unchanged except `diagnostics/…`; no email record.
  - `test_extra_session_runs` and `test_missing_year_warns`.
  - `test_degraded_sources`: index file missing with 1-day-old index history → weak-vs-market still computed; surveillance missing → buy ideas present + banner text; industry list missing with no cache → warning, all industries "Other".
  - `test_holiday_exits_quietly`: date in `holidays` → 0, no email, no fetch, no lock.
  - `test_missing_bhavcopy_returns_2`: archive always None, fake clock advanced by `sleep` past `poll_until` → 2, polled every 15 min.
  - `test_optional_sources_become_warnings`: index and industry fetch fail → 0, warnings mention both.
  - `test_bad_holdings_row_reported_not_fatal`.
  - `test_unhandled_error_returns_1`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** full suite `uv run pytest` → all PASS.
- [ ] **Step 5: Verify live locally:** `uv run mint backfill --days 400 --end 2026-11-27 --local-store ./data` then `uv run mint run --date 2026-11-27 --local-store ./data --local-inputs . --no-email --out out/2026-11-27.html` → exit 0, run < 2 min, sensible ideas (spot-check 2 against a chart).
- [ ] **Step 6: Commit** `feat: daily pipeline orchestration and run command`.

---

### Task 12: OWNER CHECKPOINT B — go live

- [ ] **Step 0 (privacy gate — nothing below until this passes):** Owner switches `ryandam9/Mint` to **private** and sets `master` as the default branch. Verify: `curl -s -o /dev/null -w '%{http_code}' https://api.github.com/repos/ryandam9/Mint/contents/holdings.csv` → `404` (unauthenticated). Set `github_repo = "ryandam9/Mint"`, `github_ref = "master"` in `terraform.tfvars`; after deploy, the run log line `inputs: holdings.csv from github ryandam9/Mint@master` confirms the ref.
- [ ] **Step 1:** Builder finds the current ASM/GSM list URL on `nsearchives.nseindia.com` (owner may need to copy it from the NSE website in a browser); set `run.surveillance_url` default in `config.yaml` or leave unset (report warns). Commit.
- [ ] **Step 2:** Owner adds NSE 2026–2027 trading holidays (and any announced special sessions to `extra_sessions`) to `config.yaml`, and real lots to `holdings.csv` on `master` (via GitHub app) — only after Step 0.
- [ ] **Step 3:** Owner creates the fine-grained GitHub token (read-only, `Contents: read`, repo `ryandam9/Mint` only) and stores it: `aws ssm put-parameter --name /mint/github_token --type SecureString`.
- [ ] **Step 4:** Owner deploys the image, runs one-off `["backfill","--days","400"]` on Fargate (expect ~10 min), then one-off `["run"]` → email arrives in the inbox (not spam).
- [ ] **Step 5: Alert drills** (each must produce exactly the expected email):
  - Crash: one-off `["probe","--date","2026-11-29"]` (a Sunday, no file → exit 2) → SNS "exit code 2".
  - Failed startup: one-off run with a non-existent image tag (`--overrides` container image `…:does-not-exist`) → SNS naming `TaskFailedToStart` / CannotPullContainer.
  - No invocation: with the schedule still disabled on a session day, invoke `mint-check-delivery` manually (Lambda console "Test") after 22:30 IST → "no report delivered for {date}".
  - Task ran but no email: one-off `["run","--no-email","--write"]` on a session day, then invoke the check → alert fires (no `accepted` record).
  - Quiet holiday: invoke the check with a date in `holidays` (test event `{"date": "YYYY-MM-DD"}`, supported by the handler) → no email.
- [ ] **Step 6:** Set `schedule_enabled = true`, `terraform apply`. Next session at 19:00 IST the report arrives unattended. Commit `docs: go-live notes` in `infra/README.md`.
