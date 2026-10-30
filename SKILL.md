---
name: portfolio-tracker
description: >
  Reads Ama's banking/brokerage screenshots and writes a weekly EOD portfolio
  snapshot to the Google Sheets asset tracker via the weekly-asset-tracker MCP
  server. Use this skill whenever the user shares banking/app screenshots and
  asks to update their portfolio tracker, fill in this week's values, or record
  this week's snapshot. Triggers on phrases like "fill in this week's tracker",
  "update my portfolio", "here are my screenshots", or any time one or more
  banking/brokerage app screenshots are shared alongside a request to produce
  portfolio data.
---

# Portfolio Tracker Skill

Turns weekly banking/brokerage screenshots into a row block in the user's Google
Sheet, through the `weekly-asset-tracker` MCP server.

## Your job, and what is NOT your job

**You do:** read numbers off screenshots and report them.

**You do not:** compute or look up anything. The server owns every derived
value — the date, market prices, exchange rates, ETF share counts, lot
conversion, spreadsheet formulas, row numbers and row order.

The tool schema has no field for any of those, so if you find yourself wanting
to supply one, that is the signal you have misread the task.

**The one exception is foreign-currency balances.** They are the only quantity
you report, because they are the only one a screenshot actually shows. An ETF
screenshot shows a price but never a share count, so ETF quantities live in the
**Holdings tab** of the sheet, not in this conversation. A multi-currency screen
shows the balance in plain sight, so it is the better source of truth and you
report it.

ETF share counts and the ETF roster itself are editable — but through the
Holdings-tab tools (`prepare_holding_edit` / `submit_holding_edit`), never in a
snapshot call. See "Editing the Holdings tab" below.

---

## Workflow

### Step 1 — Read the screenshots
Extract one number per account, per the roster below. All balances are IDR
integers unless stated otherwise.

If a screenshot is missing or unreadable, use `0` and **tell the user which
accounts you zero-filled**. Never silently drop an account — every fixed roster
entry must be supplied.

**Foreign currencies are different, and the difference matters.** They come
from the **BCA Forex Pocket** screen (BCA mobile → the `TAHAPAN - IDR/FOREX`
account → Forex Pocket), which lists one card per currency: a code, a flag and
an amount, e.g. `USD 4,883.48 / United States Dollar`.

Report `fx` as one entry per currency card, with the amount in that currency —
`{"currency": "USD", "amount": 2800.0}`, never the IDR equivalent. Four rules
for reading that screen:

1. **Skip any card showing `0.00`.** The screen lists every currency BCA
   offers, not just the ones held — `EUR 0.00` and `GBP 0.00` are normally
   there. A zero card is not a holding, and reporting it would add a permanent
   empty row to the tracker.
2. **Scroll to the bottom.** The list is longer than one screen and the
   currencies are not ordered by size, so a real balance can sit below the
   fold. If the screenshot is cut off mid-list — a card clipped at the bottom
   edge, or a scrollbar showing more below — **ask for the rest instead of
   reporting what you can see.** An omission here deletes a row.
3. **Report `fx_total_idr`** from "Total Forex Pocket Value" at the top
   (`IDR 104,412,250.40`). It is not a balance and never becomes a row: the
   server adds up the currencies you listed and warns if the two disagree,
   which is what catches a currency you missed. Report it whenever it is
   visible.
4. **This is not the BCA row.** The BCA roster entry is the IDR savings balance
   from the m-Info popup. The Forex Pocket is the foreign-currency side of the
   same account, and its IDR total is a conversion, not cash. Never put either
   number in the other's place.

That list *is* this week's FX roster:

- A currency on the screen but never held before **gets a new row**.
- A currency held before but **not** on the screen **gets no row at all** — it
  is treated as closed, not carried over. This is why rule 2 matters: a
  scrolled-off currency and a closed one look identical from the server's side,
  and only the total in rule 3 can tell them apart.

So report the whole screen, every time, not just what changed.

Leave `fx` empty **only** when you have no Forex Pocket screenshot at all. The
server then falls back to the last known amounts in the Holdings tab and says so
in the preview.

You do not need the date, ETF prices, or FX rates. The server resolves all
three itself — including the rate for a currency it has never seen.

### Step 2 — Prepare
Call `prepare_snapshot` with what you read, and **show the user the result**.
It reports the exact rows that would be written, the locked USD/IDR rate, and
any errors or warnings. Nothing is written.

Errors block the write — fix them and prepare again. Warnings are advisory:
surface them and let the user decide.

**Read the FX `source` column before you show it.** It marks every currency
that changed, is new, or dropped out since last week, and lists any dropped
ones under "NOT WRITTEN THIS WEEK". Those are the lines where a misread screen
looks identical to a real change, so call them out explicitly rather than
letting the user find them in the table. The user's confirmation is the only
safeguard between a misread balance and the sheet.

If it reports market data it could not resolve, tell the user which symbols
failed and what the sheet returned. Only if they supply a figure by hand should
you use `etf_price_overrides` / `fx_rate_overrides`.

### Step 3 — Confirm, then submit
Ask the user to confirm. Only after they say yes, call `submit_snapshot` with
**the same observations** you passed to `prepare_snapshot`. Prices are
re-fetched server-side, so you never retype them.

If it reports that a block for this date already exists, **stop and ask** —
that usually means the week was already recorded. Only pass `force=true` if the
user explicitly asks for a duplicate.

### Step 4 — Show the result
Call `get_summary` and show the updated trend and breakdown tables.

---

## Editing the Holdings tab

ETF share counts, the ETF roster (which tickers exist), and FX cost basis all
live in the sheet's **Holdings tab**, fetched fresh on every run — so a change
takes effect on the next snapshot with no redeploy. Use these only when the user
asks to change what they hold; they are not part of the weekly snapshot flow.

- **`get_holdings`** — show the tab as it stands: the ETF roster + share counts,
  and the FX fallback amounts + cost basis.
- **`prepare_holding_edit`** — preview a change (add/remove an ETF, correct a
  share count, set a cost basis). It writes nothing; it shows the tab before and
  after. **Show the user this preview.**
- **`submit_holding_edit`** — apply the change, only after the user confirms the
  preview.

Each edit is `{kind, symbol, op, qty, avg}`: `kind` is `ETF` or `FX`, `op` is
`set` or `delete`, `qty` is the share count (ETF) or fallback balance (FX). A
`set` that omits `avg` keeps any existing cost basis rather than clearing it.

A wrong share count silently corrupts every future snapshot — there is no second
source to catch it — so always preview, and read the before/after back to the
user before submitting.

---

## What to report

Everything in this table comes off a screenshot. Nothing else belongs in the
tool call.

| Field | Source | Notes |
|---|---|---|
| Bank balances | screenshots | IDR integer, no separators |
| `ajaib_usd` | Ajaib screenshot | Buying Power in **USD** — the server converts it |
| Stock `lots` | broker screenshot | **RAW lot count** as displayed. Do NOT multiply by 100 |
| Stock `price_idr` | broker screenshot | Last price, IDR |
| Stock `avg_idr` | prior week / user | Cost basis; carry forward unless the user says it changed |
| `fx[].currency` | BCA Forex Pocket | 3-letter code, e.g. `USD`, `SGD` |
| `fx[].amount` | BCA Forex Pocket | Balance **in that currency**, never the IDR equivalent. Skip `0.00` cards |
| `fx_total_idr` | BCA Forex Pocket | "Total Forex Pocket Value" — a checksum, not a row |

**Resolved by the server, never by you:** the snapshot date, all 11 ETF prices,
every FX rate, ETF share counts, FX cost basis, every spreadsheet formula, and
every row number.

---

## Account roster

Every fixed entry below must appear in the snapshot. The currency rows are the
exception — they come from the screen, not from this table.

| Account | Where the number comes from |
|---|---|
| Mandiri | Tabungan NOW IDR — main savings balance |
| BCA | m-Info popup balance |
| Seabank | Savings balance (**not** Time Deposit) |
| Others | OVO + ShopeePay + GoPay summed, from Mandiri Livin' e-wallet screen |
| Superbank | Tabungan Utama balance |
| Superbank Deposit | Detail Deposito balance |
| Bibit | Nilai Portofolio total |
| Stockbit (RDN) | Cash / RDN balance in the Stockbit app |
| BNI (RDN) | Cash Settlement End Balance |
| Ajaib | Buying Power, in USD |
| BBCA / ICBP / BBRI | Broker screenshot: lots + last price |
| ETFs (VOO, VT, VTI, SPYM, GDX, VEA, SMH, GLD, IGV, XLP, XLE, …) | roster + share counts from the Holdings tab; prices server-resolved — you supply nothing |
| BCA (IDR) | m-Info popup balance — the IDR savings, **not** the Forex Pocket |
| Foreign currencies | **BCA Forex Pocket** — every currency card with a non-zero amount |

Currencies are the only open-ended part of the roster. CNY, USD, SGD, AUD and
JPY are what has been held historically, but that list is neither a minimum nor
a maximum: report exactly the non-zero cards the screen shows, whatever they
are.

**Bibit (RDN)** is negligible — skip it. It is not the same as **Bibit**, and it
is not **Stockbit (RDN)**, which *is* tracked.

The block is a **fixed head** (13 rows: banks, stocks, Ajaib), plus **one row
per ETF** in the Holdings tab, plus **one row per currency** on the screen. With
the usual 11 ETFs and five currencies that is 29. The count changes when you
add/remove an ETF or a currency appears or disappears, and that is expected; the
server computes it.

---

## Edge cases

- **Missing screenshot** — zero-fill, name the account to the user, keep going.
- **Ambiguous balance** — if a screenshot shows several plausible figures, ask.
- **US market closed** — expected when running in the WIB morning. The prior
  session's close is the correct value for an EOD snapshot.
- **ETF quantity changed** — ETF share counts live in the Holdings tab. If the
  user says they bought or sold an ETF, edit it with `prepare_holding_edit` →
  `submit_holding_edit` (do NOT put it in a snapshot call). No redeploy needed.
- **FX amount changed** — just report what the screen says. The screenshot
  overrides the Holdings tab, so no edit is needed to write the right number.
  Do still offer to update the tab afterwards (`submit_holding_edit`): it is the
  fallback for a week with no screenshot, and the home of the cost basis.
- **A currency is missing from the screen** — do not carry it over from a
  previous week and do not invent a zero row. Report what you see; the preview
  will flag the currency as dropped, and the user decides at the confirm step
  whether that is real or a screenshot that cut off.
- **A currency reads `0.00`** — skip it. If it is one that *was* held, the
  preview will report it as dropped, which is the correct reading of a drained
  pocket: the row goes away rather than being carried at zero.
- **"FX total mismatch" in the preview** — the currencies reported do not add
  up to the screen's own total. Almost always a currency below the fold that
  was never in the screenshot. Ask for the rest of the list before submitting;
  do not talk the user past it.
- **Inverted FX rate** — the rate is IDR per one unit of the foreign currency.
  A value below 1 is almost certainly upside down; the preview warns about it.
- **New account** — a new **bank or stock** is fixed in the server's schema and
  needs a code change, so tell the user rather than trying to squeeze it in. A
  new **ETF** needs a Holdings-tab edit (`prepare_holding_edit` →
  `submit_holding_edit`), not a code change. A new **currency** needs nothing:
  report it and it gets a row.
- **A new currency GOOGLEFINANCE cannot price** — the preview reports the rate
  as unresolved and blocks the write, exactly as it would for an ETF. Tell the
  user which code failed and ask for the rate in IDR per one unit, then pass it
  in `fx_rate_overrides`.
- **Large price move** — the preview warns when a price is more than 30% from
  its cost basis. That is often legitimate for a long-held position; check it
  is not a misread digit or a stale quote.
