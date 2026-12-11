"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('shaft_reviewed', 'alarm_missed')
WINDOW = 600
SHADOW = True
ACTIONS = dict(stage='stage-bearing-index', publish='publish-bearing-index', bind='bind-vibration-exporter',
               observe='ingest-bearing-bands', decide='search-bearing-alarms', feedback='record-bearing-review')


def option(data):
    low = integer_field(data, 'rpm_low', 9000, 1)
    high = integer_field(data, 'rpm_high', 9000, low)
    return {**key_and_label(data), 'shaft': identifier(data['shaft'], 'shaft'),
            'rpm': [low, high], 'orders': identifiers(data['orders'], 'orders')}


def observation(schema, data):
    if schema not in (1, 2):
        raise ValueError('Unsupported vibration summary')
    facts = data['bands']
    if not isinstance(facts, dict) or not 1 <= len(facts) <= 25:
        raise ValueError('Band summary needs 1–25 entries')
    bands = {identifier(key, 'order'): integer(val, key, 0, 100000) for key, val in facts.items()}
    return {'bands': bands, 'energy': integer_field(data, 'total_energy', 500000),
            'noise': integer_field(data, 'noise_floor', 500000) if schema == 2 else 0}


def context(data):
    return {'segment': identifier(data['shaft'], 'shaft'), 'orders': identifiers(data['wanted'], 'wanted'),
            'rpm': integer_field(data, 'rpm', 9000, 1), 'floor': integer_field(data, 'floor', 100000, 1)}


def invariant(row, frame, query):
    if frame['state'] != 'fresh':
        return ['vibration_scan_stale']
    value = frame['values']
    if abs(sum(value['bands'].values()) + value['noise'] - value['energy']) > 3:
        return ['spectral_energy_residual']
    return []


def select(active, request, sources, evidence, bucket):
    matched = []
    for key, entry in active['entries'].items():
        state = sources[key]
        if (entry['shaft'] != request['segment'] or not entry['rpm'][0] <= request['rpm'] <= entry['rpm'][1]
                or invariant(entry, state, request)):
            continue
        values = state['values']['bands']
        alarms = {name: values.get(name, 0) for name in request['orders'] if name in entry['orders']
                  and values.get(name, 0) >= request['floor']}
        if alarms:
            matched.append(choice(key, sum(alarms.values()) + 25 * len(alarms), 'shaft_speed_match', alarm_orders=alarms))
    return score_order(matched)


def compare(reference, candidate, request):
    def peaks(rows):
        result = {}
        for row in rows:
            for order, magnitude in row['alarm_orders'].items():
                result[order] = max(magnitude, result.get(order, 0))
        return result
    old = peaks(reference)
    new = peaks(candidate)
    lost = sorted(old.keys() - new.keys())
    attenuated = sorted(order for order in old.keys() & new.keys() if new[order] * 100 < old[order] * 80)
    return {'coverage_key': request['segment'] + ':' + str(request['rpm'] // 250), 'lost': lost,
            'attenuated': attenuated, 'unsafe': not old or bool(lost or attenuated)}
