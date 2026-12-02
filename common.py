"""Shared helpers: settings, Google Sheets, encrypted login session, email OTP, auto-login.

Every secret comes from environment variables (GitHub Secrets). Nothing secret lives in the code.
"""
import base64, email, hashlib, imaplib, json, os, re, time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import gspread
from cryptography.fernet import Fernet

BH = timezone(timedelta(hours=3), "Asia/Bahrain")  # Bahrain is always UTC+3 (no daylight saving)

# On your PC, settings come from a .env file next to the scripts (never upload it to GitHub)
_envfile = Path(__file__).with_name(".env")
if _envfile.exists():
    for _line in _envfile.read_text(encoding="utf-8").splitlines():
        if "=" in _line and not _line.strip().startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())
STATE_DIR = Path(os.getenv("STATE_DIR", "state"))
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())


def env(key, default=None):
    v = os.getenv(key, default)
    if v is None or v == "":
        raise SystemExit(f"Missing setting: {key} (add it under GitHub → Settings → Secrets → Actions)")
    return v


def now_bh():
    return datetime.now(BH)


def log(msg):
    print(f"[{now_bh():%H:%M:%S}] {msg}", flush=True)


# ---------------- Google Sheets ----------------
def open_db():
    gc = gspread.service_account_from_dict(json.loads(env("GOOGLE_SERVICE_ACCOUNT_JSON")))
    return gc.open_by_key(env("ERP_DB_ID"))


def sheet(db, name, cols=20):
    try:
        return db.worksheet(name)
    except gspread.WorksheetNotFound:
        return db.add_worksheet(name, rows=100, cols=cols)


def write_table(ws, header, rows):
    """Replace a whole tab with header + rows (text kept as typed)."""
    data = [header] + rows
    ws.resize(rows=max(len(data), 2), cols=max(len(header), 1))
    ws.clear()
    ws.update(values=data, range_name="A1", value_input_option="RAW")


# ---------------- Encrypted login session (cookies) ----------------
def _fernet():
    key = hashlib.sha256(env("SESSION_KEY").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def load_session(name):
    p = STATE_DIR / f"{name}.enc"
    if not p.exists():
        return None
    try:
        return json.loads(_fernet().decrypt(p.read_bytes()))
    except Exception:
        return None


def save_session(name, state):
    STATE_DIR.mkdir(exist_ok=True)
    (STATE_DIR / f"{name}.enc").write_bytes(_fernet().encrypt(json.dumps(state).encode()))


# ---------------- OTP from email ----------------
def _body_text(msg):
    parts = msg.walk() if msg.is_multipart() else [msg]
    out = []
    for p in parts:
        if p.get_content_type() in ("text/plain", "text/html"):
            try:
                out.append(p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "ignore"))
            except Exception:
                pass
    return re.sub(r"<[^>]+>", " ", " ".join(out))


def fetch_otp(sent_after, timeout=180, skip=()):
    """Wait for the login-code email (sent after `sent_after`) and return the code.
    Codes in `skip` were already tried (e.g. another job's code that arrived at the same time)."""
    if not os.getenv("OTP_IMAP_USER") and os.getenv("HEADED") == "1":
        # Testing on your PC without the Gmail set up yet: type the code yourself
        print("\n>>> TYPE the login code from your Outlook email below and press Enter:", flush=True)
        return input().strip()
    host = os.getenv("OTP_IMAP_HOST", "imap.gmail.com")
    user, pw = env("OTP_IMAP_USER"), env("OTP_IMAP_PASSWORD")
    sender = os.getenv("OTP_FROM", "").lower()
    rx = re.compile(os.getenv("OTP_REGEX", r"(?:code|Code|CODE)\D{0,60}?(\d{6})|\b(\d{6})\b"))
    deadline = time.time() + timeout
    while time.time() < deadline:
        m = imaplib.IMAP4_SSL(host)
        try:
            m.login(user, pw)
            m.select("INBOX")
            since = (sent_after - timedelta(days=1)).strftime("%d-%b-%Y")
            _, ids = m.search(None, f'(SINCE "{since}")')
            for i in reversed(ids[0].split()[-15:]):
                _, data = m.fetch(i, "(RFC822)")
                msg = email.message_from_bytes(data[0][1])
                try:
                    when = parsedate_to_datetime(msg["Date"])
                except Exception:
                    continue
                if when < sent_after - timedelta(seconds=10):
                    break
                if sender and sender not in str(msg.get("From", "")).lower():
                    continue
                hit = rx.search(str(msg.get("Subject", "")) + " " + _body_text(msg))
                code = hit and (hit.group(1) or hit.group(2))
                if code and code not in skip:
                    log("Login code received")
                    return code
        finally:
            try:
                m.logout()
            except Exception:
                pass
        time.sleep(8)
    raise RuntimeError("Login code email did not arrive in time")


# ---------------- Auto-login ----------------
EMAIL_SEL = ["input[name=identifier]", "input[type=email]", "input[name=email]", "input[name=username]", "input[name=loginfmt]", "#username", "input[autocomplete=username]"]
PASS_SEL = ["input[type=password]"]
OTP_SEL = ["input[name='credentials.passcode']:not([type=password])", "input[autocomplete=one-time-code]", "input[name*=otp i]", "input[name*=code i]", "input[id*=otp i]", "input[id*=code i]", "input[inputmode=numeric]"]
NEXT_SEL = ["button[type=submit]", "input[type=submit]", "button:has-text('Next')", "button:has-text('Continue')",
            "button:has-text('Sign in')", "button:has-text('Log in')", "button:has-text('Login')", "button:has-text('Verify')"]


def _first(page, sels, wait_ms=8000):
    end = time.time() + wait_ms / 1000
    while time.time() < end:
        for s in sels:
            loc = page.locator(s)
            try:
                if loc.count() and loc.first.is_visible():
                    return loc
            except Exception:
                pass
        page.wait_for_timeout(400)
    return None


def _next(page):
    b = _first(page, NEXT_SEL, 2000)
    if b:
        b.first.click()
    else:
        page.keyboard.press("Enter")
    page.wait_for_timeout(2500)


def ensure_login(page, url, logged_in):
    """Open `url`; if a login form appears, fill email, password and the emailed code."""
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    if logged_in(page):
        log("Session still valid")
        return
    log("Session expired, logging in")
    started = datetime.now(BH)
    f = _first(page, EMAIL_SEL)
    if f:
        f.first.fill(env("TALABAT_USER"))
        if not _first(page, PASS_SEL, 800):
            _next(page)
    f = _first(page, PASS_SEL)
    if f:
        f.first.fill(env("TALABAT_PASSWORD"))
        _next(page)
    # Okta: pick the email factor and ask to type the code (instead of clicking the email link)
    for label in ["Send me an email", "Receive a code via email", "Send email", "Email"]:
        b = page.locator(f"[data-se='okta_email'] a, [data-se='email'] a, button:has-text('{label}'), a:has-text('{label}'), input[value='{label}']")
        try:
            if b.count() and b.first.is_visible():
                started = datetime.now(BH)
                b.first.click()
                page.wait_for_timeout(2500)
                break
        except Exception:
            pass
    for label in ["Enter a verification code instead", "Enter a code instead", "enter a code"]:
        b = page.locator(f"a:has-text('{label}'), button:has-text('{label}')")
        if b.count() and b.first.is_visible():
            b.first.click()
            page.wait_for_timeout(1500)
            break
    boxes = _first(page, OTP_SEL, 20000)
    if boxes:
        code = fetch_otp(started)
        if boxes.count() >= len(code):        # one box per digit
            for i, ch in enumerate(code):
                boxes.nth(i).fill(ch)
        else:
            boxes.first.fill(code)
        keep = page.locator("input[name=rememberMe], input[name*=remember i]")
        if keep.count():
            try:
                keep.first.check()
            except Exception:
                pass
        _next(page)
        # Wait for the code to be accepted: either we leave Okta, or the code field goes away.
        for _ in range(20):
            page.wait_for_timeout(1500)
            if logged_in(page):
                break
            if "okta.com" not in page.url and "cloudflareaccess" not in page.url:
                break
            if not _first(page, OTP_SEL, 500):
                break
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(6000)
    if not logged_in(page):
        raise RuntimeError(f"Login did not succeed (now on: {page.url}). Run once with HEADED=1 on your PC to see the screen.")
    log("Logged in")
"""Shared helpers: settings, Google Sheets, encrypted login session, email OTP, auto-login.

Every secret comes from environment variables (GitHub Secrets). Nothing secret lives in the code.
"""
import base64, email, hashlib, imaplib, json, os, re, time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import gspread
from cryptography.fernet import Fernet

BH = timezone(timedelta(hours=3), "Asia/Bahrain")  # Bahrain is always UTC+3 (no daylight saving)

# On your PC, settings come from a .env file next to the scripts (never upload it to GitHub)
_envfile = Path(__file__).with_name(".env")
if _envfile.exists():
    for _line in _envfile.read_text(encoding="utf-8").splitlines():
        if "=" in _line and not _line.strip().startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())
STATE_DIR = Path(os.getenv("STATE_DIR", "state"))
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text())


def env(key, default=None):
    v = os.getenv(key, default)
    if v is None or v == "":
        raise SystemExit(f"Missing setting: {key} (add it under GitHub → Settings → Secrets → Actions)")
    return v


def now_bh():
    return datetime.now(BH)


def log(msg):
    print(f"[{now_bh():%H:%M:%S}] {msg}", flush=True)


# ---------------- Google Sheets ----------------
def open_db():
    gc = gspread.service_account_from_dict(json.loads(env("GOOGLE_SERVICE_ACCOUNT_JSON")))
    return gc.open_by_key(env("ERP_DB_ID"))


def sheet(db, name, cols=20):
    try:
        return db.worksheet(name)
    except gspread.WorksheetNotFound:
        return db.add_worksheet(name, rows=100, cols=cols)


def write_table(ws, header, rows):
    """Replace a whole tab with header + rows (text kept as typed)."""
    data = [header] + rows
    ws.resize(rows=max(len(data), 2), cols=max(len(header), 1))
    ws.clear()
    ws.update(values=data, range_name="A1", value_input_option="RAW")


# ---------------- Encrypted login session (cookies) ----------------
def _fernet():
    key = hashlib.sha256(env("SESSION_KEY").encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def load_session(name):
    p = STATE_DIR / f"{name}.enc"
    if not p.exists():
        return None
    try:
        return json.loads(_fernet().decrypt(p.read_bytes()))
    except Exception:
        return None


def save_session(name, state):
    STATE_DIR.mkdir(exist_ok=True)
    (STATE_DIR / f"{name}.enc").write_bytes(_fernet().encrypt(json.dumps(state).encode()))


# ---------------- OTP from email ----------------
def _body_text(msg):
    parts = msg.walk() if msg.is_multipart() else [msg]
    out = []
    for p in parts:
        if p.get_content_type() in ("text/plain", "text/html"):
            try:
                out.append(p.get_payload(decode=True).decode(p.get_content_charset() or "utf-8", "ignore"))
            except Exception:
                pass
    return re.sub(r"<[^>]+>", " ", " ".join(out))


def fetch_otp(sent_after, timeout=180, skip=()):
    """Wait for the login-code email (sent after `sent_after`) and return the code.
    Codes in `skip` were already tried (e.g. another job's code that arrived at the same time)."""
    if not os.getenv("OTP_IMAP_USER") and os.getenv("HEADED") == "1":
        # Testing on your PC without the Gmail set up yet: type the code yourself
        print("\n>>> TYPE the login code from your Outlook email below and press Enter:", flush=True)
        return input().strip()
    host = os.getenv("OTP_IMAP_HOST", "imap.gmail.com")
    user, pw = env("OTP_IMAP_USER"), env("OTP_IMAP_PASSWORD")
    sender = os.getenv("OTP_FROM", "").lower()
    rx = re.compile(os.getenv("OTP_REGEX", r"(?:code|Code|CODE)\D{0,60}?(\d{6})|\b(\d{6})\b"))
    deadline = time.time() + timeout
    while time.time() < deadline:
        m = imaplib.IMAP4_SSL(host)
        try:
            m.login(user, pw)
            m.select("INBOX")
            since = (sent_after - timedelta(days=1)).strftime("%d-%b-%Y")
            _, ids = m.search(None, f'(SINCE "{since}")')
            for i in reversed(ids[0].split()[-15:]):
                _, data = m.fetch(i, "(RFC822)")
                msg = email.message_from_bytes(data[0][1])
                try:
                    when = parsedate_to_datetime(msg["Date"])
                except Exception:
                    continue
                if when < sent_after - timedelta(seconds=10):
                    break
                if sender and sender not in str(msg.get("From", "")).lower():
                    continue
                hit = rx.search(str(msg.get("Subject", "")) + " " + _body_text(msg))
                code = hit and (hit.group(1) or hit.group(2))
                if code and code not in skip:
                    log("Login code received")
                    return code
        finally:
            try:
                m.logout()
            except Exception:
                pass
        time.sleep(8)
    raise RuntimeError("Login code email did not arrive in time")


# ---------------- Auto-login ----------------
EMAIL_SEL = ["input[name=identifier]", "input[type=email]", "input[name=email]", "input[name=username]", "input[name=loginfmt]", "#username", "input[autocomplete=username]"]
PASS_SEL = ["input[type=password]"]
OTP_SEL = ["input[name='credentials.passcode']:not([type=password])", "input[autocomplete=one-time-code]", "input[name*=otp i]", "input[name*=code i]", "input[id*=otp i]", "input[id*=code i]", "input[inputmode=numeric]"]
NEXT_SEL = ["button[type=submit]", "input[type=submit]", "button:has-text('Next')", "button:has-text('Continue')",
            "button:has-text('Sign in')", "button:has-text('Log in')", "button:has-text('Login')", "button:has-text('Verify')"]


def _first(page, sels, wait_ms=8000):
    end = time.time() + wait_ms / 1000
    while time.time() < end:
        for s in sels:
            loc = page.locator(s)
            try:
                if loc.count() and loc.first.is_visible():
                    return loc
            except Exception:
                pass
        page.wait_for_timeout(400)
    return None


def _next(page):
    b = _first(page, NEXT_SEL, 2000)
    if b:
        b.first.click()
    else:
        page.keyboard.press("Enter")
    page.wait_for_timeout(2500)


def ensure_login(page, url, logged_in):
    """Open `url`; if a login form appears, fill email, password and the emailed code."""
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(5000)
    if logged_in(page):
        log("Session still valid")
        return
    log("Session expired, logging in")
    started = datetime.now(BH)
    f = _first(page, EMAIL_SEL)
    if f:
        f.first.fill(env("TALABAT_USER"))
        if not _first(page, PASS_SEL, 800):
            _next(page)
    f = _first(page, PASS_SEL)
    if f:
        f.first.fill(env("TALABAT_PASSWORD"))
        _next(page)
    # Okta: pick the email factor and ask to type the code (instead of clicking the email link)
    for label in ["Send me an email", "Receive a code via email", "Send email", "Email"]:
        b = page.locator(f"[data-se='okta_email'] a, [data-se='email'] a, button:has-text('{label}'), a:has-text('{label}'), input[value='{label}']")
        try:
            if b.count() and b.first.is_visible():
                started = datetime.now(BH)
                b.first.click()
                page.wait_for_timeout(2500)
                break
        except Exception:
            pass
    for label in ["Enter a verification code instead", "Enter a code instead", "enter a code"]:
        b = page.locator(f"a:has-text('{label}'), button:has-text('{label}')")
        if b.count() and b.first.is_visible():
            b.first.click()
            page.wait_for_timeout(1500)
            break
    used = []
    for attempt in range(3):              # another job may log in at the same moment: try the next code
        boxes = _first(page, OTP_SEL, 20000 if attempt == 0 else 4000)
        if not boxes:
            break
        if attempt:
            log("Code not accepted, waiting for the next code email")
            for label in ["Resend", "Send again", "resend"]:
                b = page.locator(f"a:has-text('{label}'), button:has-text('{label}')")
                try:
                    if b.count() and b.first.is_visible():
                        started = datetime.now(BH)
                        b.first.click()
                        page.wait_for_timeout(2000)
                        break
                except Exception:
                    pass
            boxes = _first(page, OTP_SEL, 4000)
            if not boxes:
                break
        code = fetch_otp(started, skip=used)
        used.append(code)
        if boxes.count() >= len(code):  # one box per digit
            for i, ch in enumerate(code):
                boxes.nth(i).fill(ch)
        else:
            boxes.first.fill(code)
        keep = page.locator("input[name=rememberMe], input[name*=remember i]")
        if keep.count():
            try:
                keep.first.check()
            except Exception:
                pass
        _next(page)
        page.wait_for_timeout(8000)
        if not _first(page, OTP_SEL, 1500):
            break
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(6000)
    if not logged_in(page):
        raise RuntimeError(f"Login did not succeed (now on: {page.url}). Run once with HEADED=1 on your PC to see the screen.")
    log("Logged in")
