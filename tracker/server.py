"""MCP tool definitions — the server half of the conversation.

    prepare_snapshot      read-only   build + validate, show it, write nothing
    submit_snapshot       WRITES      the only tool that writes a weekly block
    get_summary           read-only   dashboard tables after a write
    get_holdings          read-only   show the Holdings tab
    prepare_holding_edit  read-only   preview a Holdings-tab change
    submit_holding_edit   WRITES      apply a Holdings-tab change
    get_market_data       read-only   DIAGNOSTIC — not part of the normal flow

The weekly task needs exactly two decisions: one from the model (read these
screenshots) and one from the human (yes, write it). Everything in between is
a fixed sequence, so it lives inside `_build_block` rather than being split
across tools the model has to remember to call in order. A step that never
varies is not a decision, and exposing it as one only creates a way to get it
wrong.

Editing holdings is the same shape: prepare_holding_edit previews, the human
confirms, submit_holding_edit writes. Both snapshot-submit and holdings-submit
are the judgement calls that are deliberately the human's, so keep them on
manual approval in Claude's connector settings.
"""

from __future__ import annotations

import logging

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from . import gas
from .assemble import assemble_rows, format_preview
from .checks import check_snapshot, format_checks
from .config import (
    fx_symbol,
    googlefinance_symbol,
    order_fx,
    today_wib,
)
from .holdings import Holdings, parse_holdings
from .models import EtfHolding, FxPosition, HoldingEdit, Observations, Snapshot

log = logging.getLogger(__name__)

mcp = MCPServer(
    name="weekly-asset-tracker",
    version="1.1.0",
    instructions=(
        "Writes a weekly EOD portfolio snapshot to the user's Google Sheet.\n\n"
        "Workflow, in full: call prepare_snapshot with the numbers you read off "
        "the screenshots, SHOW THE RESULT TO THE USER, and call submit_snapshot "
        "with the same observations only once they confirm. Then get_summary.\n\n"
        "Report only what a screenshot shows. The server picks the date, fetches "
        "every ETF price and FX rate, reads ETF share counts from the Holdings "
        "tab in the sheet, and computes all formulas and row numbers itself. "
        "Never supply prices, rates, formulas, row numbers or ETF share counts.\n\n"
        "The ONE quantity you do report is foreign-currency balances: list every "
        "currency on the multi-currency screen with its amount. That list is the "
        "week's FX roster — a currency you omit gets no row at all.\n\n"
        "To add, remove or correct an ETF or an FX cost basis, edit the Holdings "
        "tab: prepare_holding_edit to preview, submit_holding_edit once the user "
        "confirms. get_holdings shows the tab as it stands."
    ),
)

# Annotations tell the client which tools are safe to auto-approve. The two
# that write — submit_snapshot and submit_holding_edit — are the only ones.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False)


@mcp.tool(annotations=READ_ONLY)
async def get_market_data() -> str:
    """DIAGNOSTIC ONLY — inspect the prices and rates the sheet currently returns.

    You do NOT need this for the weekly snapshot; prepare_snapshot fetches the
    same figures itself. Use it only when the user asks to see current prices,
    or when prepare_snapshot reports market data it could not resolve and you
    are helping them work out why.

    ETF prices are USD per share. FX rates are IDR per ONE unit of the currency.
    The ETF and FX rosters come from the Holdings tab.
    """
    holdings = parse_holdings(await gas.fetch_holdings())
    etf_tickers = holdings.etf_tickers
    fx_currencies = holdings.fx_currencies

    symbols = [googlefinance_symbol(t, ()) for t in etf_tickers]
    symbols += [fx_symbol(c) for c in fx_currencies]
    resolved, unresolved = await gas.fetch_prices(symbols)

    lines = ["ETF prices (USD per share):"]
    missing: list[str] = []
    for ticker in etf_tickers:
        value = resolved.get(googlefinance_symbol(ticker, ()))
        if value is None:
            missing.append(ticker)
        else:
            lines.append(f"  {ticker:<6} {value:>12.2f}")

    lines.append("")
    lines.append("FX rates (IDR per 1 unit):")
    for currency in fx_currencies:
        value = resolved.get(fx_symbol(currency))
        if value is None:
            missing.append(currency)
        else:
            lines.append(f"  {currency:<6} {value:>12.4f}")

    if missing:
        lines += ["", f"NOT RESOLVED: {', '.join(missing)}."]
        # Show what the sheet actually held, so the cause is visible rather
        # than the symbol just going missing.
        for symbol, cell in unresolved.items():
            lines.append(f"    {symbol} -> {cell}")
    return "\n".join(lines)


async def _build_block(
    obs: Observations,
) -> tuple[Snapshot, list[list], int, dict, tuple[str, ...], Holdings]:
    """Resolve everything the server owns, then assemble and validate.

    This is the whole workflow that used to be three separate tool calls:
    fetch the roster + start row, pick the date, fetch market data, build the
    snapshot, check it, lock the FX rate, lay out the grid. The sequence never
    varies, so there is nothing here for a model to decide — and because prices
    are fetched rather than passed in, they cannot be mistyped in transit.

    Returns (snapshot, rows, start_row, checks, fx_roster, holdings). Writes
    nothing.
    """
    date = obs.date or today_wib()

    # Start row AND the Holdings tab arrive together. The tab owns the ETF
    # roster (which tickers, and how many shares of each) and the FX fallback
    # + cost basis.
    start_row, raw_holdings = await gas.fetch_layout()
    holdings = parse_holdings(raw_holdings)
    etf_tickers = holdings.etf_tickers

    # The FX roster is this week's, not a constant. Whatever the screenshot
    # showed IS the roster; the Holdings tab only stands in when nothing was
    # observed at all. ETFs are untouched by any of this — their roster and
    # their quantities both come from the Holdings tab, because an ETF
    # screenshot shows neither.
    observed_fx = {f.currency: f.amount for f in obs.fx}
    from_screenshot = bool(observed_fx)
    if not from_screenshot:
        observed_fx = {
            code: (rec.get("qty") or 0.0) for code, rec in holdings.fx.items()
        }
        log.info("No FX observed; falling back to Holdings tab (%s)", list(observed_fx))

    fx_roster = order_fx(observed_fx, known_order=holdings.fx_currencies)

    symbols = [googlefinance_symbol(t, ()) for t in etf_tickers]
    symbols += [fx_symbol(c) for c in fx_roster]
    resolved, unresolved = await gas.fetch_prices(symbols)

    etf_overrides = {e.ticker: e.price_usd for e in obs.etf_price_overrides}
    fx_overrides = {f.currency: f.rate_idr for f in obs.fx_rate_overrides}

    etfs: list[EtfHolding] = []
    fx: list[FxPosition] = []
    missing: list[str] = []

    for ticker in etf_tickers:
        price = etf_overrides.get(ticker)
        if price is None:
            price = resolved.get(googlefinance_symbol(ticker, ()))
        if price is None:
            missing.append(ticker)
        else:
            etfs.append(EtfHolding(ticker=ticker, price_usd=price))

    for currency in fx_roster:
        rate = fx_overrides.get(currency)
        if rate is None:
            rate = resolved.get(fx_symbol(currency))
        if rate is None:
            # Still an error, as before: a rate we could not fetch would value
            # the holding at nothing. A brand-new currency GOOGLEFINANCE does
            # not know lands here, and fx_rate_overrides is the way out.
            missing.append(currency)
        else:
            fx.append(FxPosition(
                currency=currency,
                amount=observed_fx[currency],
                rate_idr=rate,
                from_screenshot=from_screenshot,
            ))

    snapshot = Snapshot(
        date=date,
        banks=obs.banks,
        ajaib_usd=obs.ajaib_usd,
        stocks=obs.stocks,
        etfs=etfs,
        fx=fx,
        fx_total_idr=obs.fx_total_idr,
    )

    checks = check_snapshot(
        snapshot, holdings, fx_expected=fx_roster, etf_expected=etf_tickers
    )
    if missing:
        detail = "; ".join(f"{sym} -> {cell}" for sym, cell in unresolved.items())
        checks["errors"].insert(0, (
            f"Market data unresolved for: {', '.join(missing)}. "
            f"The sheet returned [{detail}]. Check GOOGLEFINANCE, or ask the "
            "user for the figures and resend them as overrides."
        ))

    fx_rate = await gas.fetch_usdidr()
    rows = assemble_rows(snapshot, start_row, fx_rate, holdings)
    return snapshot, rows, start_row, checks, fx_roster, holdings


@mcp.tool(annotations=READ_ONLY)
async def prepare_snapshot(observations: Observations) -> str:
    """Build and validate this week's snapshot WITHOUT writing to the sheet.

    Report only what you can read off the screenshots. The server picks the
    date, fetches every ETF price and FX rate, looks up ETF share counts in the
    Holdings tab, and computes all formulas and row numbers itself.

    Foreign-currency balances are the exception: report every currency on the
    multi-currency screen with its amount, because that list decides which FX
    rows this week's block contains. Check the preview's FX source column
    before showing it — it names every currency that changed, appeared, or
    dropped out since last week.

    Always call this first and SHOW THE RESULT TO THE USER. It reports the exact
    rows that would be written, the locked USD/IDR rate, and any errors or
    warnings. Nothing is saved.
    """
    snapshot, rows, start_row, checks, fx_roster, holdings = await _build_block(observations)

    return "\n\n".join([
        f"PREVIEW — nothing written. Snapshot date {snapshot.date}.",
        format_preview(rows, start_row, snapshot, holdings, fx_roster),
        format_checks(checks),
        (
            "Fix the errors above before submitting."
            if checks["errors"]
            else "Ready to write. Show this to the user, and call submit_snapshot "
                 "only once they confirm."
        ),
    ])


@mcp.tool(annotations=WRITES)
async def submit_snapshot(observations: Observations, force: bool = False) -> str:
    """Write this week's snapshot to the Google Sheet. THIS MODIFIES THE SHEET.

    Pass the SAME observations you gave prepare_snapshot. Prices and rates are
    re-fetched server-side rather than carried over, so you never retype them.

    Only call this after prepare_snapshot has been shown to the user and they
    have explicitly confirmed. Refuses to write if validation finds errors, or
    if the sheet already contains a block for this date.

    Set force=True only when the user explicitly asks to write a duplicate date.
    """
    snapshot, rows, start_row, checks, fx_roster, holdings = await _build_block(observations)

    if checks["errors"]:
        return (
            "REFUSED — validation failed, nothing was written.\n\n"
            + format_checks(checks)
        )

    try:
        message = await gas.write_rows(rows, start_row, force=force)
    except gas.GasError as exc:
        return f"WRITE FAILED — the sheet was not modified.\n\n{exc}"

    log.info("Wrote %s rows at %s for %s", len(rows), start_row, snapshot.date)
    return "\n\n".join([
        f"WRITTEN — {message}",
        format_preview(rows, start_row, snapshot, holdings, fx_roster),
        format_checks(checks),
    ])


@mcp.tool(annotations=READ_ONLY)
async def get_summary() -> str:
    """Read back the two dashboard tables: week-to-week trend and asset breakdown.

    Call this immediately after a successful submit_snapshot and show both
    tables to the user — it is how they see the week land. The trend table
    covers every asset category plus the TOTAL row.
    """
    summary = await gas.fetch_summary()
    return "\n\n".join([
        "## Week-to-Week Trend",
        _markdown_table(summary["trend"]["values"]),
        "## Asset Breakdown",
        _markdown_table(summary["breakdown"]["values"]),
    ])


@mcp.tool(annotations=READ_ONLY)
async def get_holdings() -> str:
    """Show the Holdings tab: the ETF roster + share counts, and the FX fallback
    amounts + cost basis.

    This is the source of truth for which ETFs the weekly block contains and how
    many shares of each. Use it to check the roster before editing it, or when
    the user asks what the tracker thinks they hold.
    """
    holdings = parse_holdings(await gas.fetch_holdings())
    return _format_holdings(holdings)


@mcp.tool(annotations=READ_ONLY)
async def prepare_holding_edit(edits: list[HoldingEdit]) -> str:
    """Preview changes to the Holdings tab WITHOUT writing.

    Use this to add a new ETF, remove one, correct a share count, or set a cost
    basis. A wrong share count silently corrupts every future snapshot, so this
    always previews first: it shows the tab before and after, and writes
    nothing. SHOW THE RESULT TO THE USER, then call submit_holding_edit with the
    same edits once they confirm.
    """
    before = parse_holdings(await gas.fetch_holdings())
    ops = _effective_ops(before, edits)
    after = _apply_ops(before, ops)
    return "\n\n".join([
        "PREVIEW — nothing written. Proposed Holdings-tab changes:",
        _format_ops(ops),
        "BEFORE:\n" + _format_holdings(before),
        "AFTER:\n" + _format_holdings(after),
        "Show this to the user, and call submit_holding_edit only once they confirm.",
    ])


@mcp.tool(annotations=WRITES)
async def submit_holding_edit(edits: list[HoldingEdit]) -> str:
    """Apply changes to the Holdings tab. THIS MODIFIES THE SHEET.

    Pass the SAME edits you gave prepare_holding_edit, and only after the user
    has seen the preview and confirmed. For a 'set' that omits avg, the existing
    cost basis is carried forward rather than cleared.
    """
    before = parse_holdings(await gas.fetch_holdings())
    ops = _effective_ops(before, edits)

    try:
        message, new_raw = await gas.write_holdings(ops)
    except gas.GasError as exc:
        return f"WRITE FAILED — the Holdings tab was not modified.\n\n{exc}"

    log.info("Edited Holdings tab: %s", message)
    return "\n\n".join([
        f"WRITTEN — {message}",
        _format_holdings(parse_holdings(new_raw)),
    ])


"""get_today_wib used to be a tool. It no longer is: prepare_snapshot resolves
the date itself, so exposing it only created a step for the model to forget."""


def _effective_ops(holdings: Holdings, edits: list[HoldingEdit]) -> list[dict]:
    """Turn HoldingEdits into Apps Script ops, resolved against current state.

    A 'set' that omits avg carries the existing cost basis forward, so changing
    a share count never silently wipes one. The Apps Script does a full-row
    write, so resolving avg here (rather than there) keeps that behaviour
    without the writer needing to read first.
    """
    ops: list[dict] = []
    for edit in edits:
        if edit.op == "delete":
            ops.append({"op": "delete", "kind": edit.kind, "symbol": edit.symbol})
            continue
        section = holdings.etfs if edit.kind == "ETF" else holdings.fx
        existing = section.get(edit.symbol) or {}
        avg = edit.avg if edit.avg is not None else existing.get("avg")
        ops.append({
            "op": "set", "kind": edit.kind, "symbol": edit.symbol,
            "qty": edit.qty, "avg": avg,
        })
    return ops


def _apply_ops(holdings: Holdings, ops: list[dict]) -> Holdings:
    """Apply ops to a copy of `holdings`, for the preview's AFTER view."""
    etfs = {k: dict(v) for k, v in holdings.etfs.items()}
    fx = {k: dict(v) for k, v in holdings.fx.items()}
    for op in ops:
        section = etfs if op["kind"] == "ETF" else fx
        if op["op"] == "delete":
            section.pop(op["symbol"], None)
        else:
            section[op["symbol"]] = {"qty": op["qty"], "avg": op.get("avg")}
    return Holdings(etfs=etfs, fx=fx)


def _format_ops(ops: list[dict]) -> str:
    """Render the proposed ops as a short, scannable list."""
    if not ops:
        return "  (no changes)"
    lines: list[str] = []
    for op in ops:
        if op["op"] == "delete":
            lines.append(f"  delete  {op['kind']:<3} {op['symbol']}")
        else:
            avg = op.get("avg")
            tail = "" if avg is None else f"  avg={avg:g}"
            lines.append(f"  set     {op['kind']:<3} {op['symbol']}  qty={op['qty']:g}{tail}")
    return "\n".join(lines)


def _format_holdings(holdings: Holdings) -> str:
    """Render the Holdings tab as a plain, aligned table."""
    def cell(v) -> str:
        return "" if v is None else f"{v:g}"

    lines = [
        f"{'kind':<4}  {'symbol':<8} {'qty':>14}  {'avg':>10}",
        f"{'-' * 4}  {'-' * 8} {'-' * 14}  {'-' * 10}",
    ]
    for ticker, rec in holdings.etfs.items():
        lines.append(f"{'ETF':<4}  {ticker:<8} {cell(rec.get('qty')):>14}  {cell(rec.get('avg')):>10}")
    for currency, rec in holdings.fx.items():
        lines.append(f"{'FX':<4}  {currency:<8} {cell(rec.get('qty')):>14}  {cell(rec.get('avg')):>10}")
    if not holdings.etfs and not holdings.fx:
        lines.append("  (the Holdings tab is empty)")
    return "\n".join(lines)


def _markdown_table(values: list[list[str]]) -> str:
    """Render a 2D array of display strings as a markdown table."""
    if not values:
        return "_(empty)_"
    header, *body = values
    width = len(header)
    lines = [
        "| " + " | ".join(str(c) for c in header) + " |",
        "|" + "---|" * width,
    ]
    for row in body:
        cells = [str(c) for c in row] + [""] * (width - len(row))
        lines.append("| " + " | ".join(cells[:width]) + " |")
    return "\n".join(lines)
