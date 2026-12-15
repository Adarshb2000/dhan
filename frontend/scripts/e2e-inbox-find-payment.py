"""Phase 22.24 browser checks: "Find its payment" in the Inbox. A dismissed order mail's row and its message page offer
the action; a click on the row action does not open the message; after a click the state text changes; a mail that names
a card has no action; no horizontal overflow. 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-inbox-find-payment.py [screenshot-dir]

Mocked API, its own vite dev server on a private port, Playwright's bundled Chromium only (see
e2e-review-groups.py for PLAYWRIGHT_CHROMIUM_PATH). The mail key and sealed parts come from the crypto test vector;
openSealed is replaced so the list and the message open without real ciphertext.
"""

import base64
import gzip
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
VEC = json.loads((ROOT / 'backend/tests/fixtures/mail_crypto_vector.json').read_text())
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}
ORDER_MSG = VEC['message_id']
BANK_MSG = '22222222-2222-4222-8222-222222222222'
ORDER_TASK = '00000000-0000-4000-8000-000000000001'
BANK_TASK = '00000000-0000-4000-8000-000000000002'
WAITING = 'An order mail with no card or account number. It joins its payment when the bank or wallet message arrives'

MIME = (
    'From: Dominos <orders@dominos.example>\r\nTo: me@paisa.test\r\nSubject: Order Successful\r\n'
    'Date: Wed, 2 Dec 2026 10:00:00 +0530\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n'
    'Order Total Rs.291.00. Payment Mode Credit Card.\r\n'
)


def patched_crypto() -> str:
    src = (ROOT / 'frontend/src/crypto/mailCrypto.js').read_text()
    gz = base64.b64encode(gzip.compress(MIME.encode())).decode()
    meta = base64.b64encode(json.dumps({'from': 'orders@dominos.example', 'subject': 'Order Successful'}).encode()).decode()
    src = src.replace('export async function openSealed(', 'async function realOpenSealed(')
    return src + (
        f'\nexport async function openSealed(k, p, id, kind) {{ return b64decode(kind === "meta" ? {json.dumps(meta)} : {json.dumps(gz)}) }}\n'
    )


def message(msg_id, task_id, *, summary, can_find, outcome_reason):
    return {'id': msg_id, 'received_at': '2026-12-02T12:00:00Z', 'size_bytes': 100, 'kind': 'mail', 'status': 'processed',
            'locked': False, 'meta_sealed': 'AA==', 'summary': summary, 'transport_tls': 'TLSv1.3', 'source': 'smtp',
            'task_id': task_id, 'can_find_payment': can_find,
            'outcome': {'task_status': 'completed', 'unlinked_reason': outcome_reason, 'linked_transaction_id': None,
                        'matched_transaction_id': None, 'holding_import_ids': [], 'needs_password': False}}


def dismissed():
    return message(ORDER_MSG, ORDER_TASK, summary='Not a transaction', can_find=True, outcome_reason='not_transaction')


def filed():
    return message(ORDER_MSG, ORDER_TASK, summary=WAITING, can_find=False, outcome_reason=None)


def bank():
    return message(BANK_MSG, BANK_TASK, summary='Not a transaction', can_find=False, outcome_reason='not_transaction')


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
    state = {'order': dismissed()}
    page.on('pageerror', lambda e: errors.append(str(e)))

    def handler(route, request):
        url = request.url.split('/api', 1)[1].split('?')[0]
        calls.append((request.method, url))

        def j(body, status=200):
            route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

        if url == '/auth/me': return j(USER)
        if url == '/auth/config': return j({'allow_signup': False})
        if url == '/mail/address': return j({'enabled': True, 'address': 'x@paisa.test'})
        if url == '/mail/key':
            return j({k: VEC[k] for k in ('key_id', 'public_key', 'wrapped', 'salt', 'iterations')})
        if url == '/mail/messages': return j({'items': [state['order'], bank()], 'next_cursor': None})
        if url == f'/mail/messages/{ORDER_MSG}': return j(state['order'])
        if url == f'/mail/messages/{ORDER_MSG}/raw': return j({'raw_sealed': VEC['raw_sealed'], 'transport_tls': 'TLSv1.3'})
        if url == f'/ai/tasks/{ORDER_TASK}/find-payment' and request.method == 'POST':
            if state.get('refuse'):
                return j({'detail': 'This item cannot be matched to a payment'}, 409)
            state['order'] = filed()
            return j({'id': ORDER_TASK})
        return j([] if request.method == 'GET' else {})

    page.route(re.compile(rf'^{URL}/api/'), handler)
    patched = patched_crypto()
    page.route('**/src/crypto/mailCrypto.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=patched))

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

    # the list
    page.goto(URL + '/inbox')
    page.wait_for_selector('#inbox-unlock')
    page.fill('#inbox-unlock', VEC['password'])
    page.get_by_role('button', name='Unlock').click()
    page.wait_for_selector('.inbox-row')
    rows = page.locator('.inbox-row')
    check(rows.count() == 2, f'{tag}: two rows')
    check(page.get_by_role('button', name='Find its payment').count() == 1, f'{tag}: only the dismissed order mail has the action')
    check(rows.nth(1).get_by_role('button', name='Find its payment').count() == 0, f'{tag}: the mail that names a card has none')
    page.screenshot(path=str(OUT / f'inbox-list-before-{tag}.png'))
    check(no_overflow(), f'{tag}: the list has no horizontal overflow')

    page.get_by_role('button', name='Find its payment').dblclick()
    page.wait_for_function("document.body.innerText.includes('joins its payment')")
    page.wait_for_timeout(300)
    posts = calls.count(('POST', f'/ai/tasks/{ORDER_TASK}/find-payment'))
    check(posts == 1, f'{tag}: the row action calls the endpoint once on a double click ({posts})')
    check(page.get_by_text('This item cannot be matched to a payment').count() == 0, f'{tag}: no refusal toast after a double click')
    check(page.url.rstrip('/').endswith('/inbox'), f'{tag}: the click did not open the message')
    check(page.get_by_role('button', name='Find its payment').count() == 0, f'{tag}: the action is gone after it')
    check(page.locator('.inbox-chip', has_text='joins its payment').count() == 1, f'{tag}: the row summary shows its new state')
    page.screenshot(path=str(OUT / f'inbox-list-after-{tag}.png'))
    check(no_overflow(), f'{tag}: the list after has no horizontal overflow')

    # the row still opens the message
    page.get_by_role('link', name='Order Successful').first.click()
    page.wait_for_selector('.inbox-outcome')
    check(f'/inbox/{ORDER_MSG}' in page.url, f'{tag}: the row subject still opens the message')

    # the message page, from the dismissed state
    state['order'] = dismissed()
    page.goto(URL + f'/inbox/{ORDER_MSG}')
    page.wait_for_selector('.inbox-outcome .btn')
    page.wait_for_selector('.inbox-body')
    button = page.locator('.inbox-outcome').get_by_role('button', name='Find its payment')
    check(button.count() == 1 and 'Not a transaction' in page.locator('.inbox-outcome').inner_text(), f'{tag}: the message shows the outcome and the button')
    page.screenshot(path=str(OUT / f'inbox-message-before-{tag}.png'))
    check(no_overflow(), f'{tag}: the message has no horizontal overflow')
    button.click()
    page.wait_for_function("document.querySelector('.inbox-outcome') && document.querySelector('.inbox-outcome').innerText.includes('joins its payment')")
    check(page.locator('.inbox-outcome').get_by_role('button', name='Find its payment').count() == 0, f'{tag}: the outcome line shows the new state, no button')
    page.screenshot(path=str(OUT / f'inbox-message-after-{tag}.png'))
    check(no_overflow(), f'{tag}: the message after has no horizontal overflow')

    # a refusal (409) shows its detail as an error toast and keeps the button
    state['order'] = dismissed()
    state['refuse'] = True
    page.goto(URL + f'/inbox/{ORDER_MSG}')
    page.wait_for_selector('.inbox-outcome .btn')
    page.locator('.inbox-outcome').get_by_role('button', name='Find its payment').click()
    page.wait_for_function("document.body.innerText.includes('This item cannot be matched to a payment')")
    check(page.locator('.inbox-outcome').get_by_role('button', name='Find its payment').is_enabled(), f'{tag}: after a 409 the button is back')
    state['refuse'] = False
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
