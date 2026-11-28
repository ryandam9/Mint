# Mint — NSE Daily Stock Advisor: Design

Date: 2026-11-28
Status: Draft for owner review

## 1. Intent

The owner trades NSE India equities and makes buy/sell decisions **daily** (no
fixed holding period — they sell when a holding keeps weakening, and buy when
something is likely to rise). They want an **advisor**, not a trading bot: every
trading evening it tells them what is happening, what to do about the stocks
they hold, and what is worth buying next session — each with reasoning they can
check. The owner always makes the final decision and places orders themselves.

Success looks like: an evening message the owner actually reads and trusts, that
catches deteriorating holdings early, surfaces a handful of good setups, and —
over a few months — has a track record that shows whether it deserves trust.

## 2. Goals, non-goals, anti-goals

**Goals**
- Run automatically every NSE trading day after market close.
- **Track A:** screen the entire NSE equity universe (~2,000+ stocks) with
  deterministic rules; check every holding for sell/exit signals.
- **Track B:** AI deep research on a small daily focus list (holdings, owner's
  focus list, up to 8 auto-picks).
- Deliver the report by email (HTML, via AWS SES): a scannable summary at
  the top, full detail below.
- Log every suggestion and measure its outcome (scorecard).

**Non-goals (v1)**
- Intraday signals, live prices, or alerts during market hours.
- Placing orders or any broker integration (holdings are entered manually).
- F&O, options, SME platform, ETFs, mutual funds, bonds.
- Tax / P&L accounting beyond simple unrealised gain/loss per holding.
- Multiple users.

**Anti-goals (failure even if it "works")**
- **Flip-flopping:** telling the owner Buy one day and Sell the next on noise.
- **Invented facts:** the AI quoting prices, dates or numbers that did not come
  from data/sources it was given.
- **Noise:** a message so long the owner stops reading it.
- **Silent failure:** a day with no report and no explanation.
- **Distribution:** this is for the owner's personal use only. Publishing its
  recommendations to others would fall under SEBI Research Analyst rules; the
  report must not be shared publicly and the repo must stay private.

## 3. Approaches considered

| Approach | Trade-off | Decision |
|---|---|---|
| **A. Fixed rule pipeline, AI only for judgement** | Cheap, repeatable, backtestable; only finds setups the rules describe | **Chosen** for the whole universe and holding checks |
| **B. Free-roaming AI research agent with tools** | Flexible, can notice unusual things; costly and non-repeatable at 2,000 stocks | **Chosen** for a small daily focus list only |
| C. ML price-prediction model | Short-horizon predictors overfit and cannot explain themselves — defeats the advisor purpose | Rejected |

The owner chose **A + B combined**: A covers everything cheaply every day; B goes
deep where money is at stake or where A found something.

## 4. How it runs

**Where:** AWS, as a scheduled **ECS Fargate task**, following the same
pattern the owner already runs in their separate `stocks-public` project —
which is reference only. **Mint is fully self-contained:** its own repo, image,
ECR repository, ECS cluster, VPC, S3 bucket, SES identity, alarms and
Terraform. Nothing is shared with `stocks-public`; code and Terraform patterns
may be copied from it, never referenced.

- **Schedule:** EventBridge Scheduler, `cron(0 19 * * ? *)` — **every day** —
  in timezone `Asia/Kolkata`. The task itself decides whether today is an NSE
  session and exits in seconds when it is not. Running daily (not Mon–Fri)
  covers special sessions such as Saturday sessions and Muhurat trading; the
  extra weekend launches cost almost nothing.
- **Network:** dedicated VPC, public subnets, task gets a public IP,
  egress-only security group (HTTPS out, no ingress). **No NAT Gateway**
  (~$40+/month — explicitly ruled out on cost). S3 via a free gateway endpoint.
- **Sizing:** small (0.5 vCPU; memory from measured peak with headroom). The
  run is network-bound, not compute-bound.
- **Region:** **`ap-southeast-2` (Sydney)** — owner's decision. All Mint AWS
  resources (including the SES identity) live there. NSE archive downloads
  were verified from a non-AWS cloud host on 2026-11-28 (§6); the first build
  step re-confirms from a Fargate task in Sydney.
- **Cost ceiling:** AWS spend should stay in the low single-digit USD per
  month. Avoid anything always-on or per-hour (NAT, EFS, load balancers,
  Secrets Manager — use SSM Parameter Store SecureString, which is free).
- Must also run locally (`docker run` or plain Python) for debugging.

**Exchange calendar:** a session is a weekday that is not in `holidays`, or
any date in `extra_sessions` (both lists in `config.yaml`, owner-maintained
from NSE circulars). The same calendar drives the daily run, backfill and the
missed-report check. If the calendar has no entries for the current year, the
run proceeds on weekdays and the report warns that the holiday list needs
updating.

**Holidays / late data:** if NSE's end-of-day file is not yet published, the
task polls inside the same run (every 15 minutes until 21:30 IST, which also
covers a late special-session close). On a non-session day it exits quietly
without a report. If data is still missing after polling on a session day, the
task exits with code 2, which raises a failure alert.

**Bounded runtime:** every network call has a timeout (30 s), and a watchdog
hard-kills the process at 23:00 IST, so no stage can hang indefinitely.

**Daily flow**

```
1. Fetch data      EOD prices + delivery for all stocks, index closes,
                   surveillance lists, corporate announcements/events
2. Update history  append today to stored price history (split/bonus adjusted)
3. Track A         universe filter → buy-setup scoring → unusual-activity scan
                   → holdings sell-signal check
4. Focus list      holdings + owner focus file + top 5 buy setups
                   + up to 3 unusual-activity stocks (deduped)
5. Track B         AI deep research note per focus stock
6. Report          HTML email via SES; archived copy to S3
7. Scorecard       log today's suggestions; evaluate older ones
```

## 5. Owner inputs

The owner edits these by hand. **Home:** the `Mint` GitHub repo, edited from
the GitHub website/app (easy from a phone). **The repo must be private before
any real holdings are entered** (owner's decision, 2026-11-28: it was public
at review time, with `claude/clever-keller-9xsxtz` as its default branch). The
owner switches it to private and sets `master` as the default branch; go-live
verifies that an unauthenticated request for `holdings.csv` returns 404.
Committed sample files stay synthetic. The repo and ref the task reads are
explicit deployment inputs (Terraform variables), not hard-coded. The task reads
them at run time through the GitHub API using a fine-grained **read-only**
token stored in SSM Parameter Store — so editing holdings never needs an image
rebuild, and the task can never write to the repo. If the fetch fails, the run
uses the last copy it saved to S3 and says so in the report.

**`holdings.csv`** — one row per purchase lot:

| column | required | example | notes |
|---|---|---|---|
| symbol | yes | `TATAPOWER` | NSE symbol |
| buy_date | yes | `2026-11-20` | |
| buy_price | yes | `410.50` | per share, ₹ |
| quantity | yes | `50` | |
| stop_loss | no | `385` | owner's own stop; overrides computed stop if set |
| notes | no | `results play` | passed to Track B as context |

Multiple rows for the same symbol are separate lots, combined into a weighted
average for analysis (one position per stock; see §7.4 for stops). When the owner sells, they delete or reduce the row.

**`watchlist.csv`** — owner's focus list: `symbol, notes`. Always gets deep
research.

**`config.yaml`** — all thresholds below, so the owner can tune without code
changes.

Invalid rows (unknown symbol, bad number) are reported in the daily message,
never crash the run.

## 6. Data sources

| Data | Primary | Fallback | Required? |
|---|---|---|---|
| EOD prices, volume, **delivery %**, all stocks | NSE CM bhavcopy from NSE archives (full bhavcopy incl. delivery; note NSE moved to the UDiFF format in 2024 — builder to confirm current file names) | yfinance `.NS` for gaps | **Yes** — no report without it |
| Price history backfill (~400 trading days) | Past bhavcopies, one-time download | yfinance | Yes |
| Split / bonus adjustment | NSE's own adjusted `PREV_CLOSE` in the bhavcopy (rules in §6.1); BSE corporate actions to confirm where reachable | — | Yes — indicators must not see fake crashes on split days |
| Nifty 50 index history | NSE index close file in archives (old dates verified available), stored as history | — | No — weak-vs-market check skipped with a warning when missing |
| Stock → industry mapping | NSE Nifty Total Market list (`ind_niftytotalmarket_list.csv`, ~750 stocks, verified) | last cached copy | No — stocks not on it count as "Other" |
| ASM / GSM surveillance lists | NSE downloads | previous day's list | No — warn if stale |
| Corporate announcements, board meetings, results dates | NSE corporate announcements & event calendar | BSE announcements (map via ISIN) | No — warn if unavailable |
| News | Claude's web search (Track B); Google News RSS per company | — | No |

**Reachability test (2026-11-28, from a non-AWS cloud container):** the full
bhavcopy with delivery % (`sec_bhavdata_full_DDMMYYYY.csv`), the UDiFF
bhavcopy, a year-old bhavcopy, the index close file and `EQUITY_L.csv` all
downloaded from `nsearchives.nseindia.com` (HTTP 200, < 1.2 s, no throttling
over consecutive requests). `www.nseindia.com` (site and JSON APIs, incl.
corporate announcements) refused (403 / redirect). The ASM list URL tried was
wrong (404) — correct URL to be found during build.

**Known risk:** NSE's website blocks automated and cloud traffic (the owner
has already seen NSE reject scripted downloads from home). The archive files
are sometimes reachable with browser-like headers and a session cookie, but the
JSON APIs (announcements) often refuse cloud IPs such as AWS. Also measured in
the owner's other project: yfinance answers AWS egress ~17× slower than a home
connection (a full NSE fetch ≈ 30 min on Fargate) — acceptable as a fallback,
but another reason to prefer the single bhavcopy file.
Rule: **every source except the bhavcopy is optional**; the report lists any
source that failed. Plan 1 has no price fallback: no bhavcopy → exit 2 and an
alert. The yfinance fallback below arrives in Plan 2.

### 6.1 Split / bonus detection
NSE sets `PREV_CLOSE` on an ex-date to the *adjusted* previous close; on a
normal day it equals the prior session's close exactly (verified on
2026-11-27: 0 of 2,783 EQ symbols differed by more than 2%). Rules:
- Infer an adjustment **only when the stored history has no missing session**
  for that symbol's comparison. Missing sessions are filled from NSE's archive
  first. If they can't be filled, no inference is made, and any mismatch is a
  data-quality warning.
- A mismatch whose factor matches a clean share-count ratio (splits 1:2, 1:5,
  1:10, 2:5; bonuses 1:1, 1:2, 2:1, 3:1, 1:4; consolidations 2:1, 5:1, 10:1,
  within 1%) is a **confirmed share-count change**. It adjusts the stored
  history *and* the owner's lots (price, stop, quantity).
- Any other mismatch (rights issue, special dividend, unknown) adjusts the
  stored history only, so indicators stay continuous. Affected holdings are
  marked **"CHECK — price adjusted by NSE, verify your lot"** and cannot be
  EXIT on stop/loss signals until the next session, when the owner can correct
  the file.
- Adjustment records are kept forever (not trimmed with the price window), so
  lots bought before the window are still adjusted correctly.

### 6.2 What still runs on degraded data
| Missing | Effect |
|---|---|
| Bhavcopy (after polling) | No report; exit 2 → alert. (Plan 2: yfinance fallback without delivery rules) |
| Delivery % for a stock (e.g. `BE` series) | Accumulation scores 0; Distribution and Unusual-activity checks skipped for it |
| Today's index file | Nifty line shows "n/a"; weak-vs-market uses index history if the last value is ≤ 2 sessions old, else skipped |
| Industry list | Last cached copy; with no cache all stocks are "Other" → the industry-relative part of the score is dropped and re-weighted, and weak-vs-market uses Nifty only |
| ASM/GSM lists | Buy ideas still shown, under a banner: "surveillance lists not checked — verify ASM/GSM before buying" |
| Owner input files (GitHub down) | Last cached copy; report says so |

**If the bhavcopy itself is blocked from AWS:** first build step is a
reachability check from a Fargate task. If it fails on a given day, the run falls back
to yfinance prices and runs Track A **without the delivery-based rules**
(Accumulation, Unusual activity, Distribution), stating this clearly in the
report. If it is blocked consistently, the builder stops and comes back to the
owner to choose another place to run it (e.g. the owner's own computer on a
schedule) — that choice is the owner's.

## 7. Track A — whole-market rules

All thresholds live in `config.yaml`; values below are starting defaults.

### 7.1 Universe filter
Keep a stock only if:
- series `EQ` (excludes `BE`/trade-to-trade, SME, others)
- close ≥ ₹20
- 20-day average traded value ≥ ₹2 crore
- not on ASM/GSM lists
- at least 60 trading days of history (stocks with < 200 days are scored
  without 200-day indicators)

Expected survivors: roughly 600–900.

### 7.2 Buy-setup score (0–100)
Weighted components (weights are the builder's starting call, tuned via backtest):
- **Trend:** close above 20/50/200-day EMAs; 50-EMA above 200-EMA.
- **Momentum:** RSI(14) in a healthy 50–70 band; penalise > 75 (overbought).
- **Relative strength:** 1-month and 3-month return percentile vs universe,
  and 1-month return vs the **median of the stock's industry peers** (decided
  2026-11-28 in place of sector indices: no hand-kept industry→index map; the
  report and the backtest use the same benchmark).
- **Breakout:** close above its 20- or 55-day high on volume ≥ 1.5× 20-day avg.
- **Accumulation:** delivery % above the stock's own 20-day average.
- **Penalties:** today's gain > 8% (chasing), ATR% extreme, results/board
  meeting within the next 3 trading days (flagged, not excluded).

Output: top 5 → buy ideas (and focus list); top 20 listed in full report.
Each idea carries a suggested **entry zone**, **stop-loss** (e.g. entry − 2×ATR
or below recent swing low) and **target** (e.g. ≥ 2× risk).

### 7.3 Unusual activity scan
Volume ≥ 3× 20-day average **and** delivery % ≥ 50% (and above its own norm).
Top 3 by volume multiple → focus list. These are "something real is
happening" stocks, not necessarily buys.

### 7.4 Holdings check (every holding, every day)
Signals, each with a plain reason string:

| Signal | Default rule | Strength |
|---|---|---|
| Stop hit | close < stop (see stop rules below) | **Exit on its own** |
| Max loss | unrealised loss ≥ 8% | strong |
| Trend break | close below 50-EMA (or below 20-EMA after being above it 10+ days) | strong |
| Distribution | down day on volume ≥ 1.5× avg with above-normal delivery % | strong |
| Consecutive falls | ≥ 2 consecutive down closes (owner's own rule) | warning |
| Weak vs market | 1-month (21-session) return trails both the Nifty 50 and the industry median by ≥ 5 pts | warning |
| Overextended | RSI > 80 or > 15% above 20-EMA | "consider booking partial profit" |
| Negative news/event | from Track B | strong |

**Stop rules (owner's decision, 2026-11-28: ratchet, whole position):**
- One stop per stock (the aggregated position), **it only ever moves up**,
  persisted between runs.
- If any lot has an owner `stop_loss`, the **tightest (highest)** owner stop
  is the position's stop, used as is.
- Otherwise computed stop = max(initial stop, trailing stop), where initial
  = average price − 2×ATR at the anchor date, and trailing = highest close
  since the anchor − 2.5×ATR. The stored stop = max(yesterday's stored stop,
  today's computed stop).
- **Anchor** = the earliest buy date. When the owner **adds** a lot, the stop
  resets and the anchor moves to the new lot's buy date, so an old peak can't
  trigger an instant exit. Removing or reducing lots (selling) keeps the stop.
- With no ATR yet (very new listing): stop = average price × (1 − max loss %).

Verdict per holding:
- **EXIT** — stop hit, or ≥ 2 strong signals
- **WATCH** — 1 strong signal, or warnings only (e.g. 2 down days)
- **BOOK PARTIAL** — overextended / target reached
- **HOLD** — nothing material
- **NO DATA** — holding has no price today (typo, suspension, symbol change)
- **CHECK** — unexplained NSE price adjustment (§6.1)

**Anti-flip-flop rule (applies to warnings, never delays a real exit):**
EXIT is issued the same day whenever its conditions are met (stop hit, or ≥ 2
strong signals). The rule only stops warnings alone from producing reversals:
a stock suggested as a buy within the last 5 trading days can go to WATCH but
not EXIT on warning signals alone — only a stop hit, ≥ 2 strong signals, or a
Track B thesis-breaking event makes it EXIT. Each verdict change in the report
states what changed since the previous day.

### 7.5 Combining Track A and Track B
The final holding verdict is computed **after** Track B (pipeline step 5),
not in step 3; step 3 produces the Track A signals.
- A Track B verdict of `REDUCE` or `SELL` that cites a specific negative event
  (e.g. bad results, downgrade, regulatory action, promoter selling) counts as
  **one strong signal**. On its own it cannot trigger EXIT; together with one
  Track A strong signal it does.
- The summary line shows the single final verdict; if the AI disagrees it is
  appended, e.g. `HOLD · AI: REDUCE (med)`.
- Buy ideas: if Track B says `AVOID` on a top-5 setup, it moves off the
  summary buy list (the next-ranked setup that Track B did not reject takes
  its place, if researched) and stays in the full report with the AI's reason.
- The scorecard logs the final verdict and, separately, the Track A-only and
  Track B-only verdicts, so each track's accuracy can be measured.

## 8. Track B — deep research agent

**Daily focus list** = holdings + `watchlist.csv` + top 5 buy setups + up to 3
unusual-activity stocks, deduplicated. Soft cap 25 stocks (configurable);
priority when over cap or over budget: holdings > watchlist > buy setups >
unusual activity.

**Per stock**, a Claude-based agent with tools:
- `price_summary` — Track A's computed facts for the stock (prices,
  indicators, signals, holding P&L). **The only allowed source of numbers about
  price.**
- `announcements` / `upcoming_events` — from section 6 sources.
- `previous_note` — its last note on this stock (memory, to say what changed).
- web search / web fetch — news, results, management commentary, sector news.

**Output** (structured JSON, rendered into the report):
- verdict: `BUY` / `ACCUMULATE` / `HOLD` / `REDUCE` / `SELL` / `AVOID`
- confidence: low / medium / high
- thesis (2–4 bullets), key risks, catalysts with dates
- entry zone / stop / target for buy-side verdicts (anchored to Track A levels)
- "what changed since last note"
- sources (URLs) for every news claim

**Guardrails:** cite sources for claims; never state a price, date or figure
not present in tool results; max tool calls and tokens per stock; a daily
total spend cap (default **$1/day, ~$25/month**, configurable; the owner
also sets a monthly limit in the Anthropic Console as a backstop) — when hit, remaining lower-priority
stocks get Track A output only, noted in the report. Model is configurable;
the builder picks defaults balancing cost and quality (e.g. a cheaper model for
auto-picks, stronger model for holdings).

## 9. The report

**One HTML email per trading day**, sent by the task itself via SES (with a
plain-text alternative).

- **Subject carries the headline**, so the inbox list alone is useful:
  `Mint · Fri 28 Nov · 1 EXIT · 1 WATCH · 3 buy ideas`
- **Top of the email = the summary** (must be readable on a phone without
  scrolling far; ~40 lines), like the sketch below.
- **Below it = the full report:** market overview, every holding with all
  signals and its full Track B note, top 20 setups, unusual activity, upcoming
  events, track record, data warnings. Colour-coded verdicts, tables, source
  links.
- An archived copy of each report is written to S3
  (`reports/YYYY-MM-DD.html`); the inbox is the everyday archive.

**Sending identity:** a Mint-owned SES domain identity (e.g. a subdomain of
the owner's domain) with Easy DKIM, managed by Mint's Terraform, so mail is
DMARC-aligned and does not land in spam. Recipient verified while the account
is in the SES sandbox (sending only to the owner, the sandbox is sufficient).

```
Mint — Fri 28 Nov
Nifty 24,310 (+0.6%) · Adv/Dec 1,240/780 · Strong: Power, PSU Bank · Weak: IT

YOUR HOLDINGS
🔴 EXIT   INFY   −6.2%  3 down days, broke 50-EMA on 2× vol, IT weak
🟡 WATCH  TATAPOWER +3.6% 2 down days; trend intact, stop ₹398
🟢 HOLD   HDFCBANK +1.1%
💰 PARTIAL BEL   +18%  RSI 82, 16% above 20-EMA

BUY IDEAS (next session)
1. XYZ  breakout on 2.4× vol · entry 512–520 · SL 488 · T 580 · AI: BUY (med)
...
⚠️ Events next 7 days: TATAPOWER results Wed
ℹ️ Data: NSE announcements unavailable today (used BSE)
(full report continues below)
```

**Failure alerts** (rare, so kept on a separate path from the daily report):
- Task exits non-zero, **or fails to start** (no container exit code, e.g.
  `TaskFailedToStart`) → EventBridge rule on ECS task state change → SNS email
  naming the task, exit code and stopped reason.
- Scheduler can't launch the task → its dead-letter queue → CloudWatch alarm →
  SNS.
- **Missed report:** an independent check at **22:30 IST every day** (a small
  Lambda on its own schedule, free tier) reads the session calendar. On a
  session day with no *recorded SES acceptance* for that date, it alerts. This
  catches a disabled schedule, a task that never started, a hang and a lost
  email. Non-session days stay quiet.
- Keep the alarm count small (each costs ~$0.10/month).

### 9.1 Run safety (retries, reruns, partial failures)
- **One run per date at a time:** a run takes a date-scoped lock in S3 using a
  conditional create. A second concurrent start exits without doing anything.
- **Consistent state:** each run writes its outputs (price history,
  adjustments, index history, holding state) under a snapshot prefix for its
  date. Only at the end does it switch a single `current` pointer, with a
  conditional update. A crash mid-run leaves the previous snapshot in force.
- **Reruns compare with the previous completed session**, never with an
  earlier run of the same date.
- **Email recorded:** before sending, the run records "sending". After SES
  accepts, it records the message ID. A rerun with an accepted record does not
  send again (unless forced). An ambiguous "sending" record with no ID (crash
  or timeout during the call) is resent: a rare duplicate is preferred over a
  missed report.
- **Diagnostic runs can't touch production:** runs for a past date, or
  `probe`, are read-only unless explicitly told to write. Their reports go
  under `diagnostics/` and never count as delivery.

## 10. Scorecard

Every suggestion (buy ideas, EXIT/WATCH/PARTIAL verdicts, Track B verdicts) is
appended to the scorecard in S3 (`scorecard/suggestions.csv`) with date, symbol, type, close price,
stop, target, source track. Each day the bot evaluates suggestions 5, 10 and 20
trading days old: return, return vs Nifty, whether target or stop was hit first.
The daily report carries a one-line rolling summary; the full report has the
table.

**Scorecard rules (fixed before any data is collected, so results reflect
trades the owner could actually have made):**
- Buy ideas are entered at the **next session's open**. If that open is above
  the entry zone's top, the idea is **unfilled** and is counted separately,
  never as a win or loss. If the open is below the stop, it is filled and
  immediately stopped.
- If a later session's range crosses **both stop and target**, the **stop is
  assumed to hit first** (conservative).
- EXIT/WATCH verdicts are measured from the next session's open, i.e. "what
  would have happened if you acted next morning".
- The backtest uses a **point-in-time universe** (filters applied with data as
  of each past date), and uses **separate tuning and evaluation periods**:
  weights are picked on the earlier period and reported on the later one. Separately, a **backtest command** runs Track A rules over the stored
history so thresholds can be tuned before trusting them.

## 11. Storage & secrets

- **GitHub `Mint` repo (private):** code, Terraform, `holdings.csv`,
  `watchlist.csv`, `config.yaml`. Owner-edited; the task only reads the three
  input files via API.
- **Mint's own S3 bucket (versioned, with noncurrent-version expiry):** dated
  snapshots behind a `current` pointer (§9.1), run records (lock, email
  record), price history (Parquet, rolling ~400 trading days), index history,
  adjustment records (kept forever), reference data (sector map,
  surveillance lists), research notes (for `previous_note`), last-good copy of
  owner inputs, reports, scorecard. Unlike the stateless `stocks-public`
  design, Mint is **stateful**: history, notes and scorecard accumulate, so
  versioning is what protects against a bad run overwriting good state.
- **SSM Parameter Store (SecureString):** `ANTHROPIC_API_KEY`, GitHub
  read-only token. Injected into the task as secrets.
- Repo must be **private** before real holdings are entered (§5).
- Image built and pushed to Mint's ECR; deploy flow (manual script vs CI) is
  the builder's call.

## 12. Constraints

- Python 3.12; Terraform for all AWS resources. Run should finish within
  ~45 min (Fargate bills wall-clock; yfinance fallback is slow from AWS).
- Free data only. Paid services: Claude API (~$25/month cap) and AWS (low
  single-digit USD/month). No NAT Gateway or other always-on resources.
- Deterministic Track A: same inputs → same output; covered by tests using
  fixture bhavcopy files.
- Personal use only (see anti-goals).

## 13. Decided by the owner
- Daily run, after market close; decisions are daily, no fixed horizon.
- Whole NSE universe scanned every day.
- Advisor only — owner decides and trades.
- Holdings entered manually in a file; no broker integration.
- Approach A for everything + approach B deep research for a focus list.
- Focus list = holdings + owner's list + auto-picks (top 5 setups + up to 3
  unusual-activity stocks).
- AI via the **Claude API**, paid with prepaid credits (not a chat
  subscription).
- Runs on **AWS ECS Fargate**, no NAT Gateway, minimal spend; report by
  **email via SES** (no Telegram).
- **AWS region `ap-southeast-2` (Sydney).**
- **Repo goes private** before real holdings are entered; `master` is the
  default branch (2026-11-28, after review).
- **Stops ratchet on the whole position**; adding a lot resets the anchor; the
  tightest owner stop applies (2026-11-28, after review).
- **Everything lives in Mint.** `stocks-public` is reference only — copy
  patterns, share nothing.

## 14. Builder's calls (proposed by Claude, owner may override)
- 19:00 IST schedule.
- Owner inputs stay in the GitHub repo, read via a read-only token.
- SSM Parameter Store instead of Secrets Manager (free).
- Claude spend cap $1/day (~$25/month).
- Email layout: headline in subject, summary on top, full report below.
- Changes after the 2026-11-28 review (`docs/superpowers/reviews/`): split
  detection rules (§6.1), degraded-data behaviour (§6.2), industry-median
  benchmark (§7.2), daily session-aware schedule and calendar (§4), run safety
  (§9.1), missed-report check (§9), scorecard fill rules (§10).
- All filter/score/signal thresholds and weights in §7 (starting defaults).
- Holding verdict scheme and anti-flip-flop rule (warnings only; never delays EXIT).
- Track A/B combination rules (§7.5): AI negative verdict = one strong signal.
- Fallback when bhavcopy is blocked: yfinance without delivery rules; escalate
  to owner if persistent.
- S3 as Mint's state store (history, notes, scorecard, reports).
- Scorecard and backtest.

## 15a. Prior art to borrow from
- **Track B (Plan 3):** consider the bull-vs-bear debate pattern from
  TauricResearch/TradingAgents — the agent argues both sides before giving a
  verdict, to reduce one-sided calls.
- **Scoring (Plan 2 tuning):** review PKScreener's (pkjmesra/PKScreener)
  breakout / VCP / consolidation setup definitions when tuning §7.2.
- Not adopted: NSE scraper libraries (jugaad-data etc.) — the archive files
  work with plain HTTP, and a scraper dependency breaks when NSE's site changes.

## 15. Left to the builder
Code structure, indicator library vs own implementation, exact score weights
(tuned by backtest), email HTML styling, model choice per tier, retry/backoff
details, test layout, Terraform module layout, deploy mechanics, build order
(suggest: AWS skeleton + NSE reachability test first, then data + Track A +
holdings + email, then scorecard/backtest, then Track B).
