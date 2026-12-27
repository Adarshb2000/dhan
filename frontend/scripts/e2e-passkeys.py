"""Phase 24.2 browser check, against the REAL backend, with Chromium's CDP virtual authenticator.

1. Add a passkey in Settings (password asked again), sign out, sign in with it, and read a stored mail in the Inbox
   without typing the password (needs PRF in the virtual authenticator: this script tries `hasPrf`).
2. An admin reset makes a new mail key: the passkey's wrap is stale and never used. The Inbox asks for the password
   once, and that unlock re-wraps the key for the passkey: the next passkey sign-in opens the Inbox again.
3. A passkey from an authenticator without PRF: listed as "Sign-in only", signs in, the Inbox asks for the password.
4. Remove a passkey (password asked), 390 and 1280 for the Settings section and the sign-in page.

Run from the repo root:

    python3 frontend/scripts/e2e-passkeys.py [screenshot-dir]

Needs: the Postgres container `postgres` (makes and drops its own database, paisa_e2e_passkeys) and a Python with the
backend's dependencies: set PAISA_BACKEND_PYTHON, or have backend/.venv or ../backend/.venv (the main checkout) around.
Own vite dev server and uvicorn on private ports; Playwright's bundled Chromium only (see e2e-review-groups.py for
PLAYWRIGHT_CHROMIUM_PATH). The vite proxy points at the compose host name, so the script forwards /api calls itself.
"""

import base64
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
WEB_PORT, API_PORT = 5203, 8213
URL = f'http://localhost:{WEB_PORT}'
API = f'http://127.0.0.1:{API_PORT}'
DB = 'paisa_e2e_passkeys'
DB_URL = f'postgresql+asyncpg://paisa:paisa@localhost:5432/{DB}'
PASSWORD = 'first-password-1'
RESET_PASSWORD = 'reset-password-2'
SUBJECT = 'Your statement is ready'


def backend_python():
    candidates = [os.environ.get('PAISA_BACKEND_PYTHON')]
    for base in (ROOT, *ROOT.parents):
        candidates.append(str(base / 'backend' / '.venv' / 'bin' / 'python'))
    for c in candidates:
        if c and Path(c).exists():
            return c
    sys.exit('No backend Python found: set PAISA_BACKEND_PYTHON')


def sh(args, **kw):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kw)


def wait_for(url, what, tries=80):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except OSError as exc:
            if getattr(exc, 'code', None):
                return
            time.sleep(0.5)
    sys.exit(f'{what} did not start')


SEED = '''
import asyncio, sys
from datetime import datetime, timezone
from app.database import async_session_maker
from app.auth import service
from app.mail import service as mail

RAW = (b"From: Bank <alerts@bank.example>\\r\\nTo: me@paisa.test\\r\\nSubject: %s\\r\\nMessage-ID: <a1@bank.example>\\r\\n"
       b"Date: Wed, 2 Dec 2026 10:00:00 +0530\\r\\nContent-Type: text/plain; charset=utf-8\\r\\n\\r\\nHello.\\r\\n") % sys.argv[1].encode()

async def go():
    async with async_session_maker() as s:
        u = await service.create_user(s, username="asha", password=sys.argv[2], name="Asha", email="asha@example.com")
        u.setup_completed_at = datetime.now(timezone.utc)
        await s.commit()
        alias = await mail.get_or_create_alias(s, u.id)
        rcpt = await mail.resolve_recipient(s, alias.local_part + "@paisa.test")
        await mail.store_raw(s, rcpt, RAW, source="import")

asyncio.run(go())
'''

RESET = '''
import asyncio, sys
from sqlalchemy import select
from app.database import async_session_maker
from app.auth import service
from app.models import User

async def go():
    async with async_session_maker() as s:
        u = (await s.execute(select(User).where(User.username == "asha"))).scalar_one()
        await service.set_password(s, u, sys.argv[1], must_change=False)
        await s.commit()

asyncio.run(go())
'''


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    py = backend_python()
    env = {**os.environ, 'JWT_SECRET': 'e2e-secret-e2e-secret-e2e-secret-1', 'DATABASE_URL': DB_URL,
           'PUBLIC_URL': URL, 'MAIL_DOMAIN': 'paisa.test', 'SECRETS_KEY': base64.urlsafe_b64encode(os.urandom(32)).decode(),
           'DATA_DIR': str(OUT / 'passkeys-data'), 'PYTHONWARNINGS': 'ignore'}
    (OUT / 'passkeys-data').mkdir(exist_ok=True)
    psql = ['docker', 'exec', 'postgres', 'psql', '-U', 'paisa', '-d', 'postgres', '-c']
    sh([*psql, f'DROP DATABASE IF EXISTS {DB}'])
    sh([*psql, f'CREATE DATABASE {DB}'])
    backend = ROOT / 'backend'
    sh([py, '-m', 'alembic', 'upgrade', 'head'], cwd=backend, env=env)
    sh([py, '-c', SEED, SUBJECT, PASSWORD], cwd=backend, env=env)
    api = subprocess.Popen([py, '-m', 'uvicorn', 'app.main:app', '--port', str(API_PORT)], cwd=backend, env=env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    web = subprocess.Popen(['node', 'node_modules/vite/bin/vite.js', '--port', str(WEB_PORT), '--strictPort'],
                           cwd=ROOT / 'frontend', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    results = []

    def check(ok, what):
        results.append((bool(ok), what))
        print(('PASS ' if ok else 'FAIL ') + what)

    try:
        wait_for(f'{API}/auth/config', 'the backend')
        wait_for(URL, 'vite')
        check(json.load(urllib.request.urlopen(f'{API}/auth/config'))['passkeys_enabled'] is True, 'the server reports passkeys on')

        launch = {}
        if os.environ.get('PLAYWRIGHT_CHROMIUM_PATH'):
            launch['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_PATH']
            if 'ms-playwright' not in launch['executable_path']:
                sys.exit('PLAYWRIGHT_CHROMIUM_PATH must be inside a ms-playwright cache: only the bundled Chromium is used')
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch)
            ctx = browser.new_context(viewport={'width': 1280, 'height': 900})

            def forward(route, request):
                path = request.url.split('/api', 1)[1]
                try:
                    headers = {k: v for k, v in request.headers.items() if k.lower() != 'host'}
                    route.fulfill(response=route.fetch(url=API + path, headers=headers))
                except Exception:  # the page or context closed while the call was in flight
                    pass

            ctx.route(re.compile(rf'^{URL}/api/'), forward)
            # Chromium's virtual authenticator answers the autofill ("conditional") request by itself, which signs in before
            # anyone can click. The flag turns that request off for the steps that click the button.
            ctx.add_init_script("if (window.PublicKeyCredential && sessionStorage.getItem('no-conditional')) "
                                "PublicKeyCredential.isConditionalMediationAvailable = async () => false")
            page = ctx.new_page()
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            cdp = ctx.new_cdp_session(page)
            cdp.send('WebAuthn.enable', {'enableUI': False})

            def authenticator(prf):
                opts = {'protocol': 'ctap2', 'transport': 'internal', 'hasResidentKey': True, 'hasUserVerification': True,
                        'isUserVerified': True, 'automaticPresenceSimulation': True}
                if prf:
                    opts['hasPrf'] = True
                return cdp.send('WebAuthn.addVirtualAuthenticator', {'options': opts})['authenticatorId']

            def password_login(pw):
                page.goto(URL + '/login')
                page.fill('#username', 'asha')
                page.fill('#password', pw)
                page.get_by_role('button', name='Sign in', exact=True).click()
                page.wait_for_url(re.compile(rf'^{URL}/(setup)?$'))
                page.evaluate("localStorage.setItem('paisa_onboarded_' + JSON.parse(localStorage.getItem('paisa_user')).id, '1')")
                page.wait_for_timeout(2500)  # the mail key is opened in the background (PBKDF2); a reload now would cut it short

            def passkey_login(conditional=False):
                page.goto(URL + '/login')
                if conditional:
                    page.evaluate("sessionStorage.removeItem('no-conditional')")
                    page.reload()
                    page.wait_for_url(re.compile(rf'^{URL}/(setup)?$'), timeout=15000)
                else:
                    page.evaluate("sessionStorage.setItem('no-conditional', '1')")
                    page.reload()
                    page.get_by_role('button', name='Sign in with a passkey').click()
                    page.wait_for_url(re.compile(rf'^{URL}/(setup)?$'), timeout=15000)
                page.evaluate("localStorage.setItem('paisa_onboarded_' + JSON.parse(localStorage.getItem('paisa_user')).id, '1')")

            def logout():
                page.goto(URL + '/settings')
                page.locator('#main').get_by_role('button', name='Log out').click()
                page.wait_for_url(re.compile(r'/login'))

            def add_passkey(name):
                page.goto(URL + '/settings')
                page.locator('#pk-pw').wait_for()
                page.fill('#pk-name', name)
                page.fill('#pk-pw', PASSWORD if not state['reset'] else RESET_PASSWORD)
                page.get_by_role('button', name='Add a passkey').click()
                page.wait_for_selector(f'.passkey-row:has-text("{name}")', timeout=20000)

            def inbox_state():
                """'open' when the list shows without asking for the password, 'locked' when it asks."""
                page.goto(URL + '/inbox')
                page.wait_for_selector('#inbox-unlock, .inbox-row', timeout=20000)
                return 'locked' if page.locator('#inbox-unlock').count() else 'open'

            state = {'reset': False}

            # ---- 1. a passkey with PRF
            prf_auth = authenticator(True)
            password_login(PASSWORD)
            check(inbox_state() == 'open', 'a password sign-in opens the Inbox')
            check(page.get_by_text(SUBJECT).count() >= 1, 'the stored mail is readable after the password sign-in')
            page.goto(URL + '/login')  # a signed-in visitor is sent on; the settings page is the real entry point
            add_passkey('Test phone')
            row = page.locator('.passkey-row', has_text='Test phone')
            has_prf = 'Opens your Inbox' in row.inner_text()
            print('INFO PRF in this virtual authenticator:', has_prf)
            check(has_prf, 'PRF: the new passkey is listed as "Opens your Inbox"')
            page.screenshot(path=str(OUT / 'passkeys-settings-1280.png'), full_page=True)

            logout()
            passkey_login(conditional=True)
            check(page.evaluate("Boolean(localStorage.getItem('paisa_token'))"), 'signed in with the passkey (autofill request)')
            logout()
            passkey_login()
            check(page.evaluate("Boolean(localStorage.getItem('paisa_token'))"), 'signed in with the passkey (button)')
            check(page.evaluate("Boolean(localStorage.getItem('paisa-device'))"), 'the device id is kept')
            if has_prf:
                check(inbox_state() == 'open', 'PRF: the Inbox opens after a passkey sign-in without typing the password')
                check(page.get_by_text(SUBJECT).count() >= 1, 'PRF: the stored mail is readable')
            else:
                check(inbox_state() == 'locked', 'no PRF: the Inbox asks for the password')

            # ---- 2. an admin reset: a new mail key, so the wrap is stale
            sh([py, '-c', RESET, RESET_PASSWORD], cwd=backend, env=env)
            state['reset'] = True
            page.goto(URL + '/settings')  # the old session is ended by the reset
            page.wait_for_url(re.compile(r'/login'))
            passkey_login()
            # in-app navigation, not a reload: the held key lives in this tab's memory only
            page.locator('a[href="/inbox"]').first.click()
            page.wait_for_selector('#inbox-unlock, .inbox-row', timeout=20000)
            check(page.locator('#inbox-unlock').count() == 1, 'after a reset the stale wrap is not used: the Inbox asks for the password')
            page.fill('#inbox-unlock', RESET_PASSWORD)
            # the browser wraps the key for the passkey right after the unlock (a page change would cut it short)
            with page.expect_response(lambda r: '/wrap' in r.url and r.request.method == 'PUT', timeout=20000) as wrapped:
                page.get_by_role('button', name='Unlock').click()
            check(wrapped.value.status == 200, 'the unlock sends a new wrap for the passkey')
            page.wait_for_selector('.inbox-row', timeout=20000)
            check(page.locator('#inbox-unlock').count() == 0, 'the password unlocks it once')
            page.goto(URL + '/settings')
            page.wait_for_selector('.passkey-row')
            if has_prf:
                page.wait_for_function("document.querySelector('.passkey-row')?.innerText.includes('Opens your Inbox')", timeout=10000)
                check(True, 'PRF: that unlock wrapped the key for the passkey again')
                logout()
                passkey_login()
                check(inbox_state() == 'open', 'PRF: the next passkey sign-in opens the Inbox again')
            logout()

            # ---- 3. an authenticator without PRF
            cdp.send('WebAuthn.removeVirtualAuthenticator', {'authenticatorId': prf_auth})
            authenticator(False)
            password_login(RESET_PASSWORD)
            add_passkey('Plain key')
            plain = page.locator('.passkey-row', has_text='Plain key').inner_text()
            check('Sign-in only' in plain, 'no PRF: the passkey is listed as "Sign-in only"')
            logout()
            passkey_login()
            check(inbox_state() == 'locked', 'no PRF: the passkey signs in and the Inbox asks for the password')

            # ---- 4. remove needs the password
            page.goto(URL + '/settings')
            page.wait_for_selector('.passkey-row')
            remove = page.locator('.passkey-row', has_text='Plain key').get_by_role('button', name='Remove')
            check(remove.is_disabled(), 'Remove waits for the password')
            page.fill('#pk-pw', 'not-the-password')
            remove.click()
            page.get_by_text('That password is not right.').wait_for()
            page.fill('#pk-pw', RESET_PASSWORD)
            remove.click()
            page.wait_for_function("!document.body.innerText.includes('Plain key')", timeout=10000)
            check(True, 'with the password the passkey is removed')
            check(not errors, f'no page errors {errors[:2]}')
            ctx.close()

            # ---- 390 wide
            mobile = browser.new_context(viewport={'width': 390, 'height': 800})
            mobile.route(re.compile(rf'^{URL}/api/'), forward)
            m = mobile.new_page()
            m.goto(URL + '/login')
            m.get_by_role('button', name='Sign in with a passkey').wait_for()
            m.screenshot(path=str(OUT / 'passkeys-login-390.png'))
            check(m.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth'), '390: the sign-in page has no overflow')
            m.fill('#username', 'asha')
            m.fill('#password', RESET_PASSWORD)
            m.get_by_role('button', name='Sign in', exact=True).click()
            m.wait_for_url(re.compile(rf'^{URL}/(setup)?$'))
            m.goto(URL + '/settings')
            m.wait_for_selector('#pk-pw')
            m.wait_for_timeout(800)  # the page slides in
            m.screenshot(path=str(OUT / 'passkeys-settings-390.png'), full_page=True)
            wide = m.evaluate("[...document.querySelectorAll('body *')].filter(e => e.getBoundingClientRect().right > document.documentElement.clientWidth).filter(e => ![...e.children].some(c => c.getBoundingClientRect().right > document.documentElement.clientWidth)).slice(0, 4).map(e => e.tagName + '.' + e.className + ':' + e.getBoundingClientRect().right)")
            check(m.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth'), f'390: Settings has no overflow {wide}')
            mobile.close()
            browser.close()
    finally:
        for proc in (web, api):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        subprocess.run(['docker', 'exec', 'postgres', 'psql', '-U', 'paisa', '-d', 'postgres', '-c', f'DROP DATABASE IF EXISTS {DB}'],
                       capture_output=True)
    failed = [w for ok, w in results if not ok]
    print(f'{len(results) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)


main()
