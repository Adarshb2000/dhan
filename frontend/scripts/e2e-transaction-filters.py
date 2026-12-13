"""Phase 22.15 browser checks: Transactions date filters never drop silently, at 390 and 1280, with a mocked API.

Run from the repo root:

    python3 frontend/scripts/e2e-transaction-filters.py [screenshot-dir]

Screenshots go to coverage/e2e-shots (git-ignored) unless a directory is given.

It needs Playwright's own bundled Chromium, never the system Google Chrome. If the installed Playwright expects a
different bundled build than the one in the ms-playwright cache, point PLAYWRIGHT_CHROMIUM_PATH at that cache's
chrome-headless-shell / Chromium binary. A path outside a "ms-playwright" cache folder is refused.

It starts the vite dev server itself on a private port and stops it again. No backend: every /api call is mocked and
the requests the page makes to /transactions are recorded.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-shots')
PORT = 5197
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}
REQS = []


def handler(route, request):
    url = request.url.split('/api', 1)[1]
    path = url.split('?')[0]

    def j(body):
        route.fulfill(status=200, content_type='application/json', body=json.dumps(body))

    if path == '/auth/me': return j(USER)
    if path == '/auth/config': return j({'allow_signup': False})
    if path == '/transactions':
        REQS.append(url)
        return j({'items': [], 'total': 0, 'page': 1, 'per_page': 20, 'total_pages': 0})
    if path == '/review/count': return j({'pending': 0})
    return j([] if request.method == 'GET' else {})


def check(ok, what, results):
    results.append((ok, what))
    print(('PASS ' if ok else 'FAIL ') + what)


def last_month():
    today = datetime.now(ZoneInfo('Asia/Kolkata')).date()
    end = today.replace(day=1) - timedelta(days=1)
    return end.replace(day=1).isoformat(), end.isoformat()


def overflow(page):
    return page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth')


def run(p, width, height, tag, results):
    launch = {}
    if os.environ.get('PLAYWRIGHT_CHROMIUM_PATH'):
        launch['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_PATH']
        if 'ms-playwright' not in launch['executable_path']:
            sys.exit('PLAYWRIGHT_CHROMIUM_PATH must be inside a ms-playwright cache: only the bundled Chromium is used')
    browser = p.chromium.launch(**launch)
    ctx = browser.new_context(viewport={'width': width, 'height': height}, locale='en-IN', timezone_id='Asia/Kolkata')
    ctx.add_init_script(
        f"try {{ localStorage.setItem('paisa_token','t'); localStorage.setItem('paisa_onboarded_{UID}','1'); "
        f"localStorage.setItem('paisa_user', {json.dumps(json.dumps(USER))}) }} catch (e) {{}}"
    )
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.on('console', lambda m: m.type == 'error' and errors.append(m.text))
    page.route(re.compile(rf'^{URL}/api/'), handler)
    page.goto(URL + '/transactions')
    page.wait_for_timeout(1200)

    def open_panel():
        page.get_by_role('button', name=re.compile('^Filters')).click()

    def click_in(selector, how='center'):
        box = page.locator(selector).bounding_box()
        page.mouse.click(box['x'] + (box['width'] / 2 if how == 'center' else 20), box['y'] + box['height'] / 2)

    # 1. A half-typed date blocks Apply with the inline error; no request, panel stays open.
    REQS.clear()
    open_panel()
    check(page.locator('#filter-date-from').bounding_box()['width'] >= 150, f'{tag}: date box is at least 150px wide', results)
    click_in('#filter-date-from')
    page.keyboard.type('0110')  # day and month, no year: value stays '' but the box is not empty
    check(page.locator('#filter-date-from').input_value() == '', f'{tag}: a half-typed date reads empty (the old bug)', results)
    page.get_by_role('button', name='Apply').click()
    page.wait_for_timeout(500)
    err = page.locator('#filter-date-from-error')
    check(err.count() == 1 and 'Enter the full date, or clear it' in err.inner_text(), f'{tag}: inline error under the half-typed box', results)
    check(page.locator('.txn-filters__panel').count() == 1, f'{tag}: panel stays open', results)
    check(REQS == [], f'{tag}: no request sent for a half-typed date', results)
    page.screenshot(path=str(OUT / f'txn-filters-{tag}-partial.png'))

    # Finish the date: the error clears on its own and Apply works.
    click_in('#filter-date-from', 'left')
    page.keyboard.press('Control+a')
    page.locator('#filter-date-from').fill('2026-10-01')
    page.locator('#filter-date-to').fill('2026-10-31')
    check(page.locator('.txn-filters__error').count() == 0, f'{tag}: error clears once the date is whole', results)

    # 2. From after To is refused inline.
    page.locator('#filter-date-from').fill('2026-11-05')
    page.get_by_role('button', name='Apply').click()
    page.wait_for_timeout(300)
    err = page.locator('#filter-date-to-error')
    check(err.count() == 1 and 'To is before From' in err.inner_text(), f'{tag}: From after To is refused inline', results)
    check(REQS == [], f'{tag}: no request for an inverted range', results)

    # 3. A quick range sets both dates and sends both.
    page.get_by_role('button', name='Last month').click()
    want_from, want_to = last_month()
    check(
        page.locator('#filter-date-from').input_value() == want_from and page.locator('#filter-date-to').input_value() == want_to,
        f'{tag}: "Last month" fills both boxes with {want_from}..{want_to}', results,
    )
    REQS.clear()
    page.get_by_role('button', name='Apply').click()
    page.wait_for_timeout(700)
    check(any(f'date_from={want_from}' in r and f'date_to={want_to}' in r for r in REQS), f'{tag}: the request carries both dates {REQS[-1:]}', results)
    check(f'date_from={want_from}' in page.url and f'date_to={want_to}' in page.url, f'{tag}: the URL carries both dates', results)

    # 4. A chip shows the filter and removes it.
    chips = page.locator('.txn-chips .chip')
    check(chips.count() == 1 and '×' in chips.first.inner_text(), f'{tag}: one chip shows the range ({chips.first.inner_text()!r})', results)
    page.screenshot(path=str(OUT / f'txn-filters-{tag}-chip.png'))
    check(not overflow(page), f'{tag}: no horizontal overflow with a chip', results)

    # 5. Reload keeps the filters.
    REQS.clear()
    page.reload()
    page.wait_for_timeout(1200)
    check(page.locator('.txn-chips .chip').count() == 1, f'{tag}: chip is still there after a reload', results)
    check(any(f'date_from={want_from}' in r and f'date_to={want_to}' in r for r in REQS), f'{tag}: reload requests with both dates', results)

    # Add a type too: both are chips, the type alone survives removing the range.
    open_panel()
    page.locator('#filter-type').select_option('expense')
    page.get_by_role('button', name='Apply').click()
    page.wait_for_timeout(500)
    check(page.locator('.txn-chips .chip').count() == 2 and 'type=expense' in page.url, f'{tag}: type adds a second chip and a URL param', results)
    REQS.clear()
    page.locator('.txn-chips .chip').first.click()
    page.wait_for_timeout(600)
    check(page.locator('.txn-chips .chip').count() == 1 and 'date_from' not in page.url, f'{tag}: removing the date chip clears it from the URL', results)
    check(bool(REQS) and 'date_from' not in REQS[-1] and 'type=expense' in REQS[-1], f'{tag}: removing a chip re-runs the query {REQS[-1:]}', results)
    page.locator('.txn-chips .chip').first.click()
    page.wait_for_timeout(500)
    check(page.locator('.txn-chips').count() == 0 and '?' not in page.url, f'{tag}: last chip removed, no filters left', results)

    # 6. Quick range "All time" clears both dates.
    open_panel()
    page.get_by_role('button', name='This month').click()
    page.get_by_role('button', name='All time').click()
    check(page.locator('#filter-date-from').input_value() == '' and page.locator('#filter-date-to').input_value() == '', f'{tag}: "All time" clears both boxes', results)
    page.screenshot(path=str(OUT / f'txn-filters-{tag}-panel.png'))
    check(not overflow(page), f'{tag}: no horizontal overflow with the panel open', results)
    check(not errors, f'{tag}: no page errors {errors[:2]}', results)
    browser.close()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    server = subprocess.Popen(
        ['npx', 'vite', '--port', str(PORT), '--strictPort'], cwd=ROOT / 'frontend', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    results = []
    try:
        for _ in range(60):
            try:
                urllib.request.urlopen(URL, timeout=1)
                break
            except OSError:
                time.sleep(0.5)
        with sync_playwright() as p:
            run(p, 390, 844, '390', results)
            run(p, 1280, 900, '1280', results)
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        subprocess.run(['pkill', '-f', f'vite --port {PORT}'], check=False)
    failed = [w for ok, w in results if not ok]
    print(f'{len(results) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)


main()
