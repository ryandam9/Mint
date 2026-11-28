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
- Deliver a short report to the owner's phone (Telegram), with a full report
  readable on GitHub.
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

**Where:** GitHub Actions in the (private) `ryandam9/mint` repo, on a cron
schedule Monday–Friday at **19:00 IST (13:30 UTC)**. Must also be runnable
locally with one command for debugging.

**Holidays / late data:** if NSE's end-of-day file is not yet published, retry
(e.g. every 20 minutes until 21:30 IST). If the day is an NSE holiday (per NSE's
published holiday list), exit quietly without a report. If data is still
missing after retries, send a short failure message.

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
6. Report          Telegram summary + full Markdown report
7. Scorecard       log today's suggestions; evaluate older ones
```

## 5. Owner inputs (files on `main`)

The owner edits these by hand (GitHub website/app). The bot never writes to
`main`, so it can never conflict with the owner's edits.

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
average for analysis. When the owner sells, they delete or reduce the row.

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
| Split / bonus adjustment | NSE corporate actions list | yfinance adjusted prices | Yes — indicators must not see fake crashes on split days |
| Nifty 50 + sector index closes | NSE index close file in archives | yfinance `^NSEI` etc. | Yes (relative strength) |
| Stock → sector mapping | NSE index constituent lists / equity master | — | Yes, refreshed weekly |
| ASM / GSM surveillance lists | NSE downloads | previous day's list | No — warn if stale |
| Corporate announcements, board meetings, results dates | NSE corporate announcements & event calendar | BSE announcements (map via ISIN) | No — warn if unavailable |
| News | Claude's web search (Track B); Google News RSS per company | — | No |

**Known risk:** NSE's website blocks automated and cloud traffic. The archive
files are usually reachable with browser-like headers and a session cookie, but
the JSON APIs (announcements) often refuse cloud IPs such as GitHub Actions.
Rule: **every source except the bhavcopy is optional**; the report lists any
source that failed. The builder should verify reachability from Actions early.

**If the bhavcopy itself is blocked from Actions:** first build step is a
reachability check from Actions. If it fails on a given day, the run falls back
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
- **Relative strength:** 1-month and 3-month return percentile vs universe and
  vs the stock's sector index.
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
| Stop hit | close < owner stop_loss, else < trailing stop = max(initial stop, highest close since buy − 2.5×ATR) | **Exit on its own** |
| Max loss | unrealised loss ≥ 8% | strong |
| Trend break | close below 50-EMA (or below 20-EMA after being above it 10+ days) | strong |
| Distribution | down day on volume ≥ 1.5× avg with above-normal delivery % | strong |
| Consecutive falls | ≥ 2 consecutive down closes (owner's own rule) | warning |
| Weak vs market | 1-month return trails both Nifty and sector by ≥ 5 pts | warning |
| Overextended | RSI > 80 or > 15% above 20-EMA | "consider booking partial profit" |
| Negative news/event | from Track B | strong |

Verdict per holding:
- **EXIT** — stop hit, or ≥ 2 strong signals
- **WATCH** — 1 strong signal, or warnings only (e.g. 2 down days)
- **BOOK PARTIAL** — overextended / target reached
- **HOLD** — nothing material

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
- The Telegram line shows the single final verdict; if the AI disagrees it is
  appended, e.g. `HOLD · AI: REDUCE (med)`.
- Buy ideas: if Track B says `AVOID` on a top-5 setup, it moves off the
  Telegram buy list (the next-ranked setup that Track B did not reject takes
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
total spend cap (configurable, ₹/USD) — when hit, remaining lower-priority
stocks get Track A output only, noted in the report. Model is configurable;
the builder picks defaults balancing cost and quality (e.g. a cheaper model for
auto-picks, stronger model for holdings).

## 9. The report

**Telegram message** (must fit one phone screen-ish; hard limit ~40 lines):

```
📊 Mint — Fri 28 Nov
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
Full report → <link>
```

**Full report:** Markdown file `reports/YYYY-MM-DD.md` on the `data` branch:
market overview, every holding with all signals and the full Track B note,
top 20 setups, unusual activity, upcoming events, track record, data warnings.

**Failure message:** if the run fails, a short Telegram message with the stage
that failed and a link to the Actions log.

## 10. Scorecard

Every suggestion (buy ideas, EXIT/WATCH/PARTIAL verdicts, Track B verdicts) is
appended to `scorecard/suggestions.csv` with date, symbol, type, close price,
stop, target, source track. Each day the bot evaluates suggestions 5, 10 and 20
trading days old: return, return vs Nifty, whether target or stop was hit first.
The daily report carries a one-line rolling summary; the full report has the
table. Separately, a **backtest command** runs Track A rules over the stored
history so thresholds can be tuned before trusting them.

## 11. Storage & secrets

- **`main` branch:** code, `holdings.csv`, `watchlist.csv`, `config.yaml`.
  Owner-edited; bot read-only.
- **`data` branch (bot-written):** price history (Parquet, rolling ~400
  trading days), reference data (sector map, surveillance lists), research
  notes (for `previous_note`), reports, scorecard. Builder may squash its
  history periodically to keep the repo small.
- **GitHub Secrets:** `ANTHROPIC_API_KEY`, `TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_CHAT_ID`.
- Repo must be **private** (holdings and reports are personal).

## 12. Constraints

- Python 3.12; run must finish well inside GitHub Actions limits (target < 20
  min).
- Free data only, except the Claude API.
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

## 14. Builder's calls (proposed by Claude, owner may override)
- GitHub Actions at 19:00 IST; Telegram delivery; full report on GitHub.
- All filter/score/signal thresholds and weights in §7 (starting defaults).
- Holding verdict scheme and anti-flip-flop rule (warnings only; never delays EXIT).
- Track A/B combination rules (§7.5): AI negative verdict = one strong signal.
- Fallback when bhavcopy is blocked: yfinance without delivery rules; escalate
  to owner if persistent.
- `main`/`data` branch split.
- Scorecard and backtest.

## 15. Left to the builder
Code structure, indicator library vs own implementation, exact score weights
(tuned by backtest), Telegram formatting details, model choice per tier,
retry/backoff details, test layout, build order (suggest: data + Track A +
holdings + Telegram first, then scorecard/backtest, then Track B).
