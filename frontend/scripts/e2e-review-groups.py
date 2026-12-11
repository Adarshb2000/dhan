"""Phase 22.7 browser checks: Review groups and the mail popup, at 360 and 1280, with a mocked API.

Run from the repo root:

    python3 frontend/scripts/e2e-review-groups.py [screenshot-dir]

Screenshots go to coverage/e2e-shots (git-ignored) unless a directory is given.

It needs Playwright's own bundled Chromium, never the system Google Chrome:

    python3 -m playwright install chromium        # the full bundled Chromium, or the headless shell it picks

If the installed Playwright expects a different bundled build than the one in ~/Library/Caches/ms-playwright (or
~/.cache/ms-playwright), point PLAYWRIGHT_CHROMIUM_PATH at that cache's chrome-headless-shell / Chromium binary. A path
outside a "ms-playwright" cache folder is refused.

It starts the vite dev server itself on a private port and stops it again. No backend, no real mail: the mail key is
the test vector of backend/tests/fixtures, and only `openSealed` is stubbed to return a fixed MIME.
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
MSG = VEC['message_id']
UID = '11111111-1111-4111-8111-111111111111'
USER = {'id': UID, 'username': 'a', 'email': None, 'name': 'A', 'date_of_birth': None, 'default_currency': 'INR',
        'is_admin': False, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z', 'setup_completed': True,
        'theme_name': 'ledger', 'theme_mode': 'light'}

MIME = (
    'From: Bank Alerts <alerts@bank.example>\r\nTo: me@paisa.test\r\nSubject: Your fixed deposit advice\r\n'
    'Date: Mon, 1 Dec 2025 10:00:00 +0530\r\nContent-Type: multipart/alternative; boundary="b1"\r\n\r\n'
    '--b1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nPLAIN TEXT VERSION of the advice.\r\n'
    '--b1\r\nContent-Type: text/html; charset=utf-8\r\n\r\n<h2>Fixed deposit advice (formatted)</h2><p>Debit of <b>Rs 3,60,000.00</b></p>\r\n--b1--\r\n'
)


def patched_crypto() -> str:
    src = (ROOT / 'frontend/src/crypto/mailCrypto.js').read_text()
    gz = base64.b64encode(gzip.compress(MIME.encode())).decode()
    src = src.replace('export async function openSealed(', 'async function realOpenSealed(')
    return src + f'\nexport async function openSealed() {{ return b64decode({json.dumps(gz)}) }}\n'


def tx(i, desc, amount):
    tid = f'00000000-0000-4000-8000-{i:012d}'
    summary = {'id': tid, 'date': '2026-10-04T00:00:00Z', 'description': desc, 'total_amount': amount, 'currency': 'INR',
               'type': 'expense', 'status': 'pending_review', 'source_account_id': None, 'destination_account_id': None,
               'account_name': 'HDFC Savings', 'ai_source': 'email', 'ai_confidence': '0.95', 'notes': None, 'tag_ids': [],
               'components': [{'category_id': None, 'category_name': 'Dining Out', 'amount': amount, 'description': None}]}
    item = {'kind': 'transaction', 'id': tid, 'task_id': None, 'receipt_task_id': None, 'source': 'email', 'confidence': '0.95',
            'low_confidence': False, 'created_at': '2026-10-04T00:00:00Z', 'amount': amount, 'currency': 'INR', 'date': '2026-10-04',
            'description': desc, 'account_id': None, 'account_name': 'HDFC Savings', 'categories': ['Dining Out'], 'reason': None,
            'reason_text': None, 'parsed': None, 'transaction': summary, 'statement_import_id': None,
            'origin': {'kind': 'mail', 'inbox_message_id': MSG, 'gone': False, 'filename': None}}
    return summary, item


S1 = [tx(i, f'Swiggy {i}', f'{100 + i}.00') for i in range(1, 5)]
S2 = [tx(10 + i, f'Amazon {i}', f'{500 + i}.00') for i in range(1, 3)]
LOOSE = tx(99, 'Cash deposit', '900.00')  # not in any group: always listed
GROUPS = {
    'count': 6, 'ids': [s['id'] for s, _ in S1 + S2],
    'groups': [
        {'key': 'sms:' + 'a' * 64, 'kind': 'sms', 'label': 'HDFCBK', 'count': 4, 'counts_for_trust': True,
         'ids': [s['id'] for s, _ in S1], 'samples': [s for s, _ in S1[::-1][:3]]},
        {'key': 'acct:22222222-2222-4222-8222-222222222222:mail', 'kind': 'mail', 'count': 2, 'counts_for_trust': False,
         'label': 'Mail · HDFC Salary (sender not recorded)', 'ids': [s['id'] for s, _ in S2], 'samples': [s for s, _ in S2[::-1][:3]]},
    ],
}
PENDING = [i for _, i in S1 + S2] + [LOOSE[1]]


def handler(route, request):
    url = request.url.split('/api', 1)[1].split('?')[0]

    def j(body, status=200):
        route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

    if url == '/auth/me': return j(USER)
    if url == '/auth/config': return j({'allow_signup': False})
    if url == '/review/pending': return j(PENDING)
    if url == '/review/count': return j({'pending': len(PENDING)})
    if url == '/review/model-reads/groups': return j(GROUPS)
    if url == '/mail/address': return j({'enabled': True, 'address': 'x@paisa.test'})
    if url == '/mail/key':
        return j({k: VEC[k] for k in ('key_id', 'public_key', 'wrapped', 'salt', 'iterations')})
    if url == f'/mail/messages/{MSG}/raw': return j({'raw_sealed': VEC['raw_sealed'], 'transport_tls': 'TLSv1.3'})
    return j([] if request.method == 'GET' else {})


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
        "try { " f"localStorage.setItem('paisa_token','t'); localStorage.setItem('paisa_onboarded_{UID}','1'); "
        f"localStorage.setItem('paisa_user', {json.dumps(json.dumps(USER))}) " "} catch (e) {} "  # the sandboxed mail frame has none
    )
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.route(re.compile(rf'^{URL}/api/'), handler)
    patched = patched_crypto()
    page.route('**/src/crypto/mailCrypto.js*', lambda r: r.fulfill(status=200, content_type='application/javascript', body=patched))
    page.goto(URL + '/review')
    page.wait_for_selector('.model-groups')
    page.wait_for_timeout(900)  # the cards fade in: judge them at rest

    names = page.locator('.model-group__name').all_inner_texts()
    check(len(names) == 2 and '4 reads' in names[0] and 'HDFCBK' in names[0], f'{tag}: two groups render with counts', results)
    check(page.locator('.review-card').count() == 1, f'{tag}: reads inside a group have no card of their own by default', results)
    page.screenshot(path=str(OUT / f'review-groups-{tag}.png'), full_page=True)

    page.get_by_role('button', name=re.compile('Show every card')).click()
    page.wait_for_timeout(900)
    check(page.locator('.review-card').count() == 7, f'{tag}: "Show every card" lists them all', results)
    opacity = page.evaluate("getComputedStyle(document.querySelector('.review-card')).opacity")
    check(opacity == '1', f'{tag}: cards are fully opaque at rest (opacity {opacity})', results)
    page.get_by_role('button', name='Hide the individual cards').click()

    page.get_by_role('button', name='Show all').first.click()
    page.wait_for_timeout(300)
    check(page.locator('.review-card').count() == 4, f'{tag}: "Show all" lists only that group', results)
    page.get_by_role('button', name='Show everything').click()

    page.get_by_role('button', name=re.compile('Approve these 4')).click()
    page.wait_for_selector('.modal')
    check('one approval for this sender' in page.locator('.modal').inner_text(), f'{tag}: a sender group says it counts', results)
    page.keyboard.press('Escape')
    page.get_by_role('button', name=re.compile('Approve these 2')).click()
    page.wait_for_selector('.modal')
    check("doesn't count toward trusting anyone" in page.locator('.modal').inner_text(), f'{tag}: a fallback group says it counts for nothing', results)
    page.screenshot(path=str(OUT / f'review-approve-group-{tag}.png'))
    page.keyboard.press('Escape')

    # the mail popup, from the loose card's source link
    page.wait_for_timeout(300)
    page.get_by_role('button', name='Show every card (6)').click()
    link = page.get_by_role('button', name=re.compile('Open the mail')).first
    link.scroll_into_view_if_needed()
    link.focus()
    link.click()
    page.wait_for_selector('#inbox-unlock')
    scroll_open = page.evaluate('window.scrollY')
    page.screenshot(path=str(OUT / f'mail-popup-gate-{tag}.png'))
    stays = []
    for _ in range(8):
        page.keyboard.press('Tab')
        stays.append(page.evaluate("!!document.activeElement.closest('.modal')"))
    check(all(stays), f'{tag}: Tab stays inside the dialog', results)
    page.fill('#inbox-unlock', VEC['password'])
    page.get_by_role('button', name='Unlock').click()
    page.wait_for_selector('.inbox-frame')
    check(page.locator('.inbox-frame').count() == 1 and page.locator('.inbox-body').count() == 0, f'{tag}: the HTML mail shows formatted by default', results)
    page.screenshot(path=str(OUT / f'mail-popup-html-{tag}.png'))
    page.get_by_role('button', name='Show plain text').click()
    page.wait_for_selector('.inbox-body')
    box = page.locator('.modal').bounding_box()
    if width <= 480:
        check(box['width'] == width and box['height'] == height, f'{tag}: the dialog is full screen', results)
    page.screenshot(path=str(OUT / f'mail-popup-plain-{tag}.png'))
    page.keyboard.press('Escape')
    page.wait_for_timeout(300)
    back = page.evaluate("!!document.activeElement && document.activeElement.textContent.startsWith('Open the mail')")
    check(back, f'{tag}: Esc returns focus to the "Open the mail" button', results)
    check(page.evaluate('window.scrollY') == scroll_open, f'{tag}: Review keeps its scroll position', results)
    page.get_by_role('button', name=re.compile('Open the mail')).first.click()
    page.wait_for_selector('.inbox-frame', timeout=5000)
    check(page.locator('#inbox-unlock').count() == 0, f'{tag}: the key is not asked for twice', results)
    check(page.get_by_role('link', name='Open in Inbox').is_visible(), f'{tag}: "Open in Inbox" link is there', results)
    page.get_by_role('button', name='Close').click()
    check(not page.evaluate('document.documentElement.scrollWidth > document.documentElement.clientWidth'), f'{tag}: no horizontal overflow', results)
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
