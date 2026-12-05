#!/usr/bin/env python3
"""One-command guided demo of the JustiKey lab prototype.

    python3 scripts/demo.py            # run the story, then keep the UI up
    python3 scripts/demo.py --no-serve # run the story and exit (CI uses this)

The demo starts a throw-away JustiKey in ./demo_data (never touching a real
justikey.db), plus an independent audit witness, then acts out the whole idea
with scripted "people" talking to the real web application over HTTP:

  1. Plates are ingested, from sample data and from the simulator.
  2. The stored history is sealed: the demo reads the raw database file and
     shows that no plate appears in it.
  3. A two-person scoped unlock: a requester asks, is refused until a second
     person signs an approval, can then read ONE plate in ONE time window and
     nothing else.
  4. The audit ledger is verified (chain, anchors, independent witness), then
     a copy of it is tampered with in two different ways, and both are caught.

Everything is synthetic. This is a laboratory prototype: it is not a
deployable system and not a compliance certificate. Standard library only.
"""
import argparse
import http.cookiejar
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib import error, parse, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from justikey.crop import render_plate  # noqa: E402
from justikey import edge_transport  # noqa: E402

DEMO_DIR = os.path.join(ROOT, "demo_data")
SAMPLE = os.path.join(ROOT, "scripts", "sample_data", "sample_observations.json")

BOLD, DIM, GREEN, RED, YELLOW, CYAN, RESET = (
    ("\033[1m", "\033[2m", "\033[32m", "\033[31m", "\033[33m", "\033[36m", "\033[0m")
    if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else ("",) * 7)


def say(msg=""):
    print(msg, flush=True)


def step(n, title):
    say(f"\n{BOLD}{CYAN}== Step {n}: {title} =={RESET}")


def ok(msg):
    say(f"  {GREEN}[ok]{RESET} {msg}")


def bad(msg):
    say(f"  {RED}[!!]{RESET} {msg}")


def note(msg):
    say(f"  {DIM}{msg}{RESET}")


class DemoError(Exception):
    pass


def expect(cond, msg):
    if not cond:
        raise DemoError(msg)


# ---------------------------------------------------------------------------
# A scripted "person" using the real web UI over HTTP
# ---------------------------------------------------------------------------

class _SameOriginRedirects(request.HTTPRedirectHandler):
    """The demo's web UI answers a login/approval POST with a 303 to another page
    of the *same* server, so the scripted browser must follow that. It follows
    only a redirect that stays on exactly the origin it started with, and
    refuses anything else (never a default-follow-anywhere opener)."""

    def __init__(self, base):
        self._origin = parse.urlparse(base)[:2]

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = parse.urlparse(parse.urljoin(req.full_url, newurl))
        if target[:2] != self._origin:
            raise edge_transport.RedirectRefused("the demo server redirected off its own origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Person:
    def __init__(self, base, username, password, totp_secret_fn):
        self.base, self.username, self.password = base, username, password
        self.totp_secret_fn = totp_secret_fn
        self.jar = http.cookiejar.CookieJar()
        self.opener = request.build_opener(request.HTTPCookieProcessor(self.jar),
                                           _SameOriginRedirects(base))

    def _do(self, req):
        try:
            with self.opener.open(req, timeout=20) as r:
                return r.status, r.read().decode("utf-8"), r.geturl()
        except error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), e.geturl()

    def get(self, path):
        return self._do(request.Request(self.base + path))

    def post(self, path, fields):
        data = parse.urlencode(fields).encode()
        return self._do(request.Request(self.base + path, data=data, method="POST"))

    def csrf(self, html):
        m = re.search(r'name="csrf_token" value="([^"]+)"', html)
        expect(m, "no CSRF token on page")
        return m.group(1)

    def login_csrf(self, html):
        m = re.search(r'name="login_csrf_token" value="([^"]+)"', html)
        expect(m, "no login CSRF token on page")
        return m.group(1)

    def login(self):
        from justikey import crypto_utils
        _, login_html, _ = self.get("/login")
        self.post("/login", {"username": self.username, "password": self.password,
                             "login_csrf_token": self.login_csrf(login_html)})
        _, html, _ = self.get("/login/totp")
        code = crypto_utils.totp_now(self.totp_secret_fn(self.username))
        status, html, url = self.post("/login/totp", {"csrf_token": self.csrf(html), "code": code})
        expect(url.endswith("/dashboard"), f"{self.username}: login failed ({status} {url})")
        return self

    def session_cookies(self):
        return [{"name": c.name, "value": c.value, "domain": "127.0.0.1", "path": "/"}
                for c in self.jar if c.name == "jk_session"]


def text_of(html):
    html = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


# ---------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------

def wait_for(url, seconds=20):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with edge_transport.urlopen_unpinned(url, 1):
                return True
        except Exception:
            time.sleep(0.2)
    return False


def run_cli(args, env):
    """Run a script, echo its output indented, return (returncode, output)."""
    p = subprocess.run([sys.executable] + args, env=env, cwd=ROOT,
                       capture_output=True, text=True)
    out = (p.stdout + p.stderr).rstrip()
    for line in out.splitlines():
        say("    " + line)
    return p.returncode, out


def copy_ledger(env, dest_dir, name):
    """Copy the ledger, its anchor log and its anchor key aside for tampering."""
    os.makedirs(dest_dir, exist_ok=True)
    src = env["JUSTIKEY_DB"]
    base, dst = src[:-3], os.path.join(dest_dir, name + ".db")
    s = sqlite3.connect(src)
    d = sqlite3.connect(dst)
    s.backup(d)
    s.close()
    d.close()
    for ext in (".anchors.jsonl", ".anchor-key"):
        if os.path.exists(base + ext):
            shutil.copy(base + ext, os.path.join(dest_dir, name + ext))
    return dst


def build_observations(now):
    data = json.load(open(SAMPLE))
    obs = []
    for o in data["observations"]:
        item = {
            "plate": o["plate"], "camera_id": o["camera_id"], "location": o["location"],
            "source_id": "demo-sample",
            "captured_at": (now - timedelta(minutes=o["minutes_ago"])).isoformat(),
        }
        if "confidence" in o:
            item["confidence"] = o["confidence"]
        if "agreement_count" in o:
            item["agreement_count"] = o["agreement_count"]
        # A synthetic tight plate-region crop, not a camera still. Stored
        # only if the read also passes the certainty policy.
        crop = render_plate(o["plate"])
        item["plate_crop"] = crop.as_data_url()
        obs.append(item)
    return data["target_plate"], obs


# ---------------------------------------------------------------------------
# The story
# ---------------------------------------------------------------------------

def port_is_free(port):
    import socket
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # same as http.server
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def story(args):
    global DEMO_DIR
    DEMO_DIR = os.path.abspath(args.data_dir)
    port, wport = args.port, args.witness_port
    for p_, label in ((port, "--port"), (wport, "--witness-port")):
        if not port_is_free(p_):
            say(f"Port {p_} is already in use. Pick another with {label} N.")
            return 2
    base, wurl = f"http://127.0.0.1:{port}", f"http://127.0.0.1:{wport}"

    if os.path.isdir(DEMO_DIR):
        shutil.rmtree(DEMO_DIR)
    os.makedirs(DEMO_DIR)

    env = dict(os.environ)
    env.update({
        "JUSTIKEY_DB": os.path.join(DEMO_DIR, "justikey.db"),
        "JUSTIKEY_WITNESS_URL": wurl,
        # the demo is a laptop prototype; development key files are fine here
        "JUSTIKEY_ANCHOR_INTERVAL": "10",
        "PYTHONUNBUFFERED": "1",
    })
    os.environ.update({k: env[k] for k in ("JUSTIKEY_DB", "JUSTIKEY_WITNESS_URL",
                                            "JUSTIKEY_ANCHOR_INTERVAL")})

    from justikey import models, db, seed  # imported after the env is set
    created, api_key = seed.seed()
    expect(api_key, "demo sensor key was not created")
    creds = {u: p for u, p, _r in seed.DEMO_USERS}

    def secret_for(username):
        conn = db.get_connection()
        try:
            return models.totp_secret_for(conn, models.get_user_by_username(conn, username))
        finally:
            conn.close()

    procs = []

    def spawn(name, argv):
        log = open(os.path.join(DEMO_DIR, name + ".log"), "w")
        procs.append((name, subprocess.Popen([sys.executable] + argv, cwd=ROOT, env=env,
                                             stdout=log, stderr=subprocess.STDOUT), log))

    def cleanup():
        for name, p, log in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
            log.close()

    try:
        say(f"{BOLD}JustiKey guided demo{RESET}  (synthetic data, laboratory prototype)")
        note(f"throw-away data in {DEMO_DIR}/ -- rerunning starts fresh")
        spawn("witness", ["scripts/witness_server.py", "--port", str(wport),
                          "--store", os.path.join(DEMO_DIR, "witness.jsonl")])
        spawn("server", ["scripts/run_server.py", "--port", str(port)])
        expect(wait_for(base + "/healthz"), f"server did not start on port {port} "
               f"(is something else using it? try --port). See server.log in the demo data directory")
        ok(f"web app on {base}, independent audit witness on {wurl}")

        # ------------------------------------------------------------------
        step(1, "Plates arrive from cameras")
        now = datetime.now(timezone.utc)
        target, sample = build_observations(now)
        body = json.dumps({"observations": sample}).encode()
        # The sensor signs every request (HMAC over time, nonce, and body); the
        # secret never goes on the wire, and unsigned ingest is refused.
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        from _signing import signed_headers
        req = request.Request(base + "/ingest", data=body, method="POST",
                              headers=dict({"Content-Type": "application/json"},
                                           **signed_headers(seed.DEMO_SOURCE_KEY, api_key, body)))
        with edge_transport.urlopen_unpinned(req, 30) as r:
            resp = json.loads(r.read())
        accepted, discarded = resp.get("accepted", 0), resp.get("discarded_low_certainty", 0)
        ok(f"sample feed: {accepted} ingested, {discarded} discarded as low-certainty "
           f"(no plate stored) -> {json.dumps(resp)[:160]}")
        expect(accepted >= 4 and discarded >= 1,
               f"expected kept demo reads plus discarded low-certainty rows, got {resp}")
        say(f"  {DIM}running the camera simulator for some live background traffic...{RESET}")
        rc, _ = run_cli(["scripts/simulator.py", "--url", base, "--api-key=" + api_key,
                         "--key-id", seed.DEMO_SOURCE_KEY,
                         "--count", "8", "--interval", "0.05"], env)
        expect(rc == 0, "simulator failed")
        conn = db.get_connection()
        total = conn.execute("SELECT COUNT(*) FROM lpr_events").fetchone()[0]
        conn.close()
        ok(f"{total} observations stored")

        # ------------------------------------------------------------------
        step(2, "The history is sealed -- plates do not appear in the database file")
        conn = db.get_connection()
        row = conn.execute("SELECT * FROM lpr_events ORDER BY id LIMIT 1").fetchone()
        conn.close()
        say("  First stored row, exactly as it sits on disk:")
        for col in ("plate", "location", "plate_index", "record_ct", "wrapped_key", "seal_version"):
            val = row[col]
            shown = "(empty: not stored in the clear)" if val in (None, "") else (str(val)[:56] + ("..." if len(str(val)) > 56 else ""))
            say(f"    {col:13s} {shown}")
        raw = b""
        for fn in os.listdir(DEMO_DIR):
            if fn.startswith("justikey.db"):
                raw += open(os.path.join(DEMO_DIR, fn), "rb").read()
        plates = sorted({o["plate"] for o in sample})
        leaked = [p for p in plates if p.encode() in raw]
        expect(not leaked, f"plaintext plates found on disk: {leaked}")
        ok(f"scanned the raw database file: 0 of {len(plates)} sample plates appear in it")
        note("The web app can write these records. In this laptop demo (local mode)")
        note("the same process can also open them; the split only holds with a")
        note("separate disclosure service. Opening still needs a signed approval from")
        note("a second person (next step). See docs/threat-model.md for what this")
        note("does NOT protect against.")

        # ------------------------------------------------------------------
        step(3, "A two-person, narrowly scoped unlock")
        officer = Person(base, "officer1", creds["officer1"], secret_for).login()
        _, dash, _ = officer.get("/dashboard")
        seen = re.search(r"(\d+) LPR observations", text_of(dash))
        say("  officer1 signs in (password + TOTP). The dashboard shows counts only: "
            f"{seen.group(1) if seen else '?'} observations, not one plate.")

        start = (now - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
        end = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M")
        _, form, _ = officer.get("/authorizations/new")
        status, _, url = officer.post("/authorizations/new", {
            "csrf_token": officer.csrf(form), "case_number": "DEMO-2026-001",
            "legal_authority": "Warrant DEMO-W-0001 (fictional)",
            "purpose": "Demonstration: locate one vehicle seen near the loading dock.",
            "target_plate": target, "window_start": start, "window_end": end})
        auth_id = int(re.search(r"/authorizations/(\d+)", url).group(1))
        ok(f"officer1 files request #{auth_id}: plate {target}, window {start}..{end} UTC")

        _, sform, _ = officer.get("/search")
        expect("no approved" in text_of(sform).lower(), "search page should offer nothing yet")
        ok("officer1 tries to search anyway: the page offers nothing -- the request is only pending")

        sup = Person(base, "supervisor1", creds["supervisor1"], secret_for).login()
        _, detail, _ = sup.get(f"/authorizations/{auth_id}")
        ok("supervisor1 (a different person) signs in and reviews the request")
        from justikey import crypto_utils
        status, _, _ = sup.post(f"/authorizations/{auth_id}/approve", {
            "csrf_token": sup.csrf(sup.get(f"/authorizations/{auth_id}/approve")[1]),
            "password": creds["supervisor1"],
            "code": crypto_utils.totp_now(secret_for("supervisor1"))})
        _, detail, _ = sup.get(f"/authorizations/{auth_id}")
        expect("approved" in text_of(detail).lower(), "approval did not take")
        ok("supervisor1 signs the approval with password + a fresh one-time code (valid ~30 min)")

        # a requester cannot approve their own request
        status, _, _ = officer.get(f"/authorizations/{auth_id}/approve")
        expect(status == 403, f"self-approval should be refused, got HTTP {status}")
        ok(f"officer1 tries to approve their own request: HTTP {status} (refused)")

        _, sform, _ = officer.get("/search")
        csrf, opt = officer.csrf(sform), re.search(r'<option value="(\d+)"', sform).group(1)
        pres = {"presence_password": creds["officer1"]} if "presence_password" in sform else {}
        _, res, _ = officer.post("/search", dict({"csrf_token": csrf, "authorization_id": opt,
                                                    "plate": target}, **pres))
        rows = re.findall(r"<tr>\s*<td>[^<]*</td>\s*<td>(\w+)</td>", res)
        expect(rows and all(p == target for p in rows), "scoped search returned wrong rows")
        ok(f"officer1 searches {target}: {len(rows)} records disclosed, all for that plate")
        expect("Unverified" in res, "disclosed matches should start as unverified")
        expect("does not decide guilt" in res.lower() or "does not decide guilt" in text_of(res).lower(),
               "disclosure should say the system does not decide guilt")
        for ts, cam in re.findall(r"<td>(\d{4}-[^<]*)</td>\s*<td>\w+</td>\s*<td>([A-Z-]+)</td>", res):
            note(f"    {ts}  {cam}")
        event_ids = re.findall(
            r'action="/search/crop"[\s\S]*?name="event_id" value="(\d+)"', res)
        expect(event_ids, "disclosed rows should offer a plate-crop review")
        csrf = officer.csrf(res)
        for eid in event_ids:
            status, crop_page, _ = officer.post("/search/crop", {
                "csrf_token": csrf, "authorization_id": opt, "event_id": eid})
            expect(status == 200, f"opening the plate crop failed for event {eid}: HTTP {status}")
            expect("data:image/" in crop_page, "plate-region crop was not shown")
            expect("audit ledger" in crop_page.lower(), "crop view should mention the audit")
            csrf = officer.csrf(crop_page)
            status, confirmed, _ = officer.post("/search/confirm", {
                "csrf_token": csrf, "authorization_id": opt, "event_id": eid,
                "decision": "confirmed"})
            expect(status == 200, f"visual confirmation failed for event {eid}: HTTP {status}")
        ok(f"officer1 opens the sealed plate-region crop and confirms "
           f"{len(event_ids)} unverified match(es); that is not a finding of guilt")

        _, sform, _ = officer.get("/search")
        _, res2, _ = officer.post("/search", dict({"csrf_token": officer.csrf(sform),
                                                     "authorization_id": opt,
                                                     "plate": "BRK482"}, **pres))
        expect("denied" in text_of(res2).lower(), "off-scope search was not denied")
        ok("officer1 tries a different plate (BRK482) on the same approval: DENIED and logged")
        officer_cookies = officer.session_cookies()
        sup_cookies = sup.session_cookies()

        # ------------------------------------------------------------------
        step(4, "The audit ledger: verified, then tampered with")
        aud = Person(base, "auditor1", creds["auditor1"], secret_for).login()
        _, page, _ = aud.get("/audit")
        _, ver, _ = aud.get("/audit/verify")
        expect("The ledger is intact" in text_of(ver), "in-app verifier did not report an intact ledger")
        ok("auditor1 opens the hash-chained ledger and runs the in-app verifier: ledger intact")
        _, form, _ = aud.get("/audit")
        aud.post("/audit/anchor", {"csrf_token": aud.csrf(form)})
        ok("auditor1 publishes a signed checkpoint (also sent to the independent witness)")
        aud_cookies = aud.session_cookies()

        say("\n  Independent command-line verifier (re-implements every check from scratch):")
        rc, _ = run_cli(["scripts/verify_audit.py", env["JUSTIKEY_DB"], "--witness", wurl], env)
        expect(rc == 0, "the genuine ledger should verify")
        ok("genuine ledger: chain, anchors and witness all agree")

        tdir = os.path.join(DEMO_DIR, "tamper")
        # (a) quietly rewrite history
        a = copy_ledger(env, tdir, "edited")
        c = sqlite3.connect(a)
        seq = c.execute("SELECT seq FROM audit_log WHERE event_type='disclosure' "
                        "ORDER BY seq LIMIT 1").fetchone()[0]
        c.execute("UPDATE audit_log SET actor='nobody' WHERE seq=?", (seq,))
        c.commit()
        c.close()
        say(f"\n  {YELLOW}Attack A:{RESET} on a COPY, rewrite who made the disclosure (entry #{seq}) to 'nobody'")
        rc, _ = run_cli(["scripts/verify_audit.py", a], env)
        expect(rc != 0, "edited ledger should fail")
        ok(f"caught: the hash chain breaks at entry #{seq} (exit code {rc})")

        # (b) delete the newest entries -- the attack a hash chain alone cannot see
        b = copy_ledger(env, tdir, "truncated")
        c = sqlite3.connect(b)
        head = c.execute("SELECT MAX(seq) FROM audit_log").fetchone()[0]
        c.execute("DELETE FROM audit_log WHERE seq >= ?", (seq,))
        c.commit()
        c.close()
        say(f"\n  {YELLOW}Attack B:{RESET} on a COPY, delete the disclosure entry (#{seq}) and everything after it,")
        say("  so the log simply ends before the search ever happened")
        rc, out = run_cli(["scripts/verify_audit.py", b, "--witness", wurl], env)
        expect(rc != 0 and "chain   : OK" in out and "anchors : FAILED" in out and "witness : FAILED" in out,
               "truncation should pass the chain but fail anchors and witness")
        ok("caught: the chain alone looks fine, but the signed checkpoints and the independent witness prove entries were removed")
        note("The real demo ledger was not modified; tampering was done on copies.")

        # ------------------------------------------------------------------
        say(f"\n{BOLD}{GREEN}Story complete.{RESET} Every step above was a real request to the real app.")
        say(f"{DIM}Reminder: this is a laboratory prototype. It is not a deployable system and not a")
        say(f"compliance certificate. Read the 'Known limitations' section of the README.{RESET}")

        if args.screenshots:
            take_screenshots(args.screenshots, base, target, auth_id, opt,
                             {"officer1": officer_cookies, "supervisor1": sup_cookies, "auditor1": aud_cookies})

        # the header's Logout button must work (it is a CSRF-protected POST)
        _, dash, _ = sup.get("/dashboard")
        _, _, url = sup.post("/logout", {"csrf_token": sup.csrf(dash)})
        _, _, after = sup.get("/dashboard")
        expect(url.endswith("/login") and after.endswith("/login"), f"logout failed ({url}, {after})")
        ok("supervisor1 clicks Logout: signed out, and the dashboard asks for a login again")

        if args.no_serve:
            return 0
        say(f"\n{BOLD}The web UI is still running -- explore it:{RESET}  {base}/login")
        say("  user        password           role")
        for u, p, r in seed.DEMO_USERS:
            say(f"  {u:11s} {p:18s} {r}")
        say("  Two-factor codes: JUSTIKEY_DB=" + os.path.relpath(env["JUSTIKEY_DB"], ROOT)
            + " python3 scripts/show_totp.py <user>")
        say("  Ctrl-C to stop.")
        try:
            while all(p.poll() is None for _, p, _ in procs):
                time.sleep(1)
        except KeyboardInterrupt:
            say("\nStopping.")
        return 0
    except DemoError as exc:
        say(f"\n{RED}Demo check failed:{RESET} {exc}")
        return 1
    finally:
        cleanup()


# ---------------------------------------------------------------------------
# Optional screenshots (needs `pip install playwright` and a Chrome/Chromium)
# ---------------------------------------------------------------------------

def take_screenshots(outdir, base, target, auth_id, opt, cookies):
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        say(f"{YELLOW}(screenshots skipped: pip install playwright){RESET}")
        return
    os.makedirs(outdir, exist_ok=True)
    say(f"\n{CYAN}Capturing screenshots into {outdir}{RESET}")
    with sync_playwright() as pw:
        launch = {"headless": True}
        for exe in ("/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"):
            if os.path.exists(exe):
                launch["executable_path"] = exe
                break
        browser = pw.chromium.launch(**launch)

        def shot(name, user, path, action=None):
            ctx = browser.new_context(viewport={"width": 1280, "height": 900})
            if user:
                ctx.add_cookies(cookies[user])
            page = ctx.new_page()
            page.goto(base + path)
            if action:
                action(page)
                page.wait_for_load_state("networkidle")
            out = os.path.join(outdir, name)
            page.screenshot(path=out, full_page=True)
            ctx.close()
            ok(name)

        def do_search(page):
            page.select_option("select[name=authorization_id]", opt)
            page.fill("input[name=plate]", target)
            if page.query_selector("input[name=presence_password]"):
                page.fill("input[name=presence_password]", "Requester#2026!")
            with page.expect_navigation():
                page.click("form[action=\"/search\"] button")

        shot("01_login.png", None, "/login")
        shot("02_dashboard_counts_only.png", "officer1", "/dashboard")
        shot("03_two_person_approval.png", "supervisor1", f"/authorizations/{auth_id}")
        shot("04_scoped_disclosure.png", "officer1", "/search", do_search)
        shot("05_audit_ledger.png", "auditor1", "/audit")
        shot("06_audit_verify.png", "auditor1", "/audit/verify")
        browser.close()


def main():
    ap = argparse.ArgumentParser(description="Guided JustiKey lab demo")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--witness-port", type=int, default=8090)
    ap.add_argument("--data-dir", default=DEMO_DIR,
                    help="where the throw-away demo database lives (wiped on every run; "
                         "default: ./demo_data)")
    ap.add_argument("--no-serve", action="store_true",
                    help="run the story and exit instead of leaving the UI running")
    ap.add_argument("--screenshots", metavar="DIR",
                    help="also capture UI screenshots into DIR (needs playwright)")
    sys.exit(story(ap.parse_args()))


if __name__ == "__main__":
    main()
