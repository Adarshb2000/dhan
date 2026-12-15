"""Phase 22.22 browser checks: Portfolio trades since the last snapshot, a held trade with its action, an unassigned
note, and an import with no holdings (no Apply), at 390 and 1280, with a mocked API.

Run from the repo root:

    python3 frontend/scripts/e2e-contract-notes.py [screenshot-dir]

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
PORT = 5197
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}


def tid(i):
    return f'00000000-0000-4000-8000-{i:012d}'


def account(i, name):
    return {'id': tid(i), 'name': name, 'type': 'brokerage', 'currency': 'INR', 'balance': '0.00', 'balance_in_default': '0.00',
            'opening_balance': '0', 'bank_name': None, 'last_four_digits': None, 'other_last_fours': [], 'client_id': None,
            'icon': None, 'is_active': True, 'holdings_value': '1000.00', 'deposit': None, 'recent_transactions': []}


def trade(i, side, qty, symbol, price, date, note, status='applied', reason=None, reason_text=None, account_id=None):
    return {'id': tid(i), 'account_id': account_id, 'trade_date': date, 'symbol': symbol, 'name': symbol, 'side': side,
            'quantity': qty, 'price': price, 'contract_note_no': note, 'status': status, 'reason': reason,
            'reason_text': reason_text}


def holding(i, account_id, name, qty, price):
    return {'id': tid(i), 'account_id': account_id, 'isin': 'INE009A01021', 'symbol': name, 'name': name, 'asset_class': 'equity',
            'quantity': qty, 'avg_cost': '1250.10', 'invested': '25002.00', 'price': price, 'price_date': '2026-12-10',
            'value': '30000.00', 'gain': '4998.00', 'gain_pct': '19.99', 'stale': False}


ZER, GRO = tid(1), tid(2)
TOTALS = {'value': '30000.00', 'invested': '25002.00', 'gain': '4998.00', 'gain_pct': '19.99', 'unpriced': 0}
PORTFOLIO = {
    'holdings_currency': 'INR', 'currency': 'INR', 'converted': False, 'totals': TOTALS,
    'accounts': [
        {'account_id': ZER, 'account_name': 'Zerodha', 'snapshot_as_of': '2026-12-08', 'holdings': [holding(11, ZER, 'INFY', '20', '1500.00')],
         'totals': TOTALS, 'last_snapshot': {'source': 'zerodha_xlsx', 'as_of': '2026-12-08'},
         'trades': [trade(21, 'buy', '10', 'INFY', '1500.2000', '2026-12-10', 'CNT-1', account_id=ZER),
                    trade(22, 'sell', '4', 'TCS', '3200.0000', '2026-12-10', 'CNT-1', account_id=ZER)],
         'held_trades': [trade(23, 'sell', '50', 'TCS', '3200.0000', '2026-12-11', 'CNT-2', 'held', 'oversold',
                               'More was sold than your holdings show', ZER)]},
        {'account_id': GRO, 'account_name': 'Groww', 'snapshot_as_of': None, 'holdings': [], 'totals': TOTALS,
         'last_snapshot': None, 'trades': [], 'held_trades': []},
    ],
    'unassigned_trades': [trade(31, 'buy', '5', 'ITC', '400.0000', '2026-12-12', 'CNT-3', 'held', 'no_account', 'No account matched this note')],
}
EMPTY_IMPORT = {'id': tid(41), 'account_id': ZER, 'source': 'email_statement', 'filename': 'weekly.pdf', 'as_of': '2026-12-07',
                'status': 'pending_review', 'created_at': '2026-12-08T00:00:00Z', 'applied_at': None, 'row_count': 0,
                'warnings': ['no_holdings_found'], 'email_subject': 'Weekly statement', 'section_label': 'Statement',
                'diff': {'added': [], 'changed': [], 'removed': []}, 'remembered': None}
CALLS = []


def handler(route, request):
    url = request.url.split('/api', 1)[1].split('?')[0]

    def j(body, status=200):
        route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

    if url == '/auth/me': return j(USER)
    if url == '/auth/config': return j({'allow_signup': False})
    if url == '/accounts': return j([account(1, 'Zerodha'), account(2, 'Groww')])
    if url == '/investments/portfolio': return j(PORTFOLIO)
    if url == '/investments/imports': return j([EMPTY_IMPORT] if 'pending_review' in request.url else [])
    if url == f'/investments/imports/{tid(41)}': return j(EMPTY_IMPORT)
    if url == '/documents/locked': return j([])
    m = re.fullmatch(r'/investments/trades/([0-9a-f-]+)/(undo|account)', url)
    if m:
        CALLS.append((m.group(1), m.group(2), request.post_data))
        return j({'undone': 2} if m.group(2) == 'undo' else {'applied': 1, 'held': 0, 'superseded': 0})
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
    del CALLS[:]

    page.goto(URL + '/portfolio')
    page.wait_for_selector('.holding')
    page.wait_for_timeout(700)
    text = re.sub(r'\s+', ' ', page.locator('.portfolio-page').inner_text())
    check('Last snapshot: Console holdings export as of' in text, f'{tag}: names the last snapshot', results)
    check('Trades since the last snapshot' in text and 'Bought 10 INFY' in text and 'Sold 4 TCS' in text, f'{tag}: lists the applied trades', results)
    check(page.get_by_role('button', name='Undo this note').count() == 1, f'{tag}: one Undo per note', results)
    check('Trades not applied' in text and 'More was sold than your holdings show' in text and 'Upload a holdings file or CAS to fix this' in text,
          f'{tag}: a held trade shows its reason and the action', results)
    check('Trades waiting for an account' in text and 'Bought 5 ITC' in text, f'{tag}: an unassigned note asks for an account', results)
    check('Statements to review' in text, f'{tag}: the pending statement is listed', results)
    check(not overflow(page), f'{tag}: no horizontal overflow', results)
    page.screenshot(path=str(OUT / f'contract-notes-portfolio-{tag}.png'), full_page=True)

    page.get_by_role('button', name='Undo this note').click()
    page.wait_for_timeout(400)
    check(CALLS and CALLS[-1][:2] == (tid(21), 'undo'), f'{tag}: Undo posts the note\'s first trade {CALLS}', results)

    apply_btn = page.get_by_role('button', name='Apply note')
    check(apply_btn.is_disabled(), f'{tag}: Apply note waits for an account', results)
    page.get_by_label('Brokerage account').first.select_option(GRO)
    apply_btn.click()
    page.wait_for_timeout(400)
    check(CALLS[-1][:2] == (tid(31), 'account') and GRO in (CALLS[-1][2] or ''), f'{tag}: assigns the account', results)

    page.get_by_role('button', name='Review').first.click()
    page.wait_for_selector('.modal')
    modal = re.sub(r'\s+', ' ', page.locator('.modal').inner_text())
    check('cannot be applied' in modal and page.get_by_role('button', name='Apply', exact=True).count() == 0,
          f'{tag}: a 0-row import has no Apply button ({modal[:100]!r})', results)
    check(page.get_by_role('button', name='Discard').count() == 1, f'{tag}: it can only be discarded', results)
    check(not overflow(page), f'{tag}: no overflow with the modal open', results)
    page.screenshot(path=str(OUT / f'contract-notes-empty-import-{tag}.png'), full_page=True)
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
