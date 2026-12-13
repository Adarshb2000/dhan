"""Phase 22.19 browser checks: the difference line on a possible match, Merge all (confirmation and result), and the
auto-merged wallet pair under "Added automatically", at 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-receipt-matching.py [screenshot-dir]

Mocked API, its own vite dev server on port 5194, Playwright's bundled Chromium only (see e2e-review-groups.py for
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
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-receipt-matching')
PORT = 5194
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


def potential(i, store, receipt_total, paid, *, diff, day_gap, tie=False):
    return {
        'kind': 'potential_match', 'id': tid(i), 'task_id': tid(i), 'receipt_task_id': tid(i), 'source': 'receipt',
        'confidence': '0.9', 'low_confidence': False, 'created_at': f'2026-10-{i % 28 + 1:02d}T00:00:00Z', 'amount': receipt_total,
        'currency': 'INR', 'date': '2026-10-04', 'description': store, 'account_id': None, 'account_name': None,
        'categories': [], 'reason': None, 'reason_text': None, 'statement_import_id': None, 'origin': None,
        'parsed': {'merge': {'merged': False, 'tie': tie, 'has_splits': False, 'diff': diff, 'day_gap': day_gap}},
        'transaction': summary(i + 100, 'Bank debit', paid),
    }


PENDING = [
    potential(1, 'Corner Cafe', '113.57', '114.00', diff='0.43', day_gap=0),
    potential(2, 'Fresh Mart', '250.00', '250.00', diff='0.00', day_gap=1),
    potential(3, 'Tied Store', '520.00', '521.00', diff='1.00', day_gap=0, tie=True),
]

WALLET_PAIR = {
    'transaction': {**summary(7, 'Corner Cafe Limited', '109.95'), 'ai_source': 'sms'}, 'sender_label': None,
    'reason': 'Merged by itself: One of the two came from a linked sender (a wallet) and the other from a card.',
    'added_at': '2026-10-04T12:00:00Z', 'can_undo': True, 'note': None, 'origin': None, 'kind': 'wallet_pair',
    'evidence_id': tid(70),
}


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
        if url == '/review/merge-many':
            body = json.loads(request.post_data or '{}')
            state['merge_body'] = body
            ids = [i for i in body['task_ids']]
            state['pending'] = [p for p in state['pending'] if p['task_id'] not in ids]
            return j({'merged': len(ids), 'merged_ids': ids, 'skipped': 0, 'skipped_ids': [], 'failed': []})
        if url == f'/review/duplicates/{tid(70)}/undo':
            state['added'] = []
            state['undone'] = True
            return j({'task_id': None, 'transaction': summary(7, 'x', '109.95')})
        if url == '/accounts': return j([])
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
    state = {'pending': list(PENDING), 'added': [WALLET_PAIR]}
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route(re.compile(rf'^{URL}/api/'), make_handler(state))

    page.goto(URL + '/review')
    page.wait_for_selector('.review-section')
    page.wait_for_timeout(900)

    gaps = [re.sub(r'\s+', ' ', t).strip() for t in page.locator('[data-testid="match-gap"]').all_inner_texts()]
    check(any('Receipt' in g and '113.57' in g and '114.00' in g and '0.43 more' in g for g in gaps), f'{tag}: the amount difference line {gaps}', results)
    check(any('1 day after the receipt' in g for g in gaps), f'{tag}: the day gap line {gaps}', results)
    page.screenshot(path=str(OUT / f'matches-{tag}.png'), full_page=True)

    button = page.get_by_role('button', name=re.compile(r'Merge all with one candidate'))
    check(button.count() == 1 and '(2)' in button.inner_text(), f'{tag}: Merge all counts only single-candidate items ({button.inner_text()!r})', results)
    check(not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth'), f'{tag}: no horizontal overflow', results)
    button.click()
    page.wait_for_selector('text=Merge all with one candidate?')
    check('2 possible matches will merge' in page.locator('.modal, [role="dialog"]').first.inner_text(), f'{tag}: the confirmation says how many will merge', results)
    page.screenshot(path=str(OUT / f'merge-all-confirm-{tag}.png'))
    page.get_by_role('button', name='Merge 2').click()
    page.wait_for_timeout(900)
    check(state.get('merge_body', {}).get('task_ids') == [tid(1), tid(2)], f'{tag}: only the single-candidate ids were sent {state.get("merge_body")}', results)
    check(page.get_by_text('2 merged').count() >= 1, f'{tag}: the result is reported', results)
    check(page.get_by_role('button', name=re.compile(r'Merge all with one candidate')).count() == 0, f'{tag}: the button is gone when none are left', results)
    page.screenshot(path=str(OUT / f'merge-all-done-{tag}.png'), full_page=True)

    # the wallet pair under "Added automatically", with its own undo
    page.get_by_role('tab', name='Added automatically').click()
    page.wait_for_selector('.review-card')
    check(page.get_by_text('Wallet pair').count() == 1, f'{tag}: the auto-merged wallet pair is listed', results)
    page.screenshot(path=str(OUT / f'wallet-pair-{tag}.png'), full_page=True)
    page.get_by_role('button', name='Undo merge').click()
    page.wait_for_timeout(700)
    check(state.get('undone') is True, f'{tag}: undo calls the duplicate undo of the pair', results)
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
