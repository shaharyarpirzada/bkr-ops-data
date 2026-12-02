"""Every 15 minutes: read Rooster → Live 3PL → Riders and write it to Google Sheets.

Tabs written in BKR_ERP_Database:
  Rooster_Live   latest picture of every rider (replaced each run)
  Live_Daily     one row per rider per shift per day (kept as history, updated each run)
"""
import json, os, re
from datetime import timedelta

from playwright.sync_api import sync_playwright

from common import CONFIG, ensure_login, load_session, log, now_bh, open_db, save_session, sheet, write_table

C = CONFIG["rooster"]
LIVE_HEADER = ["Snapshot_At", "Rider_ID", "Name", "Phone", "Session_Start", "Session_End", "UTR", "Deliveries",
               "Worked_Min", "Acceptance_Pct", "Wallet_BHD", "Breaks", "Break_Min", "Late_Min", "Rider_State", "No_Show"]
DAILY_HEADER = ["Date", "Rider_ID", "Name", "Session", "First_Seen", "Last_Seen", "Max_Late_Min", "Worked_Min",
                "Deliveries", "Break_Min", "Last_State", "Logged_In", "No_Show"]
ON_SHIFT = re.compile(C["on_shift_states"], re.I)


def mins(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return round(h * 60 + m + s / 60, 1)


def parse_chunk(rid, txt):
    g = lambda rx, d="": (re.search(rx, txt) or [None, d])[1]
    times = re.findall(r"\b\d{1,3}:\d{2}:\d{2}\b", txt)  # time worked, breaks time, late time
    sess = re.search(r"\b(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})\b", txt)
    tail = re.split(r"\b\d{1,3}:\d{2}:\d{2}\b", txt)[-1]          # text after the Late time column
    tail = re.split(r"Items per page|Showing \d+ results", tail)[0]   # drop the page footer
    words = [l.strip() for l in tail.splitlines() if re.fullmatch(r"[A-Za-z][A-Za-z .\-_/]{1,30}", l.strip())]
    state = " ".join(words)
    if re.fullmatch(r"by .+", state, re.I):                         # "Break" + "By rider" split across lines
        state = "Break " + state.lower()
    m = re.search(r"Break(?: by [a-z ]+)?|Temp\. offline|Not working|Available|Starting|Ending|Working|Ready|Late",
                  state, re.I)
    state = m.group(0) if m else state
    return {
        "id": rid,
        "name": re.sub(r"\s*-\s*BKR\s*$", "", g(r"Name:\s*([^\n]+)")).strip(),
        "phone": g(r"Phone no\.?:\s*(\+?\d+)"),
        "start": sess.group(1) if sess else "", "end": sess.group(2) if sess else "",
        "utr": g(r"UTR:\s*([\d.]+)", "0"), "deliveries": int(g(r"Deliveries:\s*(\d+)", "0")),
        "worked": mins(times[0]) if len(times) > 0 else 0,
        "accept": g(r"(\d+(?:\.\d+)?)\s*%", ""),
        "wallet": g(r"BHD\s*(-?[\d.,]+)", ""),
        "breaks": g(r"BHD\s*-?[\d.,]+\s+(\d+)\s", "0"),
        "break_min": mins(times[1]) if len(times) > 1 else 0,
        "late": mins(times[2]) if len(times) > 2 else 0,
        "state": state,
    }


SCROLL_JS = """() => { let n=0; document.querySelectorAll('*').forEach(el => {
  const st = getComputedStyle(el);
  if (el.scrollHeight > el.clientHeight + 50 && /(auto|scroll)/.test(st.overflowY)) { el.scrollTop = el.scrollHeight; n++; } });
  window.scrollTo(0, document.body.scrollHeight); return n; }"""
NEXT_SEL = ["button[aria-label*='next' i]:not([disabled])", "[aria-label*='next page' i]:not([disabled])",
            "li.pagination-next:not(.disabled) a", "button:has-text('Load more')", "button:has-text('Show more')"]


def collect(page, found):
    text = page.evaluate("document.body.innerText")
    parts = re.split(r"\bID:\s*(\d{4,})", text)
    for i in range(1, len(parts) - 1, 2):
        found[parts[i]] = parse_chunk(parts[i], parts[i + 1])


def bump_page_size(page):
    """If there is a 'rows per page' selector, choose the largest option."""
    for sel in ["select"]:
        for i in range(page.locator(sel).count()):
            el = page.locator(sel).nth(i)
            try:
                opts = [o for o in el.locator("option").all_inner_texts() if o.strip().isdigit()]
                if opts:
                    el.select_option(label=max(opts, key=int))
                    page.wait_for_timeout(2500)
                    log(f"   rows per page set to {max(opts, key=int)}")
                    return
            except Exception:
                pass


def scrape(page, expected):
    found, still = {}, 0
    bump_page_size(page)
    for _ in range(200):
        before = len(found)
        collect(page, found)
        if expected and len(found) >= expected:
            break
        page.evaluate(SCROLL_JS)
        page.mouse.move(700, 700)
        page.mouse.wheel(0, 3000)
        page.wait_for_timeout(900)
        collect(page, found)
        if len(found) == before:
            clicked = False
            # Rooster: numbered page buttons under nav[aria-label=Pagination]
            nav = page.locator("nav[aria-label='Pagination'] button")
            cur = page.locator("nav[aria-label='Pagination'] button[data-selected='true']")
            if nav.count() and cur.count():
                want = str(int(cur.first.inner_text().strip() or 0) + 1)
                nxt = page.locator("nav[aria-label='Pagination'] button", has_text=re.compile(rf"^\s*{want}\s*$"))
                if nxt.count():
                    nxt.first.click()
                    page.wait_for_timeout(2500)
                    still = 0
                    continue
            for sel in NEXT_SEL:
                b = page.locator(sel)
                if b.count() and b.first.is_visible():
                    b.first.click()
                    page.wait_for_timeout(2000)
                    clicked = True
                    break
            still = 0 if clicked else still + 1
        else:
            still = 0
        if still >= 4:
            break
    return list(found.values())


# ---------------- Live data via the Rooster API (reliable; the page scrape is only a fallback) ----------------
# The Live 3PL page is backed by this JSON endpoint; reading it directly avoids the pagination / text
# parsing problems of scraping the rendered page (missing riders, mangled states).
LIVE_API = "/api/rider-live-operations/v1/external/city/1/riders"


def _g(d, *keys):
    """Case-insensitive lookup across candidate keys, with simple dotted-path support."""
    for k in keys:
        cur, ok = d, True
        for part in k.split("."):
            if isinstance(cur, dict):
                hit = next((cur[kk] for kk in cur if kk.lower() == part.lower()), None)
                cur = hit
            else:
                ok = False; break
        if ok and cur not in (None, ""):
            return cur
    return None


def _num(v):
    try:
        return float(str(v).replace(",", "").replace("%", "").strip())
    except Exception:
        return 0.0


def _hm(v):
    """A clock time HH:MM out of an ISO timestamp or an already-HH:MM string."""
    s = str(v or "")
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


def _minutes(v):
    """Worked/break time -> minutes. Accepts seconds (int), 'HH:MM:SS', or minutes."""
    if v is None or v == "":
        return 0.0
    s = str(v)
    if ":" in s:
        p = [int(x) for x in s.split(":")]
        while len(p) < 3:
            p.insert(0, 0)
        return round(p[0] * 60 + p[1] + p[2] / 60, 1)
    n = _num(v)
    return round(n / 60, 1) if n > 1000 else round(n, 1)   # big number => seconds


def map_api(x):
    return {
        "id": str(_g(x, "employee_id", "rider_id", "id", "employeeId", "riderId", "rider.id", "employee.id") or "").strip(),
        "name": str(_g(x, "name", "employee_name", "full_name", "rider_name", "employeeName", "rider.name", "employee.name") or "").strip(),
        "phone": str(_g(x, "phone", "phone_number", "mobile", "phoneNumber", "rider.phone", "employee.phone") or "").strip(),
        "start": _hm(_g(x, "shift_start", "session_start", "start_time", "shiftStart", "shift.start_at", "shift.start", "session.start")),
        "end": _hm(_g(x, "shift_end", "session_end", "end_time", "shiftEnd", "shift.end_at", "shift.end", "session.end")),
        "utr": _num(_g(x, "utr", "utr_ratio", "utilisation", "utilization")),
        "deliveries": int(_num(_g(x, "deliveries", "completed_orders", "orders_delivered", "delivered_orders", "orders", "completedOrders"))),
        "worked": _minutes(_g(x, "working_time", "worked_time", "working_minutes", "worked_minutes", "work_time", "workingTime", "time_worked")),
        "accept": _num(_g(x, "acceptance_rate", "acceptance", "acceptance_pct", "acceptanceRate")),
        "wallet": _num(_g(x, "wallet_balance", "wallet", "balance", "walletBalance")),
        "breaks": int(_num(_g(x, "breaks", "breaks_count", "break_count", "number_of_breaks") or 0)),
        "break_min": _minutes(_g(x, "break_time", "breaks_time", "break_minutes", "total_break_time", "breakTime")),
        "late": _minutes(_g(x, "late_time", "late_minutes", "lateness", "late", "lateTime")),
        "state": str(_g(x, "state", "status", "rider_state", "live_state", "shift_state", "current_state", "riderState") or "").strip(),
    }


def fetch_live_api(page, reqs):
    """Fetch every page of the live API inside the logged-in page (so auth headers come for free)."""
    cap = next(((u, h) for u, h in reversed(reqs) if LIVE_API in u), None)
    if not cap:
        return []
    url, hdr = cap
    hdr = {k: v for k, v in hdr.items() if not k.startswith(":") and k.lower() not in ("host", "content-length", "cookie", "referer", "user-agent")}
    base = re.sub(r"[?#].*", "", url)
    out, pg = [], 0
    while pg < 40:
        u = f"{base}?page={pg}&size=40"
        r = page.evaluate("async ([u,h]) => { const r = await fetch(u,{headers:h,credentials:'include'}); return {s:r.status,t:await r.text()} }", [u, hdr])
        if not (200 <= r["s"] < 300) or not r["t"].strip().startswith(("{", "[")):
            break
        j = json.loads(r["t"])
        arr = j.get("content") or j.get("data") or j.get("riders") or j.get("items") or (j if isinstance(j, list) else [])
        out += arr
        if len(arr) < 40 or j.get("last") is True:
            break
        pg += 1
    return out


INSPECT = "--inspect" in os.sys.argv


def main():
    now = now_bh()
    stamp = now.strftime("%Y-%m-%d %H:%M")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.getenv("HEADED") != "1")
        ctx = browser.new_context(storage_state=load_session("rooster"), viewport={"width": 1600, "height": 1200})
        page = ctx.new_page()
        reqs, net = [], []
        page.on("request", lambda q: reqs.append((q.url, q.headers)) if q.resource_type in ("xhr", "fetch") and "/api/" in q.url else None)
        page.on("response", lambda r: net.append(f"{r.status} {r.request.resource_type} {r.url[:200]}") if r.request.resource_type in ("xhr", "fetch") else None)
        ensure_login(page, C["url"], lambda pg: "live-3pl" in pg.url and pg.locator("input[type=password]").count() == 0
                     and "Search Riders" in pg.evaluate("document.body.innerText"))
        page.wait_for_selector("text=/Showing \\d+ results/", timeout=60000)
        m = re.search(r"Showing (\d+) results", page.evaluate("document.body.innerText"))
        expected = int(m.group(1)) if m else 0
        riders = []
        try:
            api = fetch_live_api(page, reqs)
            if api:
                log(f"Live API returned {len(api)} riders")
                log("API SAMPLE " + json.dumps(api[0], default=str)[:1600])
                try:   # TEMP: dump the raw shape so the field mapping can be finalised
                    sheet(open_db(), "Debug_API", 2).update(range_name="A1", values=[
                        ["sample1", json.dumps(api[0], default=str)[:48000]],
                        ["sample2", json.dumps(api[1] if len(api) > 1 else {}, default=str)[:48000]]])
                except Exception as e:
                    log("debug write failed: " + str(e))
                mapped = [m for m in (map_api(x) for x in api) if m["id"]]
                good = sum(1 for m in mapped if m["state"])
                if mapped and good >= len(mapped) * 0.8 and (not expected or len(mapped) >= expected * 0.8):
                    riders = mapped
                    log(f"Using live API data: {len(riders)} riders, {good} with a state")
                else:
                    log(f"Live API mapping looked off ({len(mapped)} ids, {good} states vs {expected} expected); using page scrape")
        except Exception as e:
            log(f"Live API failed ({e}); using page scrape")
        if not riders:
            riders = scrape(page, expected)
        log(f"Page says {expected} riders; using {len(riders)}")
        if INSPECT or (expected and len(riders) < expected * 0.9):
            os.makedirs("inspect", exist_ok=True)
            page.screenshot(path="inspect/rooster_screen.png", full_page=True)
            open("inspect/rooster_network.txt", "w").write("\n".join(net))
            open("inspect/rooster_page.html", "w", encoding="utf-8").write(page.content())
        save_session("rooster", ctx.storage_state())
        browser.close()
    if INSPECT:
        log("Inspect mode: nothing written to Google Sheets. Screenshot saved in the inspect folder.")
        return
    if not riders:
        raise SystemExit("No riders found on the page; layout may have changed")

    ns_min = C["no_show_after_late_min"]
    for r in riders:
        r["no_show"] = "Y" if r["worked"] == 0 and r["late"] >= ns_min and not ON_SHIFT.search(r["state"]) else ""

    db = open_db()
    write_table(sheet(db, "Rooster_Live", len(LIVE_HEADER)), LIVE_HEADER, [[
        stamp, r["id"], r["name"], r["phone"], r["start"], r["end"], r["utr"], r["deliveries"], r["worked"],
        r["accept"], r["wallet"], r["breaks"], r["break_min"], r["late"], r["state"], r["no_show"]] for r in riders])

    # ---- daily history (one row per rider + shift + day) ----
    ws = sheet(db, "Live_Daily", len(DAILY_HEADER))
    old = ws.get_all_values()
    rows = old[1:] if old and old[0] == DAILY_HEADER else []
    keep_from = (now - timedelta(days=C["keep_daily_days"])).strftime("%Y-%m-%d")
    rows = [x for x in rows if x and x[0] >= keep_from]
    index = {(x[0], x[1], x[3]): x for x in rows}
    for r in riders:
        if not r["start"]:
            continue
        # a shift that started later in the day than "now" began yesterday (crosses midnight)
        hm = now.strftime("%H:%M")
        day = now - timedelta(days=1) if (r["start"] > hm and hm < "06:00" and r["start"] >= "12:00") else now
        key = (day.strftime("%Y-%m-%d"), r["id"], f'{r["start"]}-{r["end"]}')
        x = index.get(key)
        logged = "Y" if r["worked"] > 0 or ON_SHIFT.search(r["state"]) else ""
        if x:
            x[2], x[5] = r["name"], stamp
            x[6] = str(max(float(x[6] or 0), r["late"]))
            x[7], x[8], x[9], x[10] = str(r["worked"]), str(r["deliveries"]), str(r["break_min"]), r["state"]
            x[11] = "Y" if x[11] == "Y" or logged else ""
            x[12] = "" if x[11] == "Y" else r["no_show"]
        else:
            index[key] = [key[0], r["id"], r["name"], key[2], stamp, stamp, str(r["late"]), str(r["worked"]),
                          str(r["deliveries"]), str(r["break_min"]), r["state"], logged, r["no_show"]]
    out = sorted(index.values(), key=lambda x: (x[0], x[1]))
    write_table(ws, DAILY_HEADER, out)
    log(f"Saved. Late now: {sum(1 for r in riders if r['late'] > 0)} · No-show risk: {sum(1 for r in riders if r['no_show'])}")


if __name__ == "__main__":
    main()
