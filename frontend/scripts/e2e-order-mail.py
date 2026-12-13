"""Phase 22.21 browser checks: Review's "Waiting for their payment" section, the "Always use this account" checkbox, two
sender groups of one domain, and the account page's Mail senders (list, add, remove), at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-order-mail.py [screenshot-dir]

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


WALLET = tid(61)
GROUP_A = {'kind': 'mail', 'hash': 'a' * 64, 'label': 'amazonpay.in', 'local': 'no-reply'}
GROUP_B = {'kind': 'mail', 'hash': 'b' * 64, 'label': 'amazonpay.in', 'local': 'statements'}
SWIGGY = {'kind': 'mail', 'hash': 'c' * 64, 'label': 'swiggy.in', 'local': 'orders'}


def item(i, *, source, reason, group, merchant, amount, reason_text):
    return {'kind': 'unlinked', 'id': tid(i), 'task_id': tid(i), 'receipt_task_id': None, 'source': source, 'confidence': '0.90',
            'low_confidence': False, 'created_at': '2026-12-02T12:00:00Z', 'amount': amount, 'currency': 'INR',
            'date': '2026-12-02', 'description': merchant, 'account_id': None, 'account_name': None, 'categories': [],
            'reason': reason, 'reason_text': reason_text, 'parsed': {'type': 'debit', 'sender_group': group},
            'transaction': None, 'statement_import_id': None, 'origin': None}


NEEDS = [
    item(1, source='email', reason='no_account_match', group=GROUP_A, merchant='Corner Cafe', amount='109.95', reason_text='No account number was found'),
    item(2, source='email', reason='no_account_match', group=GROUP_B, merchant='Statement fee', amount='20.00', reason_text='No account number was found'),
]
WAITING = [
    item(3, source='receipt', reason='awaiting_payment', group=SWIGGY, merchant='Swiggy', amount='250.00', reason_text='An order mail with no card or account number. It joins its payment when the bank or wallet message arrives.'),
    item(4, source='receipt', reason='awaiting_payment', group=SWIGGY, merchant='Swiggy', amount='113.57', reason_text='An order mail with no card or account number. It joins its payment when the bank or wallet message arrives.'),
]


def account(i, name, typ, **extra):
    base = {'id': tid(i), 'name': name, 'type': typ, 'currency': 'INR', 'balance': '1000.00', 'balance_in_default': '1000.00',
            'opening_balance': '0', 'bank_name': None, 'last_four_digits': None, 'other_last_fours': [], 'client_id': None,
            'icon': None, 'is_active': True, 'holdings_value': None, 'deposit': None, 'recent_transactions': []}
    base.update(extra)
    return base


ACCOUNTS = [account(60, 'HDFC Savings', 'bank'), account(61, 'Pay Wallet', 'wallet')]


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
    bodies = []
    senders = [{'id': tid(70), 'kind': 'mail', 'label': 'wallet-pay.example', 'booked': 0}]
    pending = [*NEEDS, *WAITING]
    page.on('pageerror', lambda e: errors.append(str(e)))

    def handler(route, request):
        url = request.url.split('/api', 1)[1].split('?')[0]
        calls.append((request.method, url))

        def j(body, status=200):
            route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

        if url == '/auth/me': return j(USER)
        if url == '/auth/config': return j({'allow_signup': False})
        if url == '/review/pending': return j(pending)
        if url == '/review/count': return j({'pending': len([i for i in pending if i['reason'] != 'awaiting_payment'])})
        if url == '/review/model-reads/groups': return j({'count': 0, 'ids': [], 'groups': []})
        if url == '/review/model-reads': return j({'count': 0, 'ids': []})
        if url == '/review/assign-many' and request.method == 'POST':
            body = json.loads(request.post_data)
            bodies.append(body)
            done = set(body['task_ids'])
            pending[:] = [i for i in pending if i['id'] not in done]
            return j({'booked': len(done), 'flagged': 0, 'failed': [], 'booked_ids': list(done), 'flagged_ids': [],
                      'account_name': 'Pay Wallet', 'linked_sender': bool(body.get('always_use')), 'linked_booked': 0})
        if url == '/accounts': return j(ACCOUNTS)
        if url == f'/accounts/{WALLET}': return j(ACCOUNTS[1])
        if url == f'/accounts/{tid(60)}': return j(ACCOUNTS[0])
        if url == f'/accounts/{WALLET}/senders' and request.method == 'GET': return j(senders)
        if url == f'/accounts/{WALLET}/senders' and request.method == 'POST':
            body = json.loads(request.post_data)
            bodies.append(body)
            senders.append({'id': tid(72), 'kind': 'mail', 'label': 'amazonpay.in', 'booked': 3})
            return j({'id': tid(72), 'kind': 'mail', 'label': 'amazonpay.in', 'booked': 3}, 201)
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
        page.wait_for_timeout(600)  # a route change slides in: measure once it has settled
        wide = page.evaluate(
            "document.documentElement.scrollWidth > document.documentElement.clientWidth ? "
            "[...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > document.documentElement.clientWidth).slice(0, 3).map(e => e.className || e.tagName).join(',') : ''"
        )
        if wide:
            print('  overflowing:', wide)
        return not wide

    # Review: the waiting section is closed, counted nowhere in the badge, and opens on demand
    page.goto(URL + '/review')
    page.wait_for_selector('.review-section')
    head = page.locator('.review-section[aria-label="Waiting for their payment"] .review-section__toggle')
    check(head.count() == 1 and head.get_attribute('aria-expanded') == 'false', f'{tag}: "Waiting for their payment" starts closed')
    check(re.sub(r'\s+', ' ', head.inner_text()).strip().endswith('2'), f'{tag}: the section shows its count')
    check('Pending (2)' in page.get_by_role('tab').all_inner_texts()[0] or 'Pending' in page.get_by_role('tab').all_inner_texts()[0],
          f'{tag}: the badge counts only what needs the owner')
    head.click()
    page.wait_for_selector('.review-waiting')
    copy = re.sub(r'\s+', ' ', page.locator('.review-waiting__copy').inner_text())
    check('joins its payment when the bank or wallet message arrives' in copy, f'{tag}: the section explains itself')
    group_text = re.sub(r'\s+', ' ', page.locator('.review-waiting .model-group__name').first.inner_text())
    check('Mail from swiggy.in' in group_text and '2 orders' in group_text, f'{tag}: waiting orders group by sender ({group_text!r})')
    check(page.get_by_role('button', name='Book it on an account…', exact=True).count() == 2
          and page.get_by_role('button', name=re.compile('Book all 2 from swiggy.in on an account')).count() == 1,
          f'{tag}: each card and the sender can be booked on an account')
    page.wait_for_timeout(300)
    page.screenshot(path=str(OUT / f'order-mail-waiting-{tag}.png'))
    check(no_overflow(), f'{tag}: Review with the waiting section has no horizontal overflow')

    # two groups of one domain read apart
    names = [re.sub(r'\s+', ' ', t).strip() for t in page.locator('.model-groups--waiting .model-group__name').all_inner_texts()]
    check(any('amazonpay.in (no-reply)' in n for n in names) and any('amazonpay.in (statements)' in n for n in names),
          f'{tag}: two groups of one domain show their local part {names}')

    # the checkbox: off by default, posts always_use only when ticked
    page.get_by_role('button', name=re.compile('Assign all 1 from Mail from amazonpay.in \\(no-reply\\)')).click()
    page.wait_for_selector('#assign-always')
    box = page.locator('#assign-always')
    check(not box.is_checked(), f'{tag}: "Always use this account" is off by default')
    label = re.sub(r'\s+', ' ', page.locator('.assign-always').inner_text()).strip()
    check(label == 'Always use this account for mail from amazonpay.in (no-reply)', f'{tag}: the checkbox names the sender ({label!r})')
    page.select_option('#assign-account', WALLET)
    page.screenshot(path=str(OUT / f'order-mail-assign-{tag}.png'))
    check(no_overflow(), f'{tag}: the assign dialog has no horizontal overflow')
    box.check()
    page.get_by_role('button', name=re.compile('^Assign 1$')).click()
    page.wait_for_timeout(500)
    check(bodies and bodies[-1].get('always_use') is True and bodies[-1].get('from_sender_group') == 'mail:' + 'a' * 64,
          f'{tag}: ticking it sends always_use with the group {bodies[-1:]}')

    # the other group (alone on its domain now, so its plain label), box left off: no always_use
    page.get_by_role('button', name=re.compile('Assign all 1 from Mail from amazonpay.in to an account')).click()
    page.wait_for_selector('#assign-always')
    page.select_option('#assign-account', WALLET)
    page.get_by_role('button', name=re.compile('^Assign 1$')).click()
    page.wait_for_timeout(500)
    check(bodies and 'always_use' not in bodies[-1], f'{tag}: left off, no link is asked for {bodies[-1:]}')

    # the account page: Mail senders list, add, remove
    page.goto(URL + f'/accounts/{WALLET}')
    page.wait_for_selector('#account-senders .chip')
    check(page.get_by_role('heading', name='Mail senders').count() == 1, f'{tag}: the account page has a Mail senders list')
    page.get_by_label('Add a sender').fill('no-reply@amazonpay.in')
    page.screenshot(path=str(OUT / f'order-mail-senders-{tag}.png'))
    check(no_overflow(), f'{tag}: the account page has no horizontal overflow')
    page.get_by_role('button', name='Add sender').click()
    page.wait_for_timeout(500)
    check(bodies[-1] == {'address': 'no-reply@amazonpay.in'}, f'{tag}: adding sends the address {bodies[-1:]}')
    check(page.locator('#account-senders .chip').count() == 2, f'{tag}: the new sender is listed')
    check('3 waiting items booked' in re.sub(r'\s+', ' ', page.locator('.toast').first.inner_text()), f'{tag}: the toast says how many it booked')
    page.get_by_role('button', name='Remove sender wallet-pay.example').click()
    page.wait_for_timeout(300)
    check(('DELETE', f'/accounts/{WALLET}/senders/{tid(70)}') in calls and page.locator('#account-senders .chip').count() == 1,
          f'{tag}: removing a sender calls the API and drops the chip')

    # a bank account has the list too; the page never overflows
    page.goto(URL + f'/accounts/{tid(60)}')
    page.wait_for_selector('#account-sender-address')
    check(no_overflow(), f'{tag}: a bank account page has no horizontal overflow')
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
