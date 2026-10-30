/**
 * Portfolio Tracker — GAS Web App Endpoint
 *
 * Deploy as: Extensions → Apps Script → Deploy → New Deployment
 *   Type: Web App
 *   Execute as: Me
 *   Who has access: Anyone  (secured by SECRET_TOKEN below)
 *
 * After deploying, copy the /exec URL — that's your GAS_ENDPOINT.
 *
 * CONFIG ─────────────────────────────────────────────────────────
 */
const SECRET_TOKEN   = "REPLACE_WITH_YOUR_SECRET";    // any random string
const SHEET_NAME     = "Sheet1";                       // your tracker tab name
const SPREADSHEET_ID = "REPLACE_WITH_YOUR_SHEET_ID";  // from the Sheet URL
const SCRATCH_SHEET  = "_price_scratch";               // hidden tab, auto-created
const HOLDINGS_SHEET = "Holdings";                     // qty/avg source of truth
// ────────────────────────────────────────────────────────────────

// The two kinds of row the Holdings tab holds. ETF rows are the ETF roster
// itself (which tickers exist) plus their share counts; FX rows are the
// fallback amounts + cost basis for the screenshot-driven FX roster. A symbol
// is interpolated nowhere dangerous, but it is still validated to ticker shape
// so a stray "=" can never land in a cell as a formula.
const HOLDINGS_KINDS = ["ETF", "FX"];
const HOLDINGS_SYMBOL_RE = /^[A-Z0-9.:-]{1,24}$/;

/**
 * GET handler.
 *
 * Request:  GET {endpoint}?token=your-secret
 * Response (default): { status, start_row, holdings:[{kind,symbol,qty,avg}] }
 *
 * The default response now carries the Holdings tab alongside start_row, so the
 * MCP server resolves the roster AND the write position in a single round-trip.
 * action=holdings returns just the table, for the read-only / preview path.
 */
function doGet(e) {
  try {
    if (e.parameter.token !== SECRET_TOKEN) {
      return respond(403, "Unauthorized");
    }

    const ss    = SpreadsheetApp.openById(SPREADSHEET_ID);
    const sheet = ss.getSheetByName(SHEET_NAME);

    if (!sheet) {
      return respond(404, `Sheet "${SHEET_NAME}" not found`);
    }

    // ── action=summary → return the two dashboard tables ──────────────
    // Return display values AND per-cell formatting so the rendered image
    // matches the sheet exactly (don't change the format).
    if (e.parameter.action === "summary") {
      const out = ContentService.createTextOutput(
        JSON.stringify({
          status:    200,
          trend:     rangeData(trendRange(sheet)),      // Week-to-Week Trend
          breakdown: rangeData(breakdownRange(sheet)),  // Asset Breakdown
        })
      );
      out.setMimeType(ContentService.MimeType.JSON);
      return out;
    }

    // ── action=prices → resolve GOOGLEFINANCE to STATIC numbers ───────
    // Why not just write =GOOGLEFINANCE into column G? Because that formula
    // recalculates forever, so every past week's snapshot would silently
    // rewrite itself to today's price. We resolve it here and hand back plain
    // numbers, which get stored as fixed values.
    if (e.parameter.action === "prices") {
      return resolvePrices(e.parameter.tickers);
    }

    // ── action=holdings → return just the Holdings tab ────────────────
    if (e.parameter.action === "holdings") {
      const out = ContentService.createTextOutput(
        JSON.stringify({ status: 200, holdings: readHoldings(ss) })
      );
      out.setMimeType(ContentService.MimeType.JSON);
      return out;
    }

    // ── default → next empty row in column A, plus the Holdings table ──
    // Find last row with data in col A, then go one past it
    const lastRow = sheet.getRange("A:A")
                         .getValues()
                         .reduce((last, [val], i) => val !== "" ? i + 1 : last, 0);
    const startRow = lastRow + 1;

    const output = ContentService.createTextOutput(
      JSON.stringify({ status: 200, start_row: startRow, holdings: readHoldings(ss) })
    );
    output.setMimeType(ContentService.MimeType.JSON);
    return output;

  } catch (err) {
    return respond(500, `Server error: ${err.message}`);
  }
}

/**
 * POST handler — writes rows to the sheet, OR edits the Holdings tab.
 *
 * Snapshot write (default) body:
 * {
 *   "token": "your-secret",
 *   "start_row": 1585,          // first row to write (integer)
 *   "rows": [                   // the block's rows, each an 11-element array
 *     ["2026-06-16", "Cash", "Mandiri", 12500000, "", "", "", "", "", "", "=GOOGLEFINANCE(\"CURRENCY:USDIDR\")"],
 *     ...
 *   ]
 * }
 *
 * Holdings edit body:
 * {
 *   "token": "your-secret",
 *   "action": "holdings",
 *   "ops": [
 *     { "op": "set",    "kind": "ETF", "symbol": "QQQ", "qty": 2.5, "avg": null },
 *     { "op": "delete", "kind": "ETF", "symbol": "XLE" }
 *   ]
 * }
 *
 * Formula strings (e.g. "=F1573*G1573") are written as-is — Sheets evaluates them.
 */
function doPost(e) {
  try {
    // ── 1. Parse body ──────────────────────────────────────────
    const payload = JSON.parse(e.postData.contents);

    // ── 2. Auth check ──────────────────────────────────────────
    if (payload.token !== SECRET_TOKEN) {
      return respond(403, "Unauthorized");
    }

    const ss = SpreadsheetApp.openById(SPREADSHEET_ID);

    // ── 2a. Holdings edit dispatch ─────────────────────────────
    // A write carrying action:"holdings" edits the Holdings tab instead of
    // appending a snapshot block. Kept on the same endpoint so there is one
    // shared secret, not two.
    if (String(payload.action || "") === "holdings") {
      return writeHoldings(ss, payload.ops);
    }

    // ── 3. Validate shape ──────────────────────────────────────
    const startRow = parseInt(payload.start_row);
    const rows     = payload.rows;

    if (!startRow || !Array.isArray(rows) || rows.length === 0) {
      return respond(400, "Missing or invalid start_row / rows");
    }

    const numCols = 11; // A–K
    for (let i = 0; i < rows.length; i++) {
      if (!Array.isArray(rows[i]) || rows[i].length !== numCols) {
        return respond(400, `Row ${i} does not have exactly ${numCols} columns (got ${rows[i]?.length})`);
      }
    }

    // ── 4. Write to sheet ──────────────────────────────────────
    const sheet = ss.getSheetByName(SHEET_NAME);

    if (!sheet) {
      return respond(404, `Sheet "${SHEET_NAME}" not found`);
    }

    // ── 4a. Duplicate-date guard ───────────────────────────────
    // Chat is freeform — "hmm, try again?" is an easy way to append a second
    // block for the same week and silently inflate the summary. Refuse
    // unless the caller explicitly passes force:true.
    const blockDate = String(rows[0][0]).trim();
    if (payload.force !== true && dateAlreadyPresent(sheet, blockDate)) {
      return respond(409,
        `A block dated ${blockDate} already exists in this sheet — refusing to ` +
        `write a duplicate. Pass force:true to override.`);
    }

    const range = sheet.getRange(startRow, 1, rows.length, numCols);

    // USER_ENTERED so formula strings are evaluated by Sheets, not stored as text
    range.setValues(rows);
    SpreadsheetApp.flush();

    return respond(200, `OK — wrote ${rows.length} rows starting at row ${startRow}`);

  } catch (err) {
    return respond(500, `Server error: ${err.message}`);
  }
}

/**
 * Resolve tickers to STATIC prices using the sheet's own GOOGLEFINANCE.
 *
 * Writes formulas to a hidden scratch tab, waits for them to settle, reads the
 * computed numbers, then clears it. Returns { status, prices: {TICKER: number} }.
 * Tickers that fail to resolve are simply absent from `prices` — the caller
 * decides what to do about them.
 */
function resolvePrices(tickersParam) {
  // Sanitise hard: these strings are interpolated into a formula, and they
  // originate from a language model. Allow only ticker-shaped input.
  // Accepts bare tickers ("VOO") and currency pairs ("CURRENCY:CNYIDR").
  const tickers = String(tickersParam || "")
    .split(",")
    .map(function (t) { return t.trim().toUpperCase(); })
    .filter(function (t) { return /^[A-Z0-9.:-]{1,24}$/.test(t); });

  if (!tickers.length) {
    return respond(400, "No valid tickers supplied");
  }

  const ss = SpreadsheetApp.openById(SPREADSHEET_ID);
  let scratch = ss.getSheetByName(SCRATCH_SHEET);
  if (!scratch) {
    scratch = ss.insertSheet(SCRATCH_SHEET);
    scratch.hideSheet();
  }
  scratch.clearContents();

  // No attribute argument: it defaults to "price" for securities, and currency
  // pairs ("CURRENCY:CNYIDR") only accept the bare form. Passing "price" to a
  // currency pair yields an error.
  //
  // No IFERROR either. It looks defensive but it converts the transient
  // "Loading..." state into "", which the poll below then reads as "settled,
  // no value" — so a cold symbol is reported unresolvable on the first pass.
  const formulas = tickers.map(function (t) {
    return ['=GOOGLEFINANCE("' + t + '")'];
  });
  const range = scratch.getRange(1, 1, formulas.length, 1);
  range.setFormulas(formulas);
  SpreadsheetApp.flush();

  // Poll until every cell holds an actual number. A cell still loading, or in
  // an error state, is not a number — so this waits out the fetch and gives up
  // only on something genuinely unavailable.
  let values = range.getValues();
  for (let attempt = 0; attempt < 15; attempt++) {
    const pending = values.some(function (r) { return typeof r[0] !== "number"; });
    if (!pending) break;
    Utilities.sleep(1000);
    SpreadsheetApp.flush();
    values = range.getValues();
  }

  // Anything that did not settle to a positive number is reported back with
  // whatever the cell actually held ("#N/A", "Loading...", ""), so a failure is
  // diagnosable from the tool output instead of silently absent.
  const prices = {};
  const unresolved = {};
  tickers.forEach(function (t, i) {
    const v = values[i] ? values[i][0] : "";
    if (typeof v === "number" && v > 0) {
      prices[t] = v;
    } else {
      unresolved[t] = String(v) || "(blank)";
    }
  });

  scratch.clearContents();

  const out = ContentService.createTextOutput(
    JSON.stringify({ status: 200, prices: prices, unresolved: unresolved })
  );
  out.setMimeType(ContentService.MimeType.JSON);
  return out;
}


/**
 * Read the Holdings tab into [{kind, symbol, qty, avg}], in sheet row order.
 *
 * Row order is meaningful: it is the order ETFs appear in each weekly block,
 * and the order known currencies are listed in. A blank qty/avg comes back as
 * null so the caller can tell "zero" from "not set" — avg is routinely unset.
 *
 * Returns [] when the tab does not exist yet, so the first deploy is safe
 * before the tab has been created; the MCP server turns an empty roster into a
 * loud validation error rather than writing a block with no ETFs.
 */
function readHoldings(ss) {
  const sheet = ss.getSheetByName(HOLDINGS_SHEET);
  if (!sheet) return [];

  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return [];   // header only, or empty

  // A..D = Kind, Symbol, Qty, Avg. Data starts at row 2.
  const values = sheet.getRange(2, 1, lastRow - 1, 4).getValues();
  const out = [];
  for (let i = 0; i < values.length; i++) {
    const kind   = String(values[i][0]).trim().toUpperCase();
    const symbol = String(values[i][1]).trim().toUpperCase();
    if (!symbol) continue;      // skip blank spacer rows

    const qtyRaw = values[i][2];
    const avgRaw = values[i][3];
    out.push({
      kind:   kind,
      symbol: symbol,
      qty:    (qtyRaw === "" || qtyRaw === null) ? null : Number(qtyRaw),
      avg:    (avgRaw === "" || avgRaw === null) ? null : Number(avgRaw),
    });
  }
  return out;
}


/**
 * Apply a list of set/delete ops to the Holdings tab.
 *
 * Each op is { op:"set", kind, symbol, qty, avg } or { op:"delete", kind, symbol }.
 * A "set" updates the matching row in place, or inserts a new one at the end of
 * its kind's group so ETF and FX rows stay contiguous. Ops are validated hard —
 * kind must be ETF/FX, symbol must be ticker-shaped, qty/avg must be numbers —
 * because these values originate from a language model and land in a cell.
 *
 * Returns { status, message, holdings } with the tab's new contents, so the
 * caller can show what landed.
 */
function writeHoldings(ss, ops) {
  if (!Array.isArray(ops) || ops.length === 0) {
    return respond(400, "Missing or empty 'ops' for holdings write");
  }

  // Create the tab (with header) on first write.
  let sheet = ss.getSheetByName(HOLDINGS_SHEET);
  if (!sheet) {
    sheet = ss.insertSheet(HOLDINGS_SHEET);
    sheet.getRange(1, 1, 1, 4).setValues([["Kind", "Symbol", "Qty", "Avg"]]);
    sheet.getRange(1, 1, 1, 4).setFontWeight("bold");
  }

  const applied = [];
  for (let i = 0; i < ops.length; i++) {
    const op     = ops[i] || {};
    const action = String(op.op || "").trim().toLowerCase();
    const kind   = String(op.kind || "").trim().toUpperCase();
    const symbol = String(op.symbol || "").trim().toUpperCase();

    if (HOLDINGS_KINDS.indexOf(kind) === -1) {
      return respond(400, `Op ${i}: kind must be one of ${HOLDINGS_KINDS.join("/")}, got "${kind}"`);
    }
    if (!HOLDINGS_SYMBOL_RE.test(symbol)) {
      return respond(400, `Op ${i}: symbol "${symbol}" is not a valid ticker/currency code`);
    }

    const rowIndex = findHoldingRow(sheet, kind, symbol);   // 1-based sheet row, or 0

    if (action === "delete") {
      if (rowIndex) {
        sheet.deleteRow(rowIndex);
        applied.push(`deleted ${kind} ${symbol}`);
      } else {
        applied.push(`${kind} ${symbol} not found (no-op)`);
      }
      continue;
    }

    if (action === "set") {
      const qty = holdingNumber(op.qty);
      const avg = holdingNumber(op.avg);
      if (qty === null) {
        return respond(400, `Op ${i}: 'set' needs a numeric qty for ${kind} ${symbol}`);
      }
      if (qty < 0 || (avg !== null && avg < 0)) {
        return respond(400, `Op ${i}: qty/avg must be >= 0 for ${kind} ${symbol}`);
      }

      const rowVals = [kind, symbol, qty, avg === null ? "" : avg];
      if (rowIndex) {
        sheet.getRange(rowIndex, 1, 1, 4).setValues([rowVals]);
        applied.push(`updated ${kind} ${symbol} -> qty ${qty}` + (avg === null ? "" : `, avg ${avg}`));
      } else {
        const anchor = lastRowOfKind(sheet, kind);   // insert after this row
        sheet.insertRowAfter(anchor);
        sheet.getRange(anchor + 1, 1, 1, 4).setValues([rowVals]);
        applied.push(`added ${kind} ${symbol} -> qty ${qty}` + (avg === null ? "" : `, avg ${avg}`));
      }
      continue;
    }

    return respond(400, `Op ${i}: op must be 'set' or 'delete', got "${action}"`);
  }

  SpreadsheetApp.flush();

  const out = ContentService.createTextOutput(
    JSON.stringify({ status: 200, message: applied.join("; "), holdings: readHoldings(ss) })
  );
  out.setMimeType(ContentService.MimeType.JSON);
  return out;
}


/** Helper: 1-based sheet row of (kind, symbol) in the Holdings tab, or 0. */
function findHoldingRow(sheet, kind, symbol) {
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return 0;
  const values = sheet.getRange(2, 1, lastRow - 1, 2).getValues();
  for (let i = 0; i < values.length; i++) {
    const k = String(values[i][0]).trim().toUpperCase();
    const s = String(values[i][1]).trim().toUpperCase();
    if (k === kind && s === symbol) return i + 2;   // back to a sheet row
  }
  return 0;
}


/**
 * Helper: the row a new entry of `kind` should be inserted AFTER.
 *
 * If the kind already has rows, that is the last of them, so the new row joins
 * its group. If it has none, it is the last row of the sheet, so a brand-new
 * kind appends at the bottom rather than shoving above an existing group.
 */
function lastRowOfKind(sheet, kind) {
  const lastRow = sheet.getLastRow();
  if (lastRow < 2) return 1;   // only header → insert right after it
  const col = sheet.getRange(2, 1, lastRow - 1, 1).getValues();
  let found = 0;
  for (let i = 0; i < col.length; i++) {
    if (String(col[i][0]).trim().toUpperCase() === kind) found = i + 2;
  }
  return found || lastRow;
}


/** Helper: coerce an incoming qty/avg to a number, or null when blank/invalid. */
function holdingNumber(v) {
  if (v === "" || v === null || v === undefined) return null;
  const n = Number(v);
  return isNaN(n) ? null : n;
}


/**
 * Helper: does column A already contain this date?
 *
 * Each weekly block writes the same date into every one of its rows, so the
 * date appearing anywhere means that week is already recorded. Column A may hold
 * real Date objects or strings depending on how the cell was formatted, so
 * normalise both to yyyy-MM-dd before comparing.
 */
function dateAlreadyPresent(sheet, dateStr) {
  const tz     = Session.getScriptTimeZone();
  const values = sheet.getRange("A:A").getValues();

  for (let i = values.length - 1; i >= 0; i--) {
    const v = values[i][0];
    if (v === "" || v === null) continue;

    const asText = Object.prototype.toString.call(v) === "[object Date]"
      ? Utilities.formatDate(v, tz, "yyyy-MM-dd")
      : String(v).trim();

    if (asText === dateStr) return true;
  }
  return false;
}


/**
 * The Week-to-Week Trend block: header at L4, running down to its TOTAL row.
 *
 * Scanned rather than hardcoded. This range was "L4:O10" until the FX category
 * was added, which pushed TOTAL from row 10 to row 11 — and a fixed range does
 * not fail loudly when that happens, it just silently returns a table with the
 * total missing. Scanning means the next asset class costs nothing here.
 */
function trendRange(sheet) {
  return blockFrom(sheet, 4, 12, 4);   // header row 4, column L, 4 wide (L..O)
}

/** The Asset Breakdown block: header at H13, same scanning rule. */
function breakdownRange(sheet) {
  return blockFrom(sheet, 13, 8, 3);   // header row 13, column H, 3 wide (H..J)
}

/**
 * Helper: a block starting at (headerRow, firstCol), extending down until the
 * first blank cell in that column, and `numCols` wide.
 */
function blockFrom(sheet, headerRow, firstCol, numCols) {
  const available = sheet.getMaxRows() - headerRow + 1;
  const column = sheet
    .getRange(headerRow, firstCol, available, 1)
    .getValues();

  let lastRow = headerRow;
  for (let i = 0; i < column.length; i++) {
    if (String(column[i][0]).trim() === "") break;
    lastRow = headerRow + i;
  }
  return sheet.getRange(headerRow, firstCol, lastRow - headerRow + 1, numCols);
}


/**
 * Helper: read a range and return its display values + per-cell formatting,
 * so the downstream renderer can reproduce the sheet's exact look.
 */
function rangeData(r) {
  return {
    values:      r.getDisplayValues(),  // text exactly as shown (currency, %, mn)
    backgrounds: r.getBackgrounds(),    // "#rrggbb" fill per cell
    fontColors:  r.getFontColors(),     // "#rrggbb" text colour per cell
    fontWeights: r.getFontWeights(),    // "bold" | "normal"
    fontStyles:  r.getFontStyles(),     // "italic" | "normal"
  };
}


/** Helper: return a JSON HTTP response */
function respond(code, message) {
  const output = ContentService.createTextOutput(
    JSON.stringify({ status: code, message })
  );
  output.setMimeType(ContentService.MimeType.JSON);
  return output;
}

/**
 * Manual test for doGet — run in Apps Script editor to verify
 * start_row detection before deploying.
 */
function testDoGet() {
  const fakeEvent = { parameter: { token: SECRET_TOKEN } };
  Logger.log(doGet(fakeEvent).getContent());
}

/**
 * Manual test for action=prices — run in the Apps Script editor to confirm
 * GOOGLEFINANCE resolves before wiring the MCP server up to it.
 */
function testResolvePrices() {
  const fakeEvent = {
    parameter: {
      token: SECRET_TOKEN,
      action: "prices",
      tickers: "VOO,VT,GLD,CURRENCY:USDIDR,CURRENCY:JPYIDR"
    }
  };
  Logger.log(doGet(fakeEvent).getContent());
}

/**
 * Manual test for the Holdings tab — run in the Apps Script editor to confirm
 * reads and edits work before wiring the MCP server up to them.
 */
function testHoldings() {
  const ss = SpreadsheetApp.openById(SPREADSHEET_ID);
  Logger.log("read: " + JSON.stringify(readHoldings(ss)));
  Logger.log("write: " + writeHoldings(ss, [
    { op: "set",    kind: "ETF", symbol: "TEST", qty: 1.23, avg: null },
    { op: "delete", kind: "ETF", symbol: "TEST" }
  ]).getContent());
}

/**
 * Manual test for doPost — run in Apps Script editor to verify
 * your sheet ID and token before deploying.
 */
function testDoPost() {
  const fakeEvent = {
    postData: {
      contents: JSON.stringify({
        token: SECRET_TOKEN,
        start_row: 1585,
        rows: [
          ["2026-06-16","Cash","Mandiri",99999999,"","","","","","","=GOOGLEFINANCE(\"CURRENCY:USDIDR\")"],
          ["2026-06-16","Cash","BCA",    11111111,"","","","","","",""]
        ]
      })
    }
  };
  Logger.log(doPost(fakeEvent).getContent());
}
