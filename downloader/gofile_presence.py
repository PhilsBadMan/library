"""Normal public-page checks only. No Premium APIs or anti-bot workarounds."""
import json
import re
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit


_BLOCKED = re.compile(r'captcha|verify (?:that )?you are human|access denied|rate limit|password.required|temporarily unavailable', re.I)


def classify(text, filename, downloadable=False):
    if _BLOCKED.search(text):
        return 'unknown'
    if filename in text and downloadable:
        return 'present'
    if re.search(r'\b(?:this content does not exist|content not found|file not found|this file has been deleted|this folder does not exist)\b',text,re.I):
        return 'missing'
    return 'unknown'


def _frozen_id(payload, code, filename):
    """Identify only a unique frozen file in the complete, public share."""
    if not isinstance(payload, dict) or payload.get('status') != 'ok':
        return None
    folder = payload.get('data')
    meta = payload.get('metadata', {})
    if not isinstance(folder, dict) or not isinstance(meta, dict):
        return None
    parent = folder.get('id')
    items = folder.get('children')
    if (not isinstance(parent, str) or not parent or folder.get('type') != 'folder'
            or folder.get('code') != code or folder.get('public') is not True
            or folder.get('canAccess') is not True or not isinstance(items, dict)
            or folder.get('childrenCount') != len(items) or meta.get('hasNextPage')
            or meta.get('totalCount', len(items)) != len(items)
            or meta.get('page', 1) != 1 or meta.get('totalPages', 1) != 1):
        return None
    match = None
    for key, item in items.items():
        if not isinstance(item, dict):
            return None
        if item.get('name') != filename:
            continue
        if (match is not None or not isinstance(key, str) or not key or item.get('id') != key
                or item.get('type') != 'file' or item.get('parentFolder') != parent
                or item.get('canAccess') is not True or item.get('isFrozen') is not True):
            return None
        match = (parent, key)
    return match


class _FolderWatch:
    """Observe only the page's own listing. A page retry supersedes an earlier request."""
    def __init__(self, page, url, filename):
        self.code = urlsplit(url).path.split('/')[-1]
        self.filename = filename
        self.pending = self.frozen = None
        page.on('request', self._start)
        page.on('requestfinished', self._finish)
        page.on('requestfailed', self._failed)

    def _start(self, request):
        if request.method == 'GET' and request.url.partition('?')[0] == 'https://api.gofile.io/contents/' + self.code:
            self.pending, self.frozen = request, None

    def _failed(self, request):
        if request is self.pending:
            self.pending = None

    def _finish(self, request):
        if request is not self.pending:
            return
        frozen = None
        try:
            response = request.response()
            if request.redirected_from is None and response.status == 200:
                frozen = _frozen_id(response.json(), self.code, self.filename)
        except Exception:
            # Optional evidence only. Do not expose response data or browser errors.
            pass
        if request is self.pending:
            self.pending, self.frozen = None, frozen


def _observe(page, url, filename):
    watch = _FolderWatch(page, url, filename)
    response = page.goto(url, wait_until='domcontentloaded', timeout=30000)
    if not response or response.status >= 500:
        return 'unknown', None
    # Give the page a chance to start its listing, then poll through slow
    # responses and delayed error messages within the existing time budget.
    for _ in range(15):
        page.wait_for_timeout(1000)
        text = page.locator('body').inner_text(timeout=3000)
        downloadable = page.get_by_role('button', name='Download', exact=True).count() > 0
        if urlsplit(page.url)[:3] != urlsplit(url)[:3]:
            return 'unknown', None
        if watch.pending is not None:
            continue
        if watch.frozen and response.status == 200 and not _BLOCKED.search(text):
            return 'cold', watch.frozen
        result = classify(text, filename, downloadable)
        if result != 'unknown':
            return result, None
    return 'unknown', None


def check_page(url, filename):
    p=urlsplit(url)
    if p.scheme!='https' or p.netloc!='gofile.io' or not re.fullmatch(r'/d/[A-Za-z0-9_-]+',p.path) or p.query or p.fragment:
        return 'unknown'
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as playwright:
            # Imports never need Chromium. Delivery installs it only when a
            # previous Gofile page actually needs a browser presence check.
            if not Path(playwright.chromium.executable_path).is_file():
                subprocess.run([sys.executable,'-m','playwright','install','--with-deps','chromium'],
                               check=True,timeout=600)
            browser=playwright.chromium.launch(headless=True)
            context=browser.new_context(accept_downloads=False)
            page = context.new_page()
            first = _observe(page, url, filename)
            result = first[0]
            if result in ('cold', 'missing'):
                page.wait_for_timeout(2000)
                second = _observe(context.new_page(), url, filename)
                if first != second:
                    result = 'present' if second[0] == 'present' else 'unknown'
                elif result == 'cold':
                    print(json.dumps({'event': 'archive.gofile_cold_storage'}), flush=True)
                    result = 'missing'  # Unavailable for delivery, not necessarily deleted.
            context.close();browser.close();return result
    except Exception:
        return 'unknown'


def download_page(url, filename, destination, expected_bytes):
    """Download only through the normal public page; ambiguity and challenges stop recovery."""
    p=urlsplit(url)
    if p.scheme!='https' or p.netloc!='gofile.io' or not re.fullmatch(r'/d/[A-Za-z0-9_-]+',p.path) or p.query or p.fragment:
        raise RuntimeError('podcast_previous_archive_unavailable')
    if type(expected_bytes) is not int or not 0<expected_bytes<=20*1024**3:raise RuntimeError('resource_limit')
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            subprocess.run([sys.executable,'-m','playwright','install','--with-deps','chromium'],check=True,timeout=600)
        browser=playwright.chromium.launch(headless=True)
        context=browser.new_context(accept_downloads=True)
        try:
            page=context.new_page()
            watch = _FolderWatch(page, url, filename)
            response=page.goto(url,wait_until='domcontentloaded',timeout=30000)
            if not response or response.status>=400:raise RuntimeError('podcast_previous_archive_unavailable')
            page.get_by_text(filename,exact=True).wait_for(timeout=30000)
            buttons=page.get_by_role('button',name='Download',exact=True)
            for _ in range(15):
                page.wait_for_timeout(1000)
                if watch.pending is None:
                    break
            text = page.locator('body').inner_text()
            if (buttons.count() != 1 or watch.pending or watch.frozen or urlsplit(page.url)[:3] != p[:3]
                    or classify(text, filename, True) != 'present'):
                raise RuntimeError('podcast_previous_archive_unavailable')
            with page.expect_download(timeout=600000) as pending:buttons.click()
            download=pending.value
            if download.suggested_filename!=filename:raise RuntimeError('podcast_previous_archive_unavailable')
            target=urlsplit(download.url)
            if target.scheme!='https' or (target.hostname!='gofile.io' and not (target.hostname or '').endswith('.gofile.io')) or target.username or target.password or target.port:raise RuntimeError('podcast_previous_archive_unavailable')
            direct=download.url;download.cancel()
            from runner import stream_file
            stream_file(direct,destination,maximum=expected_bytes,allowed={'application/x-7z-compressed','application/octet-stream','binary/octet-stream'},attempts=1)
            if destination.stat().st_size!=expected_bytes:raise RuntimeError('verification_failed')
        finally:
            context.close();browser.close()
