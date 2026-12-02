"""Staleness watchdog. One check per run (the workflow loops it every ~10 min).

Emails an alert when a feed goes stale, and a second email when it recovers:
  - Rooster live:  no new snapshot for more than ROOSTER_STALE_MIN minutes (default 20)
  - Tableau:       no fresh load for more than TABLEAU_STALE_HOURS hours (default 25 = "didn't run today")

Recipient: the Settings tab's ALERT_EMAIL (Key/Value), else the sending Gmail account itself.
State is kept in a Monitor_State tab so each transition is emailed once (with a re-reminder every
REMIND_HOURS while still stale). Nothing secret is stored; it reuses the existing Gmail app password.
"""
import os, smtplib, ssl, sys, time
from email.mime.text import MIMEText
from datetime import datetime, timedelta

from common import env, open_db, now_bh, log, BH

ROOSTER_STALE_MIN = int(os.getenv("ROOSTER_STALE_MIN", "20"))
TABLEAU_STALE_HOURS = int(os.getenv("TABLEAU_STALE_HOURS", "25"))
REMIND_HOURS = int(os.getenv("ALERT_REMIND_HOURS", "6"))
STATE_TAB = "Monitor_State"
TB_FRESH_TABS = ["TB_RiderPerformance", "TB_RiderPerformance7d", "TB_AbsentRidersReport",
                 "TB_DailyPerformance", "TB_LateLoginReport", "TB_NoShowReport"]


def parse_dt(s):
    s = str(s).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=BH)
        except Exception:
            pass
    return None


def col_max_dt(ws, name):
    """Newest datetime in the column `name` of a worksheet (or None)."""
    v = ws.get_all_values()
    if len(v) < 2 or name not in v[0]:
        return None
    i = v[0].index(name)
    best = None
    for r in v[1:]:
        if i < len(r):
            d = parse_dt(r[i])
            if d and (not best or d > best):
                best = d
    return best


def settings(db):
    out = {}
    try:
        for r in db.worksheet("Settings").get_all_values()[1:]:
            if r and r[0]:
                out[r[0].strip()] = (r[1].strip() if len(r) > 1 else "")
    except Exception:
        pass
    return out


def check(db):
    """Return {source: detail} for every feed that is currently stale."""
    now, issues = now_bh(), {}
    # Rooster live — newest Snapshot_At in Rooster_Live
    try:
        latest = col_max_dt(db.worksheet("Rooster_Live"), "Snapshot_At")
    except Exception:
        latest = None
    if not latest or (now - latest) > timedelta(minutes=ROOSTER_STALE_MIN):
        age = "no data yet" if not latest else f"{int((now - latest).total_seconds() // 60)} min ago"
        issues["Rooster live"] = f"last snapshot {age} (alert over {ROOSTER_STALE_MIN} min)"
    # Tableau — newest Downloaded_At across the Tableau tabs
    newest = None
    for t in TB_FRESH_TABS:
        try:
            d = col_max_dt(db.worksheet(t), "Downloaded_At")
            if d and (not newest or d > newest):
                newest = d
        except Exception:
            pass
    if not newest or (now - newest) > timedelta(hours=TABLEAU_STALE_HOURS):
        age = "no data yet" if not newest else f"{int((now - newest).total_seconds() // 3600)} h ago"
        issues["Tableau"] = f"last load {age} (alert over {TABLEAU_STALE_HOURS} h)"
    return issues


def load_state(db):
    try:
        ws = db.worksheet(STATE_TAB)
    except Exception:
        ws = db.add_worksheet(STATE_TAB, rows=20, cols=5)
        ws.update(values=[["Source", "Status", "Since", "Last_Alert", "Detail"]], range_name="A1")
    st = {}
    for r in ws.get_all_values()[1:]:
        if r and r[0]:
            st[r[0]] = {"status": r[1] if len(r) > 1 else "ok",
                        "since": r[2] if len(r) > 2 else "",
                        "last_alert": r[3] if len(r) > 3 else "",
                        "detail": r[4] if len(r) > 4 else ""}
    return ws, st


def save_state(ws, st):
    data = [["Source", "Status", "Since", "Last_Alert", "Detail"]]
    for k, v in st.items():
        data.append([k, v["status"], v["since"], v["last_alert"], v["detail"]])
    ws.resize(rows=max(len(data), 2), cols=5)
    ws.clear()
    ws.update(values=data, range_name="A1", value_input_option="RAW")


def send_email(db, subject, body):
    user, pw = env("OTP_IMAP_USER"), env("OTP_IMAP_PASSWORD")
    to = settings(db).get("ALERT_EMAIL") or os.getenv("ALERT_EMAIL") or user
    msg = MIMEText(body)
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    with smtplib.SMTP_SSL(os.getenv("SMTP_HOST", "smtp.gmail.com"), 465, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        s.send_message(msg)
    log(f"Alert emailed to {to}: {subject}")


def main():
    db = open_db()
    issues = check(db)
    ws, st = load_state(db)
    now = now_bh(); stamp = now.strftime("%Y-%m-%d %H:%M")
    for source in ["Rooster live", "Tableau"]:
        cur = st.get(source, {"status": "ok", "since": "", "last_alert": "", "detail": ""})
        if source in issues:
            detail = issues[source]
            if cur["status"] != "stale":                       # just went stale
                send_email(db, f"⚠ BKR Ops: {source} data is STALE", f"{source} is stale.\n{detail}\nChecked {stamp} Bahrain time.")
                st[source] = {"status": "stale", "since": stamp, "last_alert": stamp, "detail": detail}
            else:                                              # still stale — remind occasionally
                la = parse_dt(cur["last_alert"])
                if not la or (now - la) > timedelta(hours=REMIND_HOURS):
                    send_email(db, f"⚠ BKR Ops: {source} still STALE", f"{source} is still stale (since {cur['since']}).\n{detail}\nChecked {stamp}.")
                    cur["last_alert"] = stamp
                cur["detail"] = detail; st[source] = cur
        else:
            if cur["status"] == "stale":                       # recovered
                send_email(db, f"✅ BKR Ops: {source} data is back", f"{source} is updating again as of {stamp}. It had been stale since {cur['since']}.")
            st[source] = {"status": "ok", "since": cur["since"], "last_alert": "", "detail": ""}
    save_state(ws, st)
    log("Rooster live: " + ("STALE — " + issues["Rooster live"] if "Rooster live" in issues else "ok")
        + "  |  Tableau: " + ("STALE — " + issues["Tableau"] if "Tableau" in issues else "ok"))


if __name__ == "__main__":
    main()
