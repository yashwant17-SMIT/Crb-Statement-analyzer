#!/usr/bin/env python3
"""
Assess intake rows Ledger never ran, and record them in the results workbook.

The ops queue holds applications that were decided without Ledger: they have
no Ledger assessment, so they are on no tab of the results workbook and on no
row of its Summary. This runs the engine over them exactly as the intake route
does -- bureau first, statements only if the gate opens -- and applies the same
single batchUpdate the Apps Script would apply.

It writes ONLY to the results workbook (Register, Summary, the detail tabs and
one tab per customer). The intake sheet is never touched: the decisions on it
were made by people, and Ledger's view of an old application does not get to
overwrite them.

    # what would run, and why each row could not
    python3 tools/intake_rerun.py --dry-run --snos-from missing.csv

    # the real thing, resumable
    python3 tools/intake_rerun.py --snos-from missing.csv --waive-freshness

--waive-freshness lifts the 15-day limits on the bureau report and on the
statement, which is the only way an application from months ago yields a band
and a revenue figure rather than "out of spec". Say so when reporting the
results: these are the figures the files support, not a live decision.

Progress is kept in a JSON file, so a run that stops can be started again and
picks up where it left off.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "tools" / "crb_deviation"))

import google_io as gio                                    # noqa: E402
from app import intake, intake_fields, sheets              # noqa: E402
from app.statements.base import StatementParseError        # noqa: E402
from app.config import Policy                              # noqa: E402
import app.main as engine                                  # noqa: E402

WAIVED = dict(crb_max_age_days=100_000, statement_max_age_days=100_000)
STATEMENT_COL = re.compile(r"statement", re.I)
NOT_A_LINK = re.compile(r"no record|no crb|invalid crn|not found|^n/?a$", re.I)


def cells(row: list[dict], i: Optional[int]) -> dict:
    return row[i] if i is not None and i < len(row) else {"text": "", "links": []}


def links_of(row: list[dict], i: Optional[int]) -> list[str]:
    return [l for l in cells(row, i)["links"] if gio.drive_id(l)]


def load_intake(session, sid: str, tab: str):
    """(header, rows with links, rows of raw values) for the intake tab."""
    title, rows = gio.read_tab(session, sid, tab)
    res = sheets._call(session, "GET", f"{sheets.API}/{sid}/values/'{title}'!A1:BZ",
                       params={"valueRenderOption": "UNFORMATTED_VALUE"})
    raw = res.get("values") or []
    return title, rows, raw


def header_row(rows: list[list[dict]]) -> int:
    """The row that names the most of the fields this tool needs."""
    best, at = -1, 0
    for n, row in enumerate(rows[:gio.HEADER_SCAN_ROWS]):
        keys = [gio.key(c["text"]) for c in row]
        score = sum(k in keys for k in ("sno", "customername", "crblink", "typeofcustomer",
                                        "loanamountrequested"))
        if score > best:
            best, at = score, n
    return at


def workbook_state(session, sid: str):
    """The tabs and Register columns plan() needs, read fresh before each write."""
    meta = sheets._call(session, "GET", f"{sheets.API}/{sid}",
                        params={"fields": "sheets.properties(sheetId,title)"})
    tabs = {s["properties"]["title"]: s["properties"]["sheetId"] for s in meta["sheets"]}
    cust, cur = sheets._col_letter(sheets.CUSTOMER_COL), sheets._col_letter(sheets.CURRENT_COL)
    res = sheets._call(session, "GET", f"{sheets.API}/{sid}/values:batchGet",
                       params={"ranges": [f"'{sheets.REGISTER}'!{cust}2:{cust}",
                                          f"'{sheets.REGISTER}'!{cur}2:{cur}"],
                               "valueRenderOption": "FORMATTED_VALUE"})
    got = res.get("valueRanges") or [{}, {}]
    names = [r[0] if r else "" for r in got[0].get("values", [])]
    current = [r[0] if r else "" for r in got[1].get("values", [])]
    register = [(n, current[i] if i < len(current) else "") for i, n in enumerate(names)]
    return tabs, register


def assess_row(session, row, raw_row, cols, cache: Path, account: str, policy: Policy,
               allow_no_amount: bool = False, bureau_only_fallback: bool = False) -> dict:
    """Run one intake row through the engine, exactly as the intake route does.

    Two concessions the live route does not make, for historical rows only:
    an application whose amount cell was never filled is still assessed (the
    engine then states the full eligible amount, and says so in
    sanction_basis), and a statement in a format the parser does not know
    leaves the bureau half of the assessment standing instead of losing the
    row altogether.
    """
    def text(field: str) -> str:
        return cells(row, cols.get(field))["text"]

    def value(field: str) -> Any:
        i = cols.get(field)
        return raw_row[i] if i is not None and i < len(raw_row) else None

    note = ""
    crb_links = links_of(row, cols.get("crb"))
    if not crb_links:
        shown = text("crb")
        raise gio.CannotAssess(
            "No CRB report link",
            f"the cell holds {shown!r}, not a Drive link" if shown else "the cell is empty",
            "Paste the Drive link to the bureau PDF on that row.")

    ctype = intake_fields.customer_type(value("customer_type") or text("customer_type"))
    raw_amount = value("amount") if value("amount") not in (None, "") else text("amount")
    if allow_no_amount:
        # An empty cell, or one holding a note to whoever owns the row, is
        # read as no amount requested rather than as a reason to skip the
        # customer. The engine then states the full eligible amount.
        try:
            amount = (intake_fields.requested_amount(raw_amount)
                      if str(raw_amount or "").strip() else None)
        except intake_fields.IntakeFieldError:
            amount = None
    else:
        amount = intake_fields.requested_amount(raw_amount)

    crb_bytes, crb_name = gio.download(session, gio.drive_id(crb_links[0]), cache, account)
    passwords = engine._crb_passwords(text("crb_password") or None, crb_name, text("national_id"))
    out, bureau = engine.assess_bureau(crb_name, crb_bytes, policy, passwords)

    statements: list[tuple[str, bytes]] = []
    if out["credit_bureau"]["gate"]["statement_parsing_allowed"]:
        for i in cols.get("statements", []):
            for link in links_of(row, i):
                data, name = gio.download(session, gio.drive_id(link), cache, account)
                statements.append((name, data))
        if statements:
            try:
                out = engine.assess_statements(out, bureau, statements[:engine.MAX_STATEMENT_FILES],
                                               [], policy, customer_type=ctype,
                                               requested_amount=amount)
            except StatementParseError as exc:
                if not bureau_only_fallback:
                    raise
                # The bureau half stands on its own; losing it as well would
                # leave the customer off the workbook entirely.
                out["statement"] = None
                out["statement_skipped"] = {"reason": f"Statement not readable: {exc}"}
                out["decision"] = "awaiting_statement"
                note = f"statement unreadable ({str(exc)[:80]})"
                statements = []
    files = {"crb": crb_name, "statement": ", ".join(n for n, _ in statements) or note}
    return {"out": out, "files": files}


def _session(token: Path, tools: Path, scopes: list[str]):
    """An authorised session for exactly these scopes, signing in only if needed."""
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    creds = Credentials.from_authorized_user_file(str(token), scopes) if token.exists() else None
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:
            creds = None
    if not creds or not creds.valid:
        creds = InstalledAppFlow.from_client_secrets_file(
            str(tools / "client_secret.json"), scopes).run_local_server(port=0)
        token.write_text(creds.to_json())
    return AuthorizedSession(creds)


def cells_of(row, cols, sno: str) -> dict:
    """The intake row's own cells, carried through to the Summary tab as typed."""
    out = {"sno": sno}
    for field in ("cust_id", "business_type", "business_group", "statement_type"):
        out[field] = cells(row, cols.get(field))["text"] or None
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--intake", default="1YAcU-5CWo-CKXU7X5Bu3PPcqjMMUm0Nqx96yY68Up4Y")
    ap.add_argument("--intake-tab", default="Analysis post 3rd Aug")
    ap.add_argument("--results", default="1pljAJK2E5hF9HzoQKASaM3gbpYgs2OPDzjLV1vaMht4")
    ap.add_argument("--snos", default="", help="comma-separated S.No values to run")
    ap.add_argument("--snos-from", default="", help="a CSV with an S.No column, e.g. missing_customers.csv")
    ap.add_argument("--waive-freshness", action="store_true",
                    help="lift the 15-day bureau and statement age limits (historical rows)")
    ap.add_argument("--dry-run", action="store_true", help="assess and report, write nothing")
    ap.add_argument("--assume-no-amount", action="store_true",
                    help="assess rows whose requested-amount cell is empty; the engine then "
                         "states the full eligible amount and records why")
    ap.add_argument("--bureau-only-fallback", action="store_true",
                    help="keep the bureau result when the statement is in an unknown format")
    ap.add_argument("--retry-failed", action="store_true",
                    help="run the rows the progress file records as failed, not just new ones")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many rows")
    ap.add_argument("--cache", default=str(ROOT / "tools" / "crb_deviation" / "cache"))
    ap.add_argument("--progress", default=str(ROOT / "tools" / "rerun_progress.json"))
    args = ap.parse_args()

    wanted: list[str] = [s.strip() for s in args.snos.split(",") if s.strip()]
    if args.snos_from:
        with open(args.snos_from, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                sno = (r.get("S.No") or r.get("S.no") or "").strip()
                if sno and sno not in wanted:
                    wanted.append(sno)
    if not wanted:
        print("Give rows to run with --snos or --snos-from.", file=sys.stderr)
        return 2

    # Two sign-ins, each with the least it needs: the cached read-only one can
    # reach Drive and the intake sheet, and the write one can only touch
    # spreadsheets. Neither has to be granted anything new.
    tools = ROOT / "tools" / "crb_deviation"
    session = _session(tools / "token.json", tools,
                       ["https://www.googleapis.com/auth/spreadsheets.readonly",
                        "https://www.googleapis.com/auth/drive.readonly"])
    writer = session if args.dry_run else _session(
        tools / "token_write.json", tools, ["https://www.googleapis.com/auth/spreadsheets"])
    account = gio.signed_in_as(session)
    sheets.SHEET_ID = args.results
    policy = Policy(**WAIVED) if args.waive_freshness else Policy()
    print(f"Signed in as {account}. Freshness limits "
          + ("WAIVED." if args.waive_freshness else "in force (15 days)."))

    title, rows, raw = load_intake(session, args.intake, args.intake_tab)
    at = header_row(rows)
    keys = [gio.key(c["text"]) for c in rows[at]]
    cols: dict[str, Any] = {"statements": []}
    for i, k in enumerate(keys):
        if k == "sno" and "sno" not in cols: cols["sno"] = i
        elif k in ("customername", "customer") and "customer" not in cols: cols["customer"] = i
        elif gio.loose_crb(k) and "crb" not in cols: cols["crb"] = i
        elif "typeofcustomer" in k or (("customer" in k or "client" in k) and "type" in k):
            cols.setdefault("customer_type", i)
        elif "amount" in k and re.search(r"request|loan|applied", k) and not re.search(r"sanction|approv", k):
            cols.setdefault("amount", i)
        elif k in ("nationalid", "idnumber", "nid", "idcopy"): cols.setdefault("national_id", i)
        elif k in ("custid", "customerid", "clientid"): cols.setdefault("cust_id", i)
        elif k == "typeofstatement" or k == "statementtype": cols.setdefault("statement_type", i)
        elif "business" in k and re.search(r"group|segment", k): cols.setdefault("business_group", i)
        elif "business" in k and re.search(r"type|nature", k): cols.setdefault("business_type", i)
        elif "crbpassword" in k or "pdfpassword" in k: cols.setdefault("crb_password", i)
        elif STATEMENT_COL.search(k) and not re.search(r"type|provider", k): cols["statements"].append(i)
    need = [f for f in ("sno", "crb", "customer_type", "amount") if f not in cols]
    if need:
        print(f"Intake tab {title!r}: no column for {', '.join(need)}.", file=sys.stderr)
        return 2
    print(f"Intake tab {title!r}, header row {at + 1}; "
          f"{len(cols['statements'])} statement column(s).")

    done: dict[str, dict] = {}
    pfile = Path(args.progress)
    if pfile.exists():
        done = json.loads(pfile.read_text())
        print(f"Resuming: {len(done)} row(s) already recorded in {pfile}.")

    by_sno = {}
    for n, row in enumerate(rows[at + 1:], start=at + 1):
        sno = cells(row, cols["sno"])["text"]
        if sno and sno not in by_sno:
            by_sno[sno] = (row, raw[n] if n < len(raw) else [])
    ok = {"Done", "Blocked at CRB", "Awaiting statement"}
    todo = [s for s in wanted if s in by_sno
            and (s not in done or (args.retry_failed and done[s].get("status") not in ok))]
    print(f"{len(wanted)} requested; {len(todo)} to run"
          + (f" (limited to {args.limit})" if args.limit else "") + ".")
    if args.limit:
        todo = todo[:args.limit]

    cache = Path(args.cache)
    tally: dict[str, int] = {}
    started = time.time()
    for i, sno in enumerate(todo, 1):
        row, raw_row = by_sno[sno]
        name = cells(row, cols.get("customer"))["text"] or "?"
        try:
            got = assess_row(session, row, raw_row, cols, cache, account, policy,
                             allow_no_amount=args.assume_no_amount,
                             bureau_only_fallback=args.bureau_only_fallback)
            status, result = intake.outcome(got["out"])
            record: dict[str, Any] = {"customer": name, "status": status, "result": result}
            if not args.dry_run:
                tabs, register = workbook_state(writer, args.results)
                plan = intake.for_sheet(got["out"], got["files"], tabs, register,
                                        cells_of(row, cols, sno))["results"]
                sheets._call(writer, "POST", f"{sheets.API}/{args.results}:batchUpdate",
                             json={"requests": plan["ops"]})
                record |= {"assessment_id": plan["assessment_id"], "tab": plan["tab"],
                           "created": plan["created"]}
            tally[status] = tally.get(status, 0) + 1
        except gio.CannotAssess as exc:
            record = {"customer": name, "status": "Cannot assess", "result": str(exc)}
            tally["Cannot assess"] = tally.get("Cannot assess", 0) + 1
        except intake_fields.IntakeFieldError as exc:
            record = {"customer": name, "status": "Bad cell", "result": str(exc)}
            tally["Bad cell"] = tally.get("Bad cell", 0) + 1
        except Exception as exc:                                   # noqa: BLE001
            record = {"customer": name, "status": "Error", "result": f"{type(exc).__name__}: {exc}",
                      "traceback": traceback.format_exc()[-800:]}
            tally["Error"] = tally.get("Error", 0) + 1
        done[sno] = record
        if not args.dry_run or True:
            pfile.write_text(json.dumps(done, indent=1, ensure_ascii=False))
        rate = (time.time() - started) / i
        print(f"[{i}/{len(todo)}] S.No {sno:>4} {name[:34]:34} {record['status']:16} "
              f"{record['result'][:70]}  (~{rate * (len(todo) - i) / 60:.0f} min left)",
              flush=True)

    print("\n" + ("Dry run. " if args.dry_run else "") + "Outcomes:")
    for k, n in sorted(tally.items(), key=lambda kv: -kv[1]):
        print(f"  {n:>4}  {k}")
    print(f"Progress written to {pfile}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
