"""Phase 23 browser checks: the public page and its redirects, both request forms, and how an admin handles requests
(badge, dashboard notice, one-click Create and Reset with the mailto: link, Copy, Dismiss). 390 and 1280.

Run from the repo root:

    python3 frontend/scripts/e2e-public-page.py [screenshot-dir]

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
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / 'coverage' / 'e2e-shots')
PORT = 5201
URL = f'http://localhost:{PORT}'
UID = '11111111-1111-4111-8111-111111111111'
ANSWER = 'Request received. An admin will look at it and reply by email.'
PW_ANSWER = 'Request received. If it matches an account, an admin will reply to the email address on that account.'
NASTY = 'a&cc=x?b@example.com'  # valid characters in an address that mean something in a mailto: link
WHEN = '2026-12-18T10:00:00Z'


def user(is_admin):
    return {'id': UID, 'username': 'boss', 'email': None, 'name': 'Boss', 'date_of_birth': None, 'default_currency': 'INR',
            'is_admin': is_admin, 'must_change_password': False, 'created_at': '2026-01-01T00:00:00Z',
            'setup_completed': True, 'theme_name': None, 'theme_mode': None}


def req(n, kind, **over):
    base = {'id': f'00000000-0000-4000-8000-00000000000{n}', 'kind': kind, 'email': None, 'name': None, 'message': None,
            'identifier': None, 'username': None, 'created_at': WHEN}
    return {**base, **over}


def pending():
    return [
        req(1, 'access', email=NASTY, name='Asha Rao', message='<b>Hello</b>, I share the flat with Ravi.'),
        req(2, 'password_reset', identifier='typed@example.com', username='meera'),
        req(3, 'password_reset', identifier='ravi', username='ravi'),
        req(4, 'access', email='spam@example.com', name='W' * 100, message='m' * 500),
    ]


class App:
    """One browser context with a mocked API."""

    def __init__(self, browser, width, height, scheme='light', who=None):
        self.ctx = browser.new_context(viewport={'width': width, 'height': height}, color_scheme=scheme,
                                       permissions=['clipboard-read', 'clipboard-write'])
        self.ctx.add_init_script(
            'window.__mail = []; HTMLAnchorElement.prototype.click = function () { window.__mail.push(this.href) };'
        )
        if who:
            stored = json.dumps(json.dumps(who))
            self.ctx.add_init_script(
                "if (!sessionStorage.getItem('seeded')) { sessionStorage.setItem('seeded', '1');"
                f"localStorage.setItem('paisa_token', 't'); localStorage.setItem('paisa_onboarded_{UID}', '1');"
                f"localStorage.setItem('paisa_user', {stored}); }}"
            )
        self.who = who
        self.requests = pending()
        self.expired = False
        self.conflict = False
        self.calls = []
        self.errors = []
        self.page = self.ctx.new_page()
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.page.route(re.compile(rf'^{URL}/api/'), self.handle)

    def handle(self, route, request):
        url = request.url.split('/api', 1)[1].split('?')[0]
        self.calls.append((request.method, url, request.post_data))

        def j(body, status=200):
            route.fulfill(status=status, content_type='application/json', body=json.dumps(body))

        if url == '/auth/config': return j({'allow_signup': False})
        if url == '/auth/access-requests': return j({'detail': ANSWER}, 202)
        if url == '/auth/password-requests': return j({'detail': PW_ANSWER}, 202)
        if url == '/auth/login': return j({'detail': 'Invalid username or password'}, 401)
        if self.expired: return j({'detail': 'Session expired'}, 401)
        if url == '/auth/me': return j(self.who)
        if url == '/review/count': return j({'pending': 0})
        if url == '/admin/users': return j([])
        if url == '/admin/users/requests': return j(self.requests)
        m = re.match(r'/admin/users/requests/([^/]+)/(.+)', url)
        if m:
            if self.conflict: return j({'detail': 'This request was already handled'}, 409)
            row = next(r for r in self.requests if r['id'] == m[1])
            self.requests = [r for r in self.requests if r['id'] != m[1]]
            if m[2] == 'dismiss': return route.fulfill(status=204)
            if row['kind'] == 'access':
                return j({'username': 'asha', 'name': row['name'], 'email': row['email'], 'password': 'TempPass23456789'})
            email = 'stored@example.com' if row['username'] == 'meera' else None
            return j({'username': row['username'], 'name': 'Meera', 'email': email, 'password': 'ResetPass2345678'})
        if url == '/dashboard/summary': return route.fulfill(status=500)
        return j([] if request.method == 'GET' else {})

    def path(self):
        return urlsplit(self.page.url).path

    def open(self, path, ends_at):
        self.page.goto(URL + path)
        self.page.wait_for_url(URL + ends_at, timeout=10000)

    def no_overflow(self):
        self.page.evaluate('Promise.all(document.getAnimations().map(a => a.finished.catch(() => {})))')
        return self.page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth')

    def shot(self, name, full=False):
        self.page.evaluate('Promise.all([document.fonts.ready, ...document.getAnimations().map(a => a.finished.catch(() => {}))])')
        self.page.screenshot(path=str(OUT / f'{name}.png'), full_page=full)


def run(browser, width, height, results):
    tag = str(width)

    def check(ok, what):
        results.append((bool(ok), what))
        print(('PASS ' if ok else 'FAIL ') + f'{tag}: {what}')

    def button(app, name, exact=True):
        return app.page.get_by_role('button', name=name, exact=exact)

    # ---- a visitor
    for scheme in ('dark', 'light'):
        v = App(browser, width, height, scheme)
        v.open('/', '/welcome')
        v.page.wait_for_selector('.welcome__title')
        v.shot(f'welcome-{tag}-{scheme}', full=True)
        check(v.no_overflow(), f'the public page has no overflow ({scheme})')
        if scheme == 'dark':
            button(v, 'Interested? Request access').click()
            v.page.wait_for_selector('#ar-name')
            v.shot(f'request-form-{tag}-dark')
            v.ctx.close()
    for path in ('/transactions', '/admin/users', '/setup', '/no-such-page'):
        v.open(path, '/welcome')
    check(True, 'protected and unknown routes go to the public page')
    v.open('/login', '/login')
    check(v.page.locator('#username').count() == 1, '/login stays directly reachable')
    v.open('/welcome', '/welcome')

    button(v, 'Interested? Request access').click()
    v.page.wait_for_selector('#ar-name')
    button(v, 'Send request').click()
    check(not [c for c in v.calls if c[0] == 'POST'], 'an empty access form is not sent')
    v.page.fill('#ar-name', 'Asha')
    v.page.fill('#ar-email', 'asha@example.com')
    v.page.fill('#ar-message', 'Hi')
    v.shot(f'request-form-{tag}')
    check(v.no_overflow(), 'the access form has no overflow')
    button(v, 'Send request').click()
    v.page.get_by_text(ANSWER).wait_for()
    sent = [json.loads(c[2]) for c in v.calls if c[1] == '/auth/access-requests']
    check(sent == [{'name': 'Asha', 'email': 'asha@example.com', 'message': 'Hi'}], 'the access form sends its fields once')
    button(v, 'Done').click()
    v.page.wait_for_selector('[role=dialog]', state='detached')

    v.page.get_by_role('link', name='Sign in').click()
    v.page.wait_for_url(URL + '/login')
    v.page.fill('#username', 'x')
    v.page.fill('#password', 'wrong')
    button(v, 'Sign in').click()
    v.page.get_by_text('Invalid username or password').wait_for()
    v.shot(f'login-{tag}')
    button(v, 'Forgot password?').click()
    v.page.fill('#pr-identifier', 'meera')
    check(v.page.get_by_text('permanently locks every email').is_visible(), 'the password form warns about stored mail')
    v.shot(f'forgot-{tag}')
    check(v.no_overflow(), 'the password form has no overflow')
    button(v, 'Ask for a new password').click()
    v.page.get_by_text(PW_ANSWER).wait_for()
    sent = [json.loads(c[2]) for c in v.calls if c[1] == '/auth/password-requests']
    check(sent == [{'identifier': 'meera'}], 'the password form sends what was typed')
    check(not v.errors, f'no page errors for a visitor {v.errors[:2]}')
    v.ctx.close()

    # ---- a signed-in user who is not an admin
    u = App(browser, width, height, who=user(False))
    u.open('/welcome', '/')
    u.page.wait_for_load_state('networkidle')
    check(u.page.locator('.dash-requests').count() == 0, 'no dashboard notice for a non-admin')
    check(u.page.locator('.sidebar__badge:visible, .bottom-nav .review-badge:visible').count() == 0, 'no badge for a non-admin')
    u.open('/admin/users', '/')
    u.page.wait_for_load_state('networkidle')
    check(not [c for c in u.calls if 'requests' in c[1]], 'a non-admin never calls the requests endpoint')
    other_tab = u.ctx.new_page()
    other_tab.route(re.compile(rf'^{URL}/api/'), u.handle)
    other_tab.goto(URL + '/more')
    other_tab.wait_for_load_state('networkidle')
    u.expired = True
    u.page.evaluate("window.dispatchEvent(new Event('focus'))")
    u.page.wait_for_url(URL + '/login')
    check(True, 'a session that expires in use goes to /login')
    other_tab.evaluate("window.dispatchEvent(new Event('focus'))")
    other_tab.wait_for_url(re.compile('/(login|welcome)$'))
    check(urlsplit(other_tab.url).path == '/login', 'so does a second tab that was open on the same session')
    u.ctx.close()

    u = App(browser, width, height, who=user(False))
    u.open('/more', '/more')
    u.page.locator('.more-page').get_by_role('button', name='Log out').click()
    u.page.wait_for_url(URL + '/login')
    u.page.wait_for_load_state('networkidle')
    check(u.path() == '/login', 'logging out lands on /login')
    u.page.reload()
    u.open('/', '/welcome')
    check(True, 'a later visit shows the public page')
    u.ctx.close()

    # ---- an admin
    a = App(browser, width, height, who=user(True))
    a.open('/', '/')
    a.page.wait_for_selector('.dash-requests')
    badge = a.page.locator('.sidebar__badge:visible, .bottom-nav .review-badge:visible')
    check(badge.count() == 1 and badge.inner_text() == '4', 'the navigation badge shows the pending count')
    a.shot(f'dashboard-notice-{tag}')
    check(a.no_overflow(), 'the dashboard has no overflow')
    a.page.get_by_role('link', name='Open requests').click()
    a.page.wait_for_url(URL + '/admin/users')
    items = a.page.locator('[aria-label=Requests] .admin-user')
    items.first.wait_for()
    check(items.count() == 4, 'the Users page lists the requests')
    check('<b>Hello</b>' in items.first.inner_text(), 'the message is shown as text')
    a.shot(f'requests-{tag}', full=True)
    check(a.no_overflow(), 'the requests list has no overflow, even with very long values')

    button(a, 'Create account').first.click()
    a.page.wait_for_selector('.admin-mail__body')
    opened = a.page.evaluate('window.__mail')
    link = a.page.get_by_role('link', name='Open mail app').get_attribute('href')
    check(opened == [link], 'Create opens the mail link once, the same one the page shows')
    parts = urlsplit(link)
    query = parse_qs(parts.query, strict_parsing=True)
    check(parts.scheme == 'mailto' and unquote(parts.path) == NASTY and '&' not in parts.path, 'the address is encoded whole')
    check(sorted(query) == ['body', 'subject'] and query['subject'] == ['Your Paisa account'], 'only a subject and a body, no added header')
    body = query['body'][0]
    check(all(x in body for x in (f'Site: {URL}', 'Username: asha', 'Temporary password: TempPass23456789',
                                  'You will choose a new password at first sign-in.')), 'the body has the sign-in details')
    check('\r\n' in body and '\n' not in body.replace('\r\n', ''), 'line breaks are CRLF')
    shown = a.page.locator('.admin-mail__body').inner_text()
    check(shown == body.replace('\r\n', '\n'), 'the page shows the same message')
    a.shot(f'created-{tag}')
    check(a.no_overflow(), 'the message has no overflow')
    button(a, 'Copy message').click()
    a.page.get_by_text('Message copied').wait_for()
    check(a.page.evaluate('navigator.clipboard.readText()') == shown, 'Copy copies the message')
    check(items.count() == 3 and badge.inner_text() == '3', 'the request and the badge count are updated')

    button(a, 'Reset password').first.click()
    a.page.wait_for_function("document.querySelectorAll('.admin-mail__body').length === 2")
    href = a.page.evaluate('window.__mail.at(-1)')
    check(href.startswith('mailto:stored%40example.com?') or href.startswith('mailto:stored@example.com?'), 'the reset mail goes to the stored address')
    check('typed' not in href, 'the typed address is not in the link')
    button(a, 'Reset password').first.click()
    a.page.get_by_text('This account has no email address.').wait_for()
    check(len(a.page.evaluate('window.__mail')) == 2, 'no mail link when the account has no address')
    no_mail = a.page.locator('.admin-shown').first
    check(no_mail.get_by_role('link').count() == 0 and no_mail.get_by_role('button', name='Copy message').count() == 1, 'only Copy is offered then')
    # plain HTTP has no navigator.clipboard
    a.page.evaluate("Object.defineProperty(navigator, 'clipboard', { value: undefined, configurable: true })")
    a.page.evaluate("document.addEventListener('copy', () => { window.__copied = document.activeElement.value })")
    no_mail.get_by_role('button', name='Copy message').click()
    a.page.wait_for_function('window.__copied')
    check('ResetPass2345678' in a.page.evaluate('window.__copied'), 'Copy works without navigator.clipboard')
    a.shot(f'handled-{tag}', full=True)

    a.conflict = True
    button(a, 'Create account').first.click()
    a.page.get_by_text('This request was already handled').wait_for()
    check(len(a.page.evaluate('window.__mail')) == 2, 'a 409 shows its reason and opens nothing')
    a.conflict = False
    button(a, 'Dismiss').first.click()
    a.page.get_by_text('No requests waiting.').wait_for()
    check(badge.count() == 0, 'after Dismiss the badge is gone')
    check(not a.errors, f'no page errors for an admin {a.errors[:2]}')
    a.ctx.close()


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    launch = {}
    if os.environ.get('PLAYWRIGHT_CHROMIUM_PATH'):
        launch['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_PATH']
        if 'ms-playwright' not in launch['executable_path']:
            sys.exit('PLAYWRIGHT_CHROMIUM_PATH must be inside a ms-playwright cache: only the bundled Chromium is used')
    server = subprocess.Popen(
        ['node', 'node_modules/vite/bin/vite.js', '--port', str(PORT), '--strictPort'],
        cwd=ROOT / 'frontend', stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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
            browser = p.chromium.launch(**launch)
            run(browser, 390, 800, results)
            run(browser, 1280, 800, results)
            browser.close()
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
    failed = [w for ok, w in results if not ok]
    print(f'{len(results) - len(failed)} passed, {len(failed)} failed')
    sys.exit(1 if failed else 0)


main()
