"""Phase 22.18 browser checks: assign many Needs account items to an account, at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-assign-many.py [screenshot-dir]

Mocked API, its own vite dev server on a private port, Playwright's bundled Chromium only (see
e2e-review-groups.py for PLAYWRIGHT_CHROMIUM_PATH).
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-shots')
PORT = 5195
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}
GROUP = {'kind': 'mail', 'hash': 'a' * 64, 'label': 'wallet-pay.example'}
KEY = 'mail:' + 'a' * 64


def tid(i):
    return f'00000000-0000-4000-8000-{i:012d}'


def unlinked(i, desc, group=GROUP, source='email'):
    parsed = {'sender_group': group} if group else {}
    return {'kind': 'unlinked', 'id': tid(i), 'task_id': tid(i), 'receipt_task_id': None, 'source': source, 'confidence': '0.9',
            'low_confidence': False, 'created_at': f'2026-10-{i % 28 + 1:02d}T00:00:00Z', 'amount': '100.00', 'currency': 'INR',
            'date': '2026-10-04', 'description': desc, 'account_id': None, 'account_name': None, 'categories': [],
            'reason': 'no_account_match', 'reason_text': 'No account matched', 'parsed': parsed, 'transaction': None,
            'statement_import_id': None, 'origin': None}


PENDING = [unlinked(1, 'Corner Cafe'), unlinked(2, 'Zomato order'), unlinked(3, 'Pizza Place'),
           unlinked(4, 'Bank text', group=None, source='sms')]


def account(i, name, typ):
    return {'id': tid(i), 'name': name, 'type': typ, 'currency': 'INR', 'balance': '0', 'balance_in_default': '0',
            'opening_balance': '0', 'bank_name': None, 'last_four_digits': None, 'other_last_fours': [], 'client_id': None,
            'icon': None, 'is_active': True, 'holdings_value': None, 'deposit': None, 'recent_transactions': []}


ACCOUNTS = [account(61, 'Pay Wallet', 'wallet'), account(62, 'ICICI', 'bank'), account(64, 'Cash', 'cash')]
CALLS = []


def handler(route, request):
    url = request.url.split('/api', 1)[1].split('?')[0]

    def j(body, status=200):
        route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

    if url == '/auth/me': return j(USER)
    if url == '/auth/config': return j({'allow_signup': False})
    if url == '/review/pending': return j(PENDING)
    if url == '/review/count': return j({'pending': len(PENDING)})
    if url == '/review/model-reads/groups': return j({'count': 0, 'ids': [], 'groups': []})
    if url == '/accounts': return j(ACCOUNTS)
    if url == '/review/assign-many':
        body = json.loads(request.post_data)
        CALLS.append(body)
        n = len(body['task_ids'])
        return j({'booked': n, 'flagged': 1, 'failed': [], 'booked_ids': body['task_ids'], 'flagged_ids': body['task_ids'][:1],
                  'account_name': 'Pay Wallet'})
    return j([] if request.method == 'GET' else {})


def check(ok, what, results):
    results.append((ok, what))
    print(('PASS ' if ok else 'FAIL ') + what)


def overflows(page):
    return page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth')


def run(p, width, height, tag, results):
    launch = {}
    if os.environ.get('PLAYWRIGHT_CHROMIUM_PATH'):
        launch['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_PATH']
        if 'ms-playwright' not in launch['executable_path']:
            sys.exit('PLAYWRIGHT_CHROMIUM_PATH must be inside a ms-playwright cache: only the bundled Chromium is used')
    browser = p.chromium.launch(**launch)
    ctx = browser.new_context(viewport={'width': width, 'height': height})
    ctx.add_init_script(
        f"localStorage.setItem('paisa_token','t'); localStorage.setItem('paisa_onboarded_{UID}','1'); "
        f"localStorage.setItem('paisa_user', {json.dumps(json.dumps(USER))});"
    )
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route(re.compile(rf'^{URL}/api/'), handler)

    def open_review():
        page.goto(URL + '/review')
        page.wait_for_selector('.review-section')
        page.wait_for_timeout(900)

    # select two items, Assign to account, summary toast
    CALLS.clear()
    open_review()
    check(page.get_by_role('button', name='Assign to account…').count() == 0, f'{tag}: no toolbar button before a selection', results)
    page.get_by_label('Select Corner Cafe').check()
    page.get_by_label('Select Zomato order').check()
    page.get_by_role('button', name='Assign to account…').click()
    page.wait_for_selector('.modal, [role="dialog"]')
    options = page.locator('#assign-account option').all_inner_texts()
    check(options == ['Choose an account', 'Pay Wallet', 'ICICI'], f'{tag}: picker lists wallet, bank, card accounts only {options}', results)
    check(page.get_by_role('button', name='Assign 2').is_disabled(), f'{tag}: Assign waits for an account', results)
    page.screenshot(path=str(OUT / f'assign-many-modal-{tag}.png'), full_page=True)
    page.select_option('#assign-account', label='Pay Wallet')
    page.get_by_role('button', name='Assign 2').click()
    page.wait_for_selector('text=2 booked to Pay Wallet')
    toast = page.get_by_text(re.compile('2 booked to Pay Wallet')).first.inner_text()
    check('1 may be duplicates' in toast, f'{tag}: summary toast {toast!r}', results)
    check(len(CALLS) == 1 and CALLS[0]['account_id'] == tid(61) and len(CALLS[0]['task_ids']) == 2 and 'from_sender_group' not in CALLS[0],
          f'{tag}: selection sends ids without a sender group', results)
    page.screenshot(path=str(OUT / f'assign-many-toast-{tag}.png'), full_page=True)
    check(not overflows(page), f'{tag}: no horizontal overflow after the toast', results)

    # the sender group "Assign all"
    CALLS.clear()
    open_review()
    button = page.get_by_role('button', name=re.compile('Assign all 3 from Mail from wallet-pay.example'))
    check(button.count() == 1, f'{tag}: sender group has Assign all to account', results)
    page.screenshot(path=str(OUT / f'assign-many-group-{tag}.png'), full_page=True)
    check(not overflows(page), f'{tag}: no horizontal overflow with the sender group', results)
    button.click()
    page.wait_for_selector('#assign-account')
    page.select_option('#assign-account', label='ICICI')
    page.get_by_role('button', name='Assign 3').click()
    page.wait_for_selector('text=3 booked to Pay Wallet')
    check(len(CALLS) == 1 and CALLS[0]['from_sender_group'] == KEY and len(CALLS[0]['task_ids']) == 3,
          f'{tag}: group sends from_sender_group and its 3 ids', results)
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
            run(p, 390, 800, '390', results)
            run(p, 1280, 800, '1280', results)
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
