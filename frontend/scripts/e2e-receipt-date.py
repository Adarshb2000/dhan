"""Phase 22.26 browser checks: the line about a doubtful receipt date, a match whose date disagrees with the payment (left
out of Merge all), the hint and result of "Check Review again", and the date sent by Create, at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-receipt-date.py [screenshot-dir]

Mocked API, its own vite dev server on port 5197, Playwright's bundled Chromium only (see e2e-review-groups.py for
PLAYWRIGHT_CHROMIUM_PATH). Screenshots go under coverage/ by default.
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
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-receipt-date')
PORT = 5197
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


FAR = 'The date may be misread: it is 314 days before you added this receipt. Check it on the receipt.'
NONE_READ = 'No date could be read from the receipt, so the day you added it is shown.'


def receipt(i, store, *, date, note=None, merge=None, reason=None):
    return {
        'kind': 'potential_match' if merge else 'unlinked', 'id': tid(i), 'task_id': tid(i), 'receipt_task_id': tid(i),
        'source': 'receipt', 'confidence': '0.9', 'low_confidence': False, 'created_at': '2026-12-19T06:00:00Z', 'amount': '429.00',
        'currency': 'INR', 'date': date, 'date_note': note, 'description': store, 'account_id': None, 'account_name': None,
        'categories': ['Healthcare'], 'reason': reason, 'reason_text': reason and 'No account could be identified for this receipt.',
        'statement_import_id': None, 'origin': None,
        'parsed': {'total_amount': '429.00', **({'merge': {'merged': False, 'tie': False, 'has_splits': False, 'diff': '0.00', **merge}} if merge else {})},
        'transaction': {**summary(i + 100, store.upper(), '429.00'), 'date': '2026-12-18T15:27:00Z'} if merge else None,
    }


PENDING = [
    receipt(1, 'Asha Medicos', date='2026-02-08', note=FAR, merge={'why_code': 'date_disagrees', 'date_disagrees': True, 'day_gap': 313}),
    receipt(2, 'Corner Books', date='2026-12-18', merge={'why_code': 'no_printed_time', 'day_gap': 0}),
    receipt(3, 'Blue Hardware', date='2026-12-19', note=NONE_READ, reason='no_account'),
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
        if url == '/review/recheck':
            state['rechecked'] = True
            return j({'matched': 0})
        if url == f'/review/tasks/{tid(3)}/create':
            state['create'] = json.loads(request.post_data or '{}')
            return j({'task_id': tid(3), 'transaction': summary(3, 'Blue Hardware', '429.00')}, 201)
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

    notes = [re.sub(r'\s+', ' ', t).strip() for t in page.locator('[data-testid="date-note"]').all_inner_texts()]
    check(sorted(notes) == sorted([FAR, NONE_READ]), f'{tag}: only the two doubtful dates say so {notes}', results)
    gaps = page.locator('[data-testid="match-gap"]').all_inner_texts()
    check(any('313 days after the receipt' in g for g in gaps), f'{tag}: the disagreeing days are shown {gaps}', results)
    button = page.get_by_role('button', name=re.compile(r'Merge all with one candidate'))
    check(button.count() == 1 and '(1)' in button.inner_text(), f'{tag}: Merge all leaves the disagreeing date out', results)
    check(page.get_by_text('Check again to match receipts and order mails with their payments').count() == 1, f'{tag}: the hint names receipts', results)
    check(not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth'), f'{tag}: no horizontal overflow', results)
    page.screenshot(path=str(OUT / f'review-{tag}.png'), full_page=True)
    button.click()
    page.wait_for_selector('text=Merge all with one candidate?')
    dialog = page.locator('.modal, [role="dialog"]').first
    check('whose date disagrees with the payment, are left for you' in dialog.inner_text(), f'{tag}: the confirmation says what is left', results)
    page.wait_for_timeout(500)  # the sheet slides in
    page.screenshot(path=str(OUT / f'merge-all-{tag}.png'))
    dialog.get_by_role('button', name='Cancel').click()
    page.get_by_role('button', name='Check Review again').click()
    page.wait_for_timeout(700)
    check(state.get('rechecked') is True, f'{tag}: Check Review again calls the server', results)

    page.get_by_role('button', name=re.compile(r'^Create')).first.click()
    page.locator(f'#rc-date-{tid(3)}').wait_for()
    page.locator(f'#rc-date-{tid(3)}').fill('2026-12-18')
    page.screenshot(path=str(OUT / f'create-{tag}.png'), full_page=True)
    form = page.locator('.review-card__create')
    form.locator(f'#rc-acct-{tid(3)}').select_option(tid(80))
    form.get_by_role('button', name='Create').click()
    page.wait_for_timeout(700)
    sent = (state.get('create') or {}).get('overrides', {}).get('date')
    check(sent == '2026-12-18T00:00:00', f'{tag}: the corrected date is sent ({sent})', results)
    check(not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth'), f'{tag}: no horizontal overflow after', results)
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
