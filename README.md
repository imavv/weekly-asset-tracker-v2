# weekly-asset-tracker

Weekly automation that turns my banking/brokerage screenshots into a portfolio
snapshot row in my Google Sheets tracker (cash, stocks, ETFs, deposits, bonds).

**Frontend:** Claude Desktop / mobile — I drop in screenshots and confirm.
**Backend:** a remote [MCP](https://modelcontextprotocol.io) server on Vercel that
does all the arithmetic and writes to the sheet through a Google Apps Script
endpoint.

```
screenshots → Claude reads them → MCP server assembles + validates → Apps Script → Sheet
```

Claude reports only what it can see (`{"ticker": "VOO", "price_usd": 512.34}`,
`{"currency": "USD", "amount": 4800}`). Every derived value — ETF share counts,
exchange rates, lot conversion, spreadsheet formulas, row numbers, FX
conversion — is computed server-side, so the model never touches the
arithmetic.

Foreign-currency balances are the one quantity read off a screenshot rather
than stored: the multi-currency screen decides which currencies get a row and
how much each holds, and the sheet's **Holdings tab** is only the fallback.

ETF share counts and the ETF roster live in that Holdings tab too, fetched live
on every run and editable from chat (`prepare_holding_edit` /
`submit_holding_edit`), so adding or removing an ETF needs no redeploy.

See [`CONTEXT.md`](CONTEXT.md) for architecture, deployment and the security
model.
