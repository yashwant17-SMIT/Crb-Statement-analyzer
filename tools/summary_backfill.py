#!/usr/bin/env python3
"""
Fill the results workbook's Summary tab with the assessments already recorded.

New assessments land on the Summary tab by themselves. Everything assessed
before the tab existed is put there by this script, rebuilt from the records
the system kept. Each source fills what the one before it could not:

    Register         every assessment ever written: identity, band, the
                     eligibility amounts, the bureau exposure.
    Monthly revenue  keyed by Assessment ID, so it covers superseded
                     assessments too: loan inflows, bank and e-wallet
                     credits, large inflows, the inflow count, days covered.
    Findings         keyed the same way: the severe and blocking findings.
    customer tabs    the formatted report for each customer's LATEST
                     assessment: transactions read, inflows counted,
                     distinct senders, the statement format.
    JSON archive     (--archive) the whole report, where a file exists. It
                     wins over everything above, being the original figures.
    intake sheet     (--intake) the ops queue's own cells: S.no, Cust ID,
                     Business Type, Type of statement. Ledger has none of
                     these; they are copied across as typed, matched on the
                     customer tab each intake row's Ledger report links to.

The columns no source can answer are left empty rather than filled with a
zero that would read as a fact. Outflow counts are the usual case: only the
original report held them, so they come back only from --archive.

    # read-only preview, writes nothing, dumps every row to CSV
    python3 tools/summary_backfill.py --oauth --dry-run --csv /tmp/summary.csv

    # the real thing
    python3 tools/summary_backfill.py --oauth

Credentials: --oauth signs in as a person through the browser (and needs
write access to go past --dry-run); without it the service account named by
GOOGLE_SERVICE_ACCOUNT_FILE is used, as the service itself does.

Re-runnable: an Assessment ID already on the Summary tab is skipped, so a
second run adds only what the first could not see.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterator, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app import sheets  # noqa: E402

CHUNK = 200          # rows per batchUpdate
TAB_CHUNK = 20       # customer tabs per values:batchGet
GID = re.compile(r"#gid=(\d+)")


# ----------------------------------------------------------------- reading ---
def read(session, sid: str, rng: str, render: str = "UNFORMATTED_VALUE") -> list[list[Any]]:
    res = sheets._call(session, "GET", f"{sheets.API}/{sid}/values/{rng}",
                       params={"valueRenderOption": render})
    return res.get("values") or []


def read_many(session, sid: str, ranges: list[str],
              render: str = "UNFORMATTED_VALUE") -> list[list[list[Any]]]:
    res = sheets._call(session, "GET", f"{sheets.API}/{sid}/values:batchGet",
                       params={"ranges": ranges, "valueRenderOption": render})
    return [r.get("values") or [] for r in res.get("valueRanges") or []]


def tab_titles(session, sid: str) -> dict[int, str]:
    res = sheets._call(session, "GET", f"{sheets.API}/{sid}",
                       params={"fields": "sheets.properties(sheetId,title)"})
    return {s["properties"]["sheetId"]: s["properties"]["title"] for s in res["sheets"]}


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return v
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def _int(v: Any) -> Optional[int]:
    n = _num(v)
    return None if n is None else int(round(n))


def _text(v: Any) -> Optional[str]:
    s = str(v).strip() if v not in (None, "") else ""
    return s or None


# ------------------------------------------------------------ the Register ---
def register(session, sid: str) -> list[dict]:
    """One dict per Register row, with the customer tab's gid off its hyperlink."""
    last = sheets._col_letter(len(sheets.REGISTER_COLS) - 1)
    plain = read(session, sid, f"'{sheets.REGISTER}'!A2:{last}")
    formulas = read(session, sid, f"'{sheets.REGISTER}'!A2:{last}", render="FORMULA")
    out = []
    for i, row in enumerate(plain):
        padded = list(row) + [None] * (len(sheets.REGISTER_COLS) - len(row))
        rec = {c.header: (v if v != "" else None) for c, v in zip(sheets.REGISTER_COLS, padded)}
        if not rec.get("Assessment ID"):
            continue
        formula = ""
        if i < len(formulas) and sheets.CUSTOMER_COL < len(formulas[i]):
            formula = str(formulas[i][sheets.CUSTOMER_COL])
        m = GID.search(formula)
        rec["_gid"] = int(m.group(1)) if m else None
        out.append(rec)
    return out


# ------------------------------------------------- the long-format detail tabs ---
def monthly_by_assessment(session, sid: str) -> dict[str, dict]:
    """Per-assessment sums the Register never held, from the Monthly revenue tab."""
    cols = sheets.DETAIL_TABS["Monthly revenue"]
    at = {c.header: i for i, c in enumerate(cols)}
    rows = read(session, sid, f"'Monthly revenue'!A2:{sheets._col_letter(len(cols) - 1)}")
    acc: dict[str, dict] = defaultdict(lambda: defaultdict(float))
    for row in rows:
        aid = _text(row[0] if row else None)
        if not aid:
            continue
        got = acc[aid]
        for src, key in (("Self-transfers (RWF)", "self_transfers"),
                         ("Loan inflows (RWF)", "loan_inflows"),
                         ("Bank / e-wallet (RWF)", "institutional_credits"),
                         ("Large txns (RWF)", "large_transactions"),
                         ("Inflow count", "inflow_count"),
                         ("Days covered", "days_covered")):
            i = at[src]
            n = _num(row[i]) if i < len(row) else None
            if n is not None:
                got[key] += n
    return {aid: {k: int(round(v)) for k, v in got.items()} for aid, got in acc.items()}


def findings_by_assessment(session, sid: str) -> dict[str, str]:
    """The findings that stop an application, one phrase each, per assessment."""
    cols = sheets.DETAIL_TABS["Findings"]
    at = {c.header: i for i, c in enumerate(cols)}
    rows = read(session, sid, f"'Findings'!A2:{sheets._col_letter(len(cols) - 1)}")
    out: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        aid = _text(row[0] if row else None)
        if not aid:
            continue
        sev = _text(row[at["Severity"]] if at["Severity"] < len(row) else None) or ""
        title = _text(row[at["Finding"]] if at["Finding"] < len(row) else None)
        if title and sev.casefold() in ("severe", "blocking") and title not in out[aid]:
            out[aid].append(title)
    return {aid: "; ".join(v) for aid, v in out.items() if v}


# ------------------------------------------------------- the customer tabs ---
# The labels the report writes, and what each one answers on the Summary row.
_PAIRS = {
    "Total transactions read": "total_transaction_count",
    "Inflows counted toward revenue": "counted_inflow_count",
    "Distinct senders": "distinct_senders_total",
    "Source format": "source_format",
}
_IN_TOTAL = re.compile(r"([\d,]+)\s+inflows in total")


def customer_tabs(session, sid: str, titles: dict[int, str],
                  gids: set[int]) -> dict[int, dict]:
    """The figures only the formatted report holds, read off each customer tab."""
    wanted = [(g, titles[g]) for g in sorted(gids) if g in titles]
    out: dict[int, dict] = {}
    for i in range(0, len(wanted), TAB_CHUNK):
        batch = wanted[i:i + TAB_CHUNK]
        ranges = [f"'{t}'!A1:C" for _, t in batch]
        try:
            blocks = read_many(session, sid, ranges)
        except sheets.SheetsError as exc:
            print(f"  ! could not read {len(batch)} tab(s): {exc}", file=sys.stderr)
            continue
        for (gid, _), rows in zip(batch, blocks):
            got: dict[str, Any] = {}
            for row in rows:
                label = _text(row[0] if row else None)
                if label not in _PAIRS or len(row) < 2:
                    continue
                key = _PAIRS[label]
                got[key] = _text(row[1]) if key == "source_format" else _int(row[1])
                note = str(row[2]) if len(row) > 2 else ""
                m = _IN_TOTAL.search(note)
                if m:
                    got["inflow_count"] = int(m.group(1).replace(",", ""))
            if got:
                out[gid] = got
        print(f"  read {min(i + TAB_CHUNK, len(wanted))}/{len(wanted)} customer tabs")
    return out


# --------------------------------------------------------- the intake sheet ---
_INTAKE_WANTED = {
    "custid": "cust_id", "customerid": "cust_id",
    "businesstype": "business_type", "typeofbusiness": "business_type",
    "broadbusinessgroups": "business_group", "businessgroup": "business_group",
    "typeofstatement": "statement_type", "statementtype": "statement_type",
    "sno": "sno", "slno": "sno", "serialno": "sno",
}
_INTAKE_KEYS = {"ledgerreport": "_link", "crblink": "_crb", "customername": "_name",
                "customer": "_name", "nationalid": "_nid", "idcopy": "_nid"}
HEADER_SCAN_ROWS = 15
# A bureau report is filed under the applicant's national ID, so the link's
# own name identifies the customer where the Ledger link is missing.
_NID = re.compile(r"(\d{13,16})")


def _name_key(s: Any) -> str:
    """A customer name reduced to its words, so MR / punctuation do not matter."""
    words = re.sub(r"[^a-z ]", " ", str(s or "").lower()).split()
    return " ".join(sorted(w for w in words if w not in {"mr", "mrs", "ms", "miss", "dr"}))


def _key(s: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def intake_cells(session, sid: str, tab: str) -> dict[str, dict[Any, dict]]:
    """The ops queue's own cells, under every key a Register row can be matched on.

    The Ledger report link is exact where there is one. Rows assessed before
    that column existed, or never assessed at all, are still matched on the
    national ID their bureau report is filed under, and failing that on the
    customer's name.
    """
    rows = read(session, sid, f"'{tab}'!A1:BZ", render="FORMULA")
    head_at, cols = None, {}
    for n, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        found: dict[str, int] = {}
        for i, cell in enumerate(row):
            k = _key(cell)
            field = _INTAKE_WANTED.get(k) or _INTAKE_KEYS.get(k)
            if field and field not in found:
                found[field] = i
        if len(found) > len(cols):
            head_at, cols = n, found
    if head_at is None:
        print("  ! no header row found on the intake tab: nothing to copy across", file=sys.stderr)
        return {}
    print(f"  intake header row {head_at + 1}: "
          + ", ".join(sorted(k for k in cols if not k.startswith("_"))))

    by: dict[str, dict[Any, dict]] = {"gid": {}, "nid": {}, "name": {}}
    for row in rows[head_at + 1:]:
        def at(field: str) -> str:
            i = cols.get(field)
            return str(row[i]) if i is not None and i < len(row) else ""
        cells = {k: _text(row[i]) for k, i in cols.items()
                 if not k.startswith("_") and i < len(row)}
        if not any(cells.values()):
            continue
        m = GID.search(at("_link"))
        if m:
            by["gid"].setdefault(int(m.group(1)), cells)
        nid = _NID.search(at("_nid")) or _NID.search(at("_crb"))
        if nid:
            by["nid"].setdefault(nid.group(1), cells)
        name = _name_key(at("_name"))
        if name:
            by["name"].setdefault(name, cells)
    print(f"  matched on: {len(by['gid'])} Ledger link(s), {len(by['nid'])} national ID(s), "
          f"{len(by['name'])} name(s)")
    return by


def intake_for(by: dict[str, dict[Any, dict]], rec: dict) -> dict:
    """The intake cells for one Register row: link first, then ID, then name."""
    if not by:
        return {}
    gid = rec.get("_gid")
    if gid and gid in by["gid"]:
        return by["gid"][gid]
    nid = _text(rec.get("National ID"))
    if nid and nid in by["nid"]:
        return by["nid"][nid]
    return by["name"].get(_name_key(rec.get("Applicant") or rec.get("Customer")), {})


# ------------------------------------------------------------ the JSON archive ---
def archive_docs(root: Path) -> Iterator[dict]:
    for path in sorted(root.rglob("*.json")):
        if path.name.startswith("."):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"  ! skipped {path}: {exc}", file=sys.stderr)
            continue
        if isinstance(doc, dict) and doc.get("assessment_id"):
            yield doc


# The policy chain: net inflow -> net revenue -> fee cap, by customer type.
# The Register kept the two ends but not the middle, so it is re-derived and
# then checked: a pair of rates is accepted only when it reproduces the fee
# cap that was actually recorded. That also tells the rates of the day apart
# from today's, so an assessment made before the November rate rise is not
# restated at the new rate.
RATE_PAIRS = {
    "new": [(0.20, 0.15), (0.15, 0.15)],
    "existing": [(0.23, 0.20), (0.18, 0.20)],
}


def recovered_net_revenue(net_inflow: Optional[float], fee_cap: Optional[float],
                          customer_type: Optional[str]) -> Optional[int]:
    """The net revenue behind a recorded fee cap, or None if none reproduces it."""
    if net_inflow is None or fee_cap is None:
        return None
    kind = (customer_type or "").strip().casefold()
    pairs = RATE_PAIRS.get(kind) or [p for ps in RATE_PAIRS.values() for p in ps]
    for net_rate, cap_rate in pairs:
        net_revenue = round(max(net_inflow, 0.0) * net_rate)
        if round(net_revenue * cap_rate) == round(fee_cap):
            return int(net_revenue)
    return None


# -------------------------------------------------------------- the row ---
def row_for(rec: dict, monthly: dict, findings: Optional[str], tab: dict,
            intake: dict) -> list[Any]:
    """One Summary row, rebuilt from every source that can answer a cell."""
    gross, net = _num(rec.get("Gross inflows (RWF)")), _num(rec.get("Net revenue (RWF)"))
    per_month = _num(rec.get("Avg monthly net revenue (RWF)"))
    requested = _num(rec.get("Requested (RWF)"))
    severe_n = _int(rec.get("Severe findings"))
    total_txns = tab.get("total_transaction_count")
    counted = tab.get("counted_inflow_count")
    inflow_n = tab.get("inflow_count") or monthly.get("inflow_count")
    days = monthly.get("days_covered")
    fmt = tab.get("source_format")
    # A decision an underwriter has since recorded is the truer status; until
    # they record one the row reads as the engine left it.
    decided = _text(rec.get("Underwriter decision"))
    status = decided if decided and decided != "Pending" else _text(rec.get("Eligibility"))

    values = {
        "S.no": intake.get("sno"),
        "Cust ID": intake.get("cust_id"),
        "Customer Name": _text(rec.get("Applicant")) or _text(rec.get("Customer")),
        "TYPE of customer": _text(rec.get("Customer type")),
        "National ID": _text(rec.get("National ID")),
        # The ops sheet's own words for it, else the format the parser read.
        "Type of Statement": intake.get("statement_type") or sheets.STATEMENT_TYPES.get(fmt, fmt),
        "CRB": _text(rec.get("Bureau band")),
        "Status": status,
        "Amount Sanctioned": _int(rec.get("Sanctioned (RWF)")),
        "Business Type": intake.get("business_type"),
        "Broad business groups": intake.get("business_group"),
        "Monthly EMI (RWF)": _int(rec.get("Monthly EMI (RWF)")),
        "Net inflow (RWF)": _int(rec.get("Net inflow (RWF)")),
        "net revenue (RWF)": recovered_net_revenue(_num(rec.get("Net inflow (RWF)")),
                                                   _num(rec.get("Fee cap (RWF)")),
                                                   _text(rec.get("Customer type"))),
        "Fee cap (RWF)": _int(rec.get("Fee cap (RWF)")),
        "Requested (RWF)": _int(requested),
        "Eligible (RWF)": _int(rec.get("Eligible (RWF)")),
        "Sanctioned (RWF)": _int(rec.get("Sanctioned (RWF)")),
        "Total transactions": total_txns,
        "Total Inflow transactions considered": counted,
        "Total Distinct senders": tab.get("distinct_senders_total"),
        "Large inflows excluded (≥1M)": monthly.get("large_transactions"),
        "Loan inflows": monthly.get("loan_inflows"),
        "(−) Bank / e-wallet credits": monthly.get("institutional_credits"),
        "inflow %": sheets._share(inflow_n, total_txns),
        "Gross Inflows (90 days)": _int(gross),
        "Net Inflows (90 days)": _int(net),
        "net inflow/gross inflow": sheets._share(net, gross),
        "Average Net Inflow per transaction": sheets._over(net, counted),
        "Net Inflows Per month": _int(per_month),
        "Net Inflows Per day": sheets._over(net, days),
        "Inflow vs Ticket size": (round(per_month / requested, 2)
                                  if per_month and requested else None),
        "Open bureau balance (RWF)": _int(rec.get("Open bureau balance (RWF)")),
        "Bureau arrears (RWF)": _int(rec.get("Bureau arrears (RWF)")),
        # The finding titles where the Findings tab still has them, else the
        # count the Register kept.
        "Severe risk finding": findings or (
            f"{severe_n} severe finding{'s' if severe_n != 1 else ''} — see the Findings tab"
            if severe_n else None),
        "Current": None,        # filled by the header formula, from the Register
        "Assessment ID": _text(rec.get("Assessment ID")),
    }
    # Outflow counts were never written to the workbook. Only the archive has
    # them, and row_from_archive() fills them in when it does.
    return [values.get(c.header) for c in sheets.SUMMARY_COLS]


def merge_archive(row: list[Any], doc: dict, intake: dict) -> list[Any]:
    """Prefer the original report wherever it answers a cell the workbook left empty."""
    full = sheets.summary_row(str(doc["assessment_id"]), doc.get("credit_bureau"),
                              doc.get("statement"),
                              {**{k: (doc.get("inputs") or {}).get(k) for k in sheets.INTAKE_CELLS},
                               **{k: v for k, v in intake.items() if v}})
    return [f if f not in (None, "") else w for f, w in zip(full, row)]


def repair_current(session, sid: str, titles: dict[int, str]) -> int:
    """Put the Current column back in step with its rows, on every keyed tab.

    A tab built by an earlier version carries one array formula in the header
    that spills from row 2, while the rows themselves start at row 3 — so
    every Current value is read off the row below it. Overwriting the header
    with plain text kills the spill, and one row-local formula repeated down
    the column is correct wherever each row sits.
    """
    by_name = {t.casefold(): g for g, t in titles.items()}
    ops, fixed = [], 0
    for name, cols in sheets.DATA_TABS.items():
        if name == sheets.REGISTER or name.casefold() not in by_name:
            continue
        gid = by_name[name.casefold()]
        cur = next(i for i, c in enumerate(cols) if c.header == "Current")
        head = {"sheetId": gid, "startRowIndex": 0, "endRowIndex": 1,
                "startColumnIndex": cur, "endColumnIndex": cur + 1}
        ops.append({"updateCells": {
            "range": head,
            "rows": [{"values": [{"userEnteredValue": {"stringValue": "Current"}}]}],
            "fields": "userEnteredValue"}})
        ops.append({"repeatCell": {
            "range": {"sheetId": gid, "startRowIndex": 1,
                      "startColumnIndex": cur, "endColumnIndex": cur + 1},
            "cell": {"userEnteredValue": {"formulaValue": str(sheets._current_formula(cols))}},
            "fields": "userEnteredValue"}})
        fixed += 1
        print(f"  {name}: header reset, column {sheets._col_letter(cur)} rewritten per row")
    if ops:
        sheets._batch(session, ops)
    return fixed


# ----------------------------------------------------------------- the run ---
def summary_ids(session, sid: str) -> set[str]:
    key = sheets._col_letter(sheets._key_col(sheets.SUMMARY_COLS))
    return {str(r[0]) for r in read(session, sid, f"'{sheets.SUMMARY}'!{key}2:{key}") if r and r[0]}


def oauth_session(write: bool):
    """Sign in as a person, through the browser the first time."""
    tools = Path(__file__).resolve().parent / "crb_deviation"
    sys.path.insert(0, str(tools))
    from google.auth.transport.requests import AuthorizedSession, Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    scopes = ["https://www.googleapis.com/auth/spreadsheets" if write else
              "https://www.googleapis.com/auth/spreadsheets.readonly"]
    token = tools / ("token_write.json" if write else "token.json")
    secret = tools / "client_secret.json"
    creds = None
    if token.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token), scopes)
        except ValueError:
            creds = None
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:
            creds = None
    if not creds or not creds.valid:
        if not secret.exists():
            raise SystemExit(f"No OAuth client file at {secret}. See tools/crb_deviation/README.md.")
        creds = InstalledAppFlow.from_client_secrets_file(str(secret), scopes).run_local_server(port=0)
        token.write_text(creds.to_json())
    return AuthorizedSession(creds)


def sheet_id(text: str) -> str:
    m = re.search(r"/spreadsheets/d/([\w-]+)", text or "")
    return m.group(1) if m else (text or "").strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", default=os.getenv("GOOGLE_SHEETS_ID", "").strip(),
                    help="the results workbook, as an ID or a URL (default: $GOOGLE_SHEETS_ID)")
    ap.add_argument("--intake", default="", help="the ops queue workbook, as an ID or a URL")
    ap.add_argument("--intake-tab", default="", help="the tab on it to read (default: the first)")
    ap.add_argument("--archive", default=os.getenv("ASSESSMENTS_DIR", "").strip(),
                    help="the JSON archive folder (default: $ASSESSMENTS_DIR)")
    ap.add_argument("--oauth", action="store_true", help="sign in as a person, not as the service account")
    ap.add_argument("--dry-run", action="store_true", help="say what would be written, write nothing")
    ap.add_argument("--csv", default="", help="also write every row to this CSV, to check before writing")
    ap.add_argument("--no-tabs", action="store_true", help="skip the customer tabs (much faster, less complete)")
    ap.add_argument("--current-only", action="store_true",
                    help="one row per customer: only assessments the Register marks Current = yes")
    ap.add_argument("--repair-current", action="store_true",
                    help="only put the Current column back in step on the keyed tabs, and stop")
    args = ap.parse_args()

    sid = sheet_id(args.results)
    if not sid:
        print("Give the results workbook with --results, or set GOOGLE_SHEETS_ID.", file=sys.stderr)
        return 2
    if args.oauth:
        session = oauth_session(write=not args.dry_run)
    else:
        if not sheets.configured():
            print("Set GOOGLE_SHEETS_ID and GOOGLE_SERVICE_ACCOUNT_FILE, or pass --oauth.",
                  file=sys.stderr)
            return 2
        session = sheets._get_session()
    sheets.SHEET_ID = sid

    titles = tab_titles(session, sid)
    by_name = {t.casefold(): g for g, t in titles.items()}
    missing = [n for n in sheets.TAB_IDS if n != sheets.SUMMARY and n.casefold() not in by_name]
    if missing:
        print(f"Not a results workbook: it has no {', '.join(missing)} tab.", file=sys.stderr)
        return 2

    if args.repair_current:
        if args.dry_run:
            print("Dry run: --repair-current would rewrite the Current column on "
                  f"{sum(1 for n in sheets.DATA_TABS if n != sheets.REGISTER and n.casefold() in by_name)}"
                  " tab(s) and write nothing else.")
            return 0
        print("Repairing the Current column…")
        print(f"Done: {repair_current(session, sid, titles)} tab(s) repaired.")
        return 0

    print("Reading the Register…")
    recs = register(session, sid)
    done = summary_ids(session, sid) if sheets.SUMMARY.casefold() in by_name else set()
    todo = [r for r in recs if str(r["Assessment ID"]) not in done]
    print(f"  {len(recs)} assessment(s); {len(recs) - len(todo)} already on the Summary tab.")
    if args.current_only:
        superseded = [r for r in todo if str(r.get("Current") or "").casefold() != "yes"]
        todo = [r for r in todo if str(r.get("Current") or "").casefold() == "yes"]
        print(f"  --current-only: {len(todo)} current, {len(superseded)} superseded left off.")

    print("Reading Monthly revenue and Findings…")
    monthly = monthly_by_assessment(session, sid)
    findings = findings_by_assessment(session, sid)

    tabs: dict[int, dict] = {}
    if not args.no_tabs:
        gids = {r["_gid"] for r in todo if r["_gid"]}
        print(f"Reading {len(gids)} customer tab(s)…")
        tabs = customer_tabs(session, sid, titles, gids)

    intake: dict[str, dict[Any, dict]] = {}
    if args.intake:
        isid = sheet_id(args.intake)
        tab = args.intake_tab or next(iter(tab_titles(session, isid).values()))
        print(f"Reading the intake tab {tab!r}…")
        intake = intake_cells(session, isid, tab)

    docs = {}
    if args.archive and Path(args.archive).is_dir():
        docs = {d["assessment_id"]: d for d in archive_docs(Path(args.archive))}
        print(f"Read {len(docs)} archived assessment(s).")

    rows = []
    for rec in todo:
        gid = rec["_gid"]
        aid = str(rec["Assessment ID"])
        cells = intake_for(intake, rec)
        row = row_for(rec, monthly.get(aid, {}), findings.get(aid), tabs.get(gid, {}), cells)
        if aid in docs:
            row = merge_archive(row, docs[aid], cells)
        rows.append(row)

    headers = [c.header for c in sheets.SUMMARY_COLS]
    filled = {h: sum(1 for r in rows if r[i] not in (None, "")) for i, h in enumerate(headers)}
    print(f"\n{len(rows)} row(s) to add. Cells filled, by column:")
    for h in headers:
        bar = "#" * int(20 * filled[h] / max(len(rows), 1))
        print(f"  {h:38} {filled[h]:>4}/{len(rows)}  {bar}")

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(headers)
            w.writerows(rows)
        print(f"\nEvery row written to {args.csv}")

    if not rows or args.dry_run:
        print("\nDry run: nothing was written." if args.dry_run else "\nNothing to add.")
        return 0

    if sheets.SUMMARY.casefold() not in by_name:
        print(f"Creating the {sheets.SUMMARY} tab.")
        sheets._batch(session, sheets._data_tab_setup(sheets.SUMMARY, sheets.SUMMARY_COLS))
    for i in range(0, len(rows), CHUNK):
        batch = rows[i:i + CHUNK]
        sheets._batch(session, [sheets._append(sheets.TAB_IDS[sheets.SUMMARY],
                                               sheets.SUMMARY_COLS, batch)])
        print(f"  wrote {i + len(batch)}/{len(rows)}")
    print(f"Done: {sheets.spreadsheet_url(sheets.TAB_IDS[sheets.SUMMARY])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
