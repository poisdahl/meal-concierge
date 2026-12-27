"""Item-specific dietary findings; provider observations are evidence, never diagnoses."""
from copy import deepcopy
import hashlib
import json
import re
import unicodedata

from core import HouseholdError

KINDS = {'allergy', 'sensitivity', 'preference', 'never_buy', 'allergy_or_sensitivity'}

# Literal food names only, not a stemmer, substring rule or clinical taxonomy.
# A specific term stays specific: a walnut rule does not become a general nut rule.
_MILK_NAMES = ('milk', 'melk', 'mjölk', 'helmelk', 'lettmelk', 'skummetmelk',
               'kremfløte', 'matfløte', 'melkepulver', 'melkeprotein', 'melkefett', 'melkesjokolade')
_PEANUT_NAMES = ('peanut', 'peanuts', 'peanøtt', 'peanøtter', 'jordnöt', 'jordnötter')
_GENERAL_NUT_NAMES = ('nøtt', 'nøtter', 'nut', 'nuts', 'tree nut', 'tree nuts', 'nötter')
_NUT_GROUPS = (
    ('valnøtt', 'valnøtter', 'walnut', 'walnuts', 'valnöt', 'valnötter'),
    ('cashew', 'cashews', 'cashew nut', 'cashew nuts', 'cashewnøtt', 'cashewnøtter', 'cashewnöt', 'cashewnötter'),
    ('almond', 'almonds', 'mandel', 'mandler', 'mandlar'),
    ('hazelnut', 'hazelnuts', 'hasselnøtt', 'hasselnøtter', 'hasselnöt', 'hasselnötter'),
    ('pistachio', 'pistachios', 'pistachio nut', 'pistachio nuts', 'pistasj', 'pistasjnøtt', 'pistasjnøtter',
     'pistasch', 'pistaschnöt', 'pistaschnötter'),
    ('pecan', 'pecans', 'pecan nut', 'pecan nuts', 'pekannøtt', 'pekannøtter', 'pekannöt', 'pekannötter'),
    ('brazil nut', 'brazil nuts', 'paranøtt', 'paranøtter', 'paranöt', 'paranötter'),
    ('macadamia', 'macadamias', 'macadamia nut', 'macadamia nuts', 'macadamianøtt', 'macadamianøtter',
     'macadamianöt', 'macadamianötter'),
)


def _nut_patterns():
    # Match whole phrases together so "without cashew nuts" cannot match a
    # second time on "nuts". Bare Swedish "nöt" can also denote beef.
    result = {}
    for group in (*_NUT_GROUPS, _GENERAL_NUT_NAMES):
        terms = group if group != _GENERAL_NUT_NAMES else group + sum(_NUT_GROUPS, ())
        choices = '|'.join(re.escape(term) for term in sorted(terms, key=len, reverse=True))
        pattern = re.compile(r'(?<!\w)(?:' + choices + r')(?!\w)')
        result.update(dict.fromkeys(group, pattern))
    return result


_NUT_PATTERNS = _nut_patterns()

# Apply a broad gluten rule in one direction only. Wheat, rye and barley
# restrictions have separate meanings. Use one longest-first expression per
# rule so "without wheat flour" cannot match again inside the same phrase.
_WHEAT = ('hvete', 'hvetemel', 'hvetemjøl', 'hvetegluten', 'durumhvete', 'durumhvetemel',
          'wheat', 'wheat flour', 'wheat gluten', 'durum wheat', 'durum wheat flour',
          'vete', 'vetemjöl', 'vetegluten', 'durumvete', 'durumvetemjöl')
_SPELT = ('spelt', 'speltmel', 'spelt flour', 'dinkel', 'dinkelmjöl')
_RYE = ('rug', 'rugmel', 'rye', 'rye flour', 'råg', 'rågmjöl')
_BARLEY = ('bygg', 'byggmel', 'barley', 'barley flour', 'kornmjöl')


_SALMON = ('laks', 'laksefilet', 'laksefileter', 'røkelaks', 'salmon', 'lax', 'laxfilé')
_COD = ('torsk', 'torskefilet', 'torskefileter', 'cod', 'torskfilé')
_SHRIMP_NAMES = ('reke', 'reker', 'shrimp', 'shrimps', 'prawn', 'prawns', 'räka', 'räkor')


def _food_patterns():
    result = {}
    for keys, names in (
        (('gluten',), ('gluten',) + _WHEAT + _SPELT + _RYE + _BARLEY),
        (('hvete', 'wheat', 'vete'), _WHEAT + _SPELT),
        (('spelt', 'dinkel'), _SPELT),
        (('rug', 'rye', 'råg'), _RYE),
        (('bygg', 'barley'), _BARLEY),
        (('fisk', 'fish'), ('fisk', 'fish') + _SALMON + _COD),
        (('laks', 'salmon', 'lax'), _SALMON),
        (('torsk', 'cod'), _COD),
        (('skalldyr', 'skaldjur', 'shellfish'), ('skalldyr', 'skaldjur', 'shellfish', 'krabbe', 'krabba',
                                                'crab', 'hummer', 'lobster', 'scampi', 'krill') + _SHRIMP_NAMES),
    ):
        choices = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
        result.update(dict.fromkeys(keys, re.compile(r'(?<!\w)(?:' + choices + r')(?!\w)')))
    return result


_FOOD_PATTERNS = _food_patterns()
_EGG_NAMES = ('egg', 'eggs', 'ägg', 'eggeplomme', 'eggeplommer', 'eggehvite', 'eggehviter', 'eggepulver')
LITERAL_EQUIVALENTS = {
    **{term: _MILK_NAMES for term in ('milk', 'melk', 'mjölk')},
    **{term: _PEANUT_NAMES for term in _PEANUT_NAMES},
    **{term: _EGG_NAMES for term in ('egg', 'eggs', 'ägg')},
    **{term: _SHRIMP_NAMES for term in _SHRIMP_NAMES},
}
_FREE_PREFIXES = {
    **{term: r'(?<!\w)(?:fiskefri(?:tt|e)?|fiskfri(?:tt|a)?|fish[- ]free)(?!\w)' for term in ('fish', 'fisk')},
    **{term: r'(?<!\w)(?:skalldyrfri(?:tt|e)?|skaldjursfri(?:tt|a)?|shellfish[- ]free)(?!\w)'
       for term in ('skalldyr', 'skaldjur', 'shellfish')},
    'gluten': r'(?<!\w)(?:glutenfri(?:tt|t|e|a)?|gluten[- ]free)(?!\w)',
    **{term: r'(?<!\w)(?:hvetefri(?:tt|e)?|vetefri(?:tt|a)?|wheat[- ]free)(?!\w)'
       for term in ('hvete', 'wheat', 'vete')},
    **{term: r'(?<!\w)(?:melkefri|mjölkfri|milk[- ]free)(?!\w)' for term in ('milk', 'melk', 'mjölk')},
    **{term: r'(?<!\w)(?:eggfri|äggfri|egg[- ]free)(?!\w)' for term in ('egg', 'eggs', 'ägg')},
    **{term: r'(?<!\w)(?:nøttefri|nötfri|nut[- ]free)(?!\w)' for term in _NUT_PATTERNS},
}


def text(value):
    return ' '.join(unicodedata.normalize('NFC', str(value)).casefold().split())


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def validate_rules(value):
    if not isinstance(value, list) or len(value) > 50:
        raise HouseholdError('diet.rules must be a bounded list')
    seen = set()
    for rule in value:
        if (not isinstance(rule, dict) or set(rule) != {'kind', 'term'}
                or not isinstance(rule['kind'], str) or rule['kind'] not in KINDS
                or not isinstance(rule['term'], str) or not 1 <= len(rule['term'].strip()) <= 200):
            raise HouseholdError('each dietary rule needs an explicit kind and ingredient/allergen term')
        key = (rule['kind'], text(rule['term']))
        if key in seen:
            raise HouseholdError('dietary rules must be distinct')
        seen.add(key)


def validate_permissions(value):
    if not isinstance(value, list) or len(value) > 100:
        raise HouseholdError('uncertainty permissions must be a bounded list')
    for permission in value:
        if not isinstance(permission, dict) or set(permission) != {'kind', 'term', 'product_ref', 'condition', 'accepted', 'notify'}:
            raise HouseholdError('uncertainty permission needs exact kind, term, product_ref, condition, accepted and notify')
        validate_rules([{k: permission[k] for k in ('kind', 'term')}])
        if permission['condition'] not in {'unknown', 'preference_deviation', 'sensitivity_conflict'} or permission['accepted'] is not True or permission['notify'] is not True or not isinstance(permission['product_ref'], (str, int)) or isinstance(permission['product_ref'], bool) or not 1 <= len(str(permission['product_ref'])) <= 500:
            raise HouseholdError('standing uncertainty permission must explicitly accept a specific product finding with notification')
        if permission['kind'] in {'allergy', 'never_buy', 'allergy_or_sensitivity'} and permission['condition'] != 'unknown':
            raise HouseholdError('known exclusions cannot be overridden')


def rules(profile):
    diet = profile.get('diet', profile)
    result = deepcopy(diet.get('rules', []))
    # Preserve old ambiguous statements and exclusions; never infer a diagnosis.
    result += [{'kind': 'allergy_or_sensitivity', 'term': term} for term in diet.get('allergies_or_sensitivities', [])]
    # Legacy "avoid" describes food preferences. Absolute exclusions belong in
    # explicit never_buy/allergy rules, not in a preference's translated label.
    result += [{'kind': 'preference', 'term': term} for term in diet.get('avoid', [])]
    return result


def observation(raw):
    """Retain only literal, bounded fields returned by the retailer for this item."""
    result = {}
    for field in ('ingredients', 'allergens', 'may_contain', 'allergen_free_from'):
        value = raw.get(field)
        if isinstance(value, str) and value.strip() and len(value) <= 8000:
            result[field] = value
        elif isinstance(value, list) and len(value) <= 100 and all(isinstance(v, str) and len(v) <= 500 for v in value):
            result[field] = deepcopy(value)
    return result


def retail_evidence(product, detail, *, cart_name=None):
    """Keep independent observations separate, including conflicting labels."""
    search = product.get('dietary_evidence', {})
    result = {**search, **detail}
    differing = {key: value for key, value in search.items()
                 if key in detail and detail[key] != value}
    if differing:
        result['search_observation'] = {**differing, **search.get('search_observation', {})}
    if cart_name and cart_name != product.get('name'):
        result['cart_name'] = cart_name
    return result


def _qualified_warning(before):
    # Keep "may not be free from" and "cannot guarantee ... free of"
    # distinct from affirmative claims. A separate sentence is independent.
    clause = re.split(r'[,;.!?]|\b(?:but|men|and is|og er|och är)\b', before)[-1]
    return re.search(r"\b(?:not|no guarantee|never|cannot|can['’]t|may|might|possibly|ikke|inte|ej|non)\b", clause)


def _affirmative_prefix(pattern, before):
    claim = re.search(pattern + r'\s*$', before)
    return bool(claim and not _qualified_warning(before[:claim.start()]))


def _qualified_food(key, food, before, after, free_prefix):
    """Keep a local free-from claim scoped to the named food and rule."""
    if key == 'gluten' and food in {'wheat', 'rye', 'barley'} and re.match(r'[- ]+(?:starch|syrup|grass)\b', after):
        return True
    if _affirmative_prefix(r'(?<!\w)free (?:from|of)', before):
        return True
    if not free_prefix or key == 'gluten' and food in {'gluten', 'wheat gluten', 'hvetegluten', 'vetegluten'}:
        return False
    if _affirmative_prefix(free_prefix, before):
        return True
    if key == 'gluten' and re.match(r'\s+(?:without|uten|utan|fri for|fri från|free from)\s+gluten\b', after):
        return True
    return bool(re.match(r'\s*(?:\(\s*)?' + free_prefix + r'(?=\s*(?:[,;.!)]|$))', after))


def matches(term, value, *, milk_ambiguity=False, free_prefix=None):
    values = value if isinstance(value, list) else [value]
    key = text(term)
    pattern = _NUT_PATTERNS.get(key) or _FOOD_PATTERNS.get(key) or re.compile(r'(?<!\w)' + re.escape(key) + r'(?!\w)')
    for part in values:
        normalized = text(part)
        for match in pattern.finditer(normalized):
            before = normalized[max(0, match.start() - 120):match.start()]
            after = normalized[match.end():match.end() + 64]
            if key in _FOOD_PATTERNS:
                if _qualified_food(key, match.group(), before, after, free_prefix):
                    continue
            elif free_prefix and re.search(free_prefix + r'\s*$', before):
                continue  # A qualified alternative is not positive evidence of the named food.
            # An explicitly plant-qualified dairy alternative is not positive
            # evidence of cream itself. Other matches/label fields still count;
            # this does not establish allergen absence or nutritional suitability.
            if text(term) in {'cream', 'sour cream', 'fløte', 'rømme', 'grädde', 'gräddfil'}:
                prefix = normalized[max(0, match.start() - 80):match.start()]
                plant = re.search(
                    r'\b(?:plant[- ]based|vegan|plantebasert|vegansk|växtbaserad)'
                    r'(?:\s+(?:alternative\s+to|alternativ\s+til|alternativ\s+till))?'
                    r'\s+(?:sour\s+)?$', prefix)
                if plant:
                    clause = re.split(r'[,;.!?]', prefix[:plant.start()])[-1]
                    if not re.search(r'\b(?:not|ikke|inte|ej)\b|\bnon[- ]*$', clause):
                        continue
            # The plant word must be a word of its own: "lakris melk" ends in "ris".
            if milk_ambiguity and re.search(
                r'(?<!\w)(?:oat|almond|soy|soya|coconut|rice)(?:[- ]*based)?[- ]*$'
                r'|(?<!\w)(?:havre|mandel|soja|kokos|ris)(?:[- ]*basert|[- ]*baserad)?[- ]*$',
                before,
            ):
                continue
            # The negation must be a word of its own: "gluten egg" ends in
            # "uten" and "cappuccino melk" in "no", and neither denies anything.
            denial = re.search(
                r'(?<!\w)(does not contain|contains no|without|no|uten|utan|fri for|fri från|inneholder ikke|innehåller inte)'
                r'(?:\s+(?:added|tilsatt|tillsatt|traces? of|spor av|spår av))?\s*$',
                before,
            )
            if denial:
                if denial[1] in {'fri for', 'fri från'} and _qualified_warning(before[:denial.start()]):
                    return True
                continue
            if (re.match(r'(?:-(?:free|fri|fritt)\b| ?(?:free|fri|fritt)\b(?!\s+(?:from|of|for|från)\b))', after)
                    and not _qualified_warning(before)
                    and not (key in {'wheat', 'hvete', 'vete'} and match.group() == 'wheat gluten')):
                continue
            return True
    return False


def _title_evidence(term, value):
    # A named food can be an explicitly qualified imitation (egg noodles
    # without egg). Only remove the immediately qualified food phrase. Other
    # clauses and independently listed ingredients remain positive evidence.
    aliases = {
        'milk': (r'(?:milk chocolate|melkesjokolade|mjölkchoklad)', r'(?:milk|melk|mjölk)'),
        'egg': (r'(?:egg noodles|ägg nudlar|eggnudler|äggnudlar)', r'(?:egg|ägg)'),
        'peanut': (r'(?:peanut butter|peanøttsmør|jordnötssmör)', r'(?:peanuts?|peanøtt(?:er)?|jordnöt(?:ter)?)'),
    }
    family = {'melk': 'milk', 'mjölk': 'milk', 'ägg': 'egg', 'peanuts': 'peanut',
              'peanøtt': 'peanut', 'peanøtter': 'peanut', 'jordnöt': 'peanut', 'jordnötter': 'peanut'}.get(text(term), text(term))
    value = text(value)
    if family in aliases:
        food, allergen = aliases[family]
        value = re.sub(r'\b' + food + r'\s+(?:without|uten|utan)\s+' + allergen + r'\b', ' ', value)
    return value


def title_positive_match(term, value):
    """Recognize a bounded set of literal allergen-bearing title compounds."""
    milk_pattern = (
        r'\b(?:melke(?:sjokolade|pulver|protein|fett|drikk|glass)'
        r'|mjölk(?:choklad|pulver|protein|fett|dryck|glass)'
        r'|milk\s*(?:chocolate|powder|protein|drink|ice\s*cream))\b'
    )
    peanut_pattern = (
        r'\b(?:(?:peanøtt|peanut)(?:smør|butter|olje|oil|mel|flour|saus|sauce|kake|cake|er|s)?'
        r'|jordnöt(?:ssmör|solja|ssås|skaka|smör|olja|sås|kaka|ter)?)\b'
    )
    egg_pattern = r'\b(?:egg(?:nudler|pasta|pulver|protein|erøre|salat)?|ägg(?:nudlar|pasta|pulver|protein|röra|sallad)?)\b'
    patterns = {
        **{key: milk_pattern for key in ('milk', 'melk', 'mjölk')},
        **{key: peanut_pattern for key in _PEANUT_NAMES},
        **{key: egg_pattern for key in ('egg', 'ägg')},
    }
    normalized_term = text(term)
    pattern = patterns.get(normalized_term)
    normalized_value = _title_evidence(term, value)
    if pattern is None:
        return False
    for match in re.finditer(pattern, normalized_value):
        before = normalized_value[max(0, match.start() - 35):match.start()]
        if (prefix := _FREE_PREFIXES.get(normalized_term)) and re.search(prefix + r'\s*$', before):
            continue
        if normalized_term in {'milk', 'melk', 'mjölk'} and re.search(
            r'(?<!\w)(?:oat|almond|soy|soya|coconut|rice)(?:[- ]*based)?[- ]*$'
            r'|(?<!\w)(?:havre|mandel|soja|kokos|ris)(?:[- ]*basert|[- ]*baserad)?[- ]*$', before
        ):
            continue
        if re.search(r'(?<!\w)(?:does not contain|contains no|without|no|uten|utan|fri for|fri från|inneholder ikke|innehåller inte)(?:\s+(?:added|tilsatt|tillsatt|traces? of|spor av|spår av))?\s*$', before) or re.match(r'[- ]?(?:free|fri|fritt)\b', normalized_value[match.end():]):
            continue
        return True
    return False


def assess(profile, item, *, recipe=False):
    evidence = {'ingredients': [v.get('item', '') for v in item.get('ingredients', [])]} if recipe else item.get('dietary_evidence', {})
    findings = []
    for rule in rules(profile):
        term, kind = rule['term'], rule['kind']
        aliases = {'milk': ['milk', 'melk', 'mjölk', 'fløte', 'casein', 'whey'], 'melk': ['melk', 'milk', 'mjölk', 'fløte', 'casein', 'whey'],
                   'smoked food': ['smoked', 'røkt', 'røkte', 'rökt'],
                   'red meat': ['beef', 'pork', 'lamb', 'storfe', 'svin', 'lam', 'oksekjøtt'],
                   'white rice': ['white rice', 'hvit ris', 'vit ris'],
                   'dry whole legumes': ['dried beans', 'dry beans', 'dried chickpeas', 'dry chickpeas', 'dried lentils', 'dry lentils', 'dried peas', 'dry peas', 'tørre bønner', 'tørkede bønner', 'tørkede kikerter', 'tørre kikerter', 'tørkede linser', 'tørre linser', 'tørkede erter', 'tørre erter']}
        terms = list(dict.fromkeys([*aliases.get(text(term), [term]), *LITERAL_EQUIVALENTS.get(text(term), ())]))
        # This packaging category appears in retail names without the rule's
        # optional category noun. Keep matching and negation checks literal.
        packaging_rule = re.fullmatch(r'boil[- ]in[- ]bag(?: produkter| products)?', text(term))
        if packaging_rule:
            terms = [term, 'boil-in-bag', 'boil in bag', 'boil in-bag', 'boil-in bag']
        # Culinary form exclusions can be stated in the retail name even when
        # the ingredient label just says 'lentils'. Names are not allergen proof.
        # A title cannot prove allergen absence, but a literal positive match is
        # retailer evidence and must never be ignored by product authorization.
        rule_evidence = {**evidence, 'product_name': item.get('name', '')}
        titles = [rule_evidence[key] for key in ('product_name', 'cart_name') if rule_evidence.get(key)]
        observations = (evidence, evidence.get('search_observation', {}))
        milk = text(term) in {'milk', 'melk', 'mjölk'} and kind in {'allergy', 'allergy_or_sensitivity', 'sensitivity'}
        prefix = _FREE_PREFIXES.get(text(term))
        present = any(matches(t, _title_evidence(term, title), milk_ambiguity=milk, free_prefix=prefix)
                      for title in titles for t in terms) or any(
            matches(t, source[field], milk_ambiguity=field == 'ingredients' and milk,
                    free_prefix=prefix if field == 'ingredients' else None)
            for source in observations for field in ('ingredients', 'allergens', 'may_contain')
            if field in source for t in terms
        )
        if (packaging_rule and kind in {'never_buy', 'preference'} and not recipe
                and item.get('provider') == 'oda' and isinstance(item.get('display'), dict)):
            subtitle = item['display'].get('package', '')
            if any(matches(t, subtitle) for t in terms):
                rule_evidence['package_description'] = subtitle
                present = True
        if not present and kind in {'allergy', 'allergy_or_sensitivity', 'sensitivity', 'never_buy'}:
            present = any(title_positive_match(term, title) for title in titles)
        # An unlisted term is not an allergen-free claim (synonyms/compound ingredients).
        free = not recipe and any(text(v) == text(term) for v in evidence.get('allergen_free_from', []) if isinstance(v, str)) if isinstance(evidence.get('allergen_free_from', []), list) else False
        condition = ('preference_deviation' if kind == 'preference' else 'sensitivity_conflict' if kind == 'sensitivity' else 'conflict') if present else 'compatible_label' if free else 'unknown'
        finding = {**rule, 'condition': condition, 'product_ref': item.get('product_ref'), 'item': item.get('name'),
                   'source': 'recipe_ingredients' if recipe else 'retailer_fields' if item.get('name') or any(k in evidence for k in ('ingredients', 'allergens', 'may_contain', 'allergen_free_from')) else 'unavailable',
                   'evidence': deepcopy(rule_evidence), 'blocked': condition == 'conflict',
                   'unknown': 'Exact retail ingredient/allergen suitability remains unresolved.' if condition == 'unknown' else None}
        finding['finding_id'] = digest(finding)
        findings.append(finding)
    return findings


def covered(profile, finding):
    if finding['blocked']:
        return False
    if finding['condition'] == 'compatible_label':
        return True
    return any(p.get('accepted') is True and p.get('notify') is True and all(str(p.get(k)) == str(finding.get(k)) for k in ('kind', 'term', 'product_ref', 'condition')) for p in profile['diet'].get('uncertainty_permissions', []))


def parse_retail_product_page(raw, url, *, provider):
    """Read the observed visible product-information rows; scripts remain inert."""
    from recipe_import_readers import _WebpageText
    parser = _WebpageText()
    parser.feed(raw.decode('utf-8') if isinstance(raw, bytes) else raw)
    lines = [line.strip() for line in ''.join(parser.parts).splitlines() if line.strip()]
    trace_label = 'Kan innehålla spår av' if provider == 'mathem' else 'Kan inneholde spor av'
    headings = {'Ingredienser', 'Allergener', trace_label}
    headings.update({'Tillverkningsland', 'Hanterad i', 'Leverantör', 'Förvaring', 'Kontaktuppgifter', 'Näringsinnehåll'}
                    if provider == 'mathem' else {'Produksjonsland', 'Leverandør', 'Oppbevaring', 'Næringsinnhold'})
    result = {'source_url': url}
    for label, field in (('Ingredienser', 'ingredients'), ('Allergener', 'allergens'), (trace_label, 'may_contain')):
        positions = [i for i, line in enumerate(lines) if line == label]
        if len(positions) != 1:
            continue
        start = positions[0] + 1
        end = next((i for i in range(start, len(lines)) if lines[i] in headings), None)
        if end is None:
            continue
        value = ' '.join(lines[start:end])
        if 0 < len(value) <= 8000:
            result[field] = value
    return result


def parse_oda_product_page(raw, url):
    return parse_retail_product_page(raw, url, provider='oda')


def read_oda_product_evidence(reference, deadline=None):
    return read_retail_product_evidence(reference, deadline, provider='oda')


def read_retail_product_evidence(reference, deadline=None, *, provider, previous=None, validator=None):
    """Unauthenticated public detail, bound to one provider product ID and origin."""
    import http.client
    import threading
    import time
    from urllib.parse import urlsplit, urljoin
    from recipe_import_sources import _PinnedConnection, _get_bytes, TIMEOUT, RecipeImportSourceError
    host, region = {'oda': ('oda.com', 'no'), 'mathem': ('www.mathem.se', 'se')}[provider]
    if not re.fullmatch(r'[1-9][0-9]{0,19}', str(reference)):
        raise HouseholdError(f'{provider} dietary detail needs an exact product ID')
    url = f'https://{host}/{region}/products/{reference}/'
    if previous is not None:
        # The retained location was bound to this exact numeric identity on
        # the previous fetch. Revalidate its bytes even on a warm checkout.
        url = previous["source_url"]
        if deadline is not None and time.monotonic() + TIMEOUT > deadline:
            return {"source_url": url, "unavailable": "detail_time_budget_exhausted"}
        try:
            raw, content_type = _get_bytes(url, maximum=2 * 1024 * 1024, public_product_validator=validator)
            if validator.get("unchanged"):
                return deepcopy(previous)
            if content_type == "text/html":
                return parse_retail_product_page(raw, url, provider=provider)
        except (OSError, http.client.HTTPException, RecipeImportSourceError, ValueError, HouseholdError):
            pass
        return {"source_url": url, "unavailable": "exact_public_product_detail_unavailable"}
    if deadline is not None and time.monotonic() + 2 * TIMEOUT > deadline:
        return {'source_url': url, 'unavailable': 'detail_time_budget_exhausted'}
    connection = _PinnedConnection(host, 443, tls=True, public_only=True)
    timer = threading.Timer(TIMEOUT, connection.abort)
    timer.daemon = True
    timer.start()
    try:
        # The observed numeric route redirects to its canonical slug. Resolve only
        # this exact identity, with no cookies, authorization, arbitrary origins or proxies.
        connection.request('HEAD', urlsplit(url).path)
        response = connection.getresponse()
        if response.status in {301, 302, 307, 308}:
            location = urljoin(url, response.getheader('Location', ''))
            parsed = urlsplit(location)
            if parsed.scheme != 'https' or parsed.netloc != host or parsed.query or parsed.fragment or not re.fullmatch('/' + region + r'/products/' + str(reference) + r'-[A-Za-z0-9._~-]+/', parsed.path):
                raise HouseholdError('Product detail redirect changed identity')
            url = location
        elif response.status != 200:
            raise HouseholdError('Oda product detail is unavailable')
        response.close()
        connection.close()
        timer.cancel()
        raw, content_type = _get_bytes(url, maximum=2 * 1024 * 1024, public_product_validator=validator)
        if content_type != 'text/html':
            raise HouseholdError('Product detail is not HTML')
        return parse_retail_product_page(raw, url, provider=provider)
    except (OSError, http.client.HTTPException, RecipeImportSourceError, ValueError, HouseholdError):
        return {'source_url': url, 'unavailable': 'exact_public_product_detail_unavailable'}
    finally:
        timer.cancel()
        connection.close()


def native_checkout_check(profile, products, *, provider):
    """Assess complete native basket names without treating titles as ingredient labels."""
    if not rules(profile):
        return None
    affected = set()
    for row in products:
        reference = str(row['product_id'])
        item = {'product_ref': reference, 'provider': provider, 'name': row['name'],
                'dietary_evidence': {'cart_name': row.get('description') or ''}}
        for finding in assess(profile, item):
            if finding['blocked']:
                raise HouseholdError(f"Product {reference} conflicts with a saved dietary exclusion. "
                                     "Remove or replace the item before checkout.")
            if finding['condition'] == 'unknown' and finding['kind'] in {'preference', 'never_buy'}:
                continue
            if finding['condition'] != 'compatible_label':
                affected.add(reference)
    # Keep rules and raw findings out of browser frames and host receipts. The
    # enclosing approval also binds the merchant, account, goods and prices.
    check = {'scope': 'product_names_only', 'review_product_ids': sorted(affected),
             'assessment_digest': digest({'provider': provider, 'diet': profile['diet'], 'products': products}),
             'guidance': 'Product names do not establish ingredient or allergen suitability. Check the labels.'}
    if affected:
        check['guidance'] += (' Review the affected items and unresolved findings with the owner. '
                              'Only then include assessment_digest as dietary_review_digest in the approval.')
    return check


def require_native_dietary_review(check, request):
    if check and check['review_product_ids']:
        if request.get('dietary_review_digest') != check['assessment_digest']:
            raise HouseholdError('Review the affected items with the owner and use the exact dietary_review_digest.')
    elif 'dietary_review_digest' in request:
        raise HouseholdError('Unexpected dietary_review_digest for this checkout.')
