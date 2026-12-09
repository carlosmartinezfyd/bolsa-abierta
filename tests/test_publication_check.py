from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests
from bolsa_abierta import publication_check as check
from bolsa_abierta.publication_check import matching_publication


class PublicationCheckTests(unittest.TestCase):
    def test_version_count_and_actual_verification_must_agree(self):
        expected = {'active_version': 'a' * 64, 'checked_at': '2026-10-13T00:00:00+00:00', 'record_count': 22}
        api = {'id': 'a' * 64, 'checked_at': '2026-10-13T00:00:00Z', 'row_count': 22}
        self.assertTrue(matching_publication(expected, api, expected))
        for change in ({'id': 'b' * 64}, {'row_count': 21}, {'checked_at': '2026-10-12T00:00:00Z'}):
            self.assertFalse(matching_publication(expected, {**api, **change}, expected))
        self.assertFalse(matching_publication(expected, api, {**expected, 'active_version': 'b' * 64}))

    def test_strict_metadata_types_and_timezone(self):
        expected = {'active_version': 'a' * 64, 'record_count': 1,
                    'checked_at': '2026-12-05T22:52:53.506241Z'}
        api = {'id': 'a' * 64, 'row_count': 1,
               'checked_at': '2026-12-05T23:52:53.506241+01:00'}
        self.assertTrue(matching_publication(expected, api, expected))
        for bad in (True, 1.0, '1', 0, -1, None):
            with self.subTest(count=bad):
                self.assertFalse(matching_publication(expected, {**api, 'row_count': bad}, expected))
                self.assertFalse(matching_publication(expected, api, {**expected, 'record_count': bad}))
        for bad in ('2026-12-05T22:52:53.506241', 'invalid', 1, [], None):
            with self.subTest(stamp=bad):
                self.assertFalse(matching_publication(expected, {**api, 'checked_at': bad}, expected))
                self.assertFalse(matching_publication(expected, api, {**expected, 'checked_at': bad}))
        for bad in ('A' * 64, 'a' * 63, '', None, []):
            with self.subTest(generation=bad):
                self.assertFalse(matching_publication(expected, {**api, 'id': bad}, expected))
                self.assertFalse(matching_publication(expected, api, {**expected, 'active_version': bad}))
        for bad in (None, [], 'invalid'):
            self.assertFalse(matching_publication(bad, api, expected))
            self.assertFalse(matching_publication(expected, bad, expected))
            self.assertFalse(matching_publication(expected, api, bad))

    def test_explicit_null_is_distinct_from_missing_timestamp(self):
        expected = {'active_version': 'a' * 64, 'record_count': 22, 'checked_at': None}
        api = {'id': 'a' * 64, 'row_count': 22, 'checked_at': None}
        self.assertTrue(matching_publication(expected, api, expected))
        without_stamp = lambda value: {k: v for k, v in value.items() if k != 'checked_at'}
        self.assertFalse(matching_publication(without_stamp(expected), api, expected))
        self.assertFalse(matching_publication(expected, without_stamp(api), expected))
        self.assertFalse(matching_publication(expected, api, without_stamp(expected)))
        self.assertFalse(matching_publication(expected, {**api, 'checked_at': '2026-12-05T00:00:00Z'}, expected))


# Synthetic payloads: same generation/count as each other, but a newly
# verified source timestamp, as in the December 5/7 incident pattern.
EXPECTED = {'active_version': 'a' * 64, 'record_count': 22393,
            'checked_at': '2026-12-05T22:52:53.506241+00:00'}
API = {'id': EXPECTED['active_version'], 'row_count': EXPECTED['record_count'],
       'checked_at': '2026-12-05T22:52:53.506241Z'}
OLD_STAMP = '2026-12-05T22:22:53.506241Z'
NEWER_STAMP = '2026-12-05T23:22:53.506241Z'
API_URL = 'https://bolsa-abierta-gateway.cmartinezmtez.workers.dev/api/positions'
PAGES_URL = 'https://carlosmartinezfyd.github.io/bolsa-abierta/data/gateway-status.json'


def response(payload=None, status=200, json_error=None):
    result = Mock(status_code=status)
    result.json.return_value = payload
    if json_error is not None:
        result.json.side_effect = json_error
    return result


def good(side):
    return response({'health': EXPECTED} if side == 'Pages' else {'version': API})


class PublicationPollingTests(unittest.TestCase):
    def run_check(self, handler, expected=EXPECTED):
        """Invoke the real CLI entrypoint with deterministic virtual time and HTTP."""
        session = Mock()
        elapsed, delays = 0, []
        calls = {'Pages': [], 'API': []}
        output = StringIO()

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            delays.append(seconds)

        def get(url, **kwargs):
            side = {PAGES_URL: 'Pages', API_URL: 'API'}[url]
            calls[side].append(kwargs)
            self.assertEqual(kwargs['headers']['Cache-Control'], 'no-cache')
            self.assertEqual(kwargs['timeout'], (5, 10))
            self.assertIs(kwargs['allow_redirects'], False)
            return handler(side, len(calls[side]), elapsed)

        session.get.side_effect = get
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / 'state.json'
            path.write_text(json.dumps({'position_status': expected}), encoding='utf-8')
            with (patch.object(sys, 'argv', ['publication_check', '--snapshot', str(path)]),
                  patch.object(check.requests, 'Session', return_value=session),
                  patch.object(check.time, 'sleep', side_effect=sleep),
                  patch.object(check.time, 'time_ns', side_effect=range(1, 1000)),
                  redirect_stdout(output)):
                code = check.main()
        self.assertIs(session.trust_env, False)
        self.assertLessEqual(len(calls['Pages']), 12)
        self.assertLessEqual(len(calls['API']), 12)
        nonces = [call['params']['verify'] for call in calls['Pages']]
        self.assertEqual(len(set(nonces)), len(nonces))
        return code, output.getvalue(), calls, delays

    def test_success_without_sleep_or_extra_requests(self):
        code, output, calls, delays = self.run_check(lambda side, n, elapsed: good(side))
        self.assertEqual(code, 0)
        self.assertIn('Pages=ok; API=ok', output)
        self.assertEqual(len(calls['Pages']), 1)
        self.assertEqual(len(calls['API']), 1)
        self.assertEqual(delays, [])

    def test_waits_for_pages_after_original_window(self):
        def handler(side, n, elapsed):
            if side == 'Pages' and elapsed < 70:
                return response({'health': {**EXPECTED, 'checked_at': OLD_STAMP}})
            return good(side)

        code, output, calls, delays = self.run_check(handler)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(sum(delays), 70)
        self.assertEqual(len(calls['Pages']), 6)
        self.assertEqual(len(calls['API']), 1)
        self.assertIn('Pages=checked_at_older; API=not_checked', output)

    def test_waits_for_api_after_original_window(self):
        def handler(side, n, elapsed):
            if side == 'API' and elapsed < 70:
                return response({'version': {**API, 'checked_at': OLD_STAMP}})
            return good(side)

        code, output, calls, delays = self.run_check(handler)
        self.assertEqual(code, 0)
        self.assertGreaterEqual(sum(delays), 70)
        self.assertEqual(len(calls['Pages']), 6)
        self.assertEqual(len(calls['API']), 6)
        self.assertIn('Pages=ok; API=checked_at_older', output)

    def test_persistent_mismatches_fail_closed(self):
        cases = (
            ('Pages', {'active_version': 'b' * 64}, 'generation_mismatch'),
            ('API', {'id': 'b' * 64}, 'generation_mismatch'),
            ('Pages', {'record_count': 22392}, 'record_count_mismatch'),
            ('API', {'row_count': 22392}, 'record_count_mismatch'),
            ('Pages', {'checked_at': OLD_STAMP}, 'checked_at_older'),
            ('API', {'checked_at': OLD_STAMP}, 'checked_at_older'),
            ('Pages', {'checked_at': NEWER_STAMP}, 'checked_at_newer'),
            ('API', {'checked_at': NEWER_STAMP}, 'checked_at_newer'),
            ('Pages', {'checked_at': None}, 'checked_at_null_mismatch'),
            ('API', {'checked_at': None}, 'checked_at_null_mismatch'),
        )
        for target, change, reason in cases:
            with self.subTest(target=target, reason=reason):
                def handler(side, n, elapsed):
                    if side != target:
                        return good(side)
                    return response({'health': {**EXPECTED, **change}} if side == 'Pages'
                                    else {'version': {**API, **change}})

                code, output, calls, delays = self.run_check(handler)
                self.assertEqual(code, 1)
                self.assertIn(f'{target}={reason}', output)
                self.assertEqual(len(calls['Pages']), 12)
                self.assertEqual(len(calls['API']), 12 if target == 'API' else 0)
                self.assertEqual(len(delays), 11)
                self.assertEqual(sum(delays), 255)
                self.assertIn('source evidence remains preserved', output)

    def test_persistent_http_errors_and_redirects_do_not_pass(self):
        for target in ('Pages', 'API'):
            for status in (302, 429, 503):
                with self.subTest(target=target, status=status):
                    code, output, calls, delays = self.run_check(
                        lambda side, n, elapsed: response(status=status) if side == target else good(side))
                    self.assertEqual(code, 1)
                    self.assertIn(f'{target}=http_{status}', output)
                    self.assertEqual(len(calls[target]), 12)
                    self.assertEqual(sum(delays), 255)

    def test_malformed_responses_and_transient_errors_are_classified_then_retried(self):
        def handler(side, n, elapsed):
            if side == 'Pages':
                if n == 1:
                    raise requests.Timeout('sensitive raw error must not be logged')
                if n == 2:
                    return response(json_error=ValueError('sensitive raw JSON must not be logged'))
                if n == 3:
                    return response([])
                if n == 4:
                    return response({'health': None})
            elif n == 1:
                raise requests.ConnectionError('sensitive raw error must not be logged')
            return good(side)

        code, output, calls, delays = self.run_check(handler)
        self.assertEqual(code, 0)
        self.assertIn('Pages=timeout', output)
        self.assertIn('Pages=invalid_json', output)
        self.assertIn('Pages=invalid_json_shape', output)
        self.assertIn('Pages=invalid_metadata', output)
        self.assertIn('API=request_error', output)
        self.assertNotIn('sensitive', output)
        self.assertEqual(len(calls['Pages']), 6)
        self.assertEqual(len(calls['API']), 2)

    def test_persistent_malformed_json_fails_without_traceback_or_payload(self):
        for target in ('Pages', 'API'):
            with self.subTest(target=target):
                code, output, calls, delays = self.run_check(
                    lambda side, n, elapsed: response(json_error=ValueError('raw body'))
                    if side == target else good(side))
                self.assertEqual(code, 1)
                self.assertIn(f'{target}=invalid_json', output)
                self.assertNotIn('raw body', output)
                self.assertEqual(len(calls[target]), 12)

    def test_does_not_combine_successes_from_different_attempts(self):
        # Even attempts would have a current API but stale Pages; odd attempts
        # have current Pages but stale API. There is no convergent pair.
        page_attempt = 0

        def handler(side, n, elapsed):
            nonlocal page_attempt
            if side == 'Pages':
                page_attempt = n
                if n % 2 == 0:
                    return response({'health': {**EXPECTED, 'checked_at': OLD_STAMP}})
            elif page_attempt % 2:
                return response({'version': {**API, 'checked_at': OLD_STAMP}})
            return good(side)

        code, output, calls, delays = self.run_check(handler)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls['Pages']), 12)
        self.assertEqual(len(calls['API']), 6)
        self.assertEqual(sum(delays), 255)

    def test_invalid_expected_metadata_is_not_retried(self):
        for expected in (None, [], {**EXPECTED, 'record_count': True},
                         {k: v for k, v in EXPECTED.items() if k != 'checked_at'}):
            with self.subTest(expected=expected):
                code, output, calls, delays = self.run_check(
                    lambda *args: self.fail('Invalid local metadata must not cause HTTP requests'), expected)
                self.assertEqual(code, 1)
                self.assertIn('Invalid local publication metadata', output)
                self.assertEqual(calls, {'Pages': [], 'API': []})
                self.assertEqual(delays, [])
