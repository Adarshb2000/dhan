"""Phase 24.1 browser check, against the REAL backend: an admin approves a request with email on, the link in the
captured message opens /set-password, the person sets a password and lands signed in, and the used link then shows the
expired page. 390 and 1280 for the page itself.

Run from the repo root:

    python3 frontend/scripts/e2e-email-links.py [screenshot-dir]

Needs: the Postgres container `postgres` (it makes and drops its own database, paisa_e2e_email), and a Python with the
backend's dependencies: set PAISA_BACKEND_PYTHON, or have backend/.venv or ../backend/.venv (the main checkout) around.
The SMTP server is a small stub in this script that keeps what it receives: no mail leaves the machine. Own vite dev
server and uvicorn on private ports; Playwright's bundled Chromium only (see e2e-review-groups.py for
PLAYWRIGHT_CHROMIUM_PATH). The vite proxy points at the compose host name, so the script forwards /api calls itself.
"""

import email
import email.policy
import json
import os
import re
import socketserver
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-shots')
WEB_PORT, API_PORT, SMTP_PORT = 5202, 8212, 2526
URL = f'http://localhost:{WEB_PORT}'
API = f'http://127.0.0.1:{API_PORT}'
DB = 'paisa_e2e_email'
DB_URL = f'postgresql+asyncpg://paisa:paisa@localhost:5432/{DB}'
PASSWORD = 'chosen-password-1'
MESSAGES = []


def backend_python():
    candidates = [os.environ.get('PAISA_BACKEND_PYTHON')]
    for base in (ROOT, *ROOT.parents):
        candidates.append(str(base / 'backend' / '.venv' / 'bin' / 'python'))
    for c in candidates:
        if c and Path(c).exists():
            return c
    sys.exit('No backend Python found: set PAISA_BACKEND_PYTHON')


class SmtpHandler(socketserver.StreamRequestHandler):
    """Just enough SMTP for smtplib: no TLS, no login. Keeps each message."""

    def reply(self, line):
        self.wfile.write(line.encode() + b'\r\n')
        self.wfile.flush()

    def handle(self):
        self.reply('220 stub ready')
        while True:
            line = self.rfile.readline()
            if not line:
                return
            cmd = line.decode(errors='replace').strip().upper()
            if cmd.startswith(('EHLO', 'HELO')):
                self.reply('250 stub')
            elif cmd.startswith('DATA'):
                self.reply('354 go')
                chunks = []
                while True:
                    part = self.rfile.readline()
                    if part in (b'.\r\n', b''):
                        break
                    chunks.append(part[1:] if part.startswith(b'..') else part)
                MESSAGES.append(email.message_from_bytes(b''.join(chunks), policy=email.policy.default))
                self.reply('250 queued')
            elif cmd.startswith('QUIT'):
                self.reply('221 bye')
                return
            else:
                self.reply('250 ok')


def sh(args, **kw):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kw)


def wait_for(url, what, tries=80):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1)
            return
        except OSError as exc:
            if getattr(exc, 'code', None):  # an HTTP answer, even a 404, means it is up
                return
            time.sleep(0.5)
    sys.exit(f'{what} did not start')


def post(path, body, token=None):
    req = urllib.request.Request(API + path, data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json', **({'Authorization': f'Bearer {token}'} if token else {})})
    return json.load(urllib.request.urlopen(req, timeout=10))


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    py = backend_python()
    env = {**os.environ, 'JWT_SECRET': 'e2e-secret-e2e-secret-e2e-secret-1', 'DATABASE_URL': DB_URL,
           'PUBLIC_URL': URL, 'SMTP_HOST': '127.0.0.1', 'SMTP_PORT': str(SMTP_PORT), 'SMTP_SECURITY': 'none',
           'SMTP_FROM': 'Paisa <paisa@example.test>', 'SMTP_USER': '', 'PYTHONWARNINGS': 'ignore'}
    sh(['docker', 'exec', 'postgres', 'psql', '-U', 'paisa', '-d', 'postgres', '-c', f'DROP DATABASE IF EXISTS {DB}'])
    sh(['docker', 'exec', 'postgres', 'psql', '-U', 'paisa', '-d', 'postgres', '-c', f'CREATE DATABASE {DB}'])
    backend = ROOT / 'backend'
    sh([py, '-m', 'alembic', 'upgrade', 'head'], cwd=backend, env=env)
    sh([py, '-c', (
        'import asyncio\n'
        'from app.database import async_session_maker\n'
        'from app.auth import service\n'
        'async def go():\n'
        '    async with async_session_maker() as s:\n'
        '        u = await service.create_user(s, username="boss", password="boss-password-1", name="Boss", email="boss@example.com", is_admin=True)\n'
        '        from datetime import datetime, timezone\n'
        '        u.setup_completed_at = datetime.now(timezone.utc)\n'
        '        await s.commit()\n'
        'asyncio.run(go())\n')], cwd=backend, env=env)

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    smtp = Server(('127.0.0.1', SMTP_PORT), SmtpHandler)
    threading.Thread(target=smtp.serve_forever, daemon=True).start()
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
        check(json.load(urllib.request.urlopen(f'{API}/auth/config'))['email_enabled'] is True, 'the server reports email on')
        post('/auth/access-requests', {'email': 'asha@example.com', 'name': 'Asha Rao', 'message': 'hello'})

        launch = {}
        if os.environ.get('PLAYWRIGHT_CHROMIUM_PATH'):
            launch['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_PATH']
            if 'ms-playwright' not in launch['executable_path']:
                sys.exit('PLAYWRIGHT_CHROMIUM_PATH must be inside a ms-playwright cache: only the bundled Chromium is used')
        with sync_playwright() as p:
            browser = p.chromium.launch(**launch)

            def context(width):
                ctx = browser.new_context(viewport={'width': width, 'height': 800})

                def forward(route, request):
                    path = request.url.split('/api', 1)[1]
                    try:
                        route.fulfill(response=route.fetch(url=API + path))
                    except Exception:  # the page or context closed while the call was in flight
                        pass

                ctx.route(re.compile(rf'^{URL}/api/'), forward)
                return ctx

            # ---- the admin approves, with email on
            admin_ctx = context(1280)
            admin = admin_ctx.new_page()
            errors = []
            admin.on('pageerror', lambda e: errors.append(str(e)))
            admin.goto(URL + '/login')
            admin.fill('#username', 'boss')
            admin.fill('#password', 'boss-password-1')
            admin.get_by_role('button', name='Sign in', exact=True).click()
            admin.wait_for_url(URL + '/')
            # no welcome tour over the page
            admin.evaluate("localStorage.setItem('paisa_onboarded_' + JSON.parse(localStorage.getItem('paisa_user')).id, '1')")
            admin.goto(URL + '/admin/users')
            box = admin.get_by_label('Email a link to choose a password')
            box.wait_for()
            check(box.is_checked(), 'the email option is on by default')
            admin.get_by_role('button', name='Create account').click()
            admin.get_by_text('A link to choose a password was emailed to asha@example.com').wait_for()
            check(len(MESSAGES) == 1, 'one message was sent')
            msg = MESSAGES[0]
            body = msg.get_body(preferencelist=('plain',)).get_content()
            link = re.search(r'(http\S+/set-password#\S+)', body)[1]
            check(msg['To'] == 'asha@example.com' and 'Temporary' not in body, 'it goes to the address and holds no password')
            admin.screenshot(path=str(OUT / 'email-admin-notice.png'), full_page=True)
            check(not errors, f'no page errors for the admin {errors[:2]}')
            admin_ctx.close()

            # ---- the person opens the link
            for width in (1280, 390):  # the link works once: only the last pass uses it
                ctx = context(width)
                page = ctx.new_page()
                page.goto(link)
                page.wait_for_selector('#sp-new')
                check('#' not in page.url and urlsplit(page.url).fragment == '', f'{width}: the token is removed from the address bar')
                check(page.get_by_text('asha.rao').first.is_visible() or page.get_by_text('asha').first.is_visible(), f'{width}: the username is shown')
                page.screenshot(path=str(OUT / f'set-password-{width}.png'))
                check(page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth'), f'{width}: no overflow')
                if width == 390:
                    page.fill('#sp-new', PASSWORD)
                    page.fill('#sp-confirm', PASSWORD + 'x')
                    page.get_by_role('button', name='Save and sign in').click()
                    page.get_by_text('The two passwords do not match.').wait_for()
                    page.fill('#sp-confirm', PASSWORD)
                    page.get_by_role('button', name='Save and sign in').click()
                    page.wait_for_url(re.compile(rf'^{URL}/(setup)?$'), timeout=15000)
                    check(page.evaluate("Boolean(localStorage.getItem('paisa_token'))"), '390: set the password and landed signed in')
                    check(page.evaluate("Boolean(localStorage.getItem('paisa-device'))"), '390: the browser keeps a device id')
                ctx.close()

            # ---- the used link
            ctx = context(390)
            page = ctx.new_page()
            page.goto(link)
            page.get_by_text('This link has expired').wait_for()
            page.screenshot(path=str(OUT / 'set-password-expired.png'))
            check(page.get_by_role('link', name='Ask for a new password').count() == 1, 'the used link shows the expired page')
            check(page.evaluate("localStorage.getItem('paisa_token')") is None, 'and signs nobody in')
            ctx.close()
            browser.close()
    finally:
        for proc in (web, api):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        smtp.shutdown()
        subprocess.run(['docker', 'exec', 'postgres', 'psql', '-U', 'paisa', '-d', 'postgres', '-c', f'DROP DATABASE IF EXISTS {DB}'],
                       capture_output=True)
    failed = [w for ok, w in results if not ok]
    print(f'{len(results) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)


main()
