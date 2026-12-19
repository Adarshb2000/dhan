"""Phase 22.27 browser checks: several documents of one purchase on one card, its sources, Separate, One purchase, and a late
mail whose payment already carries a like one, at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-purchase-group.py [screenshot-dir]

Mocked API, its own vite dev server on port 5203, Playwright's bundled Chromium only (see e2e-review-groups.py for
PLAYWRIGHT_CHROMIUM_PATH). Screenshots go under coverage/ by default.
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-purchase-group')
PORT = 5203
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}


def tid(i):
    return f'00000000-0000-4000-8000-{i:012d}'


def summary(i, desc, amount):
    return {'id': tid(i), 'date': '2026-10-04T15:20:00Z', 'description': desc, 'total_amount': amount, 'currency': 'INR',
            'type': 'expense', 'status': 'confirmed', 'source_account_id': None, 'destination_account_id': None,
            'account_name': 'HDFC Savings', 'ai_source': 'sms', 'ai_confidence': '0.95', 'notes': None, 'tag_ids': [],
            'components': [{'category_id': tid(90), 'category_name': 'Groceries', 'amount': amount, 'description': None}]}


def member(i, source, name, amount='308.00'):
    return {'task_id': tid(i), 'source': source, 'description': name, 'amount': amount, 'currency': 'INR', 'date': '2026-12-18',
            'receipt_task_id': None, 'origin': None}


def card(i, store, amount, *, group=None, merge=None):
    return {
        'kind': 'potential_match' if merge else 'unlinked', 'id': tid(i), 'task_id': tid(i), 'receipt_task_id': tid(i),
        'source': 'receipt', 'confidence': '0.95', 'low_confidence': False, 'created_at': '2026-12-19T06:00:00Z', 'amount': amount,
        'currency': 'INR', 'date': '2026-12-18', 'description': store, 'account_id': None, 'account_name': None,
        'categories': ['Dining out'], 'reason': None if merge else 'no_account',
        'reason_text': None if merge else 'No account could be identified for this receipt.', 'statement_import_id': None, 'origin': None,
        'parsed': {'total_amount': amount, **({'merge': {'merged': False, 'tie': False, 'has_splits': False, 'diff': '0.00', 'day_gap': 0, **merge}} if merge else {})},
        'transaction': {**summary(i + 100, store.upper(), amount), 'date': '2026-12-18T15:27:00Z'} if merge else None,
        'group': group,
    }


EAT = {'sure': True, 'members': [member(11, 'order_mail', 'EatClub'), member(12, 'email', 'EatClub invoice for a rather long order title that has to wrap')]}
RIDE = {'sure': False, 'members': [member(21, 'order_mail', 'Uber', '181.86')]}
PENDING = [
    card(1, 'EatClub', '308.00', group=EAT),
    card(2, 'Uber', '181.86', group=RIDE, merge={'why_code': 'no_printed_time', 'tie': True}),
    card(3, 'Corner Books', '99.00', merge={'why_code': 'same_purchase', 'same_purchase': True}),
]
ACCOUNTS = [{'id': tid(80), 'name': 'HDFC Savings', 'type': 'bank', 'currency': 'INR', 'is_active': True, 'is_system': False,
             'current_balance': '1000.00', 'opening_balance': '0.00', 'last_four_digits': '1234', 'other_last_fours': []}]


def make_handler(state):
    def handler(route, request):
        url = request.url.split('/api', 1)[1].split('?')[0]

        def j(body, status=200):
            route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

        if url == '/auth/me': return j(USER)
        if url == '/auth/config': return j({'allow_signup': False})
        if url == '/review/pending': return j(state['pending'])
        if url == '/review/count': return j({'pending': len(state['pending'])})
        if url == '/review/model-reads/groups': return j({'count': 0, 'ids': [], 'groups': []})
        if url == '/review/auto-added': return j(state['added'])
        if url == f'/review/tasks/{tid(11)}/separate':
            state['separate'] = True
            first = {**PENDING[0], 'group': {'sure': True, 'members': EAT['members'][1:]}}
            state['pending'] = [first, card(11, 'EatClub order', '308.00'), *state['pending'][1:]]
            return route.fulfill(status=204, body='')
        if url == f'/review/tasks/{tid(2)}/same-purchase':
            state['same'] = json.loads(request.post_data or '{}')
            state['pending'] = [{**i, 'group': {**RIDE, 'sure': True}, 'parsed': {**i['parsed'], 'merge': {**i['parsed']['merge'], 'tie': False}}}
                                if i['task_id'] == tid(2) else i for i in state['pending']]
            return route.fulfill(status=204, body='')
        if url == '/accounts': return j(ACCOUNTS)
        return j([] if request.method == 'GET' else {})
    return handler


def check(ok, what, results):
    results.append((ok, what))
    print(('PASS ' if ok else 'FAIL ') + what)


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
    state = {'pending': list(PENDING), 'added': []}
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route(re.compile(rf'^{URL}/api/'), make_handler(state))

    page.goto(URL + '/review')
    page.wait_for_selector('.review-section')
    page.wait_for_timeout(900)

    wide = 'document.documentElement.scrollWidth > document.documentElement.clientWidth'
    groups = page.locator('.review-purchase')
    check(groups.count() == 2, f'{tag}: two grouped cards', results)
    sure = groups.filter(has_text='The same purchase as 2 other items')
    check(sure.count() == 1 and sure.locator('li').count() == 2, f'{tag}: the sure group lists its sources', results)
    check(page.get_by_text('Is this one purchase or 2?').count() == 1, f'{tag}: the unsure pair is asked about', results)
    one = page.get_by_role('button', name='One purchase')
    check(one.count() == 1, f'{tag}: one question to answer', results)
    check(page.get_by_role('button', name=re.compile('Merge all with one candidate')).count() == 0, f'{tag}: neither is offered to Merge all', results)
    check(page.get_by_role('button', name='Same purchase', exact=True).count() == 1, f'{tag}: the late mail asks', results)
    heights = [b.bounding_box()['height'] for b in page.locator('.review-purchase__separate').all()]
    check(all(h >= 44 for h in heights), f'{tag}: Separate is easy to tap {heights}', results)
    check(not page.evaluate(wide), f'{tag}: no horizontal overflow', results)
    page.screenshot(path=str(OUT / f'review-{tag}.png'), full_page=True)

    one.click()
    page.wait_for_timeout(900)
    check(sorted((state.get('same') or {}).get('task_ids', [])) == [tid(2), tid(21)], f'{tag}: One purchase sends what was shown', results)
    check(page.get_by_role('button', name='Merge', exact=True).count() == 1, f'{tag}: then it can be merged', results)
    page.get_by_role('button', name='Separate order mail EatClub').click()
    page.wait_for_timeout(900)
    check(state.get('separate') is True and page.get_by_text('EatClub order').count() >= 1, f'{tag}: Separate gives it its own card', results)
    check(not page.evaluate(wide), f'{tag}: no horizontal overflow after', results)
    page.screenshot(path=str(OUT / f'after-{tag}.png'), full_page=True)
    check(not errors, f'{tag}: no page errors {errors[:2]}', results)
    browser.close()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    server = subprocess.Popen(
        ['npx', 'vite', '--port', str(PORT), '--strictPort'], cwd=ROOT / 'frontend', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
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
        os.killpg(server.pid, signal.SIGTERM)  # npx and the vite it started, nothing else
        server.wait(timeout=10)
    failed = [w for ok, w in results if not ok]
    print(f'{len(results) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)


main()
