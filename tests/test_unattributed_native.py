"""Only consistent observations of the original mobile payment can support local closure."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_oda_vipps_order_lookup as lookup
import test_unattributed_holds as holds
from core import HouseholdError


class NativeClosureTests(unittest.TestCase):
    def setUp(self):
        self.source = lookup.VippsOrderLookupTests()
        self.source.setUp()
        self.addCleanup(self.source.doCleanups)
        self.browser = self.source.browser
        self.poll = self.source.poll
        self.validation = self.source.validation
        self.rows = self.source.native.rows
        self.context = deepcopy(self.source.context)

    def read(self, **changes):
        original = self.source.active
        with patch("oda_payment_switch.subprocess.Popen", side_effect=AssertionError("unexpected process")):
            proof = self.browser.checkout_vipps_closure_state({**self.context, **changes}, deadline=30)
        self.assertEqual(self.source.active, original)
        self.assertEqual(self.source.scripts, [])
        self.assertEqual(self.browser._checkout_deadline, 100.0)
        return proof

    def unknown(self, **changes):
        self.assertEqual(self.read(**changes), {"status": "unknown"})

    def test_complete_terminal_history_reports_only_status_and_stable_opaque_identity(self):
        self.source.tabs["initial"] = "store"
        self.source.active = "initial"
        self.rows.append({**self.poll, "timestamp": 1.5, "requestId": "earlier",
                          "responseBody": json.dumps({"status": "SUBMITTED"})})
        for terminal in ("ACCEPTED", "REJECTED", "FAILED", "TIMEOUT"):
            with self.subTest(terminal=terminal):
                self.poll["responseBody"] = json.dumps({"status": terminal})
                result = self.read()
                self.assertEqual(set(result), {"status", "terminal_status", "native_payment_digest"})
                self.assertEqual(result["status"], "sent" if terminal == "ACCEPTED" else "expired")
                self.assertEqual(result["terminal_status"], terminal)
                self.assertRegex(result["native_payment_digest"], r"^[a-f0-9]{64}$")
                self.assertEqual(result, self.read())

    def test_identity_changes_for_a_different_native_payment_or_poll(self):
        digest = self.read()["native_payment_digest"]
        claims = json.loads(self.validation["responseBody"])
        changed = {**claims, "fallback": claims["fallback"].replace("/456/", "/457/")}
        with patch.dict(self.validation, responseBody=json.dumps(changed)):
            self.assertNotEqual(self.read()["native_payment_digest"], digest)
        url = claims["url"] + "?other=1"
        with patch.dict(self.validation, responseBody=json.dumps({**claims, "url": url})), patch.dict(self.poll, url=url):
            self.assertNotEqual(self.read()["native_payment_digest"], digest)

    def test_tied_active_poll_or_conflicting_earlier_acceptance_is_not_a_timeout(self):
        for timestamp, status in ((2, "SUBMITTED"), (1.5, "ACCEPTED"), (3, "PENDING"),
                                  (3, "SUBMITTED"), (3, "ACCEPTED"), (0, "SUBMITTED")):
            with self.subTest(timestamp=timestamp, status=status):
                self.rows[2:] = [{**self.poll, "timestamp": timestamp, "requestId": "another",
                                  "responseBody": json.dumps({"status": status})}]
                self.unknown()
        self.rows[2:] = [{**self.poll, "timestamp": 3, "requestId": "unrelated",
                          "headers": {"authorization": "Bearer different"}, "responseBody": '{"status":"SUBMITTED"}'}]
        self.assertEqual(self.read()["terminal_status"], "TIMEOUT")

    def test_failed_partial_or_unreadable_poll_never_revives_a_terminal_observation(self):
        for change in ({"status": 500}, {"status": None}, {"timestamp": None}, {"requestId": "poll"},
                       {"headers": {}}, {"responseBody": None}, {"responseBody": "{}"},
                       {"responseBody": '{"status":"SUBMITTED","status":"TIMEOUT"}'}):
            with self.subTest(change=change):
                self.rows[2:] = [{**self.poll, "timestamp": 3, "requestId": "later", **change}]
                self.unknown()

    def test_second_validation_cannot_rebind_a_previous_poll(self):
        self.rows.append({**self.validation, "timestamp": 3, "requestId": "different-payment",
                          "responseBody": self.validation["responseBody"].replace("/456/", "/457/")})
        self.unknown()

    def test_new_poll_during_read_invalidates_the_observation(self):
        def invoke(*args):
            result = self.source.invoke(*args)
            if args[:2] == ("network", "request") and args[2] == "poll":
                self.rows.append({**self.poll, "timestamp": 3, "requestId": "late",
                                  "responseBody": '{"status":"SUBMITTED"}'})
            return result

        with patch.object(self.browser, "_invoke", side_effect=invoke):
            self.unknown()

    def test_gateway_navigation_during_observation_cannot_supply_proof(self):
        def invoke(*args):
            result = self.source.invoke(*args)
            if args[:2] == ("network", "request"):
                self.source.url = "https://oda.com/no/"
            return result

        with patch.object(self.browser, "_invoke", side_effect=invoke):
            self.unknown()

    def test_retain_exact_tab_original_request_amount_and_gateway(self):
        for changes in ({"expected_total": True}, {"expected_total": 4371}, {"order_id": "child"},
                        {"pay_response_order_id": "known"}, {"tab_id": "gone"}, {"gateway_url_digest": "a" * 64}):
            with self.subTest(changes=changes):
                self.unknown(**changes)
        for url in (self.source.gateway + "&extra=1", self.source.gateway.replace("pay.vipps.no", "example.org")):
            with patch.object(self.source, "url", url):
                self.unknown(gateway_url_digest=hashlib.sha256(url.encode()).hexdigest())
        with patch.object(self.browser, "checkout_provider", "mathem"):
            self.unknown()
        with patch.object(self.browser, "_invoke", side_effect=HouseholdError("unavailable")):
            self.unknown()
        self.source.clock = 30
        self.unknown()

    def test_newly_conflicting_native_evidence_keeps_the_reviewed_checkout_pending(self):
        flow = holds.UnattributedHolds()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        self.source.raw = "{}"  # No independent merchant order was identified.
        self.browser.vipps_phone_number = "00000000"
        self.validation["responseBody"] = self.validation["responseBody"].replace("4370", "3500")
        for method in ("checkout_vipps_request_state", "checkout_vipps_order_id", "checkout_vipps_closure_state"):
            setattr(flow.browser, method, getattr(self.browser, method))
        with flow.flow.app.store.locked() as state:
            state["pending_checkout"]["vipps_request_context"].update(
                tab_id=self.context["tab_id"], gateway_url_digest=self.context["gateway_url_digest"])
        approval = flow.review()
        self.rows.append({**self.poll, "requestId": "tied", "responseBody": '{"status":"SUBMITTED"}'})
        flow.assert_held(approval)
