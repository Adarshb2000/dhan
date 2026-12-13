"""Phase 22.16 browser checks: the account form's linked senders and the Review "Always use" offer, at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-sender-links.py [screenshot-dir]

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
PORT = 5197
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}


def tid(i):
    return f'00000000-0000-4000-8000-{i:012d}'


WALLET = tid(61)
TASK = tid(5)
ITEM = {'kind': 'unlinked', 'id': TASK, 'task_id': TASK, 'receipt_task_id': None, 'source': 'email', 'confidence': '0.90',
        'low_confidence': False, 'created_at': '2026-12-02T12:00:00Z', 'amount': '109.95', 'currency': 'INR',
        'date': '2026-12-02', 'description': 'Corner Cafe Limited', 'account_id': None, 'account_name': None, 'categories': [],
        'reason': 'no_account_match', 'reason_text': 'No account number was found in the message',
        'parsed': {'type': 'debit', 'verified_sender': {'kind': 'mail', 'hash': 'a' * 64, 'label': 'wallet-pay.example'}},
        'transaction': None, 'statement_import_id': None, 'origin': None}


def account(i, name, typ, **extra):
    base = {'id': tid(i), 'name': name, 'type': typ, 'currency': 'INR', 'balance': '1000.00', 'balance_in_default': '1000.00',
            'opening_balance': '0', 'bank_name': None, 'last_four_digits': None, 'other_last_fours': [], 'client_id': None,
            'icon': None, 'is_active': True, 'holdings_value': None, 'deposit': None, 'recent_transactions': []}
    base.update(extra)
    return base


ACCOUNTS = [account(60, 'HDFC Savings', 'bank'), account(61, 'Pay Wallet', 'wallet')]
SENDERS = [{'id': tid(70), 'kind': 'mail', 'label': 'wallet-pay.example'}, {'id': tid(71), 'kind': 'sms', 'label': 'PAYWLT'}]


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
    calls = []
    senders = list(SENDERS)
    pending = [ITEM]
    page.on('pageerror', lambda e: errors.append(str(e)))

    def handler(route, request):
        url = request.url.split('/api', 1)[1].split('?')[0]
        calls.append((request.method, url))

        def j(body, status=200):
            route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

        if url == '/auth/me': return j(USER)
        if url == '/auth/config': return j({'allow_signup': False})
        if url == '/review/pending': return j(pending)
        if url == '/review/count': return j({'pending': len(pending)})
        if url == '/review/model-reads/groups': return j({'count': 0, 'ids': [], 'groups': []})
        if url == '/review/model-reads': return j({'count': 0, 'ids': []})
        if url == f'/review/tasks/{TASK}/create' and request.method == 'POST':
            pending.clear()
            return j({'task_id': TASK, 'transaction': None, 'evidence_id': None}, 201)
        if url == '/review/recheck': return j({'matched': 1})
        if url == '/accounts': return j(ACCOUNTS)
        if url == f'/accounts/{WALLET}': return j(ACCOUNTS[1])
        if url == f'/accounts/{WALLET}/senders' and request.method == 'GET': return j(senders)
        if url == f'/accounts/{WALLET}/senders' and request.method == 'POST':
            return j({'id': tid(72), 'kind': 'mail', 'label': 'wallet-pay.example'}, 201)
        if url.startswith(f'/accounts/{WALLET}/senders/') and request.method == 'DELETE':
            gone = url.rsplit('/', 1)[1]
            senders[:] = [s for s in senders if s['id'] != gone]
            return route.fulfill(status=204)
        return j([] if request.method == 'GET' else {})

    page.route(re.compile(rf'^{URL}/api/'), handler)

    def check(ok, what):
        results.append((ok, what))
        print(('PASS ' if ok else 'FAIL ') + what)

    def no_overflow():
        return not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth')

    # the account form lists the linked senders and removes one
    page.goto(URL + f'/accounts/{WALLET}')
    page.wait_for_selector('button:has-text("Edit")')
    page.get_by_role('button', name='Edit', exact=True).click()
    page.wait_for_selector('#account-senders')
    chips = [re.sub(r'\s+', ' ', t).strip() for t in page.locator('#account-senders .chip').all_inner_texts()]
    check(len(chips) == 2 and chips[0].startswith('Mail · wallet-pay.example') and chips[1].startswith('Text · PAYWLT'), f'{tag}: form lists linked senders {chips}')
    page.wait_for_timeout(400)
    page.screenshot(path=str(OUT / f'sender-links-form-{tag}.png'))
    check(no_overflow(), f'{tag}: account form has no horizontal overflow')
    page.get_by_role('button', name='Remove sender PAYWLT').click()
    page.wait_for_timeout(300)
    check(page.locator('#account-senders .chip').count() == 1 and ('DELETE', f'/accounts/{WALLET}/senders/{tid(71)}') in calls,
          f'{tag}: removing a sender calls the API and drops the chip')

    # Review: create from a Needs account item, then the offer
    page.goto(URL + '/review')
    page.wait_for_selector('.review-card')
    page.get_by_role('button', name='Create', exact=True).first.click()
    page.locator('select[id^="rc-acct-"]').select_option(WALLET)
    page.get_by_role('button', name='Create', exact=True).last.click()
    page.wait_for_selector('.toast__action')
    offer = page.locator('.toast').first.inner_text()
    check('Always use Pay Wallet for mail from wallet-pay.example?' in re.sub(r'\s+', ' ', offer), f'{tag}: the offer names the account and the sender ({offer!r})')
    check(not any(m == 'POST' and u.endswith('/senders') for m, u in calls), f'{tag}: nothing is linked before the click')
    page.screenshot(path=str(OUT / f'sender-links-offer-{tag}.png'))
    check(no_overflow(), f'{tag}: review with the offer has no horizontal overflow')
    page.locator('.toast__action').click()
    page.wait_for_timeout(500)
    check(('POST', f'/accounts/{WALLET}/senders') in calls and ('POST', '/review/recheck') in calls, f'{tag}: one click links the sender and checks Review again')
    check(not errors, f'{tag}: no page errors {errors[:2]}')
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
