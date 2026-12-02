#!/usr/bin/env python3
"""
Give every intake customer a Summary row, including the ones with no figures.

A customer the engine cannot assess would otherwise be missing from the tab,
and a tab that silently omits people reads as complete when it is not. This
writes a stand-in row for each of them: the cells the intake sheet owns, a
Status of "Not assessed", and the reason in the last column -- the error the
run recorded, or what the CRB cell holds instead of a link.

Nothing is invented. Every engine figure stays empty, because there is no
assessment behind it; only what a person typed on the intake row is copied,
plus the band they noted themselves.

Re-runnable: the stand-in rows are the ones with no Assessment ID, so they
are cleared and rebuilt each time. A customer assessed since the last run
loses their stand-in and keeps their real row.

    python3 tools/summary_placeholders.py --dry-run
    python3 tools/summary_placeholders.py
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tools" / "crb_deviation"))
sys.path.insert(0, str(ROOT / "tools"))

import google_io as gio                                    # noqa: E402
from app import sheets                                     # noqa: E402
from intake_rerun import _session                          # noqa: E402
from summary_prune import delete_ops                       # noqa: E402

REASON = "Not assessed because"
# What the ops team types into the CRB cell when the bureau returns nothing.
NO_REPORT = ("no record", "no crb", "invalid crn", "not found", "n/a", "no report")


def ensure_column(session, sid: str, gid: int, n_cols: int) -> list[dict]:
    """Widen the tab to hold the reason column, and give it its header."""
    i = len(sheets.SUMMARY_COLS) - 1
    col = sheets.SUMMARY_COLS[i]
    ops: list[dict] = []
    if n_cols < len(sheets.SUMMARY_COLS):
        ops.append({"appendDimension": {"sheetId": gid, "dimension": "COLUMNS",
                                        "length": len(sheets.SUMMARY_COLS) - n_cols}})
    ops.append({"updateCells": {
        "range": {"sheetId": gid, "startRowIndex": 0, "endRowIndex": 1,
                  "startColumnIndex": i, "endColumnIndex": i + 1},
        "rows": [{"values": [{"userEnteredValue": {"stringValue": col.header},
                              "userEnteredFormat": {
                                  "backgroundColor": sheets.NAVY, "wrapStrategy": "WRAP",
                                  "verticalAlignment": "MIDDLE",
                                  "textFormat": sheets._text(10, True, sheets._rgb("#FFFFFF"))}}]}],
        "fields": "userEnteredValue,userEnteredFormat"}})
    ops.append({"updateDimensionProperties": {
        "range": {"sheetId": gid, "dimension": "COLUMNS", "startIndex": i, "endIndex": i + 1},
        "properties": {"pixelSize": col.width}, "fields": "pixelSize"}})
    ops.append({"repeatCell": {
        "range": {"sheetId": gid, "startRowIndex": 1, "startColumnIndex": i, "endColumnIndex": i + 1},
        "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}},
        "fields": "userEnteredFormat(wrapStrategy,verticalAlignment)"}})
    return ops


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", default="1pljAJK2E5hF9HzoQKASaM3gbpYgs2OPDzjLV1vaMht4")
    ap.add_argument("--intake", default="1YAcU-5CWo-CKXU7X5Bu3PPcqjMMUm0Nqx96yY68Up4Y")
    ap.add_argument("--intake-tab", default="Analysis post 3rd Aug")
    ap.add_argument("--progress", default="", help="the run's progress JSON, for the exact reason")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    tools = ROOT / "tools" / "crb_deviation"
    reader = _session(tools / "token.json", tools,
                      ["https://www.googleapis.com/auth/spreadsheets.readonly",
                       "https://www.googleapis.com/auth/drive.readonly"])
    writer = reader if args.dry_run else _session(
        tools / "token_write.json", tools, ["https://www.googleapis.com/auth/spreadsheets"])
    sheets.SHEET_ID = args.results

    progress = {}
    if args.progress and Path(args.progress).exists():
        progress = json.loads(Path(args.progress).read_text())

    # --- the intake tab -----------------------------------------------------
    title, rows = gio.read_tab(reader, args.intake, args.intake_tab)
    hdr = [c["text"] for c in rows[1]]
    H = {h: i for i, h in enumerate(hdr)}

    def cell(r, name):
        i = H.get(name)
        return r[i] if i is not None and i < len(r) else {"text": "", "links": []}

    def txt(r, name):
        return cell(r, name)["text"].strip()

    customers = [r for r in rows[2:] if txt(r, "Customer Name")]
    print(f"Intake tab {title!r}: {len(customers)} customer(s).")

    # --- what the Summary already holds -------------------------------------
    meta = sheets._call(reader, "GET", f"{sheets.API}/{args.results}",
                        params={"fields": "sheets.properties(sheetId,title,gridProperties.columnCount)"})
    tab = next((s["properties"] for s in meta["sheets"]
                if s["properties"]["title"] == sheets.SUMMARY), None)
    if tab is None:
        print("No Summary tab on that workbook.", file=sys.stderr)
        return 2
    gid, n_cols = tab["sheetId"], tab["gridProperties"]["columnCount"]

    last = sheets._col_letter(len(sheets.SUMMARY_COLS) - 1)
    grid = sheets._call(reader, "GET", f"{sheets.API}/{args.results}/values/'{sheets.SUMMARY}'!A2:{last}",
                        params={"valueRenderOption": "UNFORMATTED_VALUE"}).get("values") or []
    C = {c.header: i for i, c in enumerate(sheets.SUMMARY_COLS)}

    def at(row, h):
        i = C[h]
        return str(row[i]).strip() if i < len(row) else ""

    assessed_snos = {at(r, "S.no") for r in grid if at(r, "Assessment ID") and at(r, "S.no")}
    stale = [i + 1 for i, r in enumerate(grid)
             if any(str(x).strip() for x in r) and not at(r, "Assessment ID")]
    print(f"Summary: {sum(1 for r in grid if at(r, 'Assessment ID'))} assessed row(s), "
          f"{len(stale)} stand-in row(s) to rebuild.")

    # --- build a stand-in for every customer with no assessed row -----------
    def reason_for(r, sno: str) -> str:
        got = progress.get(sno)
        if got and got.get("status") not in (None, "Done", "Blocked at CRB", "Awaiting statement"):
            return f"{got['status']}: {got['result']}"
        shown = txt(r, "CRB Link")
        if not [l for l in cell(r, "CRB Link")["links"] if gio.drive_id(l)]:
            if shown and any(w in shown.casefold() for w in NO_REPORT):
                return (f"The bureau returned nothing for this applicant: the CRB cell reads "
                        f"{shown!r}. Pull a report, or record that there is none.")
            return ("No CRB report link on the intake row"
                    + (f": the cell holds {shown!r}" if shown else ": the cell is empty")
                    + ". Paste the Drive link to the bureau PDF.")
        if got:
            return f"{got['status']}: {got['result']}"
        return "Not run through Ledger yet."

    out = []
    for r in customers:
        sno = txt(r, "S.No")
        if sno and sno in assessed_snos:
            continue
        values = {
            "S.no": sno or None,
            "Cust ID": txt(r, "Cust ID") or None,
            "Customer Name": txt(r, "Customer Name"),
            "TYPE of customer": txt(r, "TYPE of customer") or None,
            "National ID": txt(r, "ID Copy") or None,
            "Type of Statement": txt(r, "Type of statement") or None,
            # The band the ops team read off the report themselves. It is
            # their note, not an assessment, and the reason column says so.
            "CRB": txt(r, "CRB band (AA, BB etc)") or None,
            "Status": "Not assessed",
            "Business Type": txt(r, "Business Type") or None,
            REASON: reason_for(r, sno),
        }
        out.append([values.get(c.header) for c in sheets.SUMMARY_COLS])

    print(f"{len(out)} stand-in row(s) to write.")
    if args.dry_run:
        for row in out[:6]:
            print("   ", row[C["S.no"]], "|", row[C["Customer Name"]], "|", row[C[REASON]][:90])
        print("Dry run: nothing written.")
        return 0

    ops = ensure_column(writer, args.results, gid, n_cols)
    ops += delete_ops(gid, stale)
    sheets._batch(writer, ops)
    for i in range(0, len(out), 200):
        sheets._batch(writer, [sheets._append(gid, sheets.SUMMARY_COLS, out[i:i + 200])])
        print(f"  wrote {min(i + 200, len(out))}/{len(out)}")
    print(f"Done: {sheets.spreadsheet_url(gid)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
