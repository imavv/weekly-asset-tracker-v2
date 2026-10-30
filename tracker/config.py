"""Configuration and the fixed asset roster.

Two kinds of thing live here:

1. **Secrets / endpoints** — read from environment variables only. Never
   defaulted to a real value, because this repo is public. A missing variable
   raises at import time so a misconfigured deploy fails loudly instead of
   silently writing nowhere.

2. **The fixed head of the roster** — the accounts whose membership never
   varies (banks, IDX stocks, Ajaib). The ETF and FX tails are NOT here any
   more: they come from the Holdings tab in the sheet, fetched per request.
   This is the single source of truth for the fixed row ordering; the model
   never chooses it.
"""

from __future__ import annotations

import datetime
import os

# ── Secrets / endpoints (env only) ───────────────────────────────────────────
# Set these in Vercel → Project → Settings → Environment Variables.


def _require(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Missing required environment variable {name!r}. "
            "Set it in Vercel → Settings → Environment Variables."
        )
    return value


def gas_endpoint() -> str:
    """The Apps Script web app /exec URL."""
    return _require("GAS_ENDPOINT")


def gas_token() -> str:
    """Shared secret the Apps Script checks. Never expose this to the model."""
    return _require("GAS_SECRET_TOKEN")


def mcp_secret() -> str:
    """The secret path segment that authorises callers of this MCP server."""
    return _require("MCP_SECRET")


# ── Sheet shape ──────────────────────────────────────────────────────────────
NUM_COLS = 11  # A–K

# Accounts whose value is read straight off a screenshot as an IDR integer.
BANK_ACCOUNTS: tuple[str, ...] = (
    "Mandiri",
    "BCA",
    "Seabank",
    "Others",
    "Superbank",
    "Superbank Deposit",
    "Bibit",
    "Stockbit (RDN)",
    "BNI (RDN)",
)

# IDX stocks — price and lot count come from the broker screenshot.
STOCK_TICKERS: tuple[str, ...] = ("BBCA", "ICBP", "BBRI")

# The base currency. An "IDR" FX row would double-count a cash balance and its
# rate would be 1, so it is rejected at the schema boundary.
BASE_CURRENCY = "IDR"

# Category per FIXED account. Ajaib is Cash even though its value is a USD
# formula. ETFs and currencies are NOT here: their category is assigned at
# runtime from the week's roster, because which ETFs and currencies exist is
# the Holdings tab's business now, not a constant.
CATEGORY: dict[str, str] = {
    "Mandiri": "Cash",
    "BCA": "Cash",
    "Seabank": "Cash",
    "Others": "Cash",
    "Superbank": "Cash",
    "Superbank Deposit": "Deposit",
    "Bibit": "MF Bonds",
    "Stockbit (RDN)": "Cash",
    "BNI (RDN)": "Cash",
    "Ajaib": "Cash",
    **{t: "Stock" for t in STOCK_TICKERS},
}

# The fixed head of the roster — everything whose membership never varies. The
# ETF tail (from the Holdings tab) and the FX tail (from the week's screenshot)
# are appended after this by build_roster. Because the server builds rows from
# a known head, "wrong row order" and "shifted columns" stop being possible
# failure modes for the part that does not change.
FIXED_HEAD: tuple[str, ...] = (
    *BANK_ACCOUNTS,
    *STOCK_TICKERS,
    "Ajaib",
)


def order_fx(currencies, known_order=()) -> tuple[str, ...]:
    """Put a week's currencies in a stable order: known ones first, then new.

    `known_order` is the order the Holdings tab lists its FX rows in. Known
    currencies keep that position so a row does not move between weeks. Anything
    new is appended alphabetically rather than in the order the model happened
    to read it off the screen — the sheet's row order should not depend on which
    way the model's eye travelled.
    """
    seen = dict.fromkeys(currencies)  # de-duplicate, preserve first appearance
    known = [c for c in known_order if c in seen]
    new = sorted(c for c in seen if c not in known_order)
    return (*known, *new)


def build_roster(etf_tickers, fx_currencies, fx_known_order=()) -> tuple[str, ...]:
    """The exact order of rows in one weekly block.

    The block is FIXED_HEAD, then the ETF tail (the Holdings tab's ETF rows, in
    their order), then this week's currencies. Its length varies with how many
    ETFs the tab holds and how many currencies the screenshot showed. Nothing
    downstream assumes a row count: the Apps Script writes `rows.length` rows,
    and the dashboard ranges scan to the first blank row rather than using a
    fixed height.
    """
    return (*FIXED_HEAD, *tuple(etf_tickers), *order_fx(fx_currencies, fx_known_order))


def category_for(name: str, etf_tickers=(), fx_currencies=()) -> str:
    """Column B for a roster entry.

    CATEGORY covers everything fixed. `etf_tickers` names the week's ETF roster
    and `fx_currencies` the week's FX roster, so an ETF or a currency the sheet
    introduced — absent from CATEGORY — still gets its category.
    """
    if name in CATEGORY:
        return CATEGORY[name]
    if name in etf_tickers:
        return "ETF"
    if name in fx_currencies:
        return "FX"
    raise KeyError(f"No category for roster entry {name!r}")


def fx_symbol(currency: str) -> str:
    """The GOOGLEFINANCE symbol for a currency: IDR per one unit."""
    return f"CURRENCY:{currency}IDR"


def googlefinance_symbol(name: str, fx_currencies=()) -> str:
    """The symbol to hand GOOGLEFINANCE for a roster entry.

    ETFs use the bare ticker; currencies need the CURRENCY:XXXIDR form. Pass
    `fx_currencies` to name which entries are currencies; with the default empty
    set, every name is treated as a bare ticker.
    """
    if name in fx_currencies:
        return fx_symbol(name)
    return name


SHARES_PER_LOT = 100  # IDX convention: 1 lot = 100 shares
FX_FORMULA = '=GOOGLEFINANCE("CURRENCY:USDIDR")'
PRICE_DEVIATION_THRESHOLD = 0.30  # advisory flag when price vs avg differs >30%

# How far the multi-currency screen's own IDR total may sit from the sum of the
# currencies reported before it is worth mentioning. It is never zero: the bank
# converts at its own rates and we convert at GOOGLEFINANCE's, which alone runs
# to about a percent. Wide enough not to cry wolf every week, narrow enough that
# a missing currency of any real size trips it.
FX_TOTAL_TOLERANCE = 0.03


def today_wib() -> str:
    """Today's date (YYYY-MM-DD) in WIB / UTC+7, regardless of server timezone.

    Vercel runs in UTC, so this must never be derived from the local clock
    without the offset — a Friday-evening WIB snapshot is still Friday.
    """
    wib = datetime.timezone(datetime.timedelta(hours=7))
    return datetime.datetime.now(wib).date().isoformat()
