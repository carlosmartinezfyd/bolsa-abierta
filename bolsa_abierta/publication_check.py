"""Verify public API/Pages convergence without searching or logging personal data."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import time
import requests


API_URL = 'https://bolsa-abierta-gateway.cmartinezmtez.workers.dev/api/positions'
PAGES_URL = 'https://carlosmartinezfyd.github.io/bolsa-abierta/data/gateway-status.json'
# Keep the existing maximum of twelve probes per endpoint. Space them across
# the Pages propagation window instead of exhausting them in 55 seconds.
RETRY_DELAYS = (5, 10, 15, 20, 25, 30, 30, 30, 30, 30, 30)


def _metadata(value, version_key='active_version', count_key='record_count'):
    """Return validated aggregate metadata and a diagnostic with no raw values."""
    if not isinstance(value, dict):
        return None, 'invalid_metadata'
    version, count = value.get(version_key), value.get(count_key)
    if not isinstance(version, str) or not re.fullmatch('[a-f0-9]{64}', version):
        return None, 'invalid_generation'
    if type(count) is not int or count <= 0:
        return None, 'invalid_record_count'
    if 'checked_at' not in value:
        return None, 'missing_checked_at'
    stamp = value['checked_at']
    if stamp is not None:
        if not isinstance(stamp, str):
            return None, 'invalid_checked_at'
        try:
            stamp = datetime.fromisoformat(stamp.replace('Z', '+00:00'))
            if stamp.utcoffset() is None:
                raise ValueError('Timezone missing')
        except ValueError:
            return None, 'invalid_checked_at'
    # Explicit null is a legitimate absence of an origin check; it must agree
    # on all three sides. A missing field is not equivalent to explicit null.
    return (version, count, stamp), 'ok'


def _compare(expected, value, version_key='active_version', count_key='record_count'):
    actual, issue = _metadata(value, version_key, count_key)
    if actual is None:
        return issue
    reasons = []
    if expected[0] != actual[0]:
        reasons.append('generation_mismatch')
    if expected[1] != actual[1]:
        reasons.append('record_count_mismatch')
    if expected[2] != actual[2]:
        if expected[2] is None or actual[2] is None:
            reasons.append('checked_at_null_mismatch')
        elif actual[2] < expected[2]:
            reasons.append('checked_at_older')
        else:
            reasons.append('checked_at_newer')
    return ','.join(reasons) or 'ok'


def matching_publication(expected, api, published):
    reference, _ = _metadata(expected)
    return (reference is not None
            and _compare(reference, api, 'id', 'row_count') == 'ok'
            and _compare(reference, published) == 'ok')


def _probe(session, url, section, expected, version_key='active_version',
           count_key='record_count', **kwargs):
    try:
        response = session.get(url, headers={'Cache-Control': 'no-cache'},
                               timeout=(5, 10), allow_redirects=False, **kwargs)
    except requests.Timeout:
        return 'timeout'
    except requests.RequestException:
        return 'request_error'
    if response.status_code != 200:
        return f'http_{response.status_code}'
    try:
        payload = response.json()
    except (ValueError, requests.RequestException):
        return 'invalid_json'
    if not isinstance(payload, dict):
        return 'invalid_json_shape'
    return _compare(expected, payload.get(section), version_key, count_key)


def verify_publication(expected, session):
    reference, issue = _metadata(expected)
    if reference is None:
        print(f'Invalid local publication metadata ({issue}); source evidence remains preserved.')
        return 1
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(attempts):
        # Pages is static. Do not spend a Worker/D1 read while Pages is stale.
        # A previous successful probe is never carried into a later attempt.
        pages = _probe(session, PAGES_URL, 'health', reference,
                       params={'verify': time.time_ns()})
        api = (_probe(session, API_URL, 'version', reference, 'id', 'row_count')
               if pages == 'ok' else 'not_checked')
        print(f'Publication attempt {attempt + 1}/{attempts}: Pages={pages}; API={api}.')
        if pages == api == 'ok':
            print('API and Pages agree on generation, record count and actual source verification time.')
            return 0
        if attempt < len(RETRY_DELAYS):
            time.sleep(RETRY_DELAYS[attempt])
    print('Public publication consistency could not be confirmed; source evidence remains preserved.')
    return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--snapshot', required=True)
    args = parser.parse_args()
    try:
        snapshot = json.loads(Path(args.snapshot).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        print('Invalid local snapshot; source evidence remains preserved.')
        return 1
    expected = snapshot.get('position_status') if isinstance(snapshot, dict) else None
    session = requests.Session()
    session.trust_env = False
    try:
        return verify_publication(expected, session)
    finally:
        session.close()


if __name__ == '__main__':
    raise SystemExit(main())
