"""Tests for the deterministic layer: assembly and validation.

These cover the transforms that used to live in `portfolio_tracker.py` — the
arithmetic that must never regress, because a silent error here writes wrong
numbers into a financial record.

Run with:  python -m pytest tests/ -q
"""

from __future__ import annotations

import pytest

from tracker.assemble import assemble_rows
from tracker.checks import check_snapshot
from tracker.config import BANK_ACCOUNTS, ETF_TICKERS, NUM_COLS, ROSTER, STOCK_TICKERS
from tracker.models import BankBalance, EtfHolding, Snapshot, StockHolding

START_ROW = 1600
FX = 16250.0


def make_snapshot(**overrides) -> Snapshot:
    """A complete, valid snapshot; override any field to test a variation."""
    data = {
        "date": "2026-08-14",
        "banks": [BankBalance(account=a, value_idr=1_000_000) for a in BANK_ACCOUNTS],
        "ajaib_usd": 412.5,
        "stocks": [
            StockHolding(ticker="BBCA", lots=44, price_idr=8300, avg_idr=7900),
            StockHolding(ticker="ICBP", lots=10, price_idr=11000, avg_idr=10500),
            StockHolding(ticker="BBRI", lots=25, price_idr=4200, avg_idr=4000),
        ],
        "etfs": [EtfHolding(ticker=t, price_usd=100.0) for t in ETF_TICKERS],
    }
    data.update(overrides)
    return Snapshot(**data)


# ── Assembly ─────────────────────────────────────────────────────────────────

def test_block_shape_and_order():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)

    assert len(rows) == len(ROSTER) == 23
    assert all(len(r) == NUM_COLS for r in rows)
    # Order comes from ROSTER, so it cannot drift.
    assert [r[2] for r in rows] == list(ROSTER)
    assert all(r[0] == "2026-08-14" for r in rows)


def test_stock_lots_are_converted_to_shares():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)
    bbca = next(r for r in rows if r[2] == "BBCA")

    assert bbca[5] == 44 * 100  # 44 lots -> 4400 shares
    assert bbca[6] == 8300


def test_etf_quantity_comes_from_holdings_not_the_model():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)
    voo = next(r for r in rows if r[2] == "VOO")

    # holdings.json says 2.5; the model supplied no quantity at all.
    assert voo[5] == 2.5
    assert voo[6] == 100.0


def test_formulas_reference_their_own_row_and_the_fx_anchor():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)

    voo_index = ROSTER.index("VOO")
    r = START_ROW + voo_index
    voo = rows[voo_index]

    assert voo[3] == f"=F{r}*G{r}*$K${START_ROW}"
    assert voo[4] == f'=CONCATENATE(A{r},"-",B{r})'

    bbca_index = ROSTER.index("BBCA")
    rb = START_ROW + bbca_index
    assert rows[bbca_index][3] == f"=F{rb}*G{rb}"


def test_ajaib_converts_usd_via_the_anchor():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)
    ajaib = next(r for r in rows if r[2] == "Ajaib")

    assert ajaib[3] == f"=412.5*$K${START_ROW}"
    assert ajaib[1] == "Cash"


def test_fx_rate_is_locked_on_the_first_row_only():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)

    assert rows[0][10] == 16250.0
    assert all(r[10] == "" for r in rows[1:])


def test_fx_falls_back_to_formula_when_unavailable():
    rows = assemble_rows(make_snapshot(), START_ROW, None)
    assert rows[0][10] == '=GOOGLEFINANCE("CURRENCY:USDIDR")'


def test_change_formulas_omitted_when_cost_basis_is_zero():
    """ETFs with avg=null in holdings.json must not emit #DIV/0!."""
    rows = assemble_rows(make_snapshot(), START_ROW, FX)
    voo = next(r for r in rows if r[2] == "VOO")

    assert voo[7] == 0        # avg is null in holdings.json
    assert voo[8] == ""       # I — no divide-by-zero
    assert voo[9] == ""       # J


def test_change_formulas_present_when_cost_basis_is_known():
    rows = assemble_rows(make_snapshot(), START_ROW, FX)
    idx = ROSTER.index("BBCA")
    r = START_ROW + idx

    assert rows[idx][8] == f"=(G{r}-H{r})/H{r}"
    assert rows[idx][9] == f"=(G{r}-H{r})*F{r}"


def test_bank_balances_are_written_as_plain_integers():
    snap = make_snapshot(
        banks=[BankBalance(account=a, value_idr=5_000) for a in BANK_ACCOUNTS]
    )
    rows = assemble_rows(snap, START_ROW, FX)
    mandiri = next(r for r in rows if r[2] == "Mandiri")

    assert mandiri[3] == 5_000
    assert mandiri[1] == "Cash"
    assert next(r for r in rows if r[2] == "Superbank Deposit")[1] == "Deposit"
    assert next(r for r in rows if r[2] == "Bibit")[1] == "MF Bonds"


# ── Validation ───────────────────────────────────────────────────────────────

def test_complete_snapshot_passes():
    assert check_snapshot(make_snapshot())["errors"] == []


def test_missing_account_is_an_error():
    partial = [BankBalance(account=a, value_idr=1) for a in BANK_ACCOUNTS[:-1]]
    result = check_snapshot(make_snapshot(banks=partial))

    assert any("Missing bank account" in e for e in result["errors"])
    assert BANK_ACCOUNTS[-1] in result["errors"][0]


def test_duplicate_ticker_is_an_error():
    dupes = [
        StockHolding(ticker="BBCA", lots=1, price_idr=1, avg_idr=1),
        StockHolding(ticker="BBCA", lots=2, price_idr=2, avg_idr=2),
        StockHolding(ticker="ICBP", lots=1, price_idr=1, avg_idr=1),
        StockHolding(ticker="BBRI", lots=1, price_idr=1, avg_idr=1),
    ]
    result = check_snapshot(make_snapshot(stocks=dupes))
    assert any("Duplicate stock" in e for e in result["errors"])


def test_price_far_from_cost_basis_warns_without_blocking():
    stocks = [
        StockHolding(ticker="BBCA", lots=44, price_idr=20000, avg_idr=7900),
        StockHolding(ticker="ICBP", lots=10, price_idr=11000, avg_idr=10500),
        StockHolding(ticker="BBRI", lots=25, price_idr=4200, avg_idr=4000),
    ]
    result = check_snapshot(make_snapshot(stocks=stocks))

    assert result["errors"] == []
    assert any("BBCA" in w and "+153%" in w for w in result["warnings"])


def test_zero_balance_warns():
    banks = [BankBalance(account=a, value_idr=0) for a in BANK_ACCOUNTS]
    result = check_snapshot(make_snapshot(banks=banks))
    assert any("Zero balance" in w for w in result["warnings"])


# ── Schema ───────────────────────────────────────────────────────────────────

def test_unknown_ticker_is_rejected_by_the_schema():
    with pytest.raises(Exception):
        StockHolding(ticker="TSLA", lots=1, price_idr=1, avg_idr=1)


def test_malformed_date_is_rejected():
    with pytest.raises(Exception):
        make_snapshot(date="14/08/2026")
