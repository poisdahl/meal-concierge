"""Explicit food-name equivalents add conflicts without guessing word stems."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dietary_assessment import assess, covered


class LiteralFoodNameTests(unittest.TestCase):
    def finding(self, term, food, *, field='ingredients', recipe=False, name='Synthetic product', kind='allergy'):
        profile = {'diet': {'rules': [{'kind': kind, 'term': term}], 'uncertainty_permissions': []}}
        item = {'name': name, 'product_ref': 1, 'ingredients': [{'item': food}]} if recipe else {
            'name': food if field == 'product_name' else name, 'product_ref': 1,
            'dietary_evidence': {} if field == 'product_name' else {field: food}}
        return assess(profile, item, recipe=recipe)[0]

    def test_demonstrated_compounds_and_inflections_are_literal_positive_evidence_in_every_field(self):
        examples = [('melk', 'helmelk'), ('milk', 'kremfløte'), ('melk', 'lettmelk'),
                    ('nøtter', 'valnøtter'), ('valnøtt', 'valnøtter'),
                    ('egg', 'eggs'), ('egg', 'eggeplommer'), ('egg', 'eggehviter'),
                    ('reke', 'reker'), ('shrimp', 'reker')]
        for term, food in examples:
            for field in ('ingredients', 'allergens', 'may_contain', 'product_name'):
                with self.subTest(term=term, food=food, field=field):
                    finding = self.finding(term, food, field=field)
                    self.assertEqual(finding['condition'], 'conflict')
                    self.assertTrue(finding['blocked'])
            self.assertEqual(self.finding(term, food, recipe=True)['condition'], 'conflict')
            self.assertEqual(self.finding(term, food, recipe=True, kind='never_buy')['condition'], 'conflict')

    def test_negative_exception_corpus_stays_unknown_without_inventing_suitability(self):
        for term, food in [('egg', 'kyllinglegg'), ('egg', 'eggplant'), ('egg', 'eggfri eggeplommer'),
                           ('hvete', 'bokhvete'), ('nøtt', 'muskatnøtt'), ('nøtter', 'muskatnøtter'),
                           ('nøtter', 'nøttefri valnøtter'), ('valnøtt', 'hasselnøtter'),
                           ('melk', 'kokosmelk'), ('melk', 'soya melk'), ('melk', 'melkefri kremfløte'),
                           ('melk', 'melkefri melkesjokolade'), ('milk', 'milk-free helmelk'),
                           ('milk', 'without helmelk'), ('reke', 'uten reker')]:
            for field, recipe in (('ingredients', False), ('product_name', False), ('ingredients', True)):
                with self.subTest(term=term, food=food, recipe=recipe, field=field):
                    finding = self.finding(term, food, recipe=recipe, field=field)
                    self.assertEqual(finding['condition'], 'unknown')
                    self.assertFalse(finding['blocked'])

    def test_lactose_free_is_not_milk_free_and_declared_allergens_override_a_title_claim(self):
        self.assertEqual(self.finding('melk', 'laktosefri helmelk')['condition'], 'conflict')
        self.assertEqual(self.finding('melk', 'helmelk', field='allergens', name='Melkefri kake')['condition'], 'conflict')
        self.assertEqual(self.finding('egg', 'eggeplommer', field='may_contain', name='Eggfri kake')['condition'], 'conflict')
        self.assertEqual(self.finding('melk', 'melkefri kake med helmelk')['condition'], 'conflict')

    def test_new_known_conflicts_do_not_accept_an_old_unknown_permission(self):
        finding = self.finding('melk', 'helmelk')
        profile = {'diet': {'uncertainty_permissions': [{'kind': 'allergy', 'term': 'melk',
            'product_ref': 1, 'condition': 'unknown', 'accepted': True, 'notify': True}]}}
        self.assertFalse(covered(profile, finding))

    def test_literal_grains_apply_across_recipe_and_retail_evidence(self):
        for term, foods in (
                ('gluten', ('siktet Hvetemel', 'wheat flour', 'vetemjöl', 'rugmel', 'durumhvete',
                            'barley flour', 'speltmel', 'hvetegluten', 'rågmjöl', 'byggmel')),
                ('hvete', ('hvetemel', 'wheat flour', 'vetemjöl', 'durumhvete', 'speltmel')),
                ('rye', ('rugmel', 'rågmjöl')), ('barley', ('byggmel', 'kornmjöl'))):
            for food in foods:
                with self.subTest(term=term, food=food):
                    for field in ('ingredients', 'allergens', 'may_contain', 'product_name'):
                        self.assertTrue(self.finding(term, food, field=field)['blocked'])
                    self.assertTrue(self.finding(term, food, recipe=True)['blocked'])

    def test_grains_preserve_specificity_and_do_not_infer_compatibility(self):
        for term, foods in (
                ('gluten', ('bokhvetemel', 'buckwheat flour', 'havremel', 'mel', 'wheat starch', 'uten hvetemel',
                            'glutenfritt hvetemel', 'gluten-free wheat flour', 'vetemjöl utan gluten',
                            'without durum wheat flour', 'glutenfri havre', 'wheat-free',
                            'wheat-starch', 'free from wheat flour', 'hvetemel glutenfritt',
                            'wheat flour (gluten-free)', 'hvetemel fri for gluten')),
                ('hvete', ('bokhvete', 'buckwheat', 'gluten', 'rugmel', 'byggmel', 'hvetefri hvetemel')),
                ('rug', ('hvetemel', 'byggmel')), ('bygg', ('rugmel', 'hvetemel'))):
            for food in foods:
                with self.subTest(term=term, food=food):
                    for field in ('ingredients', 'product_name'):
                        self.assertEqual(self.finding(term, food, field=field)['condition'], 'unknown')
                    self.assertEqual(self.finding(term, food, recipe=True)['condition'], 'unknown')

    def test_local_qualifiers_must_match_the_restriction_and_not_be_negated(self):
        for term, food in (('wheat', 'wheat flour free from milk'), ('rye', 'rye flour free from milk'),
                           ('hvete', 'hvetemel fri for gluten'), ('wheat', 'wheat gluten-free'),
                           ('wheat', 'wheat gluten free from dairy'), ('vete', 'vetemjöl fri från gluten'),
                           ('wheat', 'not wheat-free wheat flour'), ('gluten', 'ikke glutenfritt hvetemel'),
                           ('gluten', 'not gluten-free wheat flour'), ('gluten', 'gluten-free wheat gluten'),
                           ('gluten', 'glutenfri havre med rugmel'), ('fisk', 'fiskefri saus med laks'),
                           ('gluten', 'not free from gluten'), ('fish', 'not free of fish'),
                           ('wheat', 'not free of wheat'), ('salmon', 'not free from salmon')):
            with self.subTest(term=term, food=food):
                self.assertTrue(self.finding(term, food, recipe=True)['blocked'])
                for field in ('ingredients', 'product_name', 'allergens', 'may_contain'):
                    self.assertTrue(self.finding(term, food, field=field)['blocked'])

    def test_uncertain_free_from_claims_cannot_override_warnings(self):
        for term, warning in (('gluten', 'may not be free from gluten'), ('fish', 'not guaranteed free from fish'),
                              ('wheat', 'cannot guarantee that this product is free of wheat'),
                              ('gluten', 'cannot guarantee gluten-free wheat flour'),
                              ('gluten', 'ikke garantert fri for gluten'), ('fish', 'inte fri från fisk'),
                              ('gluten', 'ikke garantert fri for spor av gluten'),
                              ('gluten', 'ikke fri for spor av hvete'), ('fish', 'inte fri från spår av fisk')):
            with self.subTest(term=term, warning=warning):
                profile = {'diet': {'rules': [{'kind': 'allergy', 'term': term}], 'uncertainty_permissions': [
                    {'kind': 'allergy', 'term': term, 'product_ref': 1, 'condition': 'unknown',
                     'accepted': True, 'notify': True}]}}
                for field in ('ingredients', 'product_name', 'allergens', 'may_contain'):
                    finding = self.finding(term, warning, field=field)
                    self.assertTrue(finding['blocked'])
                    self.assertFalse(covered(profile, finding))
                conflicting = {'may_contain': warning, 'allergen_free_from': [term]}
                self.assertTrue(assess(profile, {'dietary_evidence': conflicting})[0]['blocked'])
                self.assertTrue(self.finding(term, warning, recipe=True)['blocked'])

    def test_a_separate_warning_does_not_negate_an_affirmative_claim(self):
        for term, claim in (('milk', 'May contain nuts but milk-free'), ('milk', 'May contain egg and is milk-free'),
                            ('wheat', 'May contain gluten but free of wheat')):
            self.assertEqual(self.finding(term, claim)['condition'], 'unknown')
        for term in ('milk', 'egg', 'gluten'):
            self.assertEqual(self.finding(term, term + '-free from day one')['condition'], 'unknown')
        for term in ('gluten', 'fish', 'wheat'):
            claim = 'Not for resale. Free from ' + term
            self.assertEqual(self.finding(term, claim)['condition'], 'unknown')
            profile = {'diet': {'rules': [{'kind': 'allergy', 'term': term}]}}
            evidence = {'ingredients': claim, 'allergen_free_from': [term]}
            self.assertEqual(assess(profile, {'dietary_evidence': evidence})[0]['condition'], 'compatible_label')

    def test_seafood_groups_are_directional(self):
        for term, food in (('fisk', 'laksefilet'), ('fish', 'torskefilet'), ('fish', 'laxfilé'),
                           ('laks', 'laksefilet'), ('skalldyr', 'reker'), ('shellfish', 'räkor'),
                           ('skalldyr', 'krabbe'), ('skaldjur', 'shrimp')):
            with self.subTest(term=term, food=food):
                self.assertTrue(self.finding(term, food, recipe=True)['blocked'])
                for field in ('ingredients', 'product_name', 'allergens', 'may_contain'):
                    self.assertTrue(self.finding(term, food, field=field)['blocked'])
        for term, food in (('fisk', 'reker'), ('skalldyr', 'laksefilet'), ('laks', 'torsk'),
                           ('torsk', 'laks'), ('reker', 'krabbe'), ('fisk', 'uten laksefilet'),
                           ('skalldyr', 'uten reker'), ('fisk', 'fiskefri laksefilet'),
                           ('skalldyr', 'streker'), ('fisk', 'lakserolje')):
            self.assertEqual(self.finding(term, food, recipe=True)['condition'], 'unknown')

    def test_independent_grain_evidence_and_rule_strength_survive_qualification(self):
        self.assertTrue(self.finding('gluten', 'Glutenfri kake med hvetemel')['blocked'])
        self.assertTrue(self.finding('gluten', 'glutenfritt hvetemel, rugmel')['blocked'])
        self.assertTrue(self.finding('hvete', 'glutenfritt hvetemel')['blocked'])
        self.assertTrue(self.finding('gluten', 'hvete', field='may_contain', name='Glutenfri bakst')['blocked'])
        self.assertTrue(self.finding('gluten', 'hvetemel', kind='never_buy')['blocked'])
        self.assertEqual(self.finding('gluten', 'hvetemel', kind='preference')['condition'], 'preference_deviation')
        self.assertEqual(self.finding('gluten', 'hvetemel', kind='sensitivity')['condition'], 'sensitivity_conflict')
        profile = {'diet': {'uncertainty_permissions': [{'kind': 'allergy', 'term': 'gluten',
            'product_ref': 1, 'condition': 'unknown', 'accepted': True, 'notify': True}]}}
        self.assertFalse(covered(profile, self.finding('gluten', 'hvetemel')))


if __name__ == '__main__':
    unittest.main()
