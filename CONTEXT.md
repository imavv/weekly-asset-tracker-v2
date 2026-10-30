# Context Handover — Weekly Asset Tracker

Turns banking/brokerage screenshots into a weekly EOD portfolio snapshot in a
Google Sheet. Claude Desktop/mobile reads the screenshots; a remote **MCP
server** on Vercel does all the arithmetic and writes to the sheet.

**Status:** live on the MCP server. The old Telegram bot (Railway) has been
removed, and ETF/FX holdings now live in a **Holdings tab** in the sheet rather
than in a bundled `holdings.json`. Repo: `github.com/imavv/weekly-asset-tracker`.

---

## Architecture

```
 You, in Claude Desktop or mobile
      │  screenshots + "update my tracker"
      ▼
 ┌──────────────────┐   Claude reads the screenshots and reports
 │  Claude + SKILL  │   OBSERVATIONS — no formulas, no row numbers
 └────────┬─────────┘
          │  MCP over Streamable HTTP (secret path in the URL)
          ▼
 ┌──────────────────────────────────────────────────────┐
 │  MCP server  (Vercel, Python)                        │
 │                                                      │
 │  prepare_snapshot   build + validate, writes nothing │
 │  submit_snapshot    ← the only writer                │
 │  get_summary        read back after a write          │
 │  get_market_data    diagnostic only                  │
 │                                                      │
 │  assemble.py  roster order, lots x100, holdings,     │
 │               FX from screenshot, formulas, FX lock  │
 │  checks.py    completeness + price sanity            │
 └────────┬─────────────────────────────────────────────┘
          │  HTTPS + GAS_SECRET_TOKEN
          ▼
 ┌──────────────────┐
 │  Apps Script     │  start_row · prices · summary · write
 │  web app (/exec) │
 └────────┬─────────┘
          ▼
     Google Sheet
```

The diagram shows the snapshot flow. Three more tools manage the sheet's
Holdings tab: `get_holdings` (read), `prepare_holding_edit` (preview) and
`submit_holding_edit` — which also writes, so `submit_snapshot` is no longer the
only writer. Both writers stay on manual approval.

### Why it is shaped this way

**Semantic tool arguments.** Claude sends `{"account": "Mandiri", "value_idr": 25000000}`,
not an 11-column spreadsheet row. The server turns observations into the A–K
grid. This makes "wrong row order" and "shifted columns" structurally impossible
rather than something a validator has to catch afterwards, and lets JSON Schema
reject malformed calls before any of our code runs.

**A workflow, not an agent.** The weekly task needs exactly two decisions: the
model reads the screenshots, the human approves the write. Everything else — the
date, market data, assembly, validation — is a fixed sequence, so it lives
inside `_build_block` rather than being split across tools the model must
remember to call in order. A step that never varies is not a decision, and
exposing it as one only creates a way to get it wrong. The `Observations` model
is where that line is drawn: it has no field for a price, rate or date, so the
model cannot supply one even by accident — and cannot mistype one between the
preview and the write, because it never handles one.

**Judgement to the model, arithmetic to the code.** Reading a blurry Superbank
screenshot needs judgement. Multiplying lots by 100 does not — and a model doing
deterministic work fails silently, where code fails loudly.

**Prices resolved to static numbers.** `get_market_data` has Apps Script
evaluate `GOOGLEFINANCE` in a hidden scratch tab and hand back plain numbers,
for both ETF prices and `CURRENCY:XXXIDR` pairs. Writing the live formula into
column G would rewrite every past week's snapshot on each recalculation.

**Summary ranges are scanned, not hardcoded.** `trendRange` / `breakdownRange`
in the Apps Script start at their header cell and read down to the first blank
row. They used to be fixed (`L4:O10`), which silently dropped the TOTAL row the
moment FX was added and pushed it down — a fixed range does not fail loudly
when the table grows, it just returns less.

**The roster is a fixed head plus two variable tails.** Cash/Deposit/MF Bonds
(9), IDX stocks (3) and Ajaib are fixed in code. Then the ETF tail, which is
whatever the Holdings tab lists (11 today), then the FX tail, which is whatever
this week's multi-currency screenshot showed. ETF value formulas convert USD
via the `$K$` anchor; FX rows do not, because column G already holds IDR per
unit.

**ETF quantities come from the Holdings tab; FX amounts come from the screenshot.**
The split looks inconsistent until you notice what each screenshot actually
contains. An Ajaib or brokerage screen shows an ETF's *price* and nothing about
how many shares are held, so a share count in a snapshot call could only ever
be a guess — it belongs in the Holdings tab, and the snapshot schema has no
field for it. Changing it is a separate, previewed edit
(`prepare_holding_edit` → `submit_holding_edit`), not part of the weekly write.

The tab is fetched on every run, in the same GET that returns the start row, so
an edit takes effect on the next snapshot with no redeploy. That is also why
the ETF ticker is shape-checked in the schema rather than a fixed `Literal`:
which tickers exist is the sheet's business now, and roster membership is
checked at request time against the fetched tab.
A multi-currency screen shows the balance itself, so the opposite holds: the
file's copy is a stale transcription of something the screenshot states
directly, and preferring the file would mean writing a number we know is older
than the one in front of us.

That makes FX the one roster the model can change. A currency it reports is
written even if the server has never heard of it; a currency it omits is
dropped rather than carried forward. Dropping is the deliberate choice: the
balances come from a single screen listing every currency, so absence from that
screen is evidence of closure, not of a missing screenshot. The failure mode it
accepts — a screen that cut off mid-list silently deleting a row — is handled
by making it loud instead of impossible: `fx_provenance` marks every changed,
new and dropped currency in the preview, and the human confirm step is where it
gets caught. An empty `fx` list is the one case that falls back to the
Holdings tab wholesale, so a forgotten screenshot cannot wipe five rows.

**The Forex Pocket's own total is a checksum.** The BCA screen the balances
come from scrolls, lists zero-balance currencies it merely offers, and does not
order by size — so a real holding can sit below the fold, and dropping absent
currencies turns that into a deleted row. The screen also states its own
"Total Forex Pocket Value" in IDR, so `fx_total_idr` is reported alongside the
balances and the server compares it to the sum of what was listed. The gap is
never zero (the bank converts at its rates, we convert at GOOGLEFINANCE's —
about 1% on real data), so the check is advisory above a 3% tolerance. It is
coarse, and deliberately so: it will not notice fifty missing pounds, but it
will notice a missing pocket worth millions, which is the failure that matters.

---

## File map

| File | Role |
|---|---|
| `api/index.py` | Vercel entrypoint — exports the ASGI app |
| `tracker/app.py` | Secret-path gate, transport wiring, per-request lifespan |
| `tracker/server.py` | MCP tool definitions + `_build_block`, the fixed workflow |
| `tracker/models.py` | Semantic input schema (Pydantic → JSON Schema) |
| `tracker/assemble.py` | Snapshot → 11-column A–K rows |
| `tracker/checks.py` | Completeness and price-sanity validation |
| `tracker/gas.py` | Apps Script client (async httpx) |
| `tracker/holdings.py` | Shapes the Holdings tab rows into ordered ETF / FX sections |
| `tracker/config.py` | Env vars + the fixed roster head (banks, stocks, Ajaib) |
| Holdings tab (in the sheet) | ETF roster + share counts (authoritative), FX fallback amounts + cost basis. **Edit from chat** |
| `portfolio_gas.js` | Apps Script source (deployed separately in Google) |
| `SKILL.md` | Instructions for Claude |
| `tests/` | 71 tests: assembly, validation, end-to-end over MCP |

---

## Deployment

### 1. Apps Script
Paste `portfolio_gas.js` into the sheet's Apps Script editor, filling in the real
`SPREADSHEET_ID` and `SECRET_TOKEN`. Deploy → **New deployment** → Web App,
execute as Me, access Anyone. Copy the `/exec` URL.

> Edits need a **New version** deploy or `/exec` keeps serving stale code.

Run `testResolvePrices` in the editor first to confirm GOOGLEFINANCE resolves.

Create a tab named **`Holdings`** with the header `Kind | Symbol | Qty | Avg` in
row 1 and one row per ETF (`ETF`) and held currency (`FX`) below it. The Apps
Script reads columns A–D by position, so keep that order. `testHoldings` writes
and deletes a throwaway row to confirm edits work.

### 2. Vercel
Import the **whole repo** — Vercel deploys a Git repo plus branch, there is no
file picker. What actually ships is narrowed by two files:

- `.vercelignore` keeps `screenshots/` and the tests out of the deployment
  entirely.
- `vercel.json` sets `outputDirectory` to an empty `public/`, so Vercel has
  nothing to serve statically. Left at the default it serves the repo root, and
  every file in it becomes fetchable from the deployment URL.

`includeFiles` still pulls `tracker/**` into the function bundle — a runtime
dependency, not a static asset. No holdings data ships with the deployment any
more; it is read from the sheet at request time.

After the first deploy, confirm nothing leaked:

```bash
curl -so /dev/null -w '%{http_code}\n' https://<project>.vercel.app/README.md   # expect 404
curl -s https://<project>.vercel.app/healthz                                    # expect ok
```

Then set environment variables:

| Variable | Value |
|---|---|
| `GAS_ENDPOINT` | the `/exec` URL |
| `GAS_SECRET_TOKEN` | must match `SECRET_TOKEN` in the Apps Script |
| `MCP_SECRET` | a long random string — `openssl rand -hex 32` |
| `MCP_ALLOWED_HOSTS` | *(optional)* your Vercel hostname, to pin Host/Origin |

### 3. Claude
Settings → Connectors → Add custom connector:

```
https://<your-project>.vercel.app/api/index?k=<MCP_SECRET>
```

**Use the query-string form on Vercel.** The catch-all rewrite replaces the
request path before the function sees it, so a secret carried in the path
(`/api/mcp/<secret>`) is stripped in transit and every call 404s. The query
string survives. Path form still works on hosts that preserve it, and locally.

`?diag=1` on any path reports how the URL actually arrived — use it if routing
misbehaves. It never echoes the secret.

Added on claude.ai, it works on desktop and mobile both.

**Keep `submit_snapshot` and `submit_holding_edit` on manual approval.** They
replace the old `/confirm` step — both are annotated `destructive_hint`, so
clients should prompt by default. Do not tick "always allow" for either.

---

## Security model

- **The URL is the credential.** A bearer secret: whoever holds it can write to
  the sheet. Unscoped, non-expiring, revocable only by rotating `MCP_SECRET` and
  re-pasting the connector URL. Accepted deliberately — the blast radius is
  appending rows to one spreadsheet. OAuth would fix the scoping but means
  running an authorization server.
- **`GAS_SECRET_TOKEN` never reaches the model.** It lives in Vercel env vars and
  is injected by `tracker/gas.py`. It is never a tool argument, because tool
  arguments land in the chat transcript. A test asserts it never appears in tool
  output.
- Bad secret returns **404**, not 403, so a scanner cannot tell the path exists.
- Tickers are sanitised in both Python and Apps Script before being interpolated
  into a `GOOGLEFINANCE` formula.

---

## Gotchas

- **Vercel does not run ASGI lifespan events.** The MCP transport starts a task
  group in its lifespan, so `tracker/app.py` builds a fresh transport app per
  request and runs the lifespan around it. Safe because we run stateless. If you
  ever switch to stateful sessions, this must be rethought.
- **Cold starts.** Apps Script can take >20s after idle. `maxDuration` is 60s in
  `vercel.json`; lower it if your plan rejects that.
- **The Holdings tab is the single source for ETF share counts.** Nothing
  cross-checks it: a wrong count typed in silently mis-values that ETF every
  week. That is why edits always go through `prepare_holding_edit` first. FX
  amounts are overridden by the screenshot, but the tab still holds the FX cost
  basis and the no-screenshot fallback, and nothing writes the screenshot's
  figure back to it — the preview reports the difference every week instead.
- **The Holdings tab is read by column position** (A–D) in the Apps Script.
  Reordering those columns breaks the read; renaming the header does not.
- **An empty or missing Holdings tab blocks the write** rather than producing a
  block with no ETF rows.
- **Duplicate writes** are blocked by a date guard in `doPost` — a second block
  for a date already in column A returns 409 unless `force:true`.

---

## Open issues

- **`SECRET_TOKEN` is still `REPLACE_WITH_YOUR_SECRET`** in the Apps Script.
  Set a real one. See the `/exec` URL note below — rotate both together.
- **This repo is public.** The 10 real banking screenshots that used to sit in
  `screenshots/` have been deleted from the working tree, but **they remain in
  the git history** and are still readable by anyone who clones the repo or
  browses an old commit. Purging them needs `git filter-repo` plus a
  force-push, and afterwards GitHub Support has to be asked to drop the
  orphaned blobs. Until that is done the deletion is cosmetic.

  They contained the account holder's full name and photo, five account
  numbers, a deposit number, a trading ID and every balance. Treat all of that
  as public.

- **`holdings.json` is deleted but still in the git history**, with exact ETF
  share counts. The deployment no longer depends on it, so it can now be purged
  along with the screenshots in the same `git filter-repo` pass.

- **A live Apps Script `/exec` URL appears in the history** (it was hardcoded in
  the now-deleted `portfolio_tracker.py`). The real `SECRET_TOKEN` was never
  committed, so the URL alone cannot write to the sheet — but it names a live
  endpoint. Rotating the deployment (new deployment → new `/exec` URL) makes
  the leak worthless and is worth doing regardless of the history purge.
- **No run log.** Vercel's filesystem is ephemeral, so runs are only in
  Vercel's log stream.

---

## Quick commands

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt pytest anyio
.venv/bin/python -m pytest tests/ -q          # 71 tests, no network needed

# Inspect the server interactively
MCP_SECRET=dev GAS_ENDPOINT=... GAS_SECRET_TOKEN=... \
  npx @modelcontextprotocol/inspector
# then connect to http://127.0.0.1:8000/api/mcp/dev via Streamable HTTP
```
