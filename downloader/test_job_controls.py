from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, call, patch

import requests
import runner
from momma_bear import MommaClient
from runner import Client, ArchiveError, build_archive, capture_space_media
from space_crawl import DiscoveryClient

class JobControlsTests(unittest.TestCase):
    def client(self, client_type=Client):
        client=client_type.__new__(client_type)
        client.base='https://example.test/job'
        client.headers={}
        client.stopped=Mock(spec=threading.Event)
        client.stopped.wait.return_value=False
        client.stopped.is_set.return_value=False
        return client

    def response(self,status,body=None):
        response=Mock()
        response.status_code=status
        response.json.return_value=body
        response.content=json.dumps(body).encode()
        response.__enter__=Mock(return_value=response)
        response.__exit__=Mock(return_value=False)
        return response

    @patch('runner.requests.post')
    def test_pause_waits_and_retries_same_checkpoint(self,post):
        client=self.client()
        post.side_effect=[self.response(423),self.response(200,{'ok':True})]
        self.assertEqual(client.call('source'),{'ok':True})
        client.stopped.wait.assert_called_once_with(10)
        self.assertEqual(post.call_args_list[0],post.call_args_list[1])

    @patch('runner.requests.post')
    def test_cancellation_is_terminal(self,post):
        client=self.client()
        post.return_value=self.response(410)
        with self.assertRaises(ArchiveError) as error:client.call('complete')
        self.assertEqual(error.exception.code,'job_cancelled')
        client.stopped.wait.assert_not_called()

    @patch('runner.requests.post')
    def test_only_explicit_api_codes_diagnose_withdrawal_or_reconnect(self,post):
        for action in ('claim','source','complete'):
            for body,expected in [({'code':'archive_withdrawn'},'archive_withdrawn'),
                                  ({'code':'reconnect_required'},'reconnect_required'),
                                  ({'error':'Cold archive unavailable'},'source_unavailable'),
                                  ({'code':'private-provider-detail'},'source_unavailable'),
                                  (['reconnect_required'],'source_unavailable')]:
                with self.subTest(action=action,body=body), redirect_stdout(io.StringIO()) as output:
                    client=self.client();post.reset_mock()
                    post.return_value=self.response(409,body)
                    with self.assertRaises(ArchiveError) as error:client.call(action)
                    self.assertEqual(error.exception.code,expected)
                    post.assert_called_once();client.stopped.wait.assert_not_called()
                    record = {'event': 'archive.api_failure', 'operation': action, 'stage': 'other',
                              'kind': 'http', 'http_status': 409}
                    if expected != 'source_unavailable':
                        record['api_code'] = expected
                    self.assertEqual(json.loads(output.getvalue()), record)

    @patch('runner.requests.post')
    def test_malformed_or_oversized_errors_stay_generic(self,post):
        for raw in (b'not json',b'{"code":"reconnect_required","error":"'+b'x'*16384+b'"}',b'\xff'):
            client=self.client();response=self.response(409);response.content=raw;post.return_value=response
            with redirect_stdout(io.StringIO()) as output, self.assertRaises(ArchiveError) as error:
                client.call('source')
            self.assertEqual(error.exception.code,'source_unavailable')
            self.assertNotIn('api_code', json.loads(output.getvalue()))

    @patch('momma_bear.time.sleep')
    @patch('runner.requests.post')
    def test_momma_reports_only_its_own_exhausted_retries(self, post, sleep):
        client = self.client(MommaClient)
        post.side_effect = [requests.Timeout('private-url'), self.response(503), self.response(200, {'ok': True})]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(client.call('entry'), {'ok': True})
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        post.side_effect = [self.response(503) for _ in range(3)]
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(ArchiveError):
            client.call('entry')
        self.assertEqual(output.getvalue().splitlines(), ['Momma Bear API request failed: entry'])

    @patch('runner.requests.post')
    def test_space_discovery_does_not_emit_archive_events(self, post):
        post.return_value = self.response(409)
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(ArchiveError):
            self.client(DiscoveryClient).call('checkpoint')
        self.assertEqual(output.getvalue(), '')

    @patch('runner.requests.post')
    def test_api_log_excludes_private_fields_and_unknown_labels(self, post):
        client = self.client()
        client.stage = 'private-stage'
        client.headers = {'Authorization': 'Bearer private-token'}
        for action, operation in [('source', 'source'), ('cold-complete', 'cold-complete'),
                                  ('page-result', 'page-result'), ('upload-intent', 'upload-intent'),
                                  ('interactive-result', 'interactive-result'), ('unlisted/private-input', 'other')]:
            with self.subTest(action=action), redirect_stdout(io.StringIO()) as output:
                post.return_value = self.response(409, {'code': 'private-detail', 'url': 'private-url'})
                with self.assertRaises(ArchiveError) as error:
                    client.call(action, {'secret': 'private-body'})
                self.assertEqual(error.exception.code, 'source_unavailable')
                self.assertEqual(json.loads(output.getvalue()), {
                    'event': 'archive.api_failure', 'operation': operation, 'stage': 'other',
                    'kind': 'http', 'http_status': 409,
                })

    @patch('runner.requests.post')
    def test_source_rejection_preserves_failure_payload(self, post):
        client = self.client()
        client.stage = 'fetching'
        post.side_effect = [self.response(200, {'leaseToken': 'private-lease'}),
                            self.response(409, {'message': 'private-detail'}), self.response(200, {})]
        with (patch.object(runner, 'Client', return_value=client), patch('runner.threading.Thread'),
              redirect_stdout(io.StringIO()) as output):
            self.assertEqual(runner.main(), 1)
        self.assertEqual([c.args[0] for c in post.call_args_list],
                         [client.base + '/' + op for op in ('claim', 'source', 'fail')])
        self.assertEqual(post.call_args.kwargs['json'], {'code': 'source_unavailable'})
        self.assertNotIn('private', output.getvalue())
        records = [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{')]
        self.assertEqual(records, [{'event': 'archive.api_failure', 'operation': 'source',
                                    'stage': 'fetching', 'kind': 'http', 'http_status': 409}])

    @patch('runner.requests.post')
    def test_recovery_and_cancellation_do_not_log_failures(self, post):
        client = self.client()
        post.side_effect = [self.response(s) for s in (423, 429, 503, 200, 410)]
        with redirect_stdout(io.StringIO()) as output:
            client.call('heartbeat')
            with self.assertRaises(ArchiveError) as error:
                client.call('source')
        self.assertEqual(error.exception.code, 'job_cancelled')
        self.assertEqual(output.getvalue(), '')
        self.assertEqual(client.stopped.wait.call_args_list, [call(10), call(10), call(20)])

    @patch('runner.requests.post')
    def test_exhausted_heartbeat_only_reports_last_attempt(self, post):
        for final, fields in [(self.response(503), {'kind': 'http', 'http_status': 503}),
                              (requests.Timeout('private-url'), {'kind': 'timeout'})]:
            client = self.client()
            client.stage = 'packaging'
            post.side_effect = [self.response(429), self.response(500), final]
            with self.subTest(fields=fields), redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(ArchiveError) as error:
                    client.call('heartbeat')
                self.assertEqual(error.exception.code, 'source_unavailable')
                self.assertEqual(client.stopped.wait.call_args_list, [call(10), call(20)])
                self.assertEqual(json.loads(output.getvalue()), {
                    'event': 'archive.api_failure', 'operation': 'heartbeat', 'stage': 'packaging', **fields,
                })

    @patch('runner.requests.post')
    def test_transport_failure_preserves_exception_without_revealing_message(self, post):
        for problem, kind, operation, stage in [
            (requests.ConnectionError('private-url'), 'connection', 'claim', 'fetching'),
            (requests.exceptions.SSLError('private-host'), 'tls', 'drive-token', 'restoring'),
            (requests.exceptions.ChunkedEncodingError('private-data'), 'response', 'heartbeat', 'verifying'),
            (requests.exceptions.ContentDecodingError('private-body'), 'response', 'handover-page', 'handover'),
        ]:
            client = self.client()
            client.stage = stage
            post.reset_mock()
            post.side_effect = problem
            with self.subTest(kind=kind, operation=operation), redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(type(problem)) as error:
                    client.call(operation)
                self.assertIs(error.exception, problem)
                post.assert_called_once()
                client.stopped.wait.assert_not_called()
                self.assertEqual(json.loads(output.getvalue()), {
                    'event': 'archive.api_failure', 'operation': operation, 'stage': stage, 'kind': kind,
                })

    @patch('runner.requests.post')
    def test_heartbeat_during_cleanup_after_completion(self, post):
        for mode, action in [('gofile', 'complete'), ('drive', 'cold-complete')]:
            client = self.client()
            client.lost = threading.Event()
            claim = {'leaseToken': 'fixture', 'verifiedResult': {'storageMode': mode}}
            post.reset_mock()
            post.side_effect = [self.response(200, claim), self.response(200, {}), self.response(409)]

            def cleanup(*args):
                client.stopped.set.assert_not_called()
                with self.assertRaises(ArchiveError) as error:
                    client.call('heartbeat')
                self.assertEqual(error.exception.code, 'source_unavailable')

            with (self.subTest(action=action), patch.object(runner, 'Client', return_value=client),
                  patch('runner.threading.Thread'), patch('runner.tempfile.TemporaryDirectory') as temp,
                  redirect_stdout(io.StringIO()) as output):
                temp.return_value.__exit__.side_effect = cleanup
                self.assertEqual(runner.main(), 0)
                self.assertEqual([c.args[0] for c in post.call_args_list],
                                 [client.base + '/' + op for op in ('claim', action, 'heartbeat')])
                self.assertNotIn('archive.api_failure', output.getvalue())
                client.stopped.set.assert_called_once_with()

    @patch('runner.requests.post')
    def test_rejected_completion_does_not_hide_heartbeat_failure(self, post):
        client = self.client()
        post.side_effect = [self.response(409), self.response(409)]
        with redirect_stdout(io.StringIO()) as output:
            for action in ('complete', 'heartbeat'):
                with self.assertRaises(ArchiveError):
                    client.call(action)
        self.assertEqual([json.loads(line)['operation'] for line in output.getvalue().splitlines()],
                         ['complete', 'heartbeat'])

    @patch('runner.requests.post')
    def test_late_heartbeat_during_shutdown_does_not_report_failure(self, post):
        client = self.client()
        client.stopped.is_set.return_value = True
        post.return_value = self.response(409)
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(ArchiveError) as error:
            client.call('heartbeat')
        self.assertEqual(error.exception.code, 'source_unavailable')
        self.assertEqual(output.getvalue(), '')

    def test_unexpected_response_errors_are_distinct_from_file_errors(self):
        # Requests' JSONDecodeError is both a ValueError and an OSError.
        for error, fields in [
            (requests.JSONDecodeError('invalid', 'private-body', 0), {'kind': 'metadata'}),
            (requests.exceptions.ChunkedEncodingError('private-url'), {'kind': 'response'}),
            (requests.exceptions.ContentDecodingError('private-body'), {'kind': 'response'}),
            (FileNotFoundError(2, 'missing', 'private-path'), {'kind': 'filesystem', 'reason': 'missing'}),
        ]:
            with self.subTest(error=type(error)), redirect_stdout(io.StringIO()) as output:
                runner.report_unexpected_failure(error, 'checking')
                self.assertEqual(json.loads(output.getvalue()), {
                    'event': 'archive.unexpected_failure', 'stage': 'checking', **fields,
                })

    @patch('runner.requests.post')
    def test_unreadable_success_response_does_not_log_body(self, post):
        post.return_value = self.response(200)
        post.return_value.json.side_effect = ValueError('private response body')
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(ValueError):
            self.client().call('source')
        self.assertEqual(json.loads(output.getvalue()), {
            'event': 'archive.api_failure', 'operation': 'source', 'stage': 'other',
            'kind': 'invalid_json', 'http_status': 200,
        })


class SourceDiagnosticsTests(unittest.TestCase):
    def test_local_rejections_report_only_fixed_reasons(self):
        card = {'cardId': 'abc12', 'title': 'Private title', 'content': {'chapters': [{'tracks': [{}]}]}}
        snapshot = {'label': '2026-01-01', 'sha256': 'a' * 64, 'trackCount': 1, 'playlistDurationSeconds': 42}
        for reason, changes in [('card_id', {}), ('snapshot_identity', {'label': 'private-label'}),
                                ('snapshot_count', {'trackCount': 2}), ('snapshot_duration', {'playlistDurationSeconds': 0})]:
            public = dict(card, cardId='private-id') if reason == 'card_id' else card
            source = {'card': card, 'publicCard': public, 'sourceSnapshot': {**snapshot, **changes}}
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
                with self.assertRaises(ArchiveError) as error:
                    build_archive(source, Path(tmp))
                self.assertEqual(error.exception.code, 'source_unavailable')
                self.assertEqual(json.loads(output.getvalue()), {'event': 'archive.source_rejected', 'reason': reason})

    def test_withdrawal_notice_is_distinct_from_api_failure(self):
        notice = {'title': 'This title is no longer free', 'duration': 13}
        source = {'card': {'content': {'chapters': [dict(notice, tracks=[notice])]}}}
        with redirect_stdout(io.StringIO()) as output, self.assertRaises(ArchiveError) as error:
            capture_space_media(source, None)
        self.assertEqual(error.exception.code, 'source_unavailable')
        self.assertEqual(json.loads(output.getvalue()), {'event': 'archive.source_rejected', 'reason': 'withdrawal_notice'})
