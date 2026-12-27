"""Workflow guidance for the active checkout payment attempt."""

from copy import deepcopy
from datetime import timedelta
import json
import unittest
from unittest.mock import patch
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from planning_assessment import workflow_status
from payment_attempts import checkout_payment_closed
from agent_views import project_agent_result
from core import HouseholdError, StateStore
from service import Application
import test_payment_recovery as payment
import test_retail_checkout_attribution as retail


class CheckoutRecoveryGuidanceTests(unittest.TestCase):
    def action(self, pending, provider="oda"):
        return workflow_status({"provider": provider, "pending_checkout": pending})["next_action"]

    def status(self, app):
        before = app.store.read()
        with patch.object(app.provider_client, "call", side_effect=AssertionError("unexpected order read")):
            raw = app.handle({"operation": "status"})
        self.assertEqual(app.store.read(), before)
        workflow = project_agent_result("status", None, raw)["workflow"]
        self.assertEqual(workflow["checkout_recovery"], raw["workflow"]["checkout_recovery"])
        return workflow

    def test_approval_overrides_switch_and_phone_guidance_after_restart(self):
        for switch in (False, True):
            with self.subTest(switch=switch):
                flow = payment.RecoveryTests()
                flow.setUp()
                self.addCleanup(flow.doCleanups)
                if switch:
                    prior = flow.prepare_saved_card_to_vipps_recovery()
                    flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                    token = flow.call("switch_payment", confirmation_id=prior["confirmation_id"],
                                      checkout_payment={"method": "saved_card"})["confirmation_id"]
                    review = self.status(flow.app)["next_action"]
                    self.assertEqual(review["action"], "confirm")
                    self.assertIn("may still be open", review["reason"])
                else:
                    token = "original"
                    with flow.app.store.locked() as state:
                        pending = state["pending_checkout"]
                        pending.pop("vipps_expiry_gateway_digest")
                        pending.update(vipps_request_status="sent", payment_requested_at=flow.now.isoformat())
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                    "status": "sent", "terminal_status": "ACCEPTED"}
                result = flow.call("reconcile", confirmation_id=token)
                self.assertFalse(result["confirmed"])
                self.assertEqual(result["checkout_recovery"]["payment_evidence"], "approval_recorded")
                flow.app = Application(StateStore(flow.temp.name, flow.settings), flow.merchant, flow.browser)
                flow.app._now = lambda: flow.now
                for _ in range(2):
                    workflow = self.status(flow.app)
                    self.assertEqual(workflow["checkout_recovery"], result["checkout_recovery"])
                    action = workflow["next_action"]
                    self.assertEqual(action["arguments"], {"action": "reconcile", "confirmation_id": token})
                    self.assertNotIn("Approve", action["reason"])
                    self.assertNotIn("on_explicit_cancellation", action)
                    self.assertIn("approval", action["reason"])
                    flow.now += timedelta(hours=2)
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                    "status": "expired", "terminal_status": "TIMEOUT"}
                later = flow.call("reconcile", confirmation_id=token)
                self.assertTrue(later["payment_replacement_blocked"])
                self.assertEqual(later["checkout_recovery"]["payment_evidence"], "approval_recorded")
                for key in ("payment_failed", "payment_request_state", "payment_request_expired",
                            "payment_dispatched", "awaiting_user_payment", "recovery_preparation_available"):
                    self.assertFalse(later.get(key), key)
                if not switch:
                    self.assertEqual(flow.app.store.read()["pending_checkout"]["vipps_request_status"], "sent")
                self.assertEqual(flow.browser.clicks, int(switch))

    def test_expired_explicit_switch_does_not_suggest_an_ordinary_payment(self):
        flow = payment.RecoveryTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        prior = flow.prepare_saved_card_to_vipps_recovery()
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        review = flow.call("switch_payment", confirmation_id=prior["confirmation_id"],
                           checkout_payment={"method": "saved_card"})
        self.assertNotEqual(review["confirmation_id"], prior["confirmation_id"])
        flow.now += timedelta(hours=2)
        workflow = self.status(flow.app)
        self.assertEqual(workflow["checkout_recovery"]["payment_evidence"], "mobile_request_unresolved")
        action = workflow["next_action"]
        self.assertEqual(action["arguments"], {"action": "reconcile", "confirmation_id": review["confirmation_id"]})
        held = flow.call(**action["arguments"])
        self.assertFalse(held.get("recovery_preparation_available"))
        self.assertEqual(flow.browser.clicks, 1)

    def test_discarded_switch_restores_reconciliation_but_cannot_resubmit_the_payment(self):
        flow = payment.RecoveryTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        token = flow.prepare_saved_card_to_vipps_recovery()["confirmation_id"]
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        review = flow.call("switch_payment", confirmation_id=token, checkout_payment={"method": "saved_card"})
        flow.merchant.calls.clear()
        self.assertTrue(flow.call("reconcile", confirmation_id=token)["idempotent"])
        receipt = flow.call("discard_review", confirmation_id=review["confirmation_id"])
        self.assertEqual(receipt["active_confirmation_id"], token)
        flow.app = Application(StateStore(flow.temp.name, flow.settings), flow.merchant, flow.browser)
        flow.app._now = lambda: flow.now
        self.assertTrue(flow.call("confirm", confirmation_id=token)["idempotent"])
        with self.assertRaises(HouseholdError):
            flow.call("reconcile", confirmation_id=token, occurrence="other")
        self.assertFalse(flow.merchant.calls)
        args = self.status(flow.app)["next_action"]["arguments"]
        self.assertEqual(args, {"action": "reconcile", "confirmation_id": token})
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "expired"}
        self.assertTrue(flow.call(**args)["payment_request_expired"])
        flow.merchant.status = "paid_and_modifiable"
        flow.merchant.calls.clear()
        self.assertTrue(flow.call(**args)["confirmed"])
        self.assertTrue(flow.call(**args)["idempotent"])
        self.assertTrue(flow.call("reconcile", confirmation_id="original")["confirmed"])
        self.assertEqual(flow.merchant.calls, ["get_orders", "get_order", "order_tracking"])
        self.assertEqual(flow.browser.clicks, 1)

    def test_newer_payment_observation_overrides_a_restored_expiry_before_card_payment(self):
        for stage in ("reconcile", "prepare", "confirm", "stopped"):
            for terminal in ("SUBMITTED", "ACCEPTED"):
                with self.subTest(stage=stage, terminal=terminal):
                    flow = payment.RecoveryTests()
                    flow.setUp()
                    self.addCleanup(flow.doCleanups)
                    submit_card = flow.browser.submit_payment_recovery
                    token = flow.prepare_saved_card_to_vipps_recovery()["confirmation_id"]
                    flow.browser.submit_payment_recovery = submit_card
                    flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                    card = {"method": "saved_card"}
                    review = flow.call("switch_payment", confirmation_id=token, checkout_payment=card)
                    flow.call("discard_review", confirmation_id=review["confirmation_id"])
                    flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                        "status": "expired", "terminal_status": "TIMEOUT"}
                    flow.call("reconcile", confirmation_id=token)
                    request = {"action": "prepare", "recovery": True, "checkout_payment": card}
                    if stage == "stopped":
                        replacement = flow.call(**request)
                        flow.browser.precondition_failure = True
                        with self.assertRaises(HouseholdError):
                            flow.call("confirm", confirmation_id=replacement["confirmation_id"])
                        flow.browser.precondition_failure = False
                    if stage == "confirm":
                        request = {"action": "confirm", "confirmation_id": flow.call(**request)["confirmation_id"]}
                    flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                        "status": "sent", **({"terminal_status": terminal} if terminal == "ACCEPTED" else {})}
                    if stage == "reconcile":
                        held = flow.call("reconcile", confirmation_id=token)
                        self.assertFalse(held.get("recovery_preparation_available"))
                        self.assertFalse(held.get("payment_request_expired"))
                    else:
                        with self.assertRaisesRegex(HouseholdError, "active or approved"):
                            flow.call(**request)
                    self.assertFalse(checkout_payment_closed(flow.app.store.read()["pending_checkout"]))
                    flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                    with self.assertRaises(HouseholdError):
                        flow.call(**request)
                    self.assertEqual(flow.browser.clicks, 1)

    def test_reactivated_original_request_invalidates_the_preview_closure(self):
        flow = payment.RecoveryTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        with flow.app.store.locked() as state:
            state["pending_checkout"]["vipps_request_attempted_at"] = flow.now.isoformat()
        card = flow.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        flow.browser.vipps_request_state = "sent"
        with self.assertRaisesRegex(HouseholdError, "active or approved"):
            flow.call("confirm", confirmation_id=card["confirmation_id"])
        pending = flow.app.store.read()["pending_checkout"]
        self.assertFalse(checkout_payment_closed(pending))
        self.assertNotIn("closed_source", pending["recovery"])
        self.assertEqual(flow.browser.clicks, 0)

    def test_archived_approval_requires_the_same_checkout_and_order(self):
        flow = payment.RecoveryTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        flow.prepare_saved_card_to_vipps_recovery()
        state = flow.app.store.read()
        pending = state["pending_checkout"]
        child = pending.pop("recovery")
        token = child["confirmation_id"]
        child["owner_vipps_approval_completed_at"] = flow.now.isoformat()
        record = {"kind": "checkout", "target_id": child["order_id"], "failed_attempt": child,
                  "result": {"confirmation_id": token, "order_id": child["order_id"],
                             "original_confirmation_id": pending["confirmation_id"]}}
        state["protected_results"] = {token: record}
        self.assertEqual(workflow_status(state, now=flow.now)["checkout_recovery"]["payment_evidence"],
                         "approval_recorded")
        record["result"]["original_confirmation_id"] = "different"
        self.assertEqual(workflow_status(state, now=flow.now)["checkout_recovery"]["payment_evidence"],
                         "unknown")

    def stopped_switch(self, failure="precondition_failure", *, discarded=False):
        flow = payment.RecoveryTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        submit = flow.browser.submit_payment_recovery
        token = flow.prepare_saved_card_to_vipps_recovery()["confirmation_id"]
        # Reproduce the normalized preference a saved-card household reopens with.
        with flow.app.store.locked() as state:
            state["checkout_payment"]["card_last4"] = None
            state["pending_checkout"]["checkout_payment"]["card_last4"] = None
        flow.browser.submit_payment_recovery = submit
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        review = flow.call("switch_payment", confirmation_id=token, checkout_payment={"method": "saved_card"})
        if discarded:
            restored = flow.call("discard_review", confirmation_id=review["confirmation_id"])
            self.assertEqual(restored["active_confirmation_id"], token)
            flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                "status": "expired", "terminal_status": "TIMEOUT"}
            flow.call("reconcile", confirmation_id=token)
            review = flow.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        setattr(flow.browser, failure, True)
        with self.assertRaises(HouseholdError):
            flow.call("confirm", confirmation_id=review["confirmation_id"])
        setattr(flow.browser, failure, False)
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "expired", "terminal_status": "TIMEOUT"}
        return flow, token

    def test_only_native_archived_expiry_allows_fresh_review_after_pre_dispatch_stop(self):
        for terminal in ("FAILED", "TIMEOUT", "REJECTED"):
            with self.subTest(terminal=terminal):
                flow, token = self.stopped_switch()
                archived = flow.app.store.read()["protected_results"][token]
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                    "status": "expired", "terminal_status": terminal}
                self.assertTrue(flow.call("reconcile", confirmation_id="original")["recovery_preparation_available"])
                self.assertEqual(flow.browser.clicks, 1)
                flow.app = Application(StateStore(flow.temp.name, flow.settings), flow.merchant, flow.browser)
                flow.app._now = lambda: flow.now
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                review = flow.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
                self.assertTrue(review["recovery"])
                self.assertEqual(flow.browser.clicks, 1)
                self.assertTrue(flow.call("confirm", confirmation_id=review["confirmation_id"])["confirmed"])
                self.assertEqual(flow.browser.clicks, 2)
                self.assertEqual(flow.app.store.read()["protected_results"][token], archived)

    def test_discard_of_earlier_preview_does_not_hide_an_archived_expiry(self):
        flow, token = self.stopped_switch(discarded=True)
        self.assertTrue(flow.call("reconcile", confirmation_id="original")["recovery_preparation_available"])
        self.assertEqual(flow.app.store.read()["pending_checkout"]["archived_vipps_expiry"]["confirmation_id"], token)
        self.assertEqual(flow.browser.clicks, 1)

    def test_expiry_cannot_clear_an_uncertain_card_or_a_different_request(self):
        for case in ("lost_response", "local_timeout", "other_order", "other_amount", "another_dispatch"):
            with self.subTest(case=case):
                flow, token = self.stopped_switch("lost_response" if case == "lost_response" else "precondition_failure")
                if case == "local_timeout":
                    flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "expired"}
                with flow.app.store.locked() as state:
                    record = state["protected_results"][token]
                    context = record["failed_attempt"]["vipps_request_context"]
                    if case == "other_order":
                        context["order_id"] = "other"
                    if case == "other_amount":
                        context["expected_total"] += 1
                    if case == "another_dispatch":
                        other = deepcopy(record)
                        other["failed_attempt"]["confirmation_id"] = other["result"]["confirmation_id"] = "other"
                        state["protected_results"]["other"] = other
                outcome = flow.call("reconcile", confirmation_id="original")
                self.assertFalse(outcome.get("recovery_preparation_available"))
                self.assertNotIn("archived_vipps_expiry", flow.app.store.read()["pending_checkout"])
                with self.assertRaisesRegex(HouseholdError, "positively closed"):
                    flow.call("prepare", recovery=True)
                self.assertEqual(flow.browser.clicks, 1 + int(case == "lost_response"))

    def test_prior_mobile_expiry_does_not_release_a_subsequent_lost_card_dispatch(self):
        flow, token = self.stopped_switch()
        flow.call("reconcile", confirmation_id="original")
        flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
        review = flow.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
        flow.browser.lost_response = True
        with self.assertRaisesRegex(HouseholdError, "response lost"):
            flow.call("confirm", confirmation_id=review["confirmation_id"])
        flow.app = Application(StateStore(flow.temp.name, flow.settings), flow.merchant, flow.browser)
        flow.app._now = lambda: flow.now
        flow.browser.lost_response = False
        result = flow.call("reconcile", confirmation_id=review["confirmation_id"])
        self.assertEqual(result["checkout_recovery"]["payment_evidence"], "card_dispatch_unresolved")
        for method in ("saved_card", "vipps"):
            with self.assertRaisesRegex(HouseholdError, "unresolved"):
                flow.call("prepare", recovery=True, checkout_payment={"method": method})
        self.assertEqual(flow.browser.clicks, 2)
        flow.merchant.status = "paid_and_modifiable"
        self.assertTrue(flow.call("reconcile", confirmation_id=review["confirmation_id"])["confirmed"])

    def test_late_activity_supersedes_archived_expiry_before_confirmation(self):
        for terminal in ("SUBMITTED", "ACCEPTED"):
            with self.subTest(terminal=terminal):
                flow, token = self.stopped_switch()
                flow.call("reconcile", confirmation_id="original")
                review = flow.call("prepare", recovery=True, checkout_payment={"method": "saved_card"})
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {
                    "status": "sent", "terminal_status": terminal}
                with self.assertRaises(HouseholdError):
                    flow.call("confirm", confirmation_id=review["confirmation_id"])
                saved = flow.app.store.read()["pending_checkout"]
                self.assertNotIn("archived_vipps_expiry", saved)
                if terminal == "ACCEPTED":
                    self.assertEqual(saved["vipps_accepted_confirmation_id"], token)
                flow.browser.checkout_vipps_request_state = lambda *a, **kw: {"status": "unknown"}
                with self.assertRaises(HouseholdError):
                    flow.call("confirm", confirmation_id=review["confirmation_id"])
                self.assertEqual(flow.browser.clicks, 1)

    def test_archived_expiry_requires_unchanged_observation_and_journal(self):
        flow, token = self.stopped_switch()
        def changed(*args, **kwargs):
            with flow.app.store.locked() as state:
                state["protected_results"][token]["failed_attempt"]["vipps_request_context"]["gateway_url_digest"] = "c" * 64
            return {"status": "expired", "terminal_status": "TIMEOUT"}
        flow.browser.checkout_vipps_request_state = changed
        with self.assertRaisesRegex(HouseholdError, "Checkout changed"):
            flow.call("reconcile", confirmation_id="original")
        self.assertNotIn("archived_vipps_expiry", flow.app.store.read()["pending_checkout"])
        self.assertEqual(flow.browser.clicks, 1)

    def test_historical_ambiguity_survives_a_shrinking_set_and_delivery_deadline(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider in case.providers:
            with self.subTest(provider=provider), case.shopping(provider):
                case.dispatch()
                rival = {**deepcopy(case.receipt), "orderNumber": "other"}
                case.shop.orders.extend([case.receipt, rival])
                case.assert_held()
                rival.update(deliveryDate="2026-09-19", deliverySlotDisplay="2026-09-19 09:00 - 12:00")
                case.restart()
                now = case.app._now() + timedelta(days=15)
                case.app._now = lambda: now
                held = case.checkout("reconcile", confirmation_id=case.token)
                self.assertFalse(held["confirmed"])
                self.assertFalse(held["recovery_preparation_available"])
                self.assertEqual(held["checkout_recovery"], {
                    "candidate_count": 1, "order_evidence": "historical_ambiguity", "payment_evidence": "unknown"})
                workflow = self.status(case.app)
                self.assertEqual(workflow["checkout_recovery"], held["checkout_recovery"])
                action = workflow["next_action"]
                self.assertEqual(action["reason"], held["next"])
                self.assertEqual(action["arguments"], {"action": "reconcile", "confirmation_id": case.token})
                self.assertEqual(case.browser.checkout_clicks, 1)

    def test_current_read_gaps_are_bounded_and_not_reported_as_new_observations_in_status(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider in case.providers:
            with self.subTest(provider=provider), case.shopping(provider):
                case.dispatch()
                def check(expected, gap=None):
                    result = case.checkout("reconcile", confirmation_id=case.token)
                    self.assertEqual(result["confirmation_id"], case.token)
                    self.assertFalse(result["confirmed"])
                    self.assertTrue(result["next"])
                    summary = result["checkout_recovery"]
                    self.assertEqual(summary["order_evidence"], expected)
                    self.assertEqual(summary.get("receipt_gaps"), [gap] if gap else None)
                    self.assertLess(len(json.dumps(summary)), 256)
                    self.assertNotIn("sensitive", json.dumps(summary))
                    self.assertNotIn("receipt_gaps", self.status(case.app)["checkout_recovery"])
                check("no_candidate")
                case.shop.orders.append({**case.receipt, "orderNumber": "sensitive-order", "grossAmount": 50})
                check("possible_order", "checkout_mismatch")
                call = case.shop.call
                def broken(tool, args, **kwargs):
                    if tool == "get_order":
                        raise HouseholdError("sensitive merchant response")
                    return call(tool, args, **kwargs)
                with patch.object(case.shop, "call", side_effect=broken):
                    check("possible_order", "read_failed")
                case.shop.orders.clear()
                case.restart()
                check("possible_order", "missing_from_history")
                self.assertEqual(case.browser.checkout_clicks, 1)

    def test_native_or_undispatched_workflows_keep_their_existing_contract(self):
        pending = {"status": "uncertain", "confirmation_id": "original"}
        state = {"provider": "oda", "pending_checkout": pending}
        self.assertNotIn("checkout_recovery", workflow_status(state, managed_recovery=False))
        self.assertNotIn("checkout_recovery", workflow_status({**state, "provider": "meny"}))
        pending["status"] = "awaiting_confirmation"
        self.assertNotIn("checkout_recovery", workflow_status(state))

    def test_ambiguous_receipts_preserve_challenge_without_selecting_a_bank_app(self):
        case = retail.RetailCheckoutAttributionTests()
        for provider in case.providers:
            with self.subTest(provider=provider), case.shopping(provider):
                case.dispatch()
                case.shop.orders.extend([case.receipt, {**case.receipt, "orderNumber": "other"}])
                with case.app.store.locked() as state:
                    state["pending_checkout"]["authentication_context"] = {"tab_id": "bank", "payment_id": "1"}
                with patch.object(case.browser, "checkout_payment_authentication", create=True,
                                  return_value={"active": True, "challenge": True}), patch.object(
                        case.browser, "choose_checkout_bank_app", create=True) as choose:
                    for action in ("reconcile", "authenticate"):
                        result = case.checkout(action, confirmation_id=case.token)
                        self.assertEqual(result["authentication_status"], "challenge")
                        self.assertFalse(result["authentication_required"])
                        self.assertFalse(result["awaiting_user_payment"])
                        self.assertNotIn("authentication_mode", result)
                        self.assertNotIn("next_action", result)
                        self.assertFalse(result["retry_allowed"])
                    choose.assert_not_called()
                self.assertNotIn("bank_app_choice_attempted", case.app.store.read()["pending_checkout"])
                self.assertEqual(case.browser.checkout_clicks, 1)

    def test_contextless_legacy_vipps_keeps_original_and_explains_exact_review(self):
        action = self.action({"status": "awaiting_user_payment", "confirmation_id": "original",
                              "checkout_payment": {"method": "vipps"}})
        self.assertEqual((action["action"], action["confirmation_id"]), ("reconcile", "original"))
        self.assertEqual(action["payment_method"], "vipps")
        self.assertNotIn("Approve the existing payment request", action["reason"])
        for required in ("no Vipps request or manual payment", "recovery=true", "order_id", "original confirmation_id",
                         "vipps_request_not_received=true", "saved_card or vipps", "checkout_payment",
                         "independently verify", "Do not erase the journal"):
            self.assertIn(required, action["reason"])

    def test_legacy_review_hint_excludes_conflicting_journal_evidence(self):
        base = {"status": "awaiting_user_payment", "confirmation_id": "original",
                "checkout_payment": {"method": "vipps"}}
        conflicts = ({"owner_vipps_approval_completed_at": "2026-09-23T12:00:00+00:00"},
                     {"payment_failure": {"payment_failed": True}},
                     {"payment_switch": {"status": "closed"}},
                     {"automatic_checkout": True}, {"authentication_unresolved": True},
                     {"unpaid_order_binding_source": "different_source"})
        for conflict in conflicts:
            with self.subTest(conflict=conflict):
                action = self.action({**base, **conflict})
                self.assertEqual(action["action"], "reconcile")
                self.assertNotIn("recovery=true", action["reason"])

    def test_sent_vipps_requires_positive_request_evidence(self):
        pending = {"status": "awaiting_user_payment", "confirmation_id": "original",
                   "checkout_payment": {"method": "vipps"}, "vipps_request_status": "sent"}
        for evidence in ({}, {"vipps_request_context": {}},
                         {"vipps_request_context": {"tab_id": "tab"}}):
            with self.subTest(evidence=evidence):
                self.assertNotIn("Approve that exact request", self.action({**pending, **evidence})["reason"])
        sent = {**pending, "vipps_request_context": {"tab_id": "tab"},
                "payment_requested_at": "2026-09-23T12:00:00+00:00"}
        action = self.action(sent)
        self.assertEqual((action["action"], action["confirmation_id"]), ("reconcile", "original"))
        self.assertIn("Approve that exact request", action["reason"])

    def test_saved_card_awaiting_payment_never_claims_vipps_request(self):
        action = self.action({"status": "awaiting_user_payment", "confirmation_id": "original",
                              "checkout_payment": {"method": "saved_card"}})
        self.assertEqual(action["action"], "reconcile")
        self.assertEqual(action["payment_method"], "saved_card")
        self.assertNotIn("Approve", action["reason"])
        self.assertNotIn("Vipps", action["reason"])

    def test_meny_acknowledged_request_retains_phone_approval_guidance(self):
        base = {"status": "awaiting_user_payment", "confirmation_id": "meny-original"}
        self.assertNotIn("Approve that exact request", self.action(base, provider="meny")["reason"])
        acknowledged = {**base, "payment_requested_at": "2026-09-23T12:00:00+00:00",
                        "payment_expires_at": "2026-09-23T12:10:00+00:00"}
        action = self.action(acknowledged, provider="meny")
        self.assertEqual((action["action"], action["confirmation_id"], action["payment_method"]),
                         ("reconcile", "meny-original", "vipps"))
        self.assertIn("MENY Vipps request was sent", action["reason"])

    def test_prepared_recovery_uses_child_confirmation_and_policy(self):
        action = self.action({"status": "awaiting_user_payment", "confirmation_id": "original",
                              "checkout_payment": {"method": "vipps"},
                              "recovery": {"status": "awaiting_confirmation", "confirmation_id": "child",
                                           "expires_at": "2099-01-01T00:00:00+00:00",
                                           "browser_review": {"payment_choice": {"method": "saved_card"}}}})
        self.assertEqual((action["action"], action["confirmation_id"]), ("confirm", "child"))
        self.assertEqual(action["payment_method"], "saved_card")
        self.assertIn("existing confirmation policy", action["reason"])
        self.assertNotIn("Vipps", action["reason"])
        self.assertEqual(workflow_status({"provider": "oda", "pending_checkout": {
            "status": "awaiting_user_payment", "confirmation_id": "original",
            "recovery": {"status": "awaiting_confirmation", "confirmation_id": "child", "browser_review": {
                "payment_choice": {"method": "saved_card"}}}}})["checkout_status"], "awaiting_confirmation")

    def test_expired_prepared_child_requests_fresh_review(self):
        action = self.action({"status": "awaiting_user_payment", "confirmation_id": "original",
                              "checkout_payment": {"method": "vipps"},
                              "recovery": {"status": "awaiting_confirmation", "confirmation_id": "expired-child",
                                           "expires_at": "2020-01-01T00:00:00+00:00",
                                           "browser_review": {"payment_choice": {"method": "saved_card"}}}})
        self.assertEqual((action["action"], action["recovery"]), ("prepare", True))
        self.assertNotIn("confirmation_id", action)
        self.assertEqual(action["checkout_payment"]["method"], "saved_card")
        self.assertIn("expired", action["reason"])

    def test_past_slot_does_not_hide_fresh_same_order_evidence(self):
        from datetime import timedelta
        from test_payment_recovery import RecoveryTests

        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                flow = RecoveryTests()
                flow.setUp()
                self.addCleanup(flow.doCleanups)
                flow.now += timedelta(days=10)
                flow.browser.payment_state = "retry_available"
                if legacy:
                    with flow.app.store.locked() as state:
                        for key in ("vipps_request_status", "vipps_request_context", "vipps_expiry_gateway_digest",
                                    "unpaid_order_id", "unpaid_order_binding_source"):
                            state["pending_checkout"].pop(key, None)
                result = flow.call("reconcile", confirmation_id="original")
                self.assertEqual(result["next_action"]["action"], "prepare")
                if legacy:
                    self.assertTrue(result["recovery_review_requires_owner_report"])
                    self.assertEqual(result["next_action"]["order_id"], "order-1")
                else:
                    self.assertTrue(result["recovery_preparation_available"])
                    review = flow.call("prepare", recovery=True)
                    action = flow.app.handle({"operation": "status"})["workflow"]["next_action"]
                    self.assertEqual(action["action"], "confirm")
                    self.assertEqual(action["confirmation_id"], review["confirmation_id"])
                self.assertEqual(flow.browser.clicks, 0)

    def test_expired_legacy_saved_card_review_refreshes_same_order_without_dispatch(self):
        from test_payment_recovery import RecoveryTests

        flow = RecoveryTests()
        flow.setUp()
        self.addCleanup(flow.doCleanups)
        with flow.app.store.locked() as state:
            pending = state["pending_checkout"]
            pending.pop("vipps_request_status")
            pending.pop("vipps_request_context", None)
            pending.pop("vipps_expiry_gateway_digest", None)
            pending.pop("unpaid_order_id")
            pending.pop("unpaid_order_binding_source")
            pending["status"] = "awaiting_user_payment"
        flow.browser.payment_state = "retry_available"
        first = flow.call("prepare", recovery=True, order_id="order-1",
                          checkout_payment={"method": "saved_card"})
        with flow.app.store.locked() as state:
            state["pending_checkout"]["recovery"]["expires_at"] = "2020-01-01T00:00:00+00:00"
        status = flow.app.handle({"operation": "status"})
        action = status["workflow"]["next_action"]
        self.assertEqual(status["workflow"]["checkout_status"], "awaiting_confirmation")
        self.assertEqual((action["action"], action["recovery"], action["order_id"], action["confirmation_id"]),
                         ("prepare", True, "order-1", "original"))
        self.assertEqual(action["checkout_payment"]["method"], "saved_card")
        self.assertNotIn("vipps_request_not_received", action)
        self.assertIn("currently confirms no Vipps request or manual payment", action["reason"])
        fresh = flow.app.handle({"operation": "checkout", "action": "prepare", "recovery": True,
                                 "order_id": action["order_id"], "confirmation_id": action["confirmation_id"],
                                 "vipps_request_not_received": True,
                                 "checkout_payment": action["checkout_payment"]})
        self.assertNotEqual(fresh["confirmation_id"], first["confirmation_id"])
        child = flow.app.store.read()["pending_checkout"]["recovery"]
        self.assertEqual(child["browser_review"]["payment_choice"], action["checkout_payment"])
        self.assertTrue(child["owner_reported_no_vipps_request"])
        self.assertEqual(child["original_confirmation_id"], "original")
        self.assertEqual(flow.browser.clicks, 0)

    def test_dispatched_recovery_reconciles_child_method(self):
        parent = {"status": "awaiting_user_payment", "confirmation_id": "original",
                  "checkout_payment": {"method": "vipps"}}
        saved_card = {**parent, "recovery": {"status": "uncertain", "confirmation_id": "card-child",
                                              "browser_review": {"payment_choice": {"method": "saved_card"}}}}
        action = self.action(saved_card)
        self.assertEqual((action["action"], action["confirmation_id"]), ("reconcile", "card-child"))
        self.assertEqual(action["payment_method"], "saved_card")
        self.assertNotIn("Vipps", action["reason"])
        vipps_child = {**parent, "recovery": {"status": "awaiting_user_payment", "confirmation_id": "vipps-child",
                                               "browser_review": {"payment_choice": {"method": "vipps"}},
                                               "vipps_request_status": "sent",
                                               "vipps_request_context": {"tab_id": "tab"},
                                               "payment_requested_at": "2026-09-23T12:00:00+00:00"}}
        action = self.action(vipps_child)
        self.assertEqual((action["action"], action["confirmation_id"]), ("reconcile", "vipps-child"))
        self.assertEqual(action["payment_method"], "vipps")
        self.assertIn("Approve that exact request", action["reason"])


if __name__ == "__main__":
    unittest.main()
