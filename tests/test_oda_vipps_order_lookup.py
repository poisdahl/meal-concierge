"""Offline readback of the merchant order behind a retained new-order Vipps page."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from core import HouseholdError
from oda_browser import OdaBrowser
import test_payment_recovery as recovery


class VippsOrderLookupTests(unittest.TestCase):
    gateway = "https://pay.vipps.no/?token=source"
    response = {"type": "checkout-payment-retry", "params": {"order_number": "order-1", "order_change_id": None}}

    def setUp(self):
        self.native, self.validation, self.poll = recovery.VippsNativeTerminalTests().fixture()
        self.context = {"tab_id": "owned", "expected_total": 4370, "order_id": None,
                        "gateway_url_digest": hashlib.sha256(self.gateway.encode()).hexdigest()}
        self.browser = OdaBrowser.__new__(OdaBrowser)
        self.browser._checkout_deadline = 100.0
        self.browser._invoke = self.invoke
        self.browser._eval = self.evaluate
        self.clock = 10.0
        self.enterContext(patch("oda_payment_switch.time.monotonic", side_effect=lambda: self.clock))
        self.active = "owned"
        self.tabs = {"owned": "payment"}
        self.url = self.gateway
        self.raw = json.dumps(self.response)
        self.scripts = []

    def invoke(self, *args):
        if args == ("tab", "list"):
            return {"tabs": [{"tabId": key, "active": self.active == key, "label": label}
                             for key, label in self.tabs.items()]}
        if args[:2] == ("tab", "new"):
            self.assertEqual(args[2:], ("--label", "meal-concierge-order-inspection", "https://oda.com/no/"))
            self.tabs["inspection"] = args[3]
            self.active = "inspection"
            return {}
        if args[0] == "tab" and args[1] in self.tabs:
            self.active = args[1]
            return {}
        if args == ("get", "url"):
            self.assertEqual(self.active, "owned")
            return {"url": self.url}
        if args[0] == "network":
            self.assertEqual(self.active, "owned")
            return self.native._invoke(*args)
        self.fail("Unexpected browser command")

    def evaluate(self, script):
        self.assertEqual(self.active, "inspection")
        self.assertLessEqual(self.browser._checkout_deadline, 14.5)
        self.assertNotIn("source", script)
        self.assertNotIn("vipps.no", script)
        self.scripts.append(script)
        return {"raw": self.raw}

    def lookup(self, **kwargs):
        original = deepcopy(self.context)
        initial_tab = self.active
        result = self.browser.checkout_vipps_order_id(self.context, **kwargs)
        self.assertEqual(self.browser._checkout_deadline, 100.0)
        self.assertEqual(self.context, original)
        self.assertEqual(self.active, initial_tab)
        return result

    def test_only_the_order_identity_returns_from_the_inspection_tab(self):
        for status in ("TIMEOUT", "ACCEPTED", "SUBMITTED"):
            self.poll["responseBody"] = json.dumps({"status": status})
            self.assertEqual(self.lookup(), "order-1")
        self.assertEqual(len(self.scripts), 3)

    def test_native_submission_or_acceptance_is_reported_before_a_failed_lookup(self):
        for status in ("ACCEPTED", "SUBMITTED", "TIMEOUT", "PENDING", "REJECTED", "FAILED"):
            events = []
            self.poll["responseBody"] = json.dumps({"status": status})

            def unavailable(script):
                events.append("read")
                raise HouseholdError("unavailable")

            with self.subTest(status=status), patch.object(self.browser, "_eval", side_effect=unavailable):
                self.assertIsNone(self.lookup(on_status=events.append))
                self.assertEqual(events, [status, "read"] if status in {"ACCEPTED", "SUBMITTED"} else ["read"])

    def test_native_status_persistence_errors_propagate_before_any_order_read(self):
        self.poll["responseBody"] = json.dumps({"status": "ACCEPTED"})
        for error in (HouseholdError("write failed"), OSError("write failed")):
            def fail(status):
                self.assertEqual(status, "ACCEPTED")
                raise error

            with self.assertRaises(type(error)) as raised:
                self.lookup(on_status=fail)
            self.assertIs(raised.exception, error)
            self.assertNotIn("inspection", self.tabs)
            self.assertEqual(self.browser._checkout_deadline, 100.0)
        self.assertFalse(self.scripts)

    def test_restore_the_original_tab_on_success_and_failure(self):
        self.tabs["initial"] = "store"
        self.active = "initial"
        self.assertEqual(self.lookup(), "order-1")
        with patch.object(self.browser, "_eval", side_effect=HouseholdError("unavailable")):
            self.assertIsNone(self.lookup())

    def test_missing_ambiguous_changed_or_non_original_sources_do_not_issue_a_read(self):
        for change in ({"order_id": "child"}, {"payment_id": "456"}, {"pay_response_order_id": "captured"},
                       {"order_change_id": "7"}, {"expected_total": True}, {"expected_total": 4371},
                       {"gateway_url_digest": "a" * 64}, {"tab_id": "missing"}):
            with self.subTest(key=next(iter(change))), patch.dict(self.context, change):
                self.assertIsNone(self.lookup())
        for url in (self.gateway + "&token=second", self.gateway.replace("pay.vipps.no", "example.org")):
            with patch.object(self, "url", url), patch.dict(self.context, gateway_url_digest=hashlib.sha256(url.encode()).hexdigest()):
                self.assertIsNone(self.lookup())
        with patch.object(self, "url", "https://oda.com/no/"):
            self.assertIsNone(self.lookup())
        with patch.dict(self.poll, headers={}):
            self.assertIsNone(self.lookup())
        with patch.dict(self.poll, responseBody=None):
            self.assertIsNone(self.lookup())
        with patch.object(self.browser, "checkout_provider", "mathem"):
            self.assertIsNone(self.lookup())
        with patch.dict(self.validation, responseBody="{}"):
            self.assertIsNone(self.lookup())
        self.native.rows.append(deepcopy(self.validation))
        self.assertIsNone(self.lookup())
        self.assertFalse(self.scripts)

    def test_only_a_single_new_order_id_is_accepted(self):
        for change in ({"order_change_id": 123}, {"order_change_id": False}, {"orderChangeId": "123"},
                       {"order_number": "a/b"}, {"order_number": 123}, {"order_number": ""}):
            self.raw = json.dumps({**self.response, "params": {**self.response["params"], **change}})
            self.assertIsNone(self.lookup())
        for raw in ("", "{", "null", json.dumps({**self.response, "type": "other"}),
                    json.dumps(self.response).replace('"order_number":', '"order_number":"other","order_number":')):
            self.raw = raw
            self.assertIsNone(self.lookup())

    def test_optional_read_is_bounded_and_never_retries_or_accepts_a_changed_gateway(self):
        self.assertIsNone(self.lookup(deadline=self.clock + 0.8))
        self.assertFalse(self.scripts)

        def timeout(script):
            self.assertEqual(self.browser._checkout_deadline, 11.5)
            self.clock = 11.5
            raise HouseholdError("synthetic timeout")

        with patch.object(self.browser, "_eval", side_effect=timeout) as read:
            self.assertIsNone(self.lookup(deadline=12))
            self.assertEqual(read.call_count, 1)

        def navigate(script):
            self.url = "https://oda.com/no/"
            return {"raw": self.raw}

        with patch.object(self.browser, "_eval", side_effect=navigate) as read:
            self.assertIsNone(self.lookup())
            self.assertEqual(read.call_count, 1)

    @unittest.skipUnless(shutil.which("node"), "Node is required to execute the isolated request")
    def test_script_uses_exactly_one_oda_get_and_rejects_foreign_origins_and_redirects(self):
        self.assertEqual(self.lookup(), "order-1")
        fixture = r"""
import vm from 'node:vm';
import assert from 'node:assert/strict';
for (const variant of ['valid','foreign','redirect','error','wrongPath','oversized']){
 const location={origin:variant==='foreign'?'https://example.org':'https://oda.com'};
 let calls=0;
 const fetch=async (path,options)=>{
  calls++;
  assert.equal(path,'/api/v1/checkout/payment/456/retry/');
  assert.equal(options.method,'GET');
  assert.equal(options.credentials,'same-origin');
  assert.equal(options.redirect,'error');
  assert.equal(options.cache,'no-store');
  assert.ok(options.signal instanceof AbortSignal);
  return {status:variant==='error'?204:200,ok:true,redirected:variant==='redirect',
          url:location.origin+path+(variant==='wrongPath'?'other':''),
          text:async()=>variant==='oversized'?'x'.repeat(4097):'read'};
 };
 const result=JSON.parse(await vm.runInNewContext(SCRIPT,{location,fetch,AbortSignal}));
 assert.equal(calls,variant==='foreign'?0:1);
 assert.deepEqual(result,variant==='valid'?{raw:'read'}:{});
}
""".replace("SCRIPT", json.dumps(self.scripts[0]))
        subprocess.run([shutil.which("node"), "--input-type=module"], input=fixture,
                       capture_output=True, text=True, timeout=10, check=True)
