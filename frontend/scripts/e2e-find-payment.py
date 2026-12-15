"""Phase 22.23 browser checks: a dismissed order mail in Processing offers "Find its payment" next to "Send to Review";
after a click the row shows its new state; no horizontal overflow. 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-find-payment.py [screenshot-dir]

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
PORT = 5199
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}
BATCH = 'day:mail:2026-12-02'
ORDER = '00000000-0000-4000-8000-000000000001'
BANK = '00000000-0000-4000-8000-000000000002'
STAGES = {'waiting': 0, 'reading': 0, 'booked': 0, 'review': 0, 'aside': 2, 'failed': 0}


def task(task_id, *, summary, outcome, reason, actions, parsed):
    return {'id': task_id, 'type': 'email', 'status': 'completed', 'parsed_result': parsed, 'confidence': 0.9,
            'linked_transaction_id': None, 'matched_transaction_id': None, 'error_message': None,
            'created_at': '2026-12-02T12:00:00Z', 'processed_at': '2026-12-02T12:00:05Z', 'summary': summary,
            'reason': reason, 'details': None, 'actions': actions, 'add_account_last_four': None, 'outcome': outcome,
            'stage': None, 'transaction_id': None, 'batch': BATCH, 'panel': {}}


def dismissed_order():
    parsed = {'amount': '291.00', 'type': 'credit', 'merchant': "Domino's", 'date': '2026-12-02', 'currency': 'INR',
              'is_transaction': False, 'dismissed': True, 'dismissed_by': 'auto', 'dismiss_reason': 'not_transaction'}
    return task(ORDER, summary='Order Successful', outcome='dismissed', reason='The model said this is not a transaction',
                actions=['to_review', 'find_payment', 'reprocess'], parsed=parsed)


def filed_order():
    parsed = {'amount': '291.00', 'type': 'debit', 'merchant': "Domino's", 'date': '2026-12-02', 'currency': 'INR',
              'is_transaction': True, 'order_state': 'waiting', 'order_by_user': True}
    return task(ORDER, summary='Order Successful', outcome='receipts',
                reason='An order mail with no card or account number. It joins its payment when the bank or wallet message arrives',
                actions=[], parsed=parsed)


def bank_mail():
    parsed = {'amount': '10.00', 'type': 'debit', 'last_four': '1234', 'merchant': 'Tea', 'date': '2026-12-02', 'currency': 'INR',
              'dismissed': True, 'dismissed_by': 'auto', 'dismiss_reason': 'not_transaction'}
    return task(BANK, summary='Card alert', outcome='dismissed', reason='The model said this is not a transaction',
                actions=['to_review', 'reprocess'], parsed=parsed)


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
    tasks = {ORDER: dismissed_order(), BANK: bank_mail()}
    page.on('pageerror', lambda e: errors.append(str(e)))

    def handler(route, request):
        url = request.url.split('/api', 1)[1].split('?')[0]
        calls.append((request.method, url))

        def j(body, status=200):
            route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

        if url == '/auth/me': return j(USER)
        if url == '/auth/config': return j({'allow_signup': False})
        if url == '/ai/tasks/summary':
            return j({'stages': STAGES, 'total': 2, 'more_batches': 0, 'now': '2026-12-02T13:00:00Z', 'batches': [
                {'id': BATCH, 'kind': 'mail', 'day': '2026-12-02', 'label': None, 'started_at': '2026-12-02T12:00:00Z',
                 'first_done_at': '2026-12-02T12:00:05Z', 'last_done_at': '2026-12-02T12:00:05Z', 'total': 2,
                 'counts': STAGES, 'running': False, 'import_status': None, 'import_total': None}]})
        if url == '/ai/status':
            return j({'queued': 0, 'processing': 0, 'oldest_queued_age_seconds': None, 'models_healthy': True})
        if url == '/ai/tasks': return j(list(tasks.values()))
        if url == f'/ai/tasks/{ORDER}/find-payment' and request.method == 'POST':
            tasks[ORDER] = filed_order()
            return j(tasks[ORDER])
        m = re.fullmatch(r'/ai/tasks/([0-9a-f-]+)', url)
        if m and m.group(1) in tasks: return j(tasks[m.group(1)])
        return j([] if request.method == 'GET' else {})

    page.route(re.compile(rf'^{URL}/api/'), handler)

    def check(ok, what):
        results.append((ok, what))
        print(('PASS ' if ok else 'FAIL ') + what)

    def no_overflow():
        page.wait_for_timeout(600)
        wide = page.evaluate(
            "document.documentElement.scrollWidth > document.documentElement.clientWidth ? "
            "[...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > document.documentElement.clientWidth).slice(0, 3).map(e => e.className || e.tagName).join(',') : ''"
        )
        if wide:
            print('  overflowing:', wide)
        return not wide

    page.goto(URL + '/processing')
    page.wait_for_selector('.batch-item')
    check(no_overflow(), f'{tag}: Processing list has no horizontal overflow')

    # a bank mail that names a card keeps only Send to Review
    page.get_by_role('button', name=re.compile('^Card alert')).click()
    page.wait_for_selector('.panel__actions')
    check(page.get_by_role('button', name='Send Card alert to Review').count() == 1
          and page.locator('.panel__actions button', has_text='Find its payment').count() == 0,
          f'{tag}: a mail that names a card has no "Find its payment"')
    page.keyboard.press('Escape')
    page.wait_for_timeout(300)

    page.get_by_role('button', name=re.compile('^Order Successful')).click()
    page.wait_for_selector('.panel__actions')
    find = page.locator('.panel__actions button', has_text='Find its payment')
    check(find.count() == 1 and page.get_by_role('button', name='Send Order Successful to Review').count() == 1,
          f'{tag}: a dismissed order mail shows "Find its payment" next to "Send to Review"')
    page.screenshot(path=str(OUT / f'find-payment-before-{tag}.png'))
    check(no_overflow(), f'{tag}: the panel has no horizontal overflow')

    find.click()
    page.wait_for_function("document.querySelector('.panel__text') && document.querySelector('.panel__text').innerText.includes('joins its payment')")
    check(('POST', f'/ai/tasks/{ORDER}/find-payment') in calls, f'{tag}: the click calls the endpoint')
    check(page.locator('.panel__actions button', has_text='Find its payment').count() == 0, f'{tag}: the button is gone after it')
    text = re.sub(r'\s+', ' ', page.locator('.panel__text').inner_text())
    check('An order mail' in text and 'joins its payment' in text, f'{tag}: the row shows its new state ({text[:70]!r})')
    page.screenshot(path=str(OUT / f'find-payment-after-{tag}.png'))
    check(no_overflow(), f'{tag}: the panel after has no horizontal overflow')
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
