"""Phase 22.14 browser checks: Review sections, ?focus=, the FD hero and grouped Accounts, at 360 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-review-sections.py [screenshot-dir]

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
PORT = 5198
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}


def tid(i):
    return f'00000000-0000-4000-8000-{i:012d}'


def item(kind, i, desc, **extra):
    base = {'kind': kind, 'id': tid(i), 'task_id': None, 'receipt_task_id': None, 'source': 'sms', 'confidence': '0.95',
            'low_confidence': False, 'created_at': f'2026-10-{i % 28 + 1:02d}T00:00:00Z', 'amount': '100.00', 'currency': 'INR',
            'date': '2026-10-04', 'description': desc, 'account_id': None, 'account_name': 'HDFC Savings', 'categories': [],
            'reason': None, 'reason_text': None, 'parsed': None, 'transaction': None, 'statement_import_id': None, 'origin': None}
    base.update(extra)
    return base


SUMMARY = {'id': '', 'date': '2026-10-04T00:00:00Z', 'description': '', 'total_amount': '100.00', 'currency': 'INR',
           'type': 'expense', 'status': 'pending_review', 'source_account_id': None, 'destination_account_id': None,
           'account_name': 'HDFC Savings', 'ai_source': 'sms', 'ai_confidence': '0.95', 'notes': None, 'tag_ids': [],
           'components': []}


def txitem(i, desc, **extra):
    return item('transaction', i, desc, transaction={**SUMMARY, 'id': tid(i), 'description': desc}, **extra)


IMPORT = '22222222-2222-4222-8222-222222222222'
PENDING = [
    item('unlinked', 1, 'No account one', reason='no_account', reason_text='No account', parsed={}),
    txitem(2, 'Swiggy new'),
    txitem(3, 'Statement row', statement_import_id=IMPORT, statement_label='HDFC statement'),
    txitem(4, 'Grouped sender read'),
    txitem(5, 'Zomato new'),
    item('fixed_deposit', 6, 'Fixed deposit HDFC', deposit={'id': tid(6), 'reason': 'x'}),
]
GROUPS = {'count': 1, 'ids': [tid(4)], 'groups': [
    {'key': 'sms:' + 'a' * 64, 'kind': 'sms', 'label': 'HDFCBK', 'count': 1, 'counts_for_trust': True,
     'ids': [tid(4)], 'samples': [{**SUMMARY, 'id': tid(4), 'description': 'Grouped sender read'}]}]}

FD = {'id': tid(50), 'account_id': tid(60), 'status': 'open', 'bank_name': 'HDFC', 'number_last4': '1234',
      'principal': '360000.00', 'start_date': '2026-10-04', 'maturity_date': '2027-10-04', 'maturity_amount': '380000.00',
      'rate': '7.0', 'period_text': None, 'maturity_instruction': None, 'renew': False, 'matures_in_days': 300,
      'source_account_id': None, 'source_account_name': None, 'funding_tx_id': tid(2), 'closure_pending': False,
      'interest_payout': False, 'can_undo_renew': False, 'can_reopen': False, 'funding_pending': True,
      'funding_review_key': f'transaction:{tid(2)}', 'closure_review_key': None}


def account(i, name, typ, balance, **extra):
    base = {'id': tid(i), 'name': name, 'type': typ, 'currency': 'INR', 'balance': balance, 'balance_in_default': balance,
            'opening_balance': '0', 'bank_name': None, 'last_four_digits': None, 'other_last_fours': [], 'client_id': None,
            'icon': None, 'is_active': True, 'holdings_value': None, 'deposit': None, 'recent_transactions': []}
    base.update(extra)
    return base


ACCOUNTS = [
    account(61, 'HDFC Savings', 'bank', '1000.00'),
    account(62, 'ICICI', 'bank', '500.00'),
    account(63, 'Card', 'credit_card', '-200.00'),
    account(64, 'Cash', 'cash', '50.00'),
    account(60, 'FD HDFC', 'deposit', '0.00', deposit=FD),
]


def handler(route, request):
    url = request.url.split('/api', 1)[1].split('?')[0]

    def j(body, status=200):
        route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

    if url == '/auth/me': return j(USER)
    if url == '/auth/config': return j({'allow_signup': False})
    if url == '/review/pending': return j(PENDING)
    if url == '/review/count': return j({'pending': len(PENDING)})
    if url == '/review/model-reads/groups': return j(GROUPS)
    if url == '/accounts': return j(ACCOUNTS)
    if url == f'/accounts/{tid(60)}': return j(ACCOUNTS[-1])
    return j([] if request.method == 'GET' else {})


def check(ok, what, results):
    results.append((ok, what))
    print(('PASS ' if ok else 'FAIL ') + what)


def in_view(page, key):
    return page.evaluate(
        """(key) => { const el = [...document.querySelectorAll('[data-review-key]')].find(e => e.dataset.reviewKey === key);
        if (!el) return false; const r = el.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight + 1; }""", key)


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

    def open_review(query=''):
        page.goto(URL + '/review' + query)
        page.wait_for_selector('.review-section')
        page.wait_for_timeout(900)

    open_review()
    heads = page.locator('.review-section__toggle').all_inner_texts()
    labels = [re.sub(r'\s+', ' ', h).strip() for h in heads]
    check([re.sub(r'^▾ ', '', x) for x in labels] == ['Needs account 1', 'Fixed deposits 1', 'New 2'], f'{tag}: sections in order with counts {labels}', results)
    page.screenshot(path=str(OUT / f'review-sections-{tag}.png'), full_page=True)

    # collapse and remember
    page.get_by_role('button', name=re.compile('^▾?\\s*New')).click()
    check(not page.get_by_text('Zomato new').is_visible(), f'{tag}: collapsing hides the cards', results)
    page.reload()
    page.wait_for_selector('.review-section')
    check(page.locator('.review-section__toggle[aria-expanded="false"]').count() == 1, f'{tag}: collapsed state is remembered', results)

    # focus inside a collapsed section
    open_review(f'?focus=transaction:{tid(5)}')
    page.wait_for_timeout(900)
    check(in_view(page, f'transaction:{tid(5)}'), f'{tag}: focus opens a collapsed section and scrolls to the item', results)
    check(page.evaluate("document.activeElement && document.activeElement.dataset.reviewKey") == f'transaction:{tid(5)}', f'{tag}: focus moves to the card', results)
    check(page.locator('.review-focus').count() == 1, f'{tag}: item is highlighted', results)
    check('focus=' not in page.url, f'{tag}: param removed', results)
    page.wait_for_timeout(3300)
    check(page.locator('.review-focus').count() == 0, f'{tag}: highlight fades', results)

    # focus inside a statement group
    open_review(f'?focus=transaction:{tid(3)}')
    page.wait_for_timeout(900)
    check(in_view(page, f'transaction:{tid(3)}'), f'{tag}: focus opens a statement group', results)

    # focus on a sender-group read
    open_review(f'?focus=transaction:{tid(4)}')
    page.wait_for_timeout(900)
    check(in_view(page, f'transaction:{tid(4)}'), f'{tag}: focus shows a card hidden in a sender group', results)

    # stale
    open_review(f'?focus=transaction:{tid(99)}')
    page.wait_for_timeout(300)
    check(page.get_by_text('That item is no longer waiting in Review.').count() >= 1, f'{tag}: stale focus toasts', results)

    # select all inside a section
    open_review()
    page.locator('.review-section__all input').first.check()
    page.wait_for_timeout(200)
    check(page.locator('.review-bulkbar').count() == 1, f'{tag}: select all in a section works', results)
    check(not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth'), f'{tag}: review has no horizontal overflow', results)

    # FD detail hero
    page.goto(URL + f'/accounts/{tid(60)}')
    page.wait_for_selector('.account-hero')
    hero = page.locator('.account-hero__balance').inner_text()
    check('3,60,000' in hero and 'Debit waiting in Review' in hero, f'{tag}: FD hero shows principal ({hero!r})', results)
    link = page.get_by_role('link', name='Go to it in Review')
    check(link.count() == 1 and f'focus=transaction%3A{tid(2)}' in (link.get_attribute('href') or ''), f'{tag}: deposit panel links to the item', results)

    # accounts sections
    page.goto(URL + '/accounts')
    page.wait_for_selector('.accounts-section')
    page.wait_for_timeout(900)  # the route fades in: judge it at rest
    heads = [re.sub(r'\s+', ' ', h).strip() for h in page.locator('.accounts-section__head').all_inner_texts()]
    check(len(heads) == 4 and heads[0].startswith('Bank accounts 2') and '1,500' in heads[0] and heads[1].startswith('Credit cards 1')
          and heads[2].startswith('Wallets and cash 1') and heads[3].startswith('Fixed deposits 1'), f'{tag}: accounts sections {heads}', results)
    page.screenshot(path=str(OUT / f'accounts-sections-{tag}.png'), full_page=True)
    check(not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth'), f'{tag}: accounts has no horizontal overflow', results)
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
            run(p, 360, 740, '360', results)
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
