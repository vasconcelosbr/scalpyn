"""Training-only feature transforms. No score, labels or validation refitting."""
from bisect import bisect_left, bisect_right
from copy import deepcopy
import math
from .contracts import digest, missing


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fit_features(train, minimum):
    eligible = [r for r in train if finite(r['decision'].get('features', {}).get('bb_width', {}).get('value'))]
    if minimum is None or len(eligible) < minimum:
        return {**missing('TRAINING_TRANSFORM_SAMPLE_REQUIRED'), 'training_n': len(eligible)}
    values = sorted(r['decision']['features']['bb_width']['value'] for r in eligible)
    body = {'method': 'TRAINING_ECDF_MIDRANK', 'bb_width_sorted': values,
            'training_ids': [r['id'] for r in eligible],
            'max_label_available_at': max(r['label_available_at'] for r in eligible)}
    return {'status': 'AVAILABLE', **body, 'transform_id': digest(body)}


def apply_features(features, transform):
    result = deepcopy(features)
    value = result.get('bb_width', {}).get('value')
    if transform.get('status') != 'AVAILABLE' or not finite(value):
        result['bb_width_percentile'] = missing('TRAINING_TRANSFORM_OR_FEATURE_REQUIRED')
        return result
    values = transform['bb_width_sorted']
    # Midrank gives deterministic handling of ties without ranking the test set.
    result['bb_width_percentile'] = {
        'status': 'AVAILABLE', 'value': (bisect_left(values, value) + bisect_right(values, value)) / (2 * len(values)),
        'transform_id': transform['transform_id'], 'producer': 'TRAINING_ECDF_MIDRANK',
        'training_max_available_at': transform['max_label_available_at']}
    return result


def apply_records(records, transform):
    return [{**r, 'decision': {**r['decision'], 'features': apply_features(r['decision'].get('features', {}), transform)}} for r in records]
