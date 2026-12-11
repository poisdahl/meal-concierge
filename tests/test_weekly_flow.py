"""Ordinary Application regressions from the interrupted weekly shop; synthetic only."""
from copy import deepcopy
from datetime import date
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import test_meal_concierge_recurring_dietary as fixture
from core import HouseholdError
from planner import equipment_conflicts
from product_planner import ingredient_search, nonfood_candidate
from recipes import _ingredient_v1
from service import Application
import menu_planning as mp


class WeeklyFlowTests(unittest.TestCase):
    setUp = fixture.RecurringDietaryTests.setUp
    profile = fixture.RecurringDietaryTests.profile
    call = fixture.RecurringDietaryTests.call
    batch = fixture.RecurringDietaryTests.batch
    shop = fixture.RecurringDietaryTests.shop

    def test_agent_week_survives_save_products_restart_and_checkout(self):
        from planner import saved_menu_minimum_evaluation
        self.profile(diet={'minimum_fish_portions': 4})
        candidates = []
        for i in range(7):
            saved = self.app.handle({'operation': 'recipes', 'action': 'save',
                'recipe': fixture.recipes_fixture.recipe(f'Chosen dinner {i}', f'chosen-{i}'),
                'idempotency_key': f'chosen-{i}'})['recipe']
            candidates.append({'recipe_ref': {'id': saved['id'], 'revision': saved['revision']}})
        request = {'week': '2026-W37', 'selection_mode': 'agent', 'candidates': candidates}
        plan = self.app.handle({'operation': 'menu', 'action': 'plan', 'planner_input': request})['plan']
        self.assertEqual(plan['status'], 'planned')
        menu, _ = self.shop(plan)
        self.assertEqual([r['name'] for r in menu['dishes']], [f'Chosen dinner {i}' for i in range(7)])
        evaluation = saved_menu_minimum_evaluation(menu, self.store.read()['profile'])
        self.assertNotEqual(evaluation['status'], 'pass')
        self.assertEqual(evaluation['enforced_status'], 'pass')
        self.app = Application(self.store, self.provider, self.browser)
        self.app.confirmation_policy = 'standing'
        result = self.call('submit', weekly=True, idempotency_key='agent-week')
        self.assertTrue(result['confirmed'], result)
        self.assertTrue(self.call('submit', weekly=True, idempotency_key='agent-week')['confirmed'])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_fresh_reset_recovers_legacy_product_authority_without_cart_write(self):
        menu, _ = self.shop(self.batch())
        with self.store.locked() as state:
            state['cart_plan'].pop('product_plan_authority', None)
        before = deepcopy(self.provider.cart)
        with self.assertRaises(HouseholdError):
            self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu)})
        reset = self.app.handle({'operation': 'products', 'action': 'prepare',
            'menu_ref': mp.menu_ref(menu), 'continuation_mode': 'reset'})
        self.assertEqual(before, self.provider.cart)
        prepared = self.app.handle({'operation': 'products', 'action': 'prepare',
            'menu_ref': mp.menu_ref(menu), 'continuation_mode': 'reset',
            'candidate_approvals': [{'requirement_id': row['requirement_id'], 'candidate_refs': ['10'],
                'selection_reason': 'This observed carrot package covers the recipe amount.'}
                for row in reset['product_plan']['requirements']]})
        self.assertTrue(self.app.handle({'operation': 'products', **prepared['apply_arguments'],
            'cart_change_requested': True})['applied'])
        self.assertEqual(before, self.provider.cart)

    def test_clear_is_digest_bound_preserves_menu_and_invalidates_completion(self):
        menu, old_plan = self.shop(self.batch())
        with self.store.locked() as state:
            state['managed_product_apply_fence'] = {'menu_ref': mp.menu_ref(menu)}
        before = deepcopy(self.provider.cart)
        with self.assertRaisesRegex(HouseholdError, 'cart_digest'):
            self.app.handle({'operation': 'cart', 'action': 'clear', 'cart_digest': 'stale'})
        self.assertEqual(before, self.provider.cart)
        read = self.app.handle({'operation': 'cart', 'action': 'get'})
        cleared = self.app.handle({'operation': 'cart', 'action': 'clear', 'cart_digest': read['cart_digest']})
        self.assertTrue(cleared['cleared'])
        self.assertEqual(self.provider.cart['items'], [])
        state = self.store.read()
        self.assertEqual(state['menu'], menu)
        for key in ('cart_plan', 'product_plan_completion', 'managed_product_apply_fence'):
            self.assertNotIn(key, state)
        stale = self.app.handle({'operation': 'products', 'action': 'apply', 'product_plan': old_plan,
            'product_plan_digest': old_plan['product_plan_digest'], 'cart_change_requested': True})
        self.assertFalse(stale['applied'])
        self.assertEqual(self.provider.cart['items'], [])
        self.assertFalse(self.call('prepare', weekly=True).get('confirmed'))

    def test_partial_clear_blocks_checkout_until_a_fresh_apply(self):
        menu, _ = self.shop(self.batch())
        quantities, names = self.app._cart_lines(self.provider.cart)
        pending = {'provider': 'oda', 'before': quantities, 'expected': quantities,
            'order_change': None, 'operations': [], 'dispatch_finished': True, 'clear_requested': True}
        with self.store.locked() as state:
            state['pending_cart_change'] = deepcopy(pending)
        self.app._complete_cart_write(pending, self.provider.cart)
        state = self.store.read()
        self.assertIsNone(state['cart_plan']['approved_cart_digest'])
        self.assertIn('managed_product_apply_fence', state)
        self.assertEqual(self.call('prepare')['reason'], 'managed_product_apply_incomplete')

    def test_clear_uncertain_result_reconciles_without_repeat(self):
        self.shop(self.batch())
        original = self.provider.call
        dispatches = []
        def uncertain(tool, arguments, **kwargs):
            result = original(tool, arguments, **kwargs)
            if tool == 'manipulate_cart':
                dispatches.append(arguments)
                raise HouseholdError('lost response after dispatch')
            return result
        read = self.app.handle({'operation': 'cart', 'action': 'get'})
        with mock.patch.object(self.provider, 'call', side_effect=uncertain):
            with self.assertRaisesRegex(HouseholdError, 'lost response'):
                self.app.handle({'operation': 'cart', 'action': 'clear', 'cart_digest': read['cart_digest']})
        self.app = Application(self.store, self.provider, self.browser)
        with self.assertRaises(HouseholdError):
            self.app.handle({'operation': 'cart', 'action': 'clear', 'cart_digest': read['cart_digest']})
        with self.assertRaisesRegex(HouseholdError, 'still uncertain'):
            self.app.handle({'operation': 'cart', 'action': 'reconcile_change'})
        self.assertEqual(len(dispatches), 1)
        self.assertIn('pending_cart_change', self.store.read())
        self.assertEqual(self.provider.cart['items'], [])
        shown = self.app.handle({'operation': 'cart', 'action': 'get', 'response_view': 'agent'})
        self.assertTrue(shown['accept_current_available'])
        with self.store.locked() as state:
            state["cart_plan"].update(partial_product_plan_digest="stale", partial_product_plan_summary={"stale": True})
        with mock.patch.object(self.provider, 'call', wraps=self.provider.call) as reads:
            accepted = self.app.handle({'operation': 'cart', 'action': 'accept_current',
                                        'operation_id': shown['operation_id'], 'cart_digest': shown['cart_digest']})
            self.assertEqual([call.args[0] for call in reads.call_args_list], ['get_cart'])
        self.assertEqual(accepted['status'], 'owner_accepted_cart')
        self.assertNotIn('cleared', accepted)
        plan = self.store.read()['cart_plan']
        self.assertFalse(set(plan).intersection({'product_plan_digest', 'product_plan_authority', 'product_plan_summary',
                                                 'partial_product_plan_digest', 'partial_product_plan_summary'}))
        self.assertTrue(self.store.read()['cart_change_receipts'][shown['operation_id']]['original_operation']['clear_requested'])


    def recurring(self, product='10'):
        name = 'Fast vare ' + product
        self.provider.recurring_catalog[name] = [fixture.products_fixture.product(product, name, 1, 'count', [fixture.products_fixture.option(3500)])]
        return self.app.handle({'operation': 'recurring', 'action': 'add', 'item': {
            'product_id': product, 'product_name': name, 'quantity': 1,
            'schedule': {'every': 1, 'unit': 'weeks', 'anchor': '2026-W37'}}})

    def reapply_recurring(self, menu):
        preview = self.app.handle({"operation": "products", "action": "prepare", "menu_ref": mp.menu_ref(menu)})
        self.assertEqual(preview["product_plan"]["status"], "prepared", preview["product_plan"]["recurring_issues"])
        applied = self.app.handle({"operation": "products", **preview["apply_arguments"], "cart_change_requested": True})
        self.assertTrue(applied["applied"], applied)
        return preview["product_plan"]

    @mock.patch.object(Application, '_household_today', lambda self, state=None: date(2026, 9, 7))
    def test_unavailable_recurring_can_be_skipped_for_one_exact_menu_occurrence(self):
        menu, _ = self.shop(self.batch())
        self.recurring("20")
        name = "Fast vare 20"
        self.provider.recurring_catalog[name][0]["availability"] = "unavailable"
        before = deepcopy(self.provider.cart)
        preparation = {"operation": "products", "action": "prepare", "menu_ref": mp.menu_ref(menu)}
        plan = self.app.handle(preparation)["product_plan"]
        issue, = plan["recurring_issues"]
        self.assertEqual(plan["status"], "needs_input")
        self.assertEqual(issue["product_id"], "20")
        page = self.app.handle({**preparation, "response_view": "agent"})
        self.assertEqual(page["progress"]["recurring_issues_count"], 1)
        detail = self.app.handle({"operation": "products", **page["recurring_issues_arguments"], "response_view": "agent"})
        self.assertEqual(detail["recurring_issues"][0]["occurrence_ref"], issue["occurrence_ref"])
        update = {"operation": "recurring", "action": "review_occurrence", "decision": "skip",
                  "occurrence_ref": issue["occurrence_ref"], "recurring_review_ref":plan["recurring_review_ref"],
                  "menu_ref": mp.menu_ref(menu)}
        with self.assertRaises(HouseholdError):
            self.app.handle({**update, "recurring_review_ref": "stale"})
        self.assertTrue(self.app.handle(update)["recorded"])
        self.assertEqual(self.provider.cart, before)
        self.app = Application(self.store, self.provider, self.browser)
        preview = self.app.handle({**preparation, "continuation_mode": "reset"})
        approvals = [{"requirement_id": r["requirement_id"], "candidate_refs": ["10"]}
                     for r in preview["product_plan"]["requirements"]]
        reviewed = self.app.handle({**preparation, "candidate_approvals": approvals})
        self.assertEqual(reviewed["product_plan"]["recurring_issues"], [])
        self.assertEqual(reviewed["product_plan"]["recurring_review"][0]["decision"], "skip")
        self.assertTrue(self.app.handle({"operation": "products", **reviewed["apply_arguments"],
                                        "cart_change_requested": True})["applied"])
        self.assertNotIn("20", self.store.read()["cart_plan"]["required_quantities"])
        self.assertEqual(self.app.handle({"operation": "recurring", "action": "due"})["due"][0]["product_id"], "20")

    @mock.patch.object(Application, "_household_today", lambda self, state=None: date(2026, 9, 7))
    def test_due_goods_cross_the_cap_and_cannot_enter_through_raw_sync(self):
        menu, menu_plan = self.shop(self.batch())
        menu_cost = menu_plan["totals"]["total_payable_ore"]
        self.recurring("20")
        before = deepcopy(self.provider.cart)
        ref = mp.menu_ref(menu)
        raw = self.app.handle({"operation": "cart", "action": "sync", "menu_ref": ref,
            "requirements": [{"product_id": "10", "product_name": "Gulrot", "quantity": 2}]})
        self.assertEqual(raw["reason"], "recurring_review_changed")
        self.assertEqual(self.provider.cart, before)
        prepared = self.app.handle({"operation": "products", "action": "prepare", "menu_ref": ref,
            "continuation_mode": "reset", "budget_ore": menu_cost,
            "candidate_approvals": self.app._plan_approvals(menu_plan)})
        self.assertIsNone(prepared["apply_arguments"])
        plan = prepared["product_plan"]
        self.assertEqual(plan["budget_status"], "exceeded")
        self.assertEqual(plan["totals"]["total_payable_ore"], menu_cost + 3500)
        self.assertEqual(plan["merchandise_budget_review"]["scope"], "menu_and_reviewed_recurring")
        self.assertEqual(plan["merchandise_budget_review"]["comparison"], "above")
        self.assertEqual(self.provider.cart, before)

    def test_digest_replaces_105_ids_and_replays_once(self):
        self.profile(diet={'rules': [{'kind': 'allergy', 'term': 'synthetic' + str(i)} for i in range(5)]})
        self.provider.cart['items'] = [{'product_id': i, 'name': 'Vare '+str(i), 'quantity': 1, 'price': 35.0} for i in range(10, 31)]
        self.provider.cart.update(count=21, subtotal=735.0)
        self.app.confirmation_policy = 'standing'
        prepared = self.call('submit', idempotency_key='digest-order')
        assessment = prepared['summary']['dietary_assessment']
        self.assertEqual(len(assessment['findings']), 105)
        compact = self.call('submit', idempotency_key='digest-order', response_view='agent')
        overview = compact['summary']['dietary_assessment']
        self.assertEqual(overview['finding_count'], 105)
        request = overview['next_action']
        while request:
            page = self.app.handle(request)
            request = page.get('next_action')
        self.assertEqual(page['assessment_digest'], assessment['assessment_digest'])
        self.assertEqual(self.browser.checkout_clicks, 0)
        with self.assertRaisesRegex(HouseholdError, 'dietary review changed'):
            self.call('submit', idempotency_key='digest-order', dietary_review_digest='wrong')
        result = self.call('submit', idempotency_key='digest-order', dietary_review_digest=assessment['assessment_digest'])
        self.assertTrue(result['confirmed'])
        self.assertTrue(self.call('submit', idempotency_key='digest-order', dietary_review_digest=assessment['assessment_digest'])['confirmed'])
        self.assertEqual(self.browser.checkout_clicks, 1)

    def test_unknown_preferences_do_not_block_but_known_allergy_does(self):
        self.profile(diet={'avoid': ['smoked food', 'red meat'], 'rules': [{'kind': 'preference', 'term': 'sugar'}]})
        prepared = self.call('prepare')
        self.assertEqual(prepared['summary']['dietary_assessment']['findings'], [])
        self.profile(diet={'rules': [{'kind': 'allergy', 'term': 'milk'}]})
        self.provider.detail_html = '<div>Ingredienser</div><div>milk</div><div>Allergener</div><div>milk</div><div>Produksjonsland</div><div>Norway</div>'
        prepared = self.call('prepare')
        result = self.call('confirm', confirmation_id=prepared['confirmation_id'], dietary_review_digest=prepared['summary']['dietary_assessment']['assessment_digest'])
        self.assertTrue(result['dietary_review_required'])
        self.assertEqual(self.browser.checkout_clicks, 0)

    def test_unknown_culinary_exclusion_is_advisory_but_known_dry_lentils_block(self):
        from dietary_assessment import assess
        self.profile(diet={'rules': [{'kind': 'never_buy', 'term': 'dry whole legumes'}]})
        self.assertEqual(self.call('prepare')['summary']['dietary_assessment']['findings'], [])
        profile = self.store.read()['profile']
        findings = assess(profile, {'name': 'Tørkede linser', 'dietary_evidence': {'ingredients': 'Grønne linser'}})
        self.assertTrue(any(f['blocked'] for f in findings))
        findings = assess(profile, {'name': 'Hermetiske linser', 'dietary_evidence': {'ingredients': 'Linser, vann'}})
        self.assertFalse(any(f['blocked'] for f in findings))

    @mock.patch.object(Application, '_household_today', lambda self, state=None: date(2026, 9, 7))
    def test_recurring_shared_sku_is_additive_idempotent_and_fulfilled(self):
        self.recurring()
        menu, products = self.shop(self.batch())
        plan = self.store.read()['cart_plan']
        self.assertEqual(plan['required_quantities']['10'], plan['menu_required_quantities']['10'] + 1)
        first_cart = deepcopy(self.provider.cart)
        sync = self.app.handle({'operation': 'cart', 'action': 'weekly', 'menu_ref': mp.menu_ref(menu)})
        self.assertTrue(sync['synced']); self.assertEqual(first_cart, self.provider.cart)
        self.recurring('20')
        sync = self.app.handle({'operation': 'cart', 'action': 'weekly', 'menu_ref': mp.menu_ref(menu)})
        self.assertEqual(sync['reason'], 'recurring_review_changed')
        reviewed = self.reapply_recurring(menu)
        self.assertNotEqual(reviewed['product_plan_digest'], products['product_plan_digest'])
        self.app.confirmation_policy = 'standing'
        result = self.call('submit', weekly=True, idempotency_key='weekly-order')
        self.assertTrue(result['confirmed'], result)
        self.assertEqual(self.app.handle({'operation': 'recurring', 'action': 'due', 'date': '2026-09-07'})['due'], [])
        self.assertTrue(self.call('submit', weekly=True, idempotency_key='weekly-order')['confirmed'])
        self.assertEqual(self.browser.checkout_clicks, 1)
        with self.store.locked() as state:
            self.app._mark_order_cancelled(state, result['order_id'], provider='oda', active_provider='oda')
        self.assertEqual(len(self.app.handle({'operation': 'recurring', 'action': 'due', 'date': '2026-09-07'})['due']), 2)

    def test_ten_staples_with_all_menu_stock_and_addon_survive(self):
        self.batch()
        for product in range(20, 30):
            self.recurring(str(product))
        plan = self.app.handle({'operation': 'menu', 'action': 'plan', 'planner_input': {
            'week': '2026-W37', 'candidates': self.candidates,
            'available_ingredients': [{'item': 'gulrot', 'quantity': 1400, 'unit': 'g'}]}})['plan']
        menu, products = self.shop(plan)
        self.assertEqual(products['requirements'], [])
        self.assertEqual(len(self.store.read()['cart_plan']['required_quantities']), 10)
        self.assertEqual(sum(i['quantity'] for i in self.provider.cart['items']), 10)
        extra = self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
            {'product_id': '50', 'product_name': 'Spirer', 'quantity': 1}]})
        self.assertEqual(len(self.provider.cart['items']), 11)
        self.assertEqual(self.store.read()['cart_plan']['product_plan_digest'], products['product_plan_digest'])
        self.assertTrue(self.app.handle({'operation': 'cart', 'action': 'weekly', 'menu_ref': mp.menu_ref(menu)})['synced'])
        self.assertEqual(sum(i['quantity'] for i in self.provider.cart['items']), 11)

    def test_missing_recurring_product_is_not_marked_bought(self):
        self.recurring('20')
        self.shop(self.batch())
        prepared = self.call('prepare')
        pending = self.store.read()['pending_checkout']
        pending['summary']['items'] = [row for row in pending['summary']['items'] if str(row['product_id']) != '20']
        with self.store.locked() as state:
            self.app._record_order_snapshot(state, pending, '1234567')
        self.assertEqual(len(self.app.handle({'operation': 'recurring', 'action': 'due', 'date': '2026-09-07'})['due']), 1)

    def test_reconcile_existing_manual_menu_goods_does_not_readd_them_as_extras(self):
        plan = self.batch()
        menu = self.app.handle({'operation': 'menu', 'action': 'save', 'planner_handoff': plan['save_handoff']})['menu']
        self.provider.cart.update(items=[], count=0, subtotal=0)
        self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
            {'product_id': '10', 'product_name': 'Gulrot', 'quantity': 2},
            {'product_id': '50', 'product_name': 'Spirer', 'quantity': 1}]})
        preview = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu)})['product_plan']
        approved = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu),
            'candidate_approvals': [{'requirement_id': r['requirement_id'], 'candidate_refs': ['10']} for r in preview['requirements']]})
        pending = self.app.handle({'operation': 'products', **approved['apply_arguments'], 'cart_change_requested': True})
        self.assertTrue(pending['cart_reconciliation_required'])
        writes = sum(tool == 'manipulate_cart' for tool, _arguments in self.provider.calls)
        with self.assertRaisesRegex(HouseholdError, 'complete a fresh products prepare/apply'):
            self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
                {'product_id': '10', 'product_name': 'Gulrot', 'quantity': 3}]})
        self.assertEqual(sum(tool == 'manipulate_cart' for tool, _arguments in self.provider.calls), writes)
        reconciled = self.app.handle({'operation': 'cart', 'action': 'reconcile', 'menu_ref': mp.menu_ref(menu),
            'cart_digest': pending['cart_plan']['cart_digest'], 'decision': 'restore_missing', 'exclude_product_ids': ['10']})
        self.assertTrue(reconciled['reconciled'])
        self.assertFalse(any(i['missing_quantity'] for i in reconciled['cart_plan']['items']))
        with self.assertRaisesRegex(HouseholdError, 'complete a fresh products prepare/apply'):
            self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
                {'product_id': '10', 'product_name': 'Gulrot', 'quantity': 3}]})
        applied = self.app.handle({'operation': 'products', **approved['apply_arguments'], 'cart_change_requested': True})
        self.assertTrue(applied['applied'])
        self.assertNotIn('managed_product_apply_fence', self.store.read())
        self.assertTrue(self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
            {'product_id': '50', 'product_name': 'Spirer', 'quantity': 1}]})['idempotent'])
        self.recurring('20')  # Changed requirements must not revive withdrawn extras.
        self.reapply_recurring(menu)
        self.assertEqual({str(i['product_id']): i['quantity'] for i in self.provider.cart['items']}, {'10': 2, '50': 1, '20': 1})

    def test_recorded_home_stock_survives_restart_and_removes_menu_goods_only(self):
        menu, products = self.shop(self.batch())
        self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
            {'product_id': '50', 'product_name': 'Oregano extra', 'quantity': 1}]})
        decisions = [{'source': source, 'action': 'have_all'}
                     for row in products['requirements'] for source in row['sources']]
        # Sources include amount detail in the plan; the decision uses its exact position.
        decisions = [{'source': {k: d['source'][k] for k in ('collection', 'recipe_index', 'ingredient_index')},
                      'action': 'have_all'} for d in decisions]
        before = deepcopy(self.provider.cart)
        recorded = self.app.handle({'operation': 'products', 'action': 'record_ingredients',
            'menu_ref': mp.menu_ref(menu), 'ingredient_decisions': decisions})
        self.assertTrue(recorded['recorded'])
        self.assertEqual(before, self.provider.cart)
        self.assertEqual(self.call('prepare', weekly=True)['reason'], 'weekly_menu_products_incomplete')
        self.app = Application(self.store, self.provider, self.browser)
        prepared = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu)})
        self.assertEqual(prepared['product_plan']['requirements'], [])
        compared = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu),
            'previous_product_plan': prepared['product_plan']})
        self.assertEqual(compared['observation_drift']['status'], 'unchanged')
        handoff_prepared = self.app.handle({'operation': 'products', 'action': 'prepare',
            'planner_handoff': menu['planner_selection']})
        self.assertEqual(handoff_prepared['product_plan']['requirements'], [])
        applied = self.app.handle({'operation': 'products', **prepared['apply_arguments'], 'cart_change_requested': True})
        self.assertTrue(applied['applied'], applied)
        self.assertEqual({str(i['product_id']): i['quantity'] for i in self.provider.cart['items']}, {'50': 1})
        self.assertTrue(self.app.handle({'operation': 'products', **prepared['apply_arguments'], 'cart_change_requested': True})['applied'])
        self.assertEqual({str(i['product_id']): i['quantity'] for i in self.provider.cart['items']}, {'50': 1})
        # Reversing the assertion buys the actual menu quantity again.
        included = [{**d, 'action': 'include'} for d in decisions]
        self.app.handle({'operation': 'products', 'action': 'record_ingredients', 'menu_ref': mp.menu_ref(menu), 'ingredient_decisions': included})
        self.assertTrue(self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu)})['product_plan']['requirements'])
        stale = self.app.handle({'operation': 'products', **prepared['apply_arguments'], 'cart_change_requested': True})
        self.assertFalse(stale['applied'])
        self.assertTrue(stale['fresh_product_plan']['requirements'])
        self.assertTrue(all(d['action'] == 'include' for d in stale['fresh_product_plan']['ingredient_decisions']))
        with self.assertRaisesRegex(HouseholdError, 'complete a fresh products prepare/apply'):
            self.app.handle({'operation': 'cart', 'action': 'ensure', 'requirements': [
                {'product_id': '50', 'product_name': 'Oregano extra', 'quantity': 2}]})
        recovered_preview = self.app.handle({
            'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu)})['product_plan']
        recovered_plan = self.app.handle({
            'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu),
            'candidate_approvals': [{'requirement_id': row['requirement_id'], 'candidate_refs': ['10']}
                                    for row in recovered_preview['requirements']],
        })
        recovered = self.app.handle({
            'operation': 'products', **recovered_plan['apply_arguments'], 'cart_change_requested': True})
        self.assertTrue(recovered['applied'])
        self.assertNotIn('managed_product_apply_fence', self.store.read())
        with self.assertRaises(HouseholdError):
            self.app.handle({'operation': 'products', 'action': 'record_ingredients',
                'menu_ref': {**mp.menu_ref(menu), 'revision': 999}, 'ingredient_decisions': included})

    def test_replacing_menu_products_removes_old_sku_and_preserves_shared_extra(self):
        menu, _products = self.shop(self.batch())
        old_quantity = self.store.read()['cart_plan']['required_quantities']['10']
        self.app.handle({'operation': 'cart', 'action': 'change', 'operations': [{'product_id': '10', 'quantity': 1}]})
        side = self.app.handle({'operation': 'recipes', 'action': 'save',
            'recipe': fixture.recipes_fixture.recipe('Extra side', 'new-side'), 'idempotency_key': 'new-side'})['recipe']
        with mock.patch.object(Application, '_household_today', return_value=date(2026, 9, 3)):
            updated = self.app.handle({'operation': 'menu', 'action': 'add_slot', 'menu_ref': mp.menu_ref(menu),
            'slot_input': {'date': '2026-09-07', 'meal_type': 'side', 'portions': 2, 'reference': {'recipe_ref': {'id': side['id'], 'revision': side['revision']}}},
            'idempotency_key': 'menu-revision-with-side'})['menu']
        self.assertNotEqual(mp.menu_ref(updated), mp.menu_ref(menu))
        menu = updated
        self.provider.product_id = 20
        prepared = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu)})
        approved = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu),
            'candidate_approvals': [{'requirement_id': r['requirement_id'], 'candidate_refs': ['20']}
                                    for r in prepared['product_plan']['requirements']]})
        result = self.app.handle({'operation': 'products', **approved['apply_arguments'], 'cart_change_requested': True})
        self.assertTrue(result['applied'], result)
        self.assertEqual({str(i['product_id']): i['quantity'] for i in self.provider.cart['items']}, {'10': 1, '20': old_quantity})

    def test_uncertain_menu_removal_preserves_the_remaining_extra_allocation(self):
        menu, products = self.shop(self.batch())
        self.app.handle({'operation': 'cart', 'action': 'change', 'operations': [{'product_id': '10', 'quantity': 1}]})
        decisions = [{'source': {k: source[k] for k in ('collection', 'recipe_index', 'ingredient_index')},
                      'action': 'have_all'} for row in products['requirements'] for source in row['sources']]
        prepared = self.app.handle({'operation': 'products', 'action': 'prepare', 'menu_ref': mp.menu_ref(menu),
            'ingredient_decisions': decisions})
        original = self.provider.call
        def lost_response(tool, arguments, **kwargs):
            result = original(tool, arguments, **kwargs)
            if tool == 'manipulate_cart':
                raise HouseholdError('synthetic lost response after deletion')
            return result
        with mock.patch.object(self.provider, 'call', side_effect=lost_response):
            result = self.app.handle({'operation': 'products', **prepared['apply_arguments'], 'cart_change_requested': True})
        self.assertTrue(result['applied'])
        plan = self.store.read()['cart_plan']
        self.assertEqual(plan['supplemental_quantities']['10'], 1)
        self.assertNotIn('10', plan['added_quantities'])
        carried = self.app._new_cart_plan({**mp.menu_ref(menu), 'revision': menu['revision']+1},
            {'10': 1}, {'10': 'Gulrot extra'}, {}, {}, set(), previous=plan)
        self.assertEqual(carried['supplemental_quantities'], {'10': 1})
        self.assertEqual(carried['added_quantities'], {})

    @mock.patch.object(Application, '_household_today', lambda self, state=None: date(2026, 9, 7))
    def test_recurring_substitution_replaces_one_occurrence_without_double_purchase(self):
        self.recurring('20')
        menu, _products = self.shop(self.batch())
        original = deepcopy(self.store.read()['recurring_items'])
        replacement = {'product_id': '21', 'product_name': 'Økologiske pærer 500g', 'quantity': 1}
        request = {'operation': 'recurring', 'action': 'substitute', 'product_id': '20',
                   'date': '2026-09-07', 'replacement': replacement}
        self.assertTrue(self.app.handle(request)['substituted'])
        self.assertTrue(self.app.handle(request)['substituted'])
        self.assertEqual(self.call('prepare', weekly=True)['reason'], 'weekly_goods_changed')
        name = replacement['product_name']
        self.provider.recurring_catalog[name] = [fixture.products_fixture.product('21', name, 500, 'g', [fixture.products_fixture.option(3500)])]
        self.reapply_recurring(menu)
        quantities = {str(i['product_id']): i['quantity'] for i in self.provider.cart['items']}
        self.assertNotIn('20', quantities); self.assertEqual(quantities['21'], 1)
        self.assertEqual(self.store.read()['recurring_items'], original)
        next_due = self.app.handle({'operation': 'recurring', 'action': 'due', 'date': '2026-09-14'})['due']
        self.assertEqual(next_due[0]['product_id'], '20')
        self.app.confirmation_policy = 'standing'
        paid = self.call('submit', weekly=True, idempotency_key='substitute-order')
        self.assertTrue(paid['confirmed'], paid)
        self.assertEqual(self.app.handle({'operation': 'recurring', 'action': 'due', 'date': '2026-09-07'})['due'], [])

    @mock.patch.object(Application, '_household_today', lambda self, state=None: date(2026, 9, 7))
    def test_weekly_scope_survives_renewal_and_token_only_confirmation(self):
        self.shop(self.batch())
        self.app.confirmation_policy = "standing"
        original = self.call("prepare", weekly=True)
        review = self.call("renew_review", confirmation_id=original["confirmation_id"])
        self.recurring("20")
        rejected = self.call("confirm", confirmation_id=review["confirmation_id"])
        self.assertEqual(rejected["reason"], "weekly_goods_changed")
        rejected = self.call("submit", idempotency_key="weekly-retry")
        self.assertEqual(rejected["reason"], "weekly_goods_changed")
        self.assertEqual(self.browser.checkout_clicks, 0)
        self.assertTrue(self.store.read()["pending_checkout"]["weekly"])

    @mock.patch.object(Application, '_household_today', lambda self, state=None: date(2026, 9, 7))
    def test_weekly_submit_of_existing_review_keeps_scope_on_same_key_retry(self):
        self.shop(self.batch())
        self.app.confirmation_policy = "standing"
        original = self.call("prepare")
        self.recurring("20")
        for arguments in ({"weekly": True}, {}):
            stopped = self.call("submit", idempotency_key="buy-the-week", **arguments)
            self.assertEqual(stopped["reason"], "weekly_goods_changed")
            self.assertEqual(stopped["confirmation_id"], original["confirmation_id"])
        self.assertEqual(self.browser.checkout_clicks, 0)

    def test_weekly_equipment_change_at_final_click_is_a_predispatch_stop(self):
        import order_operations
        self.shop(self.batch())
        review = self.call("prepare", weekly=True)
        assess = order_operations.assess_menu

        def equipment_changed(state):
            if (state.get("pending_checkout") or {}).get("status") == "clicking":
                return {"issues": [{"code": "equipment_unavailable"}]}
            return assess(state)

        with mock.patch.object(order_operations, "assess_menu", side_effect=equipment_changed):
            with self.assertRaisesRegex(HouseholdError, "equipment requirement"):
                self.call("confirm", confirmation_id=review["confirmation_id"])
        self.assertEqual(self.browser.checkout_clicks, 0)
        self.assertIsNone(self.store.read()["pending_checkout"])

    def test_saved_menu_equipment_is_checked_at_confirmation(self):
        self.profile(meals={'equipment': ['pot','pan','oven','blender']})
        self.shop(self.batch())
        # Old/imported frozen menus must be checked too, including after preparation.
        with self.store.locked() as state:
            state['menu']['dishes'][0]['steps'] = ['Use a blender.']
        prepared = self.call('prepare')
        self.profile(meals={'equipment': ['pot','pan','oven']})
        self.assertIn('equipment_unavailable', [i['code'] for i in self.app.handle({'operation':'menu','action':'assess'})['assessment']['issues']])
        result = self.call('confirm', confirmation_id=prepared['confirmation_id'])
        self.assertEqual(result['reason'], 'equipment_unavailable')
        self.assertEqual(self.browser.checkout_clicks, 0)

    def test_weekly_raw_cart_cannot_claim_menu_coverage(self):
        self.assertEqual(self.call('prepare', weekly=True)['reason'], 'weekly_menu_products_incomplete')
        self.assertEqual(self.browser.checkout_clicks, 0)

    def test_batch_menu_renders_recipe_sources_and_pdf_without_changing_snapshot(self):
        from recipe_delivery import render_menu, render_pdf
        import pypdfium2
        plan = self.batch()
        menu = self.app.handle({'operation': 'menu', 'action': 'save', 'planner_handoff': plan['save_handoff']})['menu']
        original = deepcopy(menu)
        rendered = render_menu(menu, self.app.recipes.assets, images=False)
        document = pypdfium2.PdfDocument(render_pdf(rendered))
        self.addCleanup(document.close)
        text = '\n'.join(page.get_textpage().get_text_range() for page in document)
        self.assertIn('Mandag 7. september 2026', text)
        self.assertIn('Ingredienser', text)
        self.assertIn('Fremgangsmåte', text)
        self.assertIn('600 g gulrot', text)
        self.assertIn('800 g gulrot', text)
        self.assertIn('Tilbered 6 porsjoner', text)
        self.assertIn('Tilbered 8 porsjoner', text)
        self.assertNotIn('200 g gulrot', text)
        self.assertNotIn("'basis':", text)
        self.assertIn('Ukeplan', text)
        self.assertIn('(rester)', text)
        for recipe in menu['dishes']:
            self.assertIn(recipe['name'], text)
        self.assertEqual(menu, original)
        self.assertEqual(self.store.read()['menu'], original)
        partial = deepcopy(menu)
        partial['dishes'][0]['ingredients'][0]['scalable'] = False
        fallback = render_menu(partial, self.app.recipes.assets, images=False)['text']
        self.assertIn('kan ikke skaleres automatisk', fallback)
        self.assertIn('200 g gulrot', fallback)

    def test_explicit_dates_and_one_plan_portions_preserve_profile(self):
        self.batch(4)
        plan = self.app.handle({'operation': 'menu', 'action': 'plan', 'planner_input': {
            'week': '2026-W37', 'dates': ['2026-09-'+str(i).zfill(2) for i in range(7,14)],
            'prepared_portion_range': [6,8], 'candidates': self.candidates}})['plan']
        self.assertEqual(plan['status'], 'planned', plan)
        menu = self.app.handle({'operation': 'menu', 'action': 'save', 'planner_handoff': plan['save_handoff']})['menu']
        self.assertEqual(len(menu['batches']), 2)
        self.assertEqual(self.store.read()['profile']['meals']['prepared_portion_range'], [4,4])

    @mock.patch.object(Application, '_household_today', return_value=date(2026,9,7))
    def test_partial_batch_replan_keeps_complete_component(self, _today):
        original, _ = self.shop(self.batch())
        self.call('prepare')
        self.profile(meals={'portions':3})  # Existing batch consumption remains two.
        prepared = self.app.handle({'operation': 'menu', 'action': 'replan_prepare',
            'menu_ref': mp.menu_ref(original), 'remaining_dates': ['2026-09-10','2026-09-11','2026-09-12','2026-09-13'],
            'planner_input': {'candidates': self.candidates}})['replan']
        self.assertEqual(prepared['status'], 'prepared', prepared)
        successor = self.app.handle({'operation': 'menu', 'action': 'replan_apply', 'replan': prepared})['menu']
        self.assertIsNone(self.store.read()['pending_checkout'])
        self.assertEqual(self.browser.checkout_clicks, 0)
        self.assertEqual(len(successor['batches']), 2)
        self.assertEqual(len(successor['slots']), 7)
        self.assertTrue(all(fixture.bp.fraction(b['consumed_at_source']) == 2 for b in successor['batches']))
        self.assertTrue(all(r['portions'] == 2 for r in successor['dishes']))
        ids = {slot['slot_id'] for slot in successor['slots']}
        for batch in successor['batches']:
            self.assertIn(batch['source_slot_id'], ids)
            self.assertTrue({s['slot_id'] for s in batch['leftovers']} <= ids)
        self.assertEqual(sum(i.get('kind')=='leftover' for i in successor['slots']), 5)

    def test_reversed_week_dates_canonicalize(self):
        self.batch()
        request = {'week':'2026-W37', 'candidates':self.candidates,
                   'dates':['2026-09-'+str(i).zfill(2) for i in range(7,14)]}
        first = self.app.handle({'operation':'menu','action':'plan','planner_input':request})['plan']
        request['dates'].reverse()
        second = self.app.handle({'operation':'menu','action':'plan','planner_input':request})['plan']
        self.assertEqual(first['save_ref'], second['save_ref'])

    def test_special_equipment_and_real_alternatives(self):
        profile = self.store.read()['profile']
        for step, expected in [('Pressure cook for 35 minutes.', 'pressure cooker'), ('Use your pressure-cooker.', 'pressure cooker'),
                               ('Blend in a blender.', 'blender'), ('Use a food processor.', 'food processor'),
                               ('Kjør deigen i kjøkkenmaskin.', 'stand mixer'), ('Cook in an airfryer.', 'air fryer'),
                               ('Cook in a slow cooker.', 'slow cooker'), ('Use a waffle iron.', 'waffle iron'), ('Kok i trykkokeren.', 'pressure cooker'), ('Kjør i blenderen.', 'blender'), ('Bruk kjøkkenmaskinen.', 'stand mixer'), ('Microwave on high for 5 minutes.', 'microwave'), ('Preheat the grill.', 'grill'), ('Cook in a pressure cooker and serve over rice or oven-roasted potatoes.', 'pressure cooker')]:
            with self.subTest(step=step):
                self.assertIn(expected, equipment_conflicts(profile, {'steps':[step]}))
        for step in ['You do not need a pressure cooker.', 'Use a pressure cooker or simmer in a covered pot for 50 minutes.', 'Mix by hand.', 'Uten trykkoker.', 'Fold in the barbecue sauce.']:
            self.assertEqual(equipment_conflicts(profile, {'steps':[step]}), [], step)
        profile['meals']['equipment'].append('blender')
        self.assertEqual(equipment_conflicts(profile, {'steps':['Use a food processor or blender.']}), [])

    def test_optional_and_local_product_search_semantics(self):
        self.assertTrue(_ingredient_v1('chili (optional)',0)['optional'])
        self.assertTrue(_ingredient_v1({'item':'chili', 'raw':'1 hot pepper (optional, for heat), chopped'},0)['optional'])
        self.assertEqual(ingredient_search('black beans','oda'), 'sorte bønner')
        self.assertTrue(nonfood_candidate({'name':'Whiskas våtfôr med torsk'}))


if __name__ == '__main__':
    unittest.main()
