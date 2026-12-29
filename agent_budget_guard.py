"""Offline gross-cost guard. No transport, secrets, or prompt storage."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, localcontext
from pathlib import Path

MICRO = Decimal(1_000_000)
MAX = 10**15
ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MODALITIES = ("text", "audio", "image", "video", "document", "tool")
OUTCOMES = ("complete", "incomplete", "rate_limited", "failed", "unknown")
class GuardError(ValueError):
    pass

def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise GuardError("Identifiers must be short lowercase non-sensitive labels.")
    return value

def number(value, label):
    if isinstance(value, bool):
        raise GuardError(label + " must be a non-negative integer")
    if type(value) is not int or not 0 <= value <= MAX:
        raise GuardError(label + " must be a non-negative bounded integer")
    return value

def decimal_value(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise GuardError("Use a decimal string or integer, not a float.")
    try:
        d = Decimal(value)
    except InvalidOperation:
        raise GuardError("Invalid decimal value.") from None
    if not d.is_finite() or d < 0 or d > MAX or len(d.as_tuple().digits) > 30 or d.as_tuple().exponent < -12:
        raise GuardError("USD amount must be finite, non-negative, and bounded.")
    return d

def usd_micro(value):
    # Budget caps must not round UP: never allow a fractional micro-dollar over cap.
    d = decimal_value(value) * MICRO
    if d != d.to_integral_value():
        raise GuardError("USD amounts permit at most six decimal places.")
    return number(int(d), "micro-USD")

def estimate(input_tokens, output_tokens, input_rate, output_rate, fixed_usd="0"):
    """Rates: USD per million tokens; output includes reasoning/tool overhead.
    Round upward; gross cost before credits. Caller must supply current rates."""
    i, o = number(input_tokens, "input_tokens"), number(output_tokens, "output_tokens")
    with localcontext() as ctx:
        ctx.prec = 80
        cost_micro = (Decimal(i) * decimal_value(input_rate)
                  + Decimal(o) * decimal_value(output_rate)
                  + decimal_value(fixed_usd) * MICRO)
    return number(int(cost_micro.to_integral_value(rounding=ROUND_CEILING)), "estimated micro-USD")

def modalities(values):
    if not isinstance(values, (list, tuple)) or not values:
        raise GuardError("At least one explicit modality is required.")
    if any(v not in MODALITIES for v in values) or len(set(values)) != len(values):
        raise GuardError("Unknown or duplicate modality.")
    return sorted(values)

def retry_policy(outcome, prior_failures, retry_after=60):
    if outcome not in OUTCOMES:
        raise GuardError("Unknown outcome.")
    n = number(prior_failures, "prior_failures")
    wait = number(retry_after, "retry_after")
    if outcome == "complete":
        return {"action": "stop_success", "wait_seconds": 0}
    if outcome == "rate_limited" and n == 0:
        return {"action": "retry_once_after_new_reservation", "wait_seconds": max(60, wait)}
    # Incomplete output is not a successful receipt; never auto-retry it.
    return {"action": "stop_review", "wait_seconds": 0}

def stamp():
    return datetime.now(timezone.utc).isoformat()

class Ledger:
    """One ledger file per budget domain; atomic reservations across processes."""
    def __init__(self, path):
        self.path = Path(path)
        self.conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS policy(id INTEGER PRIMARY KEY CHECK(id=1),
          daily_cap INTEGER NOT NULL, job_cap INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS requests (
          id TEXT PRIMARY KEY, job TEXT NOT NULL, provider TEXT NOT NULL,
          model TEXT NOT NULL, reserved_at TEXT NOT NULL, utc_day TEXT NOT NULL,
          input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
          input_rate TEXT NOT NULL, output_rate TEXT NOT NULL, fixed_usd TEXT NOT NULL,
          modalities TEXT NOT NULL, estimated_micro INTEGER NOT NULL,
          charged_micro INTEGER, actual_at TEXT, retry_after INTEGER NOT NULL DEFAULT 60,
          outcome TEXT NOT NULL DEFAULT 'pending', promo TEXT NOT NULL DEFAULT 'unknown',
          CHECK(outcome IN ('pending','complete','incomplete','rate_limited','failed','unknown'))
        );
        """)
    def close(self):
        self.conn.close()
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()
    @contextmanager
    def tx(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.rollback()
            raise
        else:
            self.conn.commit()
    def initialize(self, daily_usd, job_usd):
        daily, job = usd_micro(daily_usd), usd_micro(job_usd)
        with self.tx():
            existing = self.conn.execute("SELECT * FROM policy WHERE id=1").fetchone()
            if existing and (existing["daily_cap"], existing["job_cap"]) != (daily, job):
                raise GuardError("Caps are immutable for this ledger; no automatic reset.")
            self.conn.execute("INSERT OR IGNORE INTO policy VALUES(1,?,?)",(daily,job))
        return {"daily_cap_micro":daily,"job_cap_micro":job}
    def _caps(self):
        row = self.conn.execute("SELECT * FROM policy WHERE id=1").fetchone()
        if row is None:
            raise GuardError("Ledger must be initialized with caps before use.")
        return row
    def _totals(self, day, job):
        # Unknown or unfinished prior-day requests still conservatively count
        # against today's exposure until a verified cost exists.
        total = "COALESCE(SUM(COALESCE(charged_micro,estimated_micro)),0)"
        daily = self.conn.execute(f"SELECT {total} FROM requests WHERE utc_day=? OR charged_micro IS NULL OR substr(actual_at,1,10)=?",(day,day)).fetchone()[0]
        perjob = self.conn.execute(f"SELECT {total} FROM requests WHERE job=?",(job,)).fetchone()[0]
        return daily, perjob
    def reserve(self, request_id, job, provider, model, input_tokens, output_tokens,
                input_rate, output_rate, media, fixed_usd="0"):
        rid, job, provider, model = map(identifier, (request_id,job,provider,model))
        cost = estimate(input_tokens,output_tokens,input_rate,output_rate,fixed_usd)
        media = modalities(media)
        with self.tx():
            # Time of eligibility follows acquisition, not the potentially stale pre-lock clock.
            now=stamp(); day=now[:10]
            caps=self._caps()
            if self.conn.execute("SELECT 1 FROM requests WHERE id=?",(rid,)).fetchone():
                raise GuardError("Request ID already exists; never replay a reservation.")
            # Fail closed after unresolved or terminal failures; only a single
            # rate-limited retry per job, after cooldown and a fresh reservation.
            previous=self.conn.execute("SELECT * FROM requests WHERE job=? ORDER BY reserved_at DESC,id DESC",(job,)).fetchall()
            failures=[r for r in previous if r["outcome"] in ("rate_limited","incomplete","failed","unknown")]
            if previous and previous[0]["outcome"]=="pending":
                raise GuardError("Prior request pending; settle before retry or use distinct job.")
            if failures:
                if len(failures)>1 or failures[0]["outcome"]!="rate_limited" or previous[0]["outcome"]!="rate_limited":
                    raise GuardError("Failure policy stopped job; manual review required.")
                elapsed=(datetime.fromisoformat(now)-datetime.fromisoformat(failures[0]["actual_at"])).total_seconds()
                if elapsed<failures[0]["retry_after"]:
                    raise GuardError("Rate-limited job must wait the recorded cooldown.")
            day_total,job_total=self._totals(day,job)
            if cost+day_total>caps["daily_cap"] or cost+job_total>caps["job_cap"]:
                raise GuardError("Gross budget preflight denied; no reservation created.")
            self.conn.execute("""INSERT INTO requests(id,job,provider,model,reserved_at,utc_day,
               input_tokens,output_tokens,input_rate,output_rate,fixed_usd,modalities,estimated_micro)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",(rid,job,provider,model,now,day,input_tokens,output_tokens,
               str(decimal_value(input_rate)),str(decimal_value(output_rate)),str(decimal_value(fixed_usd)),json.dumps(media),cost))
        return self.receipt(rid)
    def settle(self, request_id, outcome, actual_usd=None, promo="unknown", retry_after=60):
        rid=identifier(request_id)
        if outcome not in OUTCOMES or promo not in ("unknown","not_applied","reported_applied"):
            raise GuardError("Invalid outcome or promo status.")
        # Promo is informational only. Settling gross cost requires verified
        # provider usage/cost evidence by caller, never assumed net discount.
        actual=None if actual_usd is None else usd_micro(actual_usd)
        wait=max(60,number(retry_after,"retry_after"))
        with self.tx():
            # Settlement and cooldown start from the same locked clock.
            now=stamp()
            row=self.conn.execute("SELECT * FROM requests WHERE id=?",(rid,)).fetchone()
            if row is None or row["outcome"]!="pending":
                raise GuardError("Only pending reservations may be settled once.")
            self.conn.execute("UPDATE requests SET charged_micro=?, actual_at=?, outcome=?, promo=?, retry_after=? WHERE id=?",
                (actual,now,outcome,promo,wait,rid))
            caps=self._caps(); daily,job=self._totals(now[:10],row["job"])
            prior_failures=sum(1 for r in self.conn.execute(
                "SELECT outcome FROM requests WHERE job=? AND id<>?",(row["job"],rid))
                if r["outcome"] in ("rate_limited","incomplete","failed","unknown"))
        out=self.receipt(rid)
        out["gross_cap_exceeded"]=daily>caps["daily_cap"] or job>caps["job_cap"]
        out["retry"]=retry_policy(outcome,prior_failures,wait)
        return out
    def receipt(self, request_id):
        r=self.conn.execute("SELECT * FROM requests WHERE id=?",(identifier(request_id),)).fetchone()
        if r is None: raise GuardError("Unknown request.")
        d=dict(r);d["modalities"]=json.loads(d["modalities"])
        d["gross_exposure_micro"]=d["charged_micro"] if d["charged_micro"] is not None else d["estimated_micro"]
        d["net_cost_micro"]=None
        d["media_review_verified"]=False # no inference or recording reviewed by this utility
        return d
    def status(self, job):
        job=identifier(job)
        with self.tx():
            caps=self._caps(); day=stamp()[:10]; d,j=self._totals(day,job)
        return {"utc_day":day,"job":job,"daily_gross_exposure_micro":d,"job_gross_exposure_micro":j,
            "daily_cap_micro":caps["daily_cap"],"job_cap_micro":caps["job_cap"],
            "net_cost_micro":None,"promo":"unknown","gross_cap_exceeded":d>caps["daily_cap"] or j>caps["job_cap"]}

def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="cmd",required=True)
    e=sub.add_parser("estimate")
    def estimate_args(a):
        a.add_argument("--input-tokens",type=int,required=True);a.add_argument("--output-tokens",type=int,required=True)
        a.add_argument("--input-rate",required=True);a.add_argument("--output-rate",required=True);a.add_argument("--fixed-usd",default="0")
    estimate_args(e)
    init=sub.add_parser("init")
    for cmd in [init]: cmd.add_argument("--ledger",required=True)
    init.add_argument("--daily-usd",required=True);init.add_argument("--job-usd",required=True)
    r=sub.add_parser("reserve");r.add_argument("--ledger",required=True)
    for arg in ("request-id","job","provider","model"):r.add_argument("--"+arg,required=True)
    r.add_argument("--media",nargs="+",choices=MODALITIES,required=True);estimate_args(r)
    s=sub.add_parser("settle");s.add_argument("--ledger",required=True);s.add_argument("--request-id",required=True)
    s.add_argument("--outcome",required=True,choices=OUTCOMES);s.add_argument("--actual-usd")
    s.add_argument("--promo",choices=("unknown","not_applied","reported_applied"),default="unknown")
    s.add_argument("--retry-after",type=int,default=60)
    t=sub.add_parser("status");t.add_argument("--ledger",required=True);t.add_argument("--job",required=True)
    q=sub.add_parser("receipt");q.add_argument("--ledger",required=True);q.add_argument("--request-id",required=True)
    a=p.parse_args(argv)
    try:
        if a.cmd=="estimate":
            result={"estimated_gross_micro":estimate(a.input_tokens,a.output_tokens,a.input_rate,a.output_rate,a.fixed_usd),"net_cost_micro":None}
        else:
            with Ledger(a.ledger) as l:
                if a.cmd=="init": result=l.initialize(a.daily_usd,a.job_usd)
                elif a.cmd=="reserve":result=l.reserve(a.request_id,a.job,a.provider,a.model,a.input_tokens,a.output_tokens,a.input_rate,a.output_rate,a.media,a.fixed_usd)
                elif a.cmd=="settle":result=l.settle(a.request_id,a.outcome,a.actual_usd,a.promo,a.retry_after)
                elif a.cmd=="status":result=l.status(a.job)
                else:result=l.receipt(a.request_id)
        print(json.dumps(result,indent=2,sort_keys=True));return 0
    except (GuardError,sqlite3.Error,ArithmeticError,OSError):
        # Only curated guard messages are safe to echo; DB errors may contain file paths.
        exc=sys.exc_info()[1]
        print(str(exc) if isinstance(exc,GuardError) else "Ledger or calculation error; inspect locally.",file=sys.stderr)
        return 2

if __name__=="__main__":
    raise SystemExit(main())
