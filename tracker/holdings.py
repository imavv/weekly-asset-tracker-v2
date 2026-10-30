"""ETF share counts and FX cost basis, read from the sheet's Holdings tab.

This used to be a static JSON file bundled with the deployment. It is now a tab
in the user's Google Sheet, fetched per request through the Apps Script, so the
roster can be edited from chat without a redeploy. This module owns only the
*shape*: turning the raw rows the endpoint returns into an ordered, typed view.
The fetch itself lives in `gas.py`.

For ETFs the tab is authoritative for both the roster (which tickers exist) and
the share count — the model is still told to leave ETF quantity alone, because
an ETF screenshot shows a price but never a share count.

For FX the tab is a **fallback**. The multi-currency screen shows the balance
directly, so the screenshot wins; the tab supplies the cost basis (which no
screenshot shows) and the fallback amount for a week with no screenshot, and it
fixes the order known currencies appear in.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Holdings:
    """The Holdings tab, split into its two sections, each in sheet-row order.

    Each record is {"qty": float | None, "avg": float | None}; a blank cell
    comes back as None so "zero" is distinguishable from "not set" — avg is
    routinely unset.
    """

    etfs: dict[str, dict]  # ticker    -> {"qty", "avg"}, in tab order
    fx: dict[str, dict]    # currency  -> {"qty", "avg"}, in tab order

    @property
    def etf_tickers(self) -> tuple[str, ...]:
        """The ETF roster, in the order the tab lists it."""
        return tuple(self.etfs)

    @property
    def fx_currencies(self) -> tuple[str, ...]:
        """The known FX currencies, in the order the tab lists them."""
        return tuple(self.fx)


def parse_holdings(raw) -> Holdings:
    """Turn the endpoint's `[{kind, symbol, qty, avg}]` into a Holdings view.

    Reads by field name, not column position, so the order of keys in the JSON
    does not matter. Row order IS preserved, because it is meaningful: it is the
    order ETFs appear in each block and the order known currencies are listed
    in. Rows with an unrecognised kind or a blank symbol are skipped.

    An empty result is returned rather than raised for an empty/absent tab; the
    caller turns "no ETFs" into a loud validation error instead of writing a
    block with no ETF rows.
    """
    etfs: dict[str, dict] = {}
    fx: dict[str, dict] = {}
    for entry in raw or []:
        kind = str(entry.get("kind", "")).strip().upper()
        symbol = str(entry.get("symbol", "")).strip().upper()
        if not symbol:
            continue
        record = {"qty": entry.get("qty"), "avg": entry.get("avg")}
        if kind == "ETF":
            etfs[symbol] = record
        elif kind == "FX":
            fx[symbol] = record
    return Holdings(etfs=etfs, fx=fx)
