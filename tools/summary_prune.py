#!/usr/bin/env python3
"""
Drop named rows from the results workbook's Summary tab.

Written for one job: removing the rows that were reconstructed from the old
Register and customer tabs, once a fresh assessment has replaced them. A
reconstruction can only carry what the workbook happened to keep -- it has no
outflow counts at all, and its S.no was matched on a name or a national ID
rather than read off the application -- so once the real figures exist, the
reconstruction is worse than nothing.

Rows are named by Assessment ID, one per line, and only those are touched.
Nothing else in the workbook changes: the Register keeps every assessment
that ever ran, and the detail tabs keep their rows.

    python3 tools/summary_prune.py --ids backfilled_ids.txt --dry-run
    python3 tools/summary_prune.py --ids backfilled_ids.txt
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tools" / "crb_deviation"))

from app import sheets                                    # noqa: E402

# Deleting rows renumbers everything below, so they go bottom-up and in one
# request: a batch applied top-down would take the wrong rows out.
def delete_ops(gid: int, rows: list[int]) -> list[dict]:
    """One deleteDimension per contiguous run of rows, highest first."""
    ops, run = [], []
    for r in sorted(rows, reverse=True):
        if run and run[-1] == r + 1:
            run.append(r)
        else:
            if run:
                ops.append(_op(gid, run))
            run = [r]
    if run:
        ops.append(_op(gid, run))
    return ops


def _op(gid: int, run: list[int]) -> dict:
    lo, hi = min(run), max(run)
    return {"deleteDimension": {"range": {"sheetId": gid, "dimension": "ROWS",
                                          "startIndex": lo, "endIndex": hi + 1}}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", default="1pljAJK2E5hF9HzoQKASaM3gbpYgs2OPDzjLV1vaMht4")
    ap.add_argument("--ids", required=True, help="file of Assessment IDs to drop, one per line")
    ap.add_argument("--dry-run", action="store_true", help="say what would go, delete nothing")
    args = ap.parse_args()

    drop = {l.strip() for l in Path(args.ids).read_text().splitlines() if l.strip()}
    if not drop:
        print(f"No Assessment IDs in {args.ids}.", file=sys.stderr)
        return 2

    tools = ROOT / "tools" / "crb_deviation"
    sys.path.insert(0, str(tools))
    from intake_rerun import _session                      # noqa: E402
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    session = (_session(tools / "token.json", tools,
                        ["https://www.googleapis.com/auth/spreadsheets.readonly"])
               if args.dry_run else _session(tools / "token_write.json", tools, scopes))
    sheets.SHEET_ID = args.results

    meta = sheets._call(session, "GET", f"{sheets.API}/{args.results}",
                        params={"fields": "sheets.properties(sheetId,title)"})
    gid = next((s["properties"]["sheetId"] for s in meta["sheets"]
                if s["properties"]["title"] == sheets.SUMMARY), None)
    if gid is None:
        print("No Summary tab on that workbook.", file=sys.stderr)
        return 2

    key = sheets._col_letter(sheets._key_col(sheets.SUMMARY_COLS))
    res = sheets._call(session, "GET", f"{sheets.API}/{args.results}/values/'{sheets.SUMMARY}'!{key}2:{key}",
                       params={"valueRenderOption": "UNFORMATTED_VALUE"})
    ids = [str(r[0]).strip() if r else "" for r in res.get("values") or []]
    # Row 1 is the header, so a value at index i sits on sheet row i + 2,
    # which is zero-based row index i + 1.
    rows = [i + 1 for i, a in enumerate(ids) if a in drop]
    missing = drop - set(ids)
    print(f"Summary holds {sum(1 for a in ids if a)} row(s); {len(rows)} named for deletion"
          + (f"; {len(missing)} named ID(s) are not on the tab" if missing else "") + ".")
    if not rows:
        return 0
    ops = delete_ops(gid, rows)
    print(f"{len(ops)} deleteDimension request(s), bottom-up.")
    if args.dry_run:
        print("Dry run: nothing deleted.")
        return 0
    sheets._batch(session, ops)
    left = sheets._call(session, "GET",
                        f"{sheets.API}/{args.results}/values/'{sheets.SUMMARY}'!{key}2:{key}",
                        params={"valueRenderOption": "UNFORMATTED_VALUE"}).get("values") or []
    print(f"Done. {sum(1 for r in left if r and str(r[0]).strip())} row(s) remain.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
