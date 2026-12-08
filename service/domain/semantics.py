"""Match collection dialects against explicit municipal discard rules."""
import re
import unicodedata

CONFIRMED = 'container_accepted'
CONDITION = ('wet', 'coated', 'laminated', 'food-soiled', 'rinsed', 'dismantled', 'bagged', 'broken', 'battery-attached')
REGIONS = ('east-quay', 'west-yard', 'old-town', 'all')
CONTAINERS = ('paper-sack', 'hard-plastics', 'residual', 'glass-bell', 'staffed-dropoff')


def lexeme(value):
    from .journal import text
    value = unicodedata.normalize('NFKC', text(value, 'material phrase', 90)).casefold()
    pieces = re.findall(r'[^\W_]+', value)
    if not 1 <= len(pieces) <= 12:
        raise ValueError('material phrase requires 1–12 tokens')
    return tuple(pieces)


def attributes(conditions, label):
    if not isinstance(conditions, list) or len(conditions) > len(CONDITION):
        raise ValueError(f'{label} must be a list of physical conditions')
    if any(code not in CONDITION for code in conditions):
        raise ValueError(f'{label} has an unrecognized physical condition')
    values = sorted(set(conditions))
    if 'rinsed' in values and 'food-soiled' in values:
        raise ValueError('rinsed and food-soiled conditions are mutually exclusive')
    return values


def clean(row):
    from .journal import text
    region = row.get('region')
    if region not in REGIONS:
        raise ValueError('unrecognized collection district')
    container = row.get('container')
    if container not in CONTAINERS:
        raise ValueError('unrecognized collection container')
    decision = row.get('decision')
    if decision not in ('accept', 'reject'):
        raise ValueError('decision must be accept or reject')
    required = attributes(row.get('requires', []), 'requires')
    excluded = attributes(row.get('forbids', []), 'forbids')
    if set(required) & set(excluded):
        raise ValueError('condition cannot be required and forbidden')
    phrase = lexeme(row.get('phrase'))
    return {'phrase': list(phrase), 'region': region, 'container': container, 'decision': decision,
            'requires': required, 'forbids': excluded, 'notice': text(row.get('notice'), 'notice')}


def keys(record):
    return {f'{record["region"]}/{record["phrase"][0]}'}


def query(data):
    region = data.get('region')
    if region not in REGIONS[:-1]:
        raise ValueError('choose a specific collection district')
    return {'phrase': lexeme(data.get('material')), 'region': region,
            'observed': set(attributes(data.get('conditions', []), 'conditions'))}


def terms(value):
    words = set(value['phrase'])
    return [f'{region}/{word}' for region in (value['region'], 'all') for word in sorted(words)]


def interval(needle, haystack):
    for offset in range(len(haystack) - len(needle) + 1):
        if tuple(haystack[offset:offset + len(needle)]) == tuple(needle):
            return offset, offset + len(needle)
    return None


def classify(hits, value):
    known, missing = [], []
    for hit, incident in hits:
        row = hit.content
        span = interval(row['phrase'], value['phrase'])
        if span is None or set(row['forbids']) & value['observed']:
            continue
        required = sorted(set(row['requires']) - value['observed'])
        entry = dict(hit.evidence(), matched_span=list(span), missing_conditions=required, warnings=incident)
        if required:
            missing.append(entry)
        else:
            known.append(entry)
    return known, missing


def priority(row, region):
    return len(row['phrase']), row['region'] == region, len(row['requires']) + len(row['forbids'])


def evaluate(hits, value):
    known, missing = classify(hits, value)
    selected = []
    rejected = []
    empty_reason = 'unknown_material_term'
    for container in sorted({item['container'] for item in known}):
        rules = [item for item in known if item['container'] == container]
        weight = max(priority(row, value['region']) for row in rules)
        top = [row for row in rules if priority(row, value['region']) == weight]
        negative = [row for row in top if row['decision'] == 'reject']
        if negative:
            rejected.extend(negative)
            empty_reason = 'container_prohibited'
        else:
            selected.extend(top)
    uncertainty = [row for row in missing if row['decision'] == 'reject' and any(
        current['container'] == row['container'] and priority(row, value['region']) >= priority(current, value['region'])
        for current in selected)]
    if uncertainty or (not selected and missing and not rejected):
        outcome = 'inspect_material_conditions'
    elif len({item['container'] for item in selected}) > 1:
        outcome = 'multiple_collection_options'
    elif selected and any(row['warnings'] for row in selected):
        outcome = 'collection_manual_review'
    elif selected:
        outcome = CONFIRMED
    else:
        outcome = empty_reason
    return {'outcome': outcome, 'matches': selected, 'match_ids': [item['id'] for item in selected],
            'prohibited': rejected, 'conditional': missing, 'normalized_material': ' '.join(value['phrase'])}


def cross_district(db, data):
    from .decisions import live_search
    one = data.get('from_region')
    two = data.get('to_region')
    if one == two:
        raise ValueError('compare two distinct collection districts')
    before = live_search(db, dict(data, region=one))
    after = live_search(db, dict(data, region=two))
    origin = {item['container'] for item in before['matches']}
    destination = {item['container'] for item in after['matches']}
    prohibitions = {item['container'] for item in after['prohibited']}
    return {'origin': {'district': one, 'outcome': before['outcome']},
            'destination': {'district': two, 'outcome': after['outcome']},
            'common_containers': sorted(origin & destination), 'new_options': sorted(destination - origin),
            'lost_options': sorted(origin - destination), 'now_prohibited': sorted(origin & prohibitions),
            'destination_conditions': sorted({name for row in after['conditional'] for name in row['missing_conditions']})}


def counter_examples(db, data):
    from .decisions import live_search
    seen = attributes(data.get('conditions', []), 'conditions')
    baseline = live_search(db, data)
    changed = []
    for condition in CONDITION:
        if condition in seen or (condition == 'food-soiled' and 'rinsed' in seen) or (condition == 'rinsed' and 'food-soiled' in seen):
            continue
        probe = live_search(db, dict(data, conditions=[*seen, condition]))
        if (baseline['outcome'], baseline['match_ids']) != (probe['outcome'], probe['match_ids']):
            changed.append({'condition': condition, 'outcome': probe['outcome'], 'evidence': probe['match_ids']})
    return {'baseline': baseline['outcome'], 'added_conditions': changed}
