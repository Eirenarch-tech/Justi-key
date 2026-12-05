"""JustiKey HTTP application server.

Built entirely on Python's standard library http.server. Implements:
  - two-step login (password, then TOTP)
  - random server-side session tokens, HttpOnly + SameSite cookies
  - CSRF protection on state-changing requests
  - warrant/legal-authority authorization requests
  - independent second-person approval (with TOTP) — self-approval is
    technically prohibited, not just discouraged by policy
  - policy-checked, narrowly-scoped disclosure of protected LPR records
  - a hash-chained audit ledger for every sensitive action
  - an authenticated ingest endpoint for sensor/simulator observations
"""
import hmac
import json
import re
import secrets
import sys
import traceback
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import (adapters, anchor, approvals, audit, config, crypto_utils, db, models,
               policy, templates, timeutil)
from . import confidence as certainty

SESSION_COOKIE = config.SESSION_COOKIE_NAME
PENDING_COOKIE = config.PENDING_COOKIE_NAME
# A double-submit token for the one form reachable before any session exists.
# _check_csrf's token lives in a session row, which /login does not have yet;
# this one lives in its own short-lived cookie instead, compared against a
# matching hidden field. It stops a cross-site POST from completing a login
# as the attacker's own account under the victim's browser (a session the
# victim might then unknowingly use, e.g. searches attributed to it) --
# SameSite=Lax already blocks that in current browsers, but a cookie
# attribute is not load-bearing on its own in this codebase's style.
LOGIN_CSRF_COOKIE = "jk_login_csrf"

ROLES = ("requester", "approver", "auditor")

# A fixed hash used to spend the same PBKDF2 work on a login attempt for an
# unknown username as for a known one. Without it, an unknown username
# returns immediately while a known one costs a full PBKDF2 derivation,
# which times the difference and turns the login form into a username oracle.
_DUMMY_SALT = "00" * 16
_DUMMY_HASH, _ = crypto_utils.hash_password("password-that-is-never-valid", _DUMMY_SALT)


class HttpError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class Redirect(Exception):
    def __init__(self, location):
        super().__init__(location)
        self.location = location


ROUTES = []


def route(method, pattern):
    regex = re.compile("^" + pattern + "$")

    def deco(fn):
        ROUTES.append((method, regex, fn))
        return fn

    return deco


def build_set_cookie(name, value, max_age=None):
    parts = [f"{name}={value}", "Path=/", "HttpOnly", "SameSite=Lax"]
    if config.COOKIE_SECURE:
        parts.append("Secure")
    if max_age is not None:
        parts.append(f"Max-Age={max_age}")
    return "; ".join(parts)


def clear_cookie(name):
    return f"{name}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"


class Handler(BaseHTTPRequestHandler):
    server_version = "JustiKey/0.1"
    # Every response sets Content-Length (redirects included), so connections
    # can safely be reused.
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- dispatch -----------------------------------------------------

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method):
        parsed = urlparse(self.path)
        path = parsed.path
        self.query = parse_qs(parsed.query)
        self.session_row = None
        self.pending_row = None
        self.current_user = None
        self._responded = False
        self.body = b""
        self.conn = None
        try:
            # Read the body before routing. A handler that rejects a request
            # early (an auth redirect, a role check) would otherwise leave the
            # body unread in the socket and desynchronize the next request on
            # a reused connection.
            if method == "POST" and not self._read_body():
                return
            self.conn = db.get_connection()
            self.current_user = self._load_user()
            for m, regex, fn in ROUTES:
                if m != method:
                    continue
                match = regex.match(path)
                if match:
                    try:
                        fn(self, **match.groupdict())
                    except Redirect as r:
                        self._redirect(r.location)
                    except HttpError as e:
                        self._send_html(
                            e.code,
                            templates.layout(str(e.code), "", user=self.current_user, csrf_token=self._csrf_for_nav(), error=e.message),
                        )
                    return
            self._send_html(
                404, templates.layout("Not Found", "", user=self.current_user, csrf_token=self._csrf_for_nav(), error="404 Not Found")
            )
        except Exception:
            # Log the detail server-side; show the client nothing but a
            # generic message, so an unexpected fault cannot leak internals.
            traceback.print_exc(file=sys.stderr)
            if not self._responded:
                self._send_html(500, templates.layout(
                    "Server error", "", user=None,
                    error="Internal server error. The incident has been logged."))
        finally:
            if self.conn is not None:
                self.conn.close()

    # -- request helpers ------------------------------------------------

    def _get_cookie(self, name):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _load_user(self):
        token = self._get_cookie(SESSION_COOKIE)
        if not token:
            return None
        session = models.get_session(self.conn, token, kind="full")
        if not session:
            return None
        user = models.get_user_by_id(self.conn, session["user_id"])
        if user:
            self.session_row = session
        return user

    def _load_pending(self):
        token = self._get_cookie(PENDING_COOKIE)
        if not token:
            return None
        pending = models.get_session(self.conn, token, kind="pending")
        self.pending_row = pending
        return pending

    def _read_body(self):
        """Read the request body once, enforcing a size cap.

        Returns False (having already responded) if the request should not
        proceed.
        """
        if "Transfer-Encoding" in self.headers:
            # This server understands exactly one way to delimit a body:
            # Content-Length. A request that also carries Transfer-Encoding
            # has bytes on the wire this handler was never going to read
            # (chunk sizes, chunk data, the trailing 0-length chunk) --
            # on a reused HTTP/1.1 connection those leftover bytes become
            # the start of whatever the client sends next, which a front-end
            # proxy may read as a second, attacker-shaped request smuggled
            # onto the same backend connection. Refuse instead of guessing.
            self.close_connection = True
            self._send_json(400, {"error": "Transfer-Encoding is not supported"})
            return False
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self._send_json(400, {"error": "invalid Content-Length"})
            return False
        if length > config.MAX_BODY_BYTES:
            self.close_connection = True
            self._send_json(413, {"error": "request body too large"})
            return False
        self.body = self.rfile.read(length) if length else b""
        return True

    def _parse_form(self):
        data = parse_qs(self.body.decode("utf-8", errors="replace"))
        return {k: v[0] for k, v in data.items()}

    def _parse_json(self):
        if not self.body:
            return {}
        return json.loads(self.body.decode("utf-8"))

    def _csrf_for_nav(self):
        row = getattr(self, "session_row", None)
        try:
            return row["csrf_token"] if row else None
        except (KeyError, IndexError, TypeError):
            return None

    def _check_csrf(self, form, session_row=None):
        session_row = session_row or self.session_row
        if not session_row:
            raise HttpError(403, "Missing session; please log in again.")
        token = form.get("csrf_token", "")
        if not token or not hmac.compare_digest(token, session_row["csrf_token"]):
            raise HttpError(403, "Invalid or missing CSRF token.")

    def _require_login(self, roles=None):
        if not self.current_user:
            raise Redirect("/login")
        if roles and self.current_user["role"] not in roles:
            raise HttpError(403, "Your role does not permit this action.")
        return self.current_user

    # -- response helpers -------------------------------------------------

    def _begin_response(self, code, content_type, length, cookies):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        # Disclosed records must never be written to a browser or proxy cache.
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, private")
        self.send_header("Pragma", "no-cache")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self._responded = True

    def _send_html(self, code, html_str, cookies=None):
        body = html_str.encode("utf-8")
        self._begin_response(code, "text/html; charset=utf-8", len(body), cookies)
        self.wfile.write(body)

    def _redirect(self, location, cookies=None):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, private")
        for c in cookies or []:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        self._responded = True

    def _send_json(self, code, obj, cookies=None):
        body = json.dumps(obj).encode("utf-8")
        self._begin_response(code, "application/json", len(body), cookies)
        self.wfile.write(body)

    def _page(self, title, body, error=None, flash=None):
        return templates.layout(title, body, user=self.current_user, csrf_token=self._csrf_for_nav(), error=error, flash=flash)


# ===========================================================================
# Home
# ===========================================================================

@route("GET", "/")
def home(h):
    raise Redirect("/dashboard" if h.current_user else "/login")


@route("GET", "/healthz")
def healthz(h):
    h._send_json(200, {"status": "ok"})


# ===========================================================================
# Authentication: password, then TOTP
# ===========================================================================

def _login_form_html(login_csrf_token):
    token = templates.escape(login_csrf_token)
    return f"""
<div class="card" style="max-width:420px;margin:40px auto;">
<h2>Sign in</h2>
<form method="post" action="/login">
<input type="hidden" name="login_csrf_token" value="{token}">
<label>Username</label>
<input type="text" name="username" autocomplete="username" required autofocus>
<label>Password</label>
<input type="password" name="password" autocomplete="current-password" required>
<button type="submit">Continue</button>
</form>
<p class="hint">This is a laboratory prototype. Demo credentials were printed to the
server console on first startup. Second-factor codes can be generated with
<code>scripts/show_totp.py &lt;username&gt;</code>.</p>
</div>
"""


def _login_page(h, code=200, error=None):
    """A fresh double-submit token every time the login form is (re)shown."""
    token = secrets.token_urlsafe(24)
    h._send_html(code, h._page("Sign in", _login_form_html(token), error=error),
                cookies=[build_set_cookie(LOGIN_CSRF_COOKIE, token,
                                          config.PENDING_LOGIN_LIFETIME_SECONDS)])


@route("GET", "/login")
def login_form(h):
    if h.current_user:
        raise Redirect("/dashboard")
    _login_page(h)


@route("POST", "/login")
def login_submit(h):
    if h.current_user:
        raise Redirect("/dashboard")
    form = h._parse_form()

    # Checked before any password work: a cross-site POST carries no cookie
    # of its own to match, so this is refused before it can start a session
    # the victim's browser did not ask for (login CSRF).
    cookie_token = h._get_cookie(LOGIN_CSRF_COOKIE) or ""
    if not cookie_token or not hmac.compare_digest(form.get("login_csrf_token", ""), cookie_token):
        _login_page(h, error="Your session timed out; please try again.")
        return

    username = (form.get("username") or "").strip()
    password = form.get("password") or ""

    locked_for = models.login_lock_remaining(h.conn, username) if username else 0
    if locked_for:
        audit.append_event(h.conn, "login_blocked", username, {"locked_seconds": locked_for})
        _login_page(h, error=(
            f"Too many failed attempts. This account is locked for another "
            f"{locked_for // 60 + 1} minute(s)."))
        return

    user = models.get_user_by_username(h.conn, username)
    if user is None:
        # Spend the same PBKDF2 work as a real check so response time does
        # not reveal whether the username exists.
        crypto_utils.verify_password(password, _DUMMY_SALT, _DUMMY_HASH)
        ok = False
    else:
        ok = crypto_utils.verify_password(password, user["salt"], user["password_hash"])
    if not ok:
        failures, locked = (models.record_login_failure(h.conn, username)
                            if username else (0, 0))
        audit.append_event(h.conn, "login_failed", username or "(blank)", {
            "reason": "bad_credentials", "failures": failures, "locked_seconds": locked})
        _login_page(h, error="Invalid username or password.")
        return
    models.clear_login_failures(h.conn, username)
    token = models.create_pending_session(h.conn, user["id"])
    h._redirect("/login/totp", cookies=[build_set_cookie(PENDING_COOKIE, token, config.PENDING_LOGIN_LIFETIME_SECONDS)])


TOTP_FORM = """
<div class="card" style="max-width:420px;margin:40px auto;">
<h2>Two-factor verification</h2>
<form method="post" action="/login/totp">
%s
<label>6-digit authenticator code</label>
<input type="text" name="code" inputmode="numeric" pattern="[0-9]*" maxlength="6" required autofocus>
<button type="submit">Verify</button>
</form>
</div>
"""


def _totp_page(h, pending, error=None):
    body = TOTP_FORM % templates.csrf_field(pending["csrf_token"])
    return h._page("Two-factor verification", body, error=error)


@route("GET", "/login/totp")
def login_totp_form(h):
    pending = h._load_pending()
    if not pending:
        raise Redirect("/login")
    h._send_html(200, _totp_page(h, pending))


@route("POST", "/login/totp")
def login_totp_submit(h):
    pending = h._load_pending()
    if not pending:
        raise Redirect("/login")
    form = h._parse_form()
    h._check_csrf(form, session_row=pending)
    user = models.get_user_by_id(h.conn, pending["user_id"])
    code = form.get("code", "")
    if not user or not models.consume_totp(h.conn, user, code, "login"):
        audit.append_event(h.conn, "login_totp_failed", user["username"] if user else "(unknown)", {})
        h._send_html(200, _totp_page(h, pending, error="Invalid, expired, or already-used code."))
        return
    models.delete_session(h.conn, h._get_cookie(PENDING_COOKIE))
    full_token = models.create_full_session(h.conn, user["id"])
    audit.append_event(h.conn, "login_success", user["username"], {"role": user["role"]})
    h._redirect(
        "/dashboard",
        cookies=[
            clear_cookie(PENDING_COOKIE),
            build_set_cookie(SESSION_COOKIE, full_token, config.SESSION_LIFETIME_SECONDS),
        ],
    )


@route("POST", "/logout")
def logout(h):
    if h.current_user and h.session_row:
        form = h._parse_form()
        h._check_csrf(form)
        audit.append_event(h.conn, "logout", h.current_user["username"], {})
        models.delete_session(h.conn, h._get_cookie(SESSION_COOKIE))
    h._redirect("/login", cookies=[clear_cookie(SESSION_COOKIE)])


# ===========================================================================
# Dashboard
# ===========================================================================

@route("GET", "/dashboard")
def dashboard(h):
    user = h._require_login()
    total_events = models.count_events(h.conn)
    discarded = models.count_low_certainty_rejects(h.conn)
    pending_auth = models.count_pending_authorizations(h.conn)
    active_auth = models.count_active_authorizations(h.conn)
    audit_entries = models.count_audit_entries(h.conn)

    role_note = {
        "requester": "You may create authorization requests and search protected records "
                     "once your requests are independently approved.",
        "approver": "You may independently review and approve or deny pending authorization "
                    "requests. You cannot approve your own requests.",
        "auditor": "You have read-only oversight access to all authorization requests and the "
                   "tamper-evident audit ledger.",
    }[user["role"]]

    body = f"""
<div class="card"><h2>System status</h2>
<div class="stats">
<div class="stat"><span class="n">{total_events}</span><span class="label">LPR observations ingested</span></div>
<div class="stat"><span class="n">{discarded}</span><span class="label">Low-certainty reads discarded</span></div>
<div class="stat"><span class="n">{pending_auth}</span><span class="label">Pending authorization requests</span></div>
<div class="stat"><span class="n">{active_auth}</span><span class="label">Active (approved, unexpired) authorizations</span></div>
<div class="stat"><span class="n">{audit_entries}</span><span class="label">Audit ledger entries</span></div>
</div>
<p class="hint">Counts only. No plate-level history is shown here or anywhere without an
approved, scoped authorization.</p>
</div>
<div class="card"><h2>Signed in as {templates.escape(user["username"])} ({templates.escape(user["role"])})</h2>
<p class="muted">{role_note}</p>
</div>
"""
    h._send_html(200, h._page("Dashboard", body))


# ===========================================================================
# Authorizations (warrant / legal-authority requests)
# ===========================================================================

@route("GET", "/authorizations")
def authorizations_list(h):
    user = h._require_login()
    rows = models.list_authorizations(h.conn, user)
    show_requester = user["role"] != "requester"
    header = "<th>Requester</th>" if show_requester else ""
    trs = []
    for r in rows:
        eff = models.effective_status(r)
        req_cell = f"<td>{templates.escape(r['requester_username'])}</td>" if show_requester else ""
        trs.append(f"""<tr>
<td><a href="/authorizations/{r['id']}">#{r['id']}</a></td>
<td>{templates.escape(r['case_number'])}</td>
<td>{templates.escape(r['target_plate'])}</td>
{req_cell}
<td>{templates.status_badge(eff)}</td>
<td>{templates.escape(r['requested_at'][:19])}</td>
</tr>""")
    table = f"""<table><thead><tr>
<th>ID</th><th>Case</th><th>Target plate</th>{header}<th>Status</th><th>Requested</th>
</tr></thead><tbody>{''.join(trs) or '<tr><td colspan="6" class="muted">No authorization requests yet.</td></tr>'}</tbody></table>"""

    heading = "My requests" if user["role"] == "requester" else "Authorization requests"
    new_link = '<p><a href="/authorizations/new"><button>New request</button></a></p>' if user["role"] == "requester" else ""
    body = f'<div class="card"><h2>{heading}</h2>{new_link}{table}</div>'
    h._send_html(200, h._page(heading, body))


NEW_AUTH_FORM = """
<div class="card" style="max-width:560px;">
<h2>New access authorization</h2>
<p class="hint">This does not grant access by itself. A different, independently authenticated
approver must review and approve this request before any records can be disclosed.</p>
<form method="post" action="/authorizations/new">
%s
<label>Case number</label>
<input type="text" name="case_number" required placeholder="CASE-2026-001">
<label>Legal authority (warrant / court order reference)</label>
<input type="text" name="legal_authority" required placeholder="Warrant 2026-001">
<label>Investigative purpose</label>
<textarea name="purpose" rows="3" required></textarea>
<label>Target plate (exact match required at search time)</label>
<input type="text" name="target_plate" required placeholder="ABC123">
<label>Authorized window start (UTC)</label>
<input type="datetime-local" name="window_start" required>
<label>Authorized window end (UTC)</label>
<input type="datetime-local" name="window_end" required>
<button type="submit">Submit request</button>
</form>
</div>
"""


@route("GET", "/authorizations/new")
def new_authorization_form(h):
    user = h._require_login(roles=["requester"])
    body = NEW_AUTH_FORM % templates.csrf_field(h.session_row["csrf_token"])
    h._send_html(200, h._page("New request", body))


@route("POST", "/authorizations/new")
def new_authorization_submit(h):
    user = h._require_login(roles=["requester"])
    form = h._parse_form()
    h._check_csrf(form)
    required = ["case_number", "legal_authority", "purpose", "target_plate", "window_start", "window_end"]
    missing = [f for f in required if not (form.get(f) or "").strip()]
    if missing:
        body = NEW_AUTH_FORM % templates.csrf_field(h.session_row["csrf_token"])
        h._send_html(200, h._page("New request", body, error="All fields are required."))
        return
    try:
        window_start = models.parse_datetime_local_utc(form["window_start"])
        window_end = models.parse_datetime_local_utc(form["window_end"])
    except ValueError:
        body = NEW_AUTH_FORM % templates.csrf_field(h.session_row["csrf_token"])
        h._send_html(200, h._page("New request", body, error="Invalid date/time."))
        return
    if window_end <= window_start:
        body = NEW_AUTH_FORM % templates.csrf_field(h.session_row["csrf_token"])
        h._send_html(200, h._page("New request", body, error="Window end must be after window start."))
        return
    within_limit, max_days = policy.check_window_breadth(window_start, window_end)
    if not within_limit:
        span = policy.window_days(window_start, window_end)
        audit.append_event(h.conn, "authorization_refused", user["username"], {
            "reason": "window_too_broad", "requested_days": round(span, 1),
            "max_days": max_days})
        body = NEW_AUTH_FORM % templates.csrf_field(h.session_row["csrf_token"])
        h._send_html(200, h._page("New request", body, error=(
            f"The requested window spans {span:.0f} days; the maximum is {max_days}. "
            f"Narrow the period, or raise it in policy if the investigation "
            f"genuinely requires more.")))
        return

    auth_id = models.create_authorization(
        h.conn,
        case_number=form["case_number"].strip(),
        legal_authority=form["legal_authority"].strip(),
        purpose=form["purpose"].strip(),
        target_plate=form["target_plate"].strip(),
        window_start=window_start,
        window_end=window_end,
        requested_by=user["id"],
    )
    audit.append_event(h.conn, "authorization_requested", user["username"], {
        "authorization_id": auth_id,
        "case_number": form["case_number"].strip(),
        "target_plate": form["target_plate"].strip().upper(),
    })
    h._redirect(f"/authorizations/{auth_id}")


def _authorization_detail_body(h, user, auth_row):
    eff = models.effective_status(auth_row)
    requester_name = auth_row["requester_username"]
    approver_name = auth_row["approver_username"]

    rows = f"""
<tr><th>Case number</th><td>{templates.escape(auth_row['case_number'])}</td></tr>
<tr><th>Legal authority</th><td>{templates.escape(auth_row['legal_authority'])}</td></tr>
<tr><th>Investigative purpose</th><td>{templates.escape(auth_row['purpose'])}</td></tr>
<tr><th>Target plate</th><td>{templates.escape(auth_row['target_plate'])}</td></tr>
<tr><th>Authorized window</th><td>{templates.escape(auth_row['window_start'])} &ndash; {templates.escape(auth_row['window_end'])}</td></tr>
<tr><th>Requested by</th><td>{templates.escape(requester_name)}</td></tr>
<tr><th>Requested at</th><td>{templates.escape(auth_row['requested_at'])}</td></tr>
<tr><th>Status</th><td>{templates.status_badge(eff)}</td></tr>
"""
    if approver_name:
        rows += f"<tr><th>Reviewed by</th><td>{templates.escape(approver_name)}</td></tr>"
    if auth_row["approved_at"]:
        rows += f"<tr><th>Reviewed at</th><td>{templates.escape(auth_row['approved_at'])}</td></tr>"
    if auth_row["status"] == "approved":
        rows += f"<tr><th>Approval expires</th><td>{templates.escape(auth_row['approval_expires_at'])}</td></tr>"
    if auth_row["denial_reason"]:
        rows += f"<tr><th>Denial reason</th><td>{templates.escape(auth_row['denial_reason'])}</td></tr>"

    actions = ""
    if user["role"] == "approver" and auth_row["status"] == "pending":
        if auth_row["requested_by"] == user["id"]:
            actions = '<p class="hint">You requested this authorization, so you cannot approve or deny it. A different approver must review it.</p>'
        else:
            actions = f"""
<div class="actions">
<a href="/authorizations/{auth_row['id']}/approve"><button>Approve (requires TOTP)</button></a>
<form method="post" action="/authorizations/{auth_row['id']}/deny" class="inline">
{templates.csrf_field(h.session_row['csrf_token'])}
<input type="text" name="reason" placeholder="Reason for denial" required style="display:inline-block;width:260px;">
<button type="submit" class="danger">Deny</button>
</form>
</div>
"""
    if user["role"] == "requester" and auth_row["requested_by"] == user["id"] and eff == "approved":
        actions += '<p><a href="/search"><button class="secondary">Go to authorized search</button></a></p>'

    return f'<div class="card"><h2>Authorization #{auth_row["id"]}</h2><table>{rows}</table>{actions}</div>'


@route("GET", r"/authorizations/(?P<auth_id>\d+)")
def authorization_detail(h, auth_id):
    user = h._require_login()
    auth_row = models.get_authorization_with_names(h.conn, int(auth_id))
    if not auth_row:
        raise HttpError(404, "Authorization not found.")
    if user["role"] == "requester" and auth_row["requested_by"] != user["id"]:
        raise HttpError(403, "You may only view your own authorization requests.")
    h._send_html(200, h._page(f"Authorization #{auth_id}", _authorization_detail_body(h, user, auth_row)))


@route("GET", r"/authorizations/(?P<auth_id>\d+)/approve")
def approve_form(h, auth_id):
    user = h._require_login(roles=["approver"])
    auth_row = models.get_authorization(h.conn, int(auth_id))
    if not auth_row:
        raise HttpError(404, "Authorization not found.")
    if auth_row["status"] != "pending":
        raise HttpError(400, "This authorization is no longer pending.")
    if auth_row["requested_by"] == user["id"]:
        raise HttpError(403, "You cannot approve your own request. A second, independent approver is required.")
    body = f"""
<div class="card" style="max-width:480px;">
<h2>Approve authorization #{auth_row['id']}</h2>
<p>Case <code>{templates.escape(auth_row['case_number'])}</code> &mdash; plate
<code>{templates.escape(auth_row['target_plate'])}</code></p>
<p class="hint">You are about to sign this authorization. Your password unlocks the
signing key that only you hold, so the approval carries your name in a form that can be
verified later and cannot be altered afterwards.</p>
<form method="post" action="/authorizations/{auth_row['id']}/approve">
{templates.csrf_field(h.session_row['csrf_token'])}
<label>Your password</label>
<input type="password" name="password" autocomplete="current-password" required autofocus>
<label>6-digit authenticator code</label>
<input type="text" name="code" inputmode="numeric" pattern="[0-9]*" maxlength="6" required>
<button type="submit">Sign and approve</button>
</form>
</div>
"""
    h._send_html(200, h._page("Approve authorization", body))


@route("POST", r"/authorizations/(?P<auth_id>\d+)/approve")
def approve_submit(h, auth_id):
    user = h._require_login(roles=["approver"])
    form = h._parse_form()
    h._check_csrf(form)
    auth_row = models.get_authorization(h.conn, int(auth_id))
    if not auth_row:
        raise HttpError(404, "Authorization not found.")
    if auth_row["requested_by"] == user["id"]:
        audit.append_event(h.conn, "self_approval_denied", user["username"], {"authorization_id": int(auth_id)})
        raise HttpError(403, "You cannot approve your own request.")
    # Password step-up: the approver's signing key is wrapped under it, so
    # the server can only sign while the approver is actually present.
    password = form.get("password", "")
    if not crypto_utils.verify_password(password, user["salt"], user["password_hash"]):
        audit.append_event(h.conn, "approval_password_failed", user["username"],
                           {"authorization_id": int(auth_id)})
        raise HttpError(403, "Password incorrect.")

    # A fresh code per approval: consuming it prevents one code from
    # rubber-stamping several requests inside the same 30-second step.
    if not models.consume_totp(h.conn, user, form.get("code", ""), "approval"):
        audit.append_event(h.conn, "approval_totp_failed", user["username"], {"authorization_id": int(auth_id)})
        raise HttpError(403, "Invalid, expired, or already-used authenticator code.")

    signing_key = _approver_signing_key(h, user, password)
    ok, reason = models.approve_authorization(h.conn, int(auth_id), user["id"],
                                              signing_key=signing_key)
    if not ok:
        audit.append_event(h.conn, "approval_denied", user["username"], {
            "authorization_id": int(auth_id), "reason": reason,
        })
        raise HttpError(400, f"Could not approve request: {reason}")
    audit.append_event(h.conn, "authorization_approved", user["username"], {
        "authorization_id": int(auth_id),
        "target_plate": auth_row["target_plate"],
        "signed": signing_key is not None,
    })
    h._redirect(f"/authorizations/{auth_id}")


def _approver_signing_key(h, user, password):
    """Unlock this approver's signing key, creating one on first use.

    Existing approvers predate signing, and their password is only available
    at this moment, so the key is generated here rather than at account
    creation. Failing to sign is not silently tolerated: an unsigned approval
    would look identical to a signed one in the database while proving
    nothing.
    """
    if not approvals.SIGNING_AVAILABLE:
        raise HttpError(500, "Approval signing is unavailable on this server.")
    if not user["signing_pub"]:
        public_hex, wrapped, salt = approvals.generate_signing_key(password)
        models.set_signing_key(h.conn, user["id"], public_hex, wrapped, salt)
        audit.append_event(h.conn, "approver_key_created", user["username"],
                           {"public_key": public_hex})
        user = models.get_user_by_id(h.conn, user["id"])
    try:
        return approvals.unwrap_signing_key(user, password)
    except approvals.ApprovalKeyError as exc:
        audit.append_event(h.conn, "approver_key_unusable", user["username"], {"reason": str(exc)})
        raise HttpError(403, "Your signing key could not be unlocked.") from exc


@route("POST", r"/authorizations/(?P<auth_id>\d+)/deny")
def deny_submit(h, auth_id):
    user = h._require_login(roles=["approver"])
    form = h._parse_form()
    h._check_csrf(form)
    reason = (form.get("reason") or "").strip() or "No reason given"
    ok, err = models.deny_authorization(h.conn, int(auth_id), user["id"], reason)
    if not ok:
        raise HttpError(400, f"Could not deny request: {err}")
    audit.append_event(h.conn, "authorization_denied", user["username"], {
        "authorization_id": int(auth_id), "reason": reason,
    })
    h._redirect(f"/authorizations/{auth_id}")


# ===========================================================================
# Authorized search / disclosure
# ===========================================================================

@route("GET", "/search")
def search_form(h):
    user = h._require_login(roles=["requester"])
    active = models.list_active_authorizations_for_user(h.conn, user["id"])
    if not active:
        body = '<div class="card"><h2>Authorized search</h2>' \
               '<p class="muted">You have no approved, unexpired authorizations. ' \
               '<a href="/authorizations/new">Create a request</a> and have it independently approved first.</p></div>'
        h._send_html(200, h._page("Search", body))
        return
    options = "".join(
        f'<option value="{r["id"]}">#{r["id"]} &mdash; case {templates.escape(r["case_number"])} '
        f'&mdash; plate {templates.escape(r["target_plate"])} '
        f'(expires {templates.escape(r["approval_expires_at"][:19])})</option>'
        for r in active
    )
    # Proof of presence. An approval is a bearer capability until its owner
    # shows up for the specific request, so the password is collected here and
    # used to sign this disclosure -- not merely to prove you are logged in.
    presence_field = ""
    if config.PRESENCE_MODE != "off" and user["signing_pub"]:
        hardware = models.webauthn_credentials_for(h.conn, user["id"])
        if hardware:
            presence_field = (
                '<p class="hint">This account uses a security key. Confirm the search on '
                'your authenticator; a password will not open records for you.</p>')
        else:
            presence_field = (
                '<label>Your password <span class="hint">(signs this search, so a stolen '
                'approval cannot be used without you)</span></label>'
                '<input type="password" name="presence_password" '
                'autocomplete="current-password" required>')

    body = f"""
<div class="card" style="max-width:560px;">
<h2>Authorized search</h2>
<p class="hint">You may only search the exact plate named in an approved authorization, and only
while that approval remains valid.</p>
<form method="post" action="/search">
{templates.csrf_field(h.session_row['csrf_token'])}
<label>Authorization</label>
<select name="authorization_id" required>{options}</select>
<label>Plate to search</label>
<input type="text" name="plate" required placeholder="ABC123">
{presence_field}
<button type="submit">Search</button>
</form>
</div>
"""
    h._send_html(200, h._page("Search", body))


@route("POST", "/search")
def search_submit(h):
    user = h._require_login(roles=["requester"])
    form = h._parse_form()
    h._check_csrf(form)
    auth_id_raw = form.get("authorization_id", "")
    plate = form.get("plate", "")
    try:
        auth_id = int(auth_id_raw)
    except ValueError:
        raise HttpError(400, "Invalid authorization.")

    presence_key = None
    if config.PRESENCE_MODE != "off" and user["signing_pub"]:
        password = form.get("presence_password") or ""
        if password:
            try:
                presence_key = approvals.unwrap_signing_key(user, password)
            except approvals.ApprovalKeyError:
                audit.append_event(h.conn, "presence_unlock_failed", user["username"],
                                   {"authorization_id": auth_id})
                raise HttpError(403, "Your signing key could not be unlocked.")

    allowed, reason, events = policy.evaluate_disclosure(
        h.conn, auth_id, plate, user, presence_key=presence_key)

    if not allowed:
        audit.append_event(h.conn, "search_denied", user["username"], {
            "authorization_id": auth_id, "requested_plate": plate.strip().upper(), "reason": reason,
        })
        message = policy.DENIAL_MESSAGES.get(reason, "Access denied.")
        body = f'<div class="card"><h2>Search denied</h2><p>{templates.escape(message)}</p>' \
               f'<p><a href="/search">Back to search</a></p></div>'
        h._send_html(200, h._page("Search denied", body, error=message))
        return

    used = models.record_disclosure(h.conn, auth_id)
    audit.append_event(h.conn, "disclosure", user["username"], {
        "authorization_id": auth_id, "target_plate": plate.strip().upper(),
        "record_count": len(events), "disclosures_used": used,
        # "a password was typed" and "a security key was touched" are
        # different events, and the ledger should not call them both
        # "disclosure" with nothing to tell them apart.
        "presence": policy.last_presence_custody(),
    })
    body = _disclosure_results_page(h, user, auth_id, events)
    h._send_html(200, h._page("Search results", body))



def _review_status_for(event, review):
    durable = event.get("review_status")
    if durable == models.DECISION_REJECTED or (review and review.get("decision") == models.DECISION_REJECTED):
        when = (review or {}).get("confirmed_at") or event.get("reviewed_at") or ""
        stamp = (when[:19] + " UTC") if when else ""
        return (
            "Rejected as a misread"
            + (f" at {templates.escape(stamp)}." if stamp else ".")
            + " This read cannot be used for any action."
        ), "rejected"
    if durable == models.DECISION_CONFIRMED or (review and review.get("decision") == models.DECISION_CONFIRMED):
        when = (review or {}).get("confirmed_at") or event.get("reviewed_at") or ""
        stamp = templates.escape(when[:19]) if when else ""
        return (
            "Visually confirmed at " + stamp +
            " UTC. This is not a determination of guilt or identity."
        ), "confirmed"
    return "Unverified", "unverified"


def _disclosure_results_page(h, user, auth_id, events):
    """Render disclosed rows as unverified until a human visually confirms."""
    confirmed = models.confirmation_map(h.conn, auth_id)
    csrf = templates.csrf_field(h.session_row["csrf_token"])
    trs = []
    withheld_rejected = 0
    shown = 0
    for e in events:
        review = confirmed.get(e["id"])
        # `e` is a full lpr_events row, so its review_status is the durable
        # outcome; _review_status_for also folds in this authorization's own
        # confirmation. No per-row query is needed.
        status, kind = _review_status_for(e, review)
        if kind == "rejected":
            # A read a reviewer marked as a misread is not shown at all: it is
            # excluded from this result, not merely labelled.
            withheld_rejected += 1
            continue
        shown += 1
        # Where the vehicle was is the part someone could act on. Until a
        # reviewer confirms the read, show only what they need to compare it
        # to the crop: plate, time, confidence.
        actionable = kind == "confirmed"
        hold = '<span class="muted">withheld until confirmed</span>'
        if kind == "unverified":
            action = (
                '<form method="post" action="/search/crop">'
                + csrf
                + f'<input type="hidden" name="authorization_id" value="{auth_id}">'
                + f'<input type="hidden" name="event_id" value="{e["id"]}">'
                + '<button type="submit">Review plate crop</button></form>'
            )
        elif kind == "confirmed":
            action = (
                '<form method="post" action="/search/crop">'
                + csrf
                + f'<input type="hidden" name="authorization_id" value="{auth_id}">'
                + f'<input type="hidden" name="event_id" value="{e["id"]}">'
                + '<button type="submit">View plate crop</button></form>'
            )
        else:
            action = ""
        conf = e["confidence"]
        conf_s = f"{conf:.2f}" if conf is not None else ""
        trs.append(
            "<tr>"
            f"<td>{templates.escape(e['captured_at'][:19])}</td>"
            f"<td>{templates.escape(e['plate'])}</td>"
            f"<td>{templates.escape(e['camera_id']) if actionable else hold}</td>"
            f"<td>{conf_s}</td>"
            f"<td>{templates.escape(e['location'] or '') if actionable else hold}</td>"
            f"<td>{templates.escape(e['source_id'] or '') if actionable else hold}</td>"
            f"<td>{status}</td>"
            f"<td>{action}</td>"
            "</tr>"
        )
    inner = "".join(trs) or '<tr><td colspan="8" class="muted">No observations found in the authorized window.</td></tr>'
    table = (
        "<table><thead><tr>"
        "<th>Captured at (UTC)</th><th>Plate</th><th>Camera</th><th>Confidence</th>"
        "<th>Location</th><th>Source</th><th>Review</th><th></th>"
        "</tr></thead><tbody>" + inner + "</tbody></table>"
    )
    return (
        f'<div class="card"><h2>Disclosed records ({shown})</h2>'
        '<p class="hint">This disclosure has been recorded in the audit ledger. '
        "Every match is unverified until a person visually confirms the read "
        "against the sealed plate-region crop, when one was stored. "
        "Justi-key does not decide guilt or identity, and no action should be "
        "taken on an unverified match. Camera, location and source stay "
        "withheld until a reviewer confirms the plate against the crop. "
        + (f"{withheld_rejected} read(s) already rejected as misreads are "
           "excluded from this result. " if withheld_rejected else "") +
        "</p>"
        f"{table}</div>"
    )


@route("POST", "/search/crop")
def search_crop(h):
    """Unseal and display one plate-region crop on the confirmation step."""
    user = h._require_login(roles=["requester"])
    form = h._parse_form()
    h._check_csrf(form)
    try:
        auth_id = int(form.get("authorization_id", ""))
        event_id = int(form.get("event_id", ""))
    except ValueError:
        raise HttpError(400, "Invalid crop request.")
    allowed, reason, opened = policy.open_plate_crop(h.conn, auth_id, event_id, user)
    if not allowed:
        message = policy.DENIAL_MESSAGES.get(reason, "Access denied.")
        audit.append_event(h.conn, "crop_view_denied", user["username"], {
            "authorization_id": auth_id, "event_id": event_id, "reason": reason,
        })
        body = (
            f'<div class="card"><h2>Plate crop not opened</h2>'
            f"<p>{templates.escape(message)}</p>"
            f'<p><a href="/search">Back to search</a></p></div>'
        )
        h._send_html(200, h._page("Plate crop not opened", body, error=message))
        return

    audit.append_event(h.conn, "crop_viewed", user["username"], {
        "authorization_id": auth_id, "event_id": event_id,
        "has_crop": bool(opened and opened.get("has_crop")),
    })
    event = h.conn.execute("SELECT * FROM lpr_events WHERE id=?", (event_id,)).fetchone()
    review = models.confirmation_map(h.conn, auth_id).get(event_id)
    status, kind = _review_status_for(dict(event) if event else {}, review)
    csrf = templates.csrf_field(h.session_row["csrf_token"])
    hidden = (
        f'<input type="hidden" name="authorization_id" value="{auth_id}">'
        f'<input type="hidden" name="event_id" value="{event_id}">'
    )
    if opened and opened.get("has_crop") and opened.get("image_b64"):
        media = templates.escape(opened.get("media_type") or "image/png")
        # image_b64 was produced by us after a scoped unseal; it is not
        # attacker-controlled HTML. Still keep it to base64 charset.
        b64 = "".join(ch for ch in opened["image_b64"] if ch.isalnum() or ch in "+/=")
        image = (
            f'<p><img src="data:{media};base64,{b64}" alt="Tight plate-region crop" '
            f'style="max-width:400px;height:auto;border:1px solid #ccc;background:#111;"></p>'
            '<p class="hint">This is a tight plate-region crop only, not a full '
            "frame or a scene. Compare the characters to the disclosed plate. "
            "This view has been recorded in the audit ledger.</p>"
        )
    else:
        image = (
            "<p>No plate-region crop was stored for this read. You can still "
            "confirm or reject against the disclosed plate text and metadata.</p>"
        )
    if kind == "rejected":
        actions = f"<p><strong>{status}</strong></p>"
    else:
        actions = (
            f"<p>{templates.escape(status)}</p>"
            '<form method="post" action="/search/confirm" style="display:inline">'
            + csrf + hidden +
            '<input type="hidden" name="decision" value="confirmed">'
            '<button type="submit">Confirm the plate matches the crop</button></form> '
            '<form method="post" action="/search/confirm" style="display:inline">'
            + csrf + hidden +
            '<input type="hidden" name="decision" value="rejected_misread">'
            '<button type="submit">Reject as a misread</button></form>'
        )
    body = (
        '<div class="card"><h2>Visual confirmation</h2>'
        + image + actions +
        '<p class="hint">A confirmation is an attestation that someone compared '
        "the read to the crop. It is not a determination of guilt or identity, "
        "and Justi-key does not decide either. A rejection marks this read as a "
        "misread and excludes it from the disclosure results page. That is "
        "enforced on that page only, not in storage.</p>"
        '<p><a href="/search">Back to search</a></p></div>'
    )
    h._send_html(200, h._page("Visual confirmation", body))


@route("POST", "/search/confirm")
def search_confirm(h):
    """Record a human confirm or reject of one disclosed match."""
    user = h._require_login(roles=["requester"])
    form = h._parse_form()
    h._check_csrf(form)
    try:
        auth_id = int(form.get("authorization_id", ""))
        event_id = int(form.get("event_id", ""))
    except ValueError:
        raise HttpError(400, "Invalid confirmation request.")
    decision = form.get("decision") or models.DECISION_CONFIRMED
    if decision not in (models.DECISION_CONFIRMED, models.DECISION_REJECTED):
        raise HttpError(400, "Invalid review decision.")
    auth_row = models.get_authorization(h.conn, auth_id)
    if auth_row is None or auth_row["requested_by"] != user["id"]:
        raise HttpError(403, "You cannot review a match on someone else's authorization.")
    if auth_row["status"] != "approved":
        raise HttpError(403, "This authorization is not approved.")
    if not models.event_in_authorization_scope(h.conn, event_id, auth_row):
        raise HttpError(403, "That observation is not inside this authorization's scope.")
    try:
        changed = models.record_visual_review(
            h.conn, auth_id, event_id, user["id"], decision)
    except models.ReviewError as exc:
        raise HttpError(403, str(exc))
    if changed and decision == models.DECISION_CONFIRMED:
        audit.append_event(h.conn, "visual_confirmation", user["username"], {
            "authorization_id": auth_id, "event_id": event_id,
            "note": "human visual confirmation of a disclosed read; not a finding of guilt",
        })
        title, heading = "Visual confirmation", "Visual confirmation recorded"
        body_text = (
            "<p>A person has recorded that they visually reviewed this read "
            "against the plate-region crop when one was stored. "
            "That is not a determination of guilt or identity, and Justi-key "
            "does not decide either.</p>"
            '<p class="hint">No further action is authorized by this confirmation alone.</p>'
        )
    elif changed and decision == models.DECISION_REJECTED:
        audit.append_event(h.conn, "visual_rejection", user["username"], {
            "authorization_id": auth_id, "event_id": event_id,
            "note": "read marked as a misread; it cannot be used for any action",
        })
        title, heading = "Misread recorded", "Read rejected as a misread"
        body_text = (
            "<p>This read has been marked as a misread. It will not be used "
            "for any action, including under a later authorization.</p>"
        )
    else:
        title, heading = "Visual review", "Review already recorded"
        body_text = "<p>This decision was already recorded for this match.</p>"
    body = (
        f'<div class="card"><h2>{heading}</h2>'
        + body_text +
        '<p><a href="/search">Back to search</a></p></div>'
    )
    h._send_html(200, h._page(title, body))


# ===========================================================================
# Audit oversight
# ===========================================================================

@route("GET", "/audit")
def audit_view(h):
    user = h._require_login(roles=["auditor"])
    # Oversight access is itself sensitive: the ledger names every plate that
    # was ever investigated. Reading it must leave a trace, or the one role
    # able to see everything is the one role nobody can review.
    audit.append_event(h.conn, "audit_log_viewed", user["username"], {})
    rows = h.conn.execute(
        "SELECT seq, timestamp, event_type, actor, details, hash FROM audit_log ORDER BY seq DESC LIMIT 300"
    ).fetchall()
    trs = "".join(f"""<tr>
<td>{r['seq']}</td>
<td>{templates.escape(r['timestamp'][:19])}</td>
<td>{templates.escape(r['event_type'])}</td>
<td>{templates.escape(r['actor'])}</td>
<td><code style="font-size:11px;">{templates.escape(r['details'])}</code></td>
<td><code style="font-size:11px;">{templates.escape(r['hash'][:16])}&hellip;</code></td>
</tr>""" for r in rows)
    table = f"""<table><thead><tr>
<th>Seq</th><th>Timestamp</th><th>Event</th><th>Actor</th><th>Details</th><th>Hash</th>
</tr></thead><tbody>{trs or '<tr><td colspan="6" class="muted">No audit entries yet.</td></tr>'}</tbody></table>"""
    body = f"""
<div class="card"><h2>Audit ledger</h2>
<p class="hint">Most recent 300 entries. Each entry's hash incorporates the previous entry's hash,
forming a tamper-evident chain.</p>
<div class="actions">
<a href="/audit/verify"><button class="secondary">Verify integrity</button></a>
<form method="post" action="/audit/anchor" class="inline">
{templates.csrf_field(h.session_row['csrf_token'])}
<button type="submit" class="secondary">Anchor ledger head now</button>
</form>
</div>
{_anchor_status_html(h)}
{table}
</div>
"""
    h._send_html(200, h._page("Audit ledger", body))


def _anchor_status_html(h):
    """Show how current the published checkpoints are.

    Anchoring failures are deliberately non-fatal to audit writes, so the
    backlog has to be visible somewhere or a persistent failure would go
    unnoticed -- the exact silent-failure mode anchoring exists to remove.
    """
    store = anchor.AnchorStore.for_connection(h.conn, create_key=False)
    if store is None:
        return ('<p class="hint">Anchoring is not configured for this database, so '
                'truncation of the ledger tail would not be detectable.</p>')
    last = store.last()
    if last is None:
        return ('<p class="hint">No checkpoints published yet. Until one exists, deleting the '
                'most recent entries would leave a shorter chain that still verifies.</p>')
    behind = anchor.entries_since_last_anchor(h.conn, store)
    witness = f" Witness: <code>{templates.escape(config.WITNESS_URL)}</code>." if config.WITNESS_URL else \
              " No external witness configured."
    return (f'<p class="hint">Last checkpoint: anchor #{last["anchor_seq"]} at audit seq='
            f'{last["audit_seq"]} ({templates.escape(last["created_at"][:19])}); '
            f'{behind} entr{"y" if behind == 1 else "ies"} since.{witness}</p>')


@route("POST", "/audit/anchor")
def audit_anchor(h):
    user = h._require_login(roles=["auditor"])
    form = h._parse_form()
    h._check_csrf(form)
    store = anchor.AnchorStore.for_connection(h.conn)
    if store is None:
        raise HttpError(400, "Anchoring is not configured for this database.")
    record = anchor.create_anchor(h.conn, store)
    if record is None:
        raise Redirect("/audit")
    audit.append_event(h.conn, "audit_anchored", user["username"], {
        "anchor_seq": record["anchor_seq"], "audit_seq": record["audit_seq"],
    })
    h._redirect("/audit")


@route("GET", "/audit/verify")
def audit_verify(h):
    user = h._require_login(roles=["auditor"])
    audit.append_event(h.conn, "audit_verified", user["username"], {})

    chain_ok, info, reason = audit.verify_chain(h.conn)
    if chain_ok:
        chain_html = (f'<p class="success">Chain: OK &mdash; {info} entries verified, '
                      f'no entry has been modified or removed from the interior.</p>')
    else:
        chain_html = (f'<p class="error">Chain: FAILED at entry seq={info}: '
                      f'{templates.escape(reason)}</p>')

    store = anchor.AnchorStore.for_connection(h.conn, create_key=False)
    if store is None:
        anchor_html = ('<p class="error">Anchors: unavailable. Without published checkpoints, '
                       'truncation of the ledger tail cannot be detected.</p>')
        anchors_ok = False
    else:
        result = anchor.verify_anchors(h.conn, store)
        cls = "success" if result["ok"] else "error"
        label = "OK" if result["ok"] else f"FAILED ({result['status']})"
        anchor_html = (f'<p class="{cls}">Anchors: {label} &mdash; '
                       f'{templates.escape(result["message"])}</p>')
        anchors_ok = result["ok"]

    verdict = ('<p>The ledger is intact.</p>' if chain_ok and anchors_ok else
               '<p><strong>This ledger has failed verification and must be treated as '
               'unreliable pending investigation.</strong></p>')

    body = f"""<div class="card"><h2>Audit integrity verification</h2>
{chain_html}
{anchor_html}
{verdict}
<p class="hint">The chain proves no entry was altered. The anchors prove none were deleted from
the end &mdash; a check the chain cannot make on its own, since removing the newest entries leaves
a shorter chain that still verifies. Verify independently from the command line with
<code>python scripts/verify_audit.py --witness &lt;url&gt;</code>, which recomputes everything
directly from the stored files and can compare against a witness this application does not
control.</p>
<p><a href="/audit">Back to audit log</a></p></div>"""
    h._send_html(200, h._page("Audit verification", body))


# ===========================================================================
# Sensor / simulator ingest
# ===========================================================================

@route("POST", "/ingest")
def ingest(h):
    """Accept observations from any registered sensor feed.

    The credential decides who the sender is; the source's registered adapter
    decides how to read what they sent. A payload cannot name its own source,
    so audit attribution here is authenticated rather than self-declared.
    """
    key_id = h.headers.get("X-JustiKey-Key-Id")
    signed = bool(key_id)    # only a verified signature lets agreement_count be believed
    if key_id:
        # Signed request: the secret never transits, and the nonce plus
        # timestamp make a captured request unreplayable.
        source, reason = models.authenticate_signed_source(
            h.conn, key_id, h.headers.get("X-JustiKey-Timestamp"),
            h.headers.get("X-JustiKey-Nonce"), h.headers.get("X-JustiKey-Signature"), h.body)
        if source is None:
            audit.append_event(h.conn, "ingest_denied", f"source:{key_id[:64]}",
                               {"reason": reason, "mode": "hmac"})
            h._send_json(401, {"error": f"signed request rejected: {reason}"})
            return
    elif not config.LAB_ALLOW_UNSIGNED_INGEST:
        # Unsigned requests are refused by default. A bearer key is replayable
        # and the body can be edited in flight; a signed request is neither.
        # One generic reason, so the reply does not say whether a presented
        # key was otherwise valid.
        audit.append_event(h.conn, "ingest_denied", "sensor:unsigned",
                           {"reason": "unsigned request refused", "mode": "none"})
        h._send_json(401, {"error": "signed requests are required; "
                                    "see docs/edge-transport.md"})
        return
    else:
        source = models.authenticate_source(h.conn, h.headers.get(config.INGEST_API_KEY_HEADER))
        if source is None:
            audit.append_event(h.conn, "ingest_denied", "sensor:unauthenticated",
                               {"reason": "unknown, revoked, or inactive credential",
                                "mode": "bearer"})
            # Deliberately one message for every bearer failure. A distinct
            # "this source requires signing" reply would confirm to an
            # attacker that the credential they hold is otherwise valid.
            h._send_json(401, {"error": "invalid, revoked, or inactive ingest credential"})
            return

    try:
        payload = h._parse_json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        h._send_json(400, {"error": "invalid JSON body"})
        return

    # A source may send one observation or a batch; batching matters for edge
    # devices reconnecting after an outage with buffered reads.
    if isinstance(payload, dict) and isinstance(payload.get("observations"), list):
        batch = payload["observations"]
    elif isinstance(payload, dict):
        batch = [payload]
    else:
        h._send_json(400, {"error": "body must be a JSON object"})
        return
    if not batch:
        h._send_json(400, {"error": "no observations supplied"})
        return
    if len(batch) > config.MAX_BATCH_OBSERVATIONS:
        h._send_json(413, {"error": f"batch exceeds {config.MAX_BATCH_OBSERVATIONS} observations"})
        return

    try:
        accepted, rejected, discarded = models.accept_observations(
            h.conn, source, batch, agreement_trusted=signed)
    except certainty.PolicyConfigError as exc:
        h._send_json(500, {"error": str(exc)})
        return

    if accepted:
        audit.append_event(h.conn, "sensor_ingest", f"source:{source['source_key']}", {
            "source_id": source["id"], "adapter": source["adapter"],
            "auth_mode": source["auth_mode"],
            "accepted": len(accepted), "rejected": len(rejected),
            "discarded_low_certainty": sum(discarded.values()),
        })
    if discarded:
        # Counts only. A discarded read must never put a plate in the ledger.
        audit.append_event(h.conn, "ingest_low_certainty", f"source:{source['source_key']}", {
            "source_id": source["id"], "discarded": sum(discarded.values()),
            "by_reason": discarded,
        })
    if rejected:
        # Malformed observations are logged too: a feed quietly failing to
        # deliver is an availability problem an operator needs to see.
        audit.append_event(h.conn, "ingest_rejected", f"source:{source['source_key']}", {
            "source_id": source["id"], "rejected": len(rejected),
            "first_error": rejected[0]["error"],
        })

    discarded_n = sum(discarded.values())
    if accepted:
        status, state = 201, "accepted"
    elif discarded_n and not rejected:
        status, state = 200, "discarded"
    else:
        status, state = 400, "rejected"
    body = {"status": state, "accepted": len(accepted), "rejected": len(rejected),
            "discarded_low_certainty": discarded_n}
    if discarded:
        body["discarded_by_reason"] = discarded
    if len(batch) == 1 and accepted:
        body["event_id"] = accepted[0]
    if rejected:
        body["errors"] = rejected[:10]
    h._send_json(status, body)


# ===========================================================================
# Server entry point
# ===========================================================================

def make_server(host="127.0.0.1", port=8080, tls_cert=None, tls_key=None, client_ca=None):
    """Build the HTTP(S) server. TLS is optional here because a reverse proxy
    often terminates it; plain HTTP is refused by the edge agent for any
    non-loopback address, so a remote sensor needs TLS somewhere.

    With `client_ca`, clients must present a certificate signed by that CA
    (mutual TLS). That is an additional layer, not a replacement for signed
    requests: the certificate says which device is connecting, the signature
    says the request is fresh and unmodified.
    """
    server = ThreadingHTTPServer((host, port), Handler)
    if tls_cert:
        import ssl
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(tls_cert, tls_key or None)
        if client_ca:
            context.load_verify_locations(client_ca)
            context.verify_mode = ssl.CERT_REQUIRED
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.tls = True
    else:
        server.tls = False
    return server


def run(host="127.0.0.1", port=8080, tls_cert=None, tls_key=None, client_ca=None):
    server = make_server(host, port, tls_cert, tls_key, client_ca)
    scheme = "https" if server.tls else "http"
    print(f"JustiKey listening on {scheme}://{host}:{port}")
    if not server.tls and host not in ("127.0.0.1", "localhost", "::1"):
        print("  WARNING: serving plain HTTP on a non-loopback address. The edge agent "
              "refuses http:// to non-local hosts; terminate TLS here (--tls-cert) "
              "or in a proxy.", file=sys.stderr)
    purge = None
    if config.RETENTION_INTERVAL_SECONDS > 0 and config.RETENTION_DAYS > 0:
        from . import retention
        purge = retention.PeriodicPurge(config.DB_PATH, config.RETENTION_INTERVAL_SECONDS).start()
        print(f"  retention: purging observations older than {config.RETENTION_DAYS} days "
              f"every {config.RETENTION_INTERVAL_SECONDS}s (JUSTIKEY_RETENTION_INTERVAL=0 turns this off)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if purge is not None:
            purge.stop()
        server.server_close()
