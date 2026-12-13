"""Phase 22.17 browser checks: the Set balance flow and the Review warning, at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-set-balance.py [screenshot-dir]

Mocked API, its own vite dev server on a private port, Playwright's bundled Chromium only (see
e2e-review-groups.py for PLAYWRIGHT_CHROMIUM_PATH). Screenshots go under coverage/ by default.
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
PORT = 5196
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}


def tid(i):
    return f'00000000-0000-4000-8000-{i:012d}'


def account(i, name, typ, balance, **extra):
    base = {'id': tid(i), 'name': name, 'type': typ, 'currency': 'INR', 'balance': balance, 'balance_in_default': balance,
            'opening_balance': '0', 'bank_name': None, 'last_four_digits': None, 'other_last_fours': [], 'client_id': None,
            'icon': None, 'is_active': True, 'holdings_value': None, 'deposit': None, 'recent_transactions': []}
    base.update(extra)
    return base


ACCOUNTS = {
    tid(61): account(61, 'HDFC Savings', 'bank', '1000.00'),
    tid(63): account(63, 'Card', 'credit_card', '-200.00'),
    tid(64): account(64, 'Cash', 'cash', '50.00'),
}
PENDING = {tid(61): 2, tid(63): 0}
POSTS = []


def handler(route, request):
    url = request.url.split('/api', 1)[1].split('?')[0]

    def j(body, status=200):
        route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

    if url == '/auth/me': return j(USER)
    if url == '/auth/config': return j({'allow_signup': False})
    m = re.fullmatch(r'/accounts/([0-9a-f-]+)/set-balance', url)
    if m:
        acc = ACCOUNTS[m.group(1)]
        if request.method == 'POST':
            body = json.loads(request.post_data)
            POSTS.append((m.group(1), body['balance']))
            acc['balance'] = body['balance']
        return j({'balance': acc['balance'], 'pending_count': PENDING.get(m.group(1), 0)})
    m = re.fullmatch(r'/accounts/([0-9a-f-]+)', url)
    if m and m.group(1) in ACCOUNTS: return j(ACCOUNTS[m.group(1)])
    if url == '/accounts': return j(list(ACCOUNTS.values()))
    return j([] if request.method == 'GET' else {})


def check(ok, what, results):
    results.append((ok, what))
    print(('PASS ' if ok else 'FAIL ') + what)


def overflow(page):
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
    for acc in ACCOUNTS.values():
        acc['balance'] = {61: '1000.00', 63: '-200.00', 64: '50.00'}[int(acc['id'][-12:])]
    del POSTS[:]

    # a bank account with 2 items waiting in Review
    page.goto(URL + f'/accounts/{tid(61)}')
    page.wait_for_selector('.account-hero')
    page.wait_for_timeout(900)
    page.get_by_role('button', name='Set balance').click()
    page.wait_for_selector('.set-balance')
    check(page.get_by_label('Balance today').count() == 1, f'{tag}: bank asks for the balance today', results)
    page.get_by_label('Balance today').fill('1500')
    page.wait_for_timeout(200)
    panel = re.sub(r'\s+', ' ', page.locator('.set-balance').inner_text())
    check('Balance now ₹1,000.00' in panel and 'New balance ₹1,500.00' in panel and 'Difference +₹500.00' in panel,
          f'{tag}: shows now, new and difference ({panel[:120]!r})', results)
    check('2 items still wait in Review' in panel and 'Clear Review first for an exact figure' in panel, f'{tag}: pending warning', results)
    page.screenshot(path=str(OUT / f'set-balance-bank-{tag}.png'), full_page=True)
    check(not overflow(page), f'{tag}: no horizontal overflow with the panel open', results)
    page.get_by_role('button', name='Save balance').click()
    page.wait_for_timeout(500)
    check(POSTS == [(tid(61), '1500.00')], f'{tag}: posts the signed figure {POSTS}', results)
    check(page.locator('.set-balance').count() == 0, f'{tag}: panel closes after saving', results)
    check('1,500.00' in page.locator('.account-hero__balance').inner_text(), f'{tag}: hero shows the new balance', results)

    # a credit card: the amount owed, saved with a minus sign, no warning
    page.goto(URL + f'/accounts/{tid(63)}')
    page.wait_for_selector('.account-hero')
    page.wait_for_timeout(900)
    page.get_by_role('button', name='Set balance').click()
    page.get_by_label('Amount owed today').fill('4200.5')
    page.wait_for_timeout(200)
    panel = re.sub(r'\s+', ' ', page.locator('.set-balance').inner_text())
    check('New balance -₹4,200.50' in panel.replace('−', '-') and 'Review;' not in panel, f'{tag}: card shows the amount owed as a minus ({panel[:140]!r})', results)
    page.screenshot(path=str(OUT / f'set-balance-card-{tag}.png'), full_page=True)
    page.get_by_role('button', name='Save balance').click()
    page.wait_for_timeout(500)
    check(POSTS[-1] == (tid(63), '-4200.50'), f'{tag}: card posts a negative balance {POSTS[-1]}', results)

    # an overpaid card: "In credit" saves a plus balance
    page.get_by_role('button', name='Set balance').click()
    page.get_by_label('In credit (overpaid)').check()
    page.get_by_label('Amount in credit today').fill('3100')
    page.wait_for_timeout(200)
    panel = re.sub(r'\s+', ' ', page.locator('.set-balance').inner_text())
    check('New balance ₹3,100.00' in panel, f'{tag}: card in credit shows a plus balance ({panel[:140]!r})', results)
    check(not overflow(page), f'{tag}: no overflow with the owed / in credit choice', results)
    page.screenshot(path=str(OUT / f'set-balance-card-credit-{tag}.png'), full_page=True)
    page.get_by_role('button', name='Save balance').click()
    page.wait_for_timeout(500)
    check(POSTS[-1] == (tid(63), '3100.00'), f'{tag}: card in credit posts a positive balance {POSTS[-1]}', results)

    # cancel leaves things alone; a cash account has no action
    page.get_by_role('button', name='Set balance').click()
    page.get_by_role('button', name='Cancel').click()
    check(page.locator('.set-balance').count() == 0 and len(POSTS) == 3, f'{tag}: cancel posts nothing', results)
    page.goto(URL + f'/accounts/{tid(64)}')
    page.wait_for_selector('.account-hero')
    check(page.get_by_role('button', name='Set balance').count() == 0, f'{tag}: cash account has no Set balance', results)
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
            run(p, 390, 760, '390', results)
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
