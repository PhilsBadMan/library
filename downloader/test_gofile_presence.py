"""Offline Chromium tests. Synthetic pages issue their own folder requests."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import Page, sync_playwright

from gofile_presence import _FolderWatch, _frozen_id, check_page, download_page


PAGE = 'https://gofile.io/d/example'
API = 'https://api.gofile.io/contents/example?page=1&pageSize=100'
NAME = 'Fixture [abc12].7z'
DOWNLOAD = 'https://gofile.io/download-fixture'
PAYLOAD = b'podcast archive'
VISIBLE = f'<div>{NAME}</div><button>Download</button>'
NOTICE = '<p>Some files here exceeded their storage period and were moved to cold storage.</p>'
COLD = [{'event': 'archive.gofile_cold_storage'}]


def listing(frozen=True, *, folder='folder', file='file', sibling=False):
    child = {'id': file, 'type': 'file', 'parentFolder': folder, 'name': NAME,
             'canAccess': True, 'link': 'must-not-be-logged'}
    if frozen is not None:
        child['isFrozen'] = frozen
    children = {file: child}
    if sibling:
        children['other'] = dict(child, id='other', name='Another.7z', isFrozen=True)
    return {'status': 'ok', 'data': {'type': 'folder', 'id': folder, 'code': 'example',
            'public': True, 'canAccess': True, 'childrenCount': len(children), 'children': children},
            'metadata': {'totalCount': len(children), 'hasNextPage': False, 'page': 1, 'totalPages': 1}}


class FrozenFileTests(unittest.TestCase):
    def test_requires_exact_unique_file_in_complete_public_folder(self):
        self.assertEqual(_frozen_id(listing(sibling=True), 'example', NAME), ('folder', 'file'))
        self.assertIsNone(_frozen_id(listing(), 'different', NAME))
        for field, value in [('name', 'Copy of ' + NAME), ('parentFolder', 'wrong'), ('type', 'folder'),
                             ('canAccess', False), ('id', 'wrong'), ('isFrozen', 'true'), ('isFrozen', 1),
                             ('isFrozen', False), ('isFrozen', None)]:
            with self.subTest(field=field, value=value):
                payload = listing()
                payload['data']['children']['file'][field] = value
                self.assertIsNone(_frozen_id(payload, 'example', NAME))
        duplicate = listing(sibling=True)
        duplicate['data']['children']['other']['name'] = NAME
        self.assertIsNone(_frozen_id(duplicate, 'example', NAME))
        for section, field, value in [('metadata', 'hasNextPage', True), ('metadata', 'totalCount', 2),
                                      ('data', 'childrenCount', 2), ('data', 'public', False)]:
            with self.subTest(section=section, field=field):
                payload = listing()
                payload[section][field] = value
                self.assertIsNone(_frozen_id(payload, 'example', NAME))

    def test_non_200_or_redirected_listing_cannot_confirm_cold(self):
        watch = _FolderWatch(Mock(), PAGE, NAME)
        for status, prior in [(403, None), (429, None), (500, None), (200, Mock())]:
            with self.subTest(status=status, redirected=prior is not None):
                request = Mock(method='GET', url=API, redirected_from=prior)
                request.response.return_value.status = status
                request.response.return_value.json.return_value = listing()
                watch._start(request)
                watch._finish(request)
                self.assertIsNone(watch.pending)
                self.assertIsNone(watch.frozen)

    def test_late_completion_cannot_overwrite_newer_listing(self):
        watch = _FolderWatch(Mock(), PAGE, NAME)
        old = Mock(method='GET', url=API, redirected_from=None)
        new = Mock(method='GET', url=API, redirected_from=None)
        for request, frozen in [(old, True), (new, None)]:
            request.response.return_value.status = 200
            request.response.return_value.json.return_value = listing(frozen)
            watch._start(request)
        watch._finish(new)
        watch._finish(old)
        old.response.assert_not_called()
        self.assertIsNone(watch.pending)
        self.assertIsNone(watch.frozen)

        # Playwright can dispatch a newer request while reading the old response.
        def retry_during_read():
            watch._start(new)
            return listing()
        old.response.return_value.json.side_effect = retry_during_read
        watch._start(old)
        watch._finish(old)
        self.assertIs(watch.pending, new)
        self.assertIsNone(watch.frozen)

    def test_timestamp_and_server_name_do_not_prove_cold_storage(self):
        payload = listing(None)
        payload['data']['children']['file'].update(serverSelected='cold4', isFrozenTimestamp=1234)
        self.assertIsNone(_frozen_id(payload, 'example', NAME))


class PublicPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        runtime = sync_playwright().start()
        cls.addClassCleanup(runtime.stop)
        cls.browser = runtime.chromium.launch(headless=True)
        cls.addClassCleanup(cls.browser.close)

    def probe(self, *loads, html=VISIBLE, late=False, redirect=False, download=False, destination=None):
        """Each load has one reply, a tuple for page retries, or None for no request."""
        context = self.browser.new_context(offline=True, accept_downloads=destination is not None)
        self.addCleanup(context.close)
        batches = [() if item is None else item if isinstance(item, tuple) else (item,) for item in loads]
        calls = []
        replies = []
        cors = {'Access-Control-Allow-Origin': '*'}

        def serve(route):
            url = route.request.url
            calls.append(url)
            if url == PAGE and calls.count(PAGE) <= len(loads):
                batch = batches[calls.count(PAGE) - 1]
                replies.extend(batch)
                # Synchronise the fixture with polling, without relying on real network timings.
                body = f"""<body>{"" if late or len(batch) > 1 else html}<script>
                    async function loadFolder() {{
                        for (let i = 0; i < {len(batch)}; i++) {{
                            try {{ await (await fetch('{API}')).text() }} catch {{ }}
                        }}
                    }}
                    { "history.replaceState(null, '', '/d/other')" if redirect else "" }
                    let ready = { "null" if late else "loadFolder()" };
                    async function tick() {{
                        if (!ready) {{ ready = loadFolder(); await ready; return }}
                        await ready;
                        document.body.innerHTML = {json.dumps(html)};
                    }}
                    { "tick()" if len(batch) > 1 else "" }
                </script></body>"""
                route.fulfill(content_type='text/html', body=body)
            elif url == DOWNLOAD and destination is not None:
                route.fulfill(body=PAYLOAD, content_type='application/octet-stream',
                              headers={'Content-Disposition': f'attachment; filename="{NAME}"'})
            elif url == API and replies:
                reply = replies.pop(0)
                if reply == 'abort':
                    route.abort()
                elif reply == 'redirect':
                    route.fulfill(status=302, headers={**cors, 'Location': API + '&other=1'})
                elif isinstance(reply, int):
                    route.fulfill(status=reply, headers=cors, json={'status': 'error'})
                else:
                    route.fulfill(json=reply, headers=cors)
            else:
                route.abort()

        context.route('**/*', serve)
        output = StringIO()
        with patch('playwright.sync_api.sync_playwright') as start, redirect_stdout(output), \
                patch.object(Page, 'wait_for_timeout', lambda page, ms: page.evaluate('tick()')):
            chromium = start.return_value.__enter__.return_value.chromium
            chromium.executable_path = sys.executable
            chromium.launch.return_value.new_context.return_value = context
            if destination is not None:
                download_page(PAGE, NAME, destination, len(PAYLOAD))
                result = 'downloaded'
            elif download:
                with patch.object(Page, 'expect_download') as click, self.assertRaisesRegex(
                        RuntimeError, 'podcast_previous_archive_unavailable'):
                    download_page(PAGE, NAME, None, 100)
                click.assert_not_called()
                result = 'stopped'
            else:
                result = check_page(PAGE, NAME)
        expected = [url for batch in batches for url in [PAGE] + [API] * len(batch)]
        if destination is not None:
            expected.append(DOWNLOAD)
        self.assertEqual(calls, expected)
        return result, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_frozen_overrides_button_only_after_two_matching_loads(self):
        self.assertEqual(self.probe(listing(), listing()), ('missing', COLD))
        for changed in [listing(file='replacement'), listing(folder='different')]:
            self.assertEqual(self.probe(listing(), changed), ('unknown', []))
        self.assertEqual(self.probe(listing(), listing(None)), ('present', []))

    def test_notice_is_not_a_second_frozen_listing(self):
        result, logs = self.probe(listing(), None, html=NOTICE + VISIBLE)
        self.assertEqual(result, 'present')
        self.assertEqual(logs, [])
        self.assertEqual(self.probe(None, html=NOTICE), ('unknown', []))

    def test_active_file_with_no_frozen_fields_beside_frozen_sibling(self):
        self.assertEqual(self.probe(listing(None, sibling=True), html=NOTICE + VISIBLE), ('present', []))
        self.assertEqual(self.probe(None), ('present', []))

    def test_missing_requires_two_late_rendered_errors(self):
        self.assertEqual(self.probe(404, 404, late=True, html='This content does not exist'), ('missing', []))
        self.assertEqual(self.probe(listing(), 404, html='This content does not exist'), ('unknown', []))

    def test_failed_or_incomplete_listing_without_page_evidence_is_unknown(self):
        incomplete = listing()
        incomplete['metadata']['hasNextPage'] = True
        absent = listing()
        absent['data']['children']['file']['name'] = 'Another.7z'
        empty = listing()
        empty['data'].update(children={}, childrenCount=0)
        empty['metadata']['totalCount'] = 0
        for reply in [403, 404, 429, 500, 'abort', 'redirect', incomplete, absent, empty, {'status': 'ok'}]:
            with self.subTest(reply=reply):
                self.assertEqual(self.probe(reply, html='Loading'), ('unknown', []))

    def test_unfinished_listing_cannot_confirm_a_download_or_cold_storage(self):
        # Withhold completion through every poll, without leaving an open browser route.
        with patch('gofile_presence._FolderWatch._finish'):
            self.assertEqual(self.probe(listing()), ('unknown', []))
            self.assertEqual(self.probe(listing(), download=True), ('stopped', []))

    def test_page_retry_can_recover(self):
        self.assertEqual(self.probe((429, listing(None))), ('present', []))
        self.assertEqual(self.probe((429, listing()), listing()), ('missing', COLD))

    def test_challenge_and_changed_page_cannot_confirm_cold(self):
        self.assertEqual(self.probe(listing(), html='Access denied' + VISIBLE), ('unknown', []))
        self.assertEqual(self.probe(listing(), redirect=True), ('unknown', []))

    def test_active_podcast_clicks_download_and_streams_the_expected_file(self):
        html = f"""<div>{NAME}</div><button onclick="location.href='{DOWNLOAD}'">Download</button>"""
        with tempfile.TemporaryDirectory() as tmp, patch('runner.stream_file') as stream:
            destination = Path(tmp) / NAME
            stream.side_effect = lambda url, path, **opts: path.write_bytes(PAYLOAD)
            self.assertEqual(self.probe(listing(None), html=html, destination=destination), ('downloaded', []))
            stream.assert_called_once_with(DOWNLOAD, destination, maximum=len(PAYLOAD), attempts=1,
                                           allowed={'application/x-7z-compressed', 'application/octet-stream',
                                                    'binary/octet-stream'})
            self.assertEqual(destination.read_bytes(), PAYLOAD)

    def test_cold_podcast_stops_before_download(self):
        self.assertEqual(self.probe(listing(), download=True), ('stopped', []))
