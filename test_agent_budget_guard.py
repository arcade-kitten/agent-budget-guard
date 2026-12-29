import concurrent.futures
from contextlib import contextmanager
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from agent_budget_guard import Ledger, GuardError, estimate, retry_policy, usd_micro

class GuardTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.path=Path(self.temp.name)/"ledger.sqlite"
        self.ledger=Ledger(self.path)
        self.ledger.initialize("0.01","0.006")
    def tearDown(self):
        self.ledger.close();self.temp.cleanup()
    def reserve(self,rid="a",job="j",cost="0.003",ledger=None):
        return (ledger or self.ledger).reserve(rid,job,"synthetic","model",0,0,"0","0",["text","audio"],cost)
    def test_estimate_round_up(self):
        self.assertEqual(estimate(1,1,"0.1","0.2"),1)
        self.assertEqual(estimate(1000,2000,"2","4","0.001"),11000)
    def test_invalid_inputs(self):
        for v in ["NaN","Infinity","-1",1.5,True]:
            with self.subTest(v=v),self.assertRaises(GuardError): estimate(1,1,v,"0")
        for v in [-1,False,1.5]:
            with self.subTest(v=v),self.assertRaises(GuardError): estimate(v,1,"0","0")
        with self.assertRaises(GuardError): usd_micro("0.0000001")
    def test_init_immutable(self):
        self.ledger.initialize("0.01","0.006")
        with self.assertRaises(GuardError):self.ledger.initialize("10","10")
    def test_pending_reserves_and_no_replay(self):
        r=self.reserve();self.assertEqual(r["gross_exposure_micro"],3000)
        self.assertFalse(r["media_review_verified"]);self.assertIsNone(r["net_cost_micro"])
        self.assertEqual(r["modalities"],["audio","text"])
        with self.assertRaises(GuardError):self.reserve("a","other")
        with self.assertRaises(GuardError):self.reserve("b","j")
    def test_job_cap(self):
        self.reserve();self.ledger.settle("a","complete","0.003")
        self.reserve("b");self.ledger.settle("b","complete","0.003")
        with self.assertRaises(GuardError):self.reserve("c",cost="0.000001")
    def test_day_cap(self):
        self.reserve("a","a","0.006");self.reserve("b","b","0.004")
        with self.assertRaises(GuardError):self.reserve("c","c","0.000001")
    def test_promo_no_discount(self):
        self.reserve();r=self.ledger.settle("a","complete","0.003","reported_applied")
        self.assertEqual(r["gross_exposure_micro"],3000);self.assertIsNone(r["net_cost_micro"])
    def test_unknown_cost_retained(self):
        self.reserve();self.ledger.settle("a","complete")
        self.assertEqual(self.ledger.status("j")["job_gross_exposure_micro"],3000)
    def test_settlement_actual_overrun(self):
        self.reserve();r=self.ledger.settle("a","complete","0.007")
        self.assertTrue(r["gross_cap_exceeded"])
        with self.assertRaises(GuardError):self.reserve("b")
    def test_actual_lower_releases_reservation(self):
        self.reserve();self.ledger.settle("a","complete","0.001")
        self.reserve("b",cost="0.005")
        self.assertEqual(self.ledger.status("j")["job_gross_exposure_micro"],6000)
    def test_no_second_settlement(self):
        self.reserve();self.ledger.settle("a","complete","0.001")
        with self.assertRaises(GuardError):self.ledger.settle("a","complete","0")
    def test_429_cooldown_one_retry(self):
        self.reserve();r=self.ledger.settle("a","rate_limited", "0")
        self.assertEqual(r["retry"]["action"],"retry_once_after_new_reservation")
        with self.assertRaises(GuardError):self.reserve("b")
        future=(datetime.now(timezone.utc)+timedelta(seconds=61)).isoformat()
        with patch("agent_budget_guard.stamp",return_value=future):
            self.reserve("b");r=self.ledger.settle("b","rate_limited","0")
            self.assertEqual(r["retry"]["action"],"stop_review")
        with self.assertRaises(GuardError):self.reserve("c")
    def test_longer_retry_after_enforced(self):
        self.reserve();r=self.ledger.settle("a","rate_limited","0",retry_after=120)
        self.assertEqual(r["retry"]["wait_seconds"],120)
        future=(datetime.now(timezone.utc)+timedelta(seconds=90)).isoformat()
        with patch("agent_budget_guard.stamp",return_value=future),self.assertRaises(GuardError):self.reserve("b")
        future=(datetime.now(timezone.utc)+timedelta(seconds=121)).isoformat()
        with patch("agent_budget_guard.stamp",return_value=future):self.reserve("b")
    def test_incomplete_stops_even_with_verified_zero_charge(self):
        self.reserve();self.ledger.settle("a","incomplete","0")
        with self.assertRaises(GuardError):self.reserve("b")
    def test_unknown_stop(self):
        self.reserve();self.ledger.settle("a","unknown")
        with self.assertRaises(GuardError):self.reserve("b")
    def test_bad_identifiers_media(self):
        with self.assertRaises(GuardError):self.reserve("contains spaces")
        with self.assertRaises(GuardError):self.ledger.reserve("a","j","synthetic","model",0,0,"0","0",["lyrics"])
    def test_cross_day_unknown_exposure(self):
        past="2026-01-01T00:00:00+00:00";present="2026-01-02T00:00:00+00:00"
        with patch("agent_budget_guard.stamp",return_value=past):self.reserve("a","a","0.006")
        with patch("agent_budget_guard.stamp",return_value=present):
            self.assertEqual(self.ledger.status("b")["daily_gross_exposure_micro"],6000)
            with self.assertRaises(GuardError):self.reserve("b","b","0.005")
            self.ledger.settle("a","complete","0.003")
            self.assertEqual(self.ledger.status("b")["daily_gross_exposure_micro"],3000)
    @contextmanager
    def clock_crosses_lock(self, before, after):
        # No real wait: acquire the real SQLite transaction, then advance clock.
        # This reproduces a blocked request spanning a UTC midnight deterministically.
        clock=[before]
        original_tx=self.ledger.tx
        @contextmanager
        def delayed_tx():
            with original_tx():
                clock[0]=after
                yield
        with patch.object(self.ledger,"tx",delayed_tx),patch("agent_budget_guard.stamp",side_effect=lambda:clock[0]):
            yield
    def test_reserve_day_is_after_lock_acquisition(self):
        before="2026-01-01T23:59:59+00:00";after="2026-01-02T00:00:01+00:00"
        with patch("agent_budget_guard.stamp",return_value=after):
            self.reserve("existing","other","0.006")
            self.ledger.settle("existing","complete","0.006")
        with self.clock_crosses_lock(before,after),self.assertRaisesRegex(GuardError,"Gross budget"):
            self.reserve("crossing","new","0.005")
        with patch("agent_budget_guard.stamp",return_value=after):
            self.assertEqual(self.ledger.status("new")["daily_gross_exposure_micro"],6000)
            with self.assertRaises(GuardError): self.ledger.receipt("crossing")
    def test_settlement_and_cooldown_use_lock_acquisition_time(self):
        before="2026-01-01T23:59:30+00:00";after="2026-01-02T00:00:01+00:00"
        with patch("agent_budget_guard.stamp",return_value=before):
            self.reserve("prior","prior","0.004")
        # Another job's actual cost already consumes today's budget.
        with patch("agent_budget_guard.stamp",return_value=after):
            self.reserve("today","today","0.006")
            self.ledger.settle("today","complete","0.006")
        with self.clock_crosses_lock(before,after):
            settled=self.ledger.settle("prior","rate_limited","0.005")
        self.assertEqual(settled["actual_at"],after)
        self.assertTrue(settled["gross_cap_exceeded"])
        # The timestamp, unlike the reservation, cannot start before lock wait.
        with patch("agent_budget_guard.stamp",return_value="2026-01-02T00:00:31+00:00"):
            with self.assertRaisesRegex(GuardError,"recorded cooldown"):
                self.reserve("retry","prior","0")
    def test_concurrent_atomicity(self):
        def worker(i):
            with Ledger(self.path) as l:
                try: self.reserve(str(i),str(i),"0.006",l);return True
                except GuardError:return False
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            results=list(ex.map(worker,[1,2]))
        self.assertEqual(sum(results),1)
        self.assertEqual(self.ledger.status("a")["daily_gross_exposure_micro"],6000)
    def test_require_init(self):
        with Ledger(Path(self.temp.name)/"uninitialized.sqlite") as other:
            with self.assertRaises(GuardError): self.reserve(ledger=other)
    def test_cli_path(self):
        base=[sys.executable,str(Path(__file__).with_name("agent_budget_guard.py"))]
        db=str(Path(self.temp.name)/"cli.sqlite")
        def cmd(*args):return subprocess.run(base+list(args),capture_output=True,text=True)
        self.assertEqual(cmd("init","--ledger",db,"--daily-usd","0.01","--job-usd","0.005").returncode,0)
        a=cmd("reserve","--ledger",db,"--request-id","r1","--job","demo","--provider","sample","--model","fixture","--input-tokens","1000","--output-tokens","2000","--input-rate","1","--output-rate","2","--media","audio")
        self.assertEqual(a.returncode,0,a.stderr);self.assertEqual(json.loads(a.stdout)["gross_exposure_micro"],5000)
        b=cmd("settle","--ledger",db,"--request-id","r1","--outcome","complete","--actual-usd","0.005")
        self.assertEqual(b.returncode,0,b.stderr)
        c=cmd("status","--ledger",db,"--job","demo")
        self.assertEqual(json.loads(c.stdout)["job_gross_exposure_micro"],5000)
        d=cmd("reserve","--ledger",db,"--request-id","r2","--job","demo","--provider","sample","--model","fixture","--input-tokens","1","--output-tokens","0","--input-rate","1","--output-rate","0","--media","text")
        self.assertEqual(d.returncode,2)

if __name__=="__main__":unittest.main()
