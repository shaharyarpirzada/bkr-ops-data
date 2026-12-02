"""Once a day (11:00 Bahrain): open each Fleet Partner Report view in Tableau, move the date slider,
download the table (Download → Crosstab → CSV) and write it to Google Sheets.

Date slider, set automatically on every run:
  range "mtd"   → start = 1st of the month of the latest data day, end = latest date available
                  (on the 1st of a month this gives the full previous month)
  range "last7" → the last 7 days (missed days fill themselves in)
  range "prevmonth" → the full month before the latest data month (on 1 Dec: October)
  End date: the script types today's date and Tableau moves it back to the last day that has data.
  That date is logged and saved in the Data_Up_To column.

Each view becomes a tab TB_<name> in BKR_ERP_Database.
  mode "replace": the tab is replaced (month-to-date picture)
  mode "history": rows for the dates in the new download are replaced, older dates are kept

  python tableau_daily.py --inspect   → nothing is written to Sheets; CSVs are saved in ./inspect/
"""
import csv, io, os, re, sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode

from playwright.sync_api import sync_playwright

from common import CONFIG, ensure_login, load_session, log, now_bh, open_db, save_session, sheet, write_table

T = CONFIG["tableau"]
DATE_RX = re.compile(r"^\s*\d{1,2}/\d{1,2}/\d{4}\s*$")


def mdy(d):
    return f"{d.month}/{d.day}/{d.year}"


def view_url(v, embed=True):
    path = "/".join(quote(x) for x in (T["workbook"], v["view"]))
    q = {":embed": "y", ":showVizHome": "no", ":toolbar": "top", ":refresh": "yes"} if embed else {}
    return f'{T["base"]}/t/{T["site"]}/views/{path}?{urlencode(q)}'


def viz_frame(page):
    """The viz is sometimes inside an iframe; return the frame that holds the date slider."""
    for _ in range(30):
        for fr in [page.main_frame, *page.frames]:
            try:
                if fr.get_by_text(DATE_RX).count() >= 2:
                    return fr
            except Exception:
                pass
        page.wait_for_timeout(1000)
    return None


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    page.wait_for_timeout(3000)


FIND_DATES_JS = r"""() => { const rx=/^\s*\d{1,2}\/\d{1,2}\/\d{4}\s*$/, out=[];
  document.querySelectorAll('body *').forEach(el => {
    if (el.closest('.tab-vizHeaderWrapper,.tab-vizHeader,.tab-tvView,.tab-tableView')) return;   // skip the data table
    const own = el.tagName==='INPUT' ? el.value : [...el.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent).join('');
    if (!rx.test(own||'')) return;
    const r = el.getBoundingClientRect();
    if (r.width>0 && r.height>0) out.push({t: own.trim(), x: r.x + r.width/2, y: r.y + r.height/2});
  }); return out; }"""


def slider_dates(page, fr):
    """The two dates of the slider (start, end) with screen positions."""
    off = {"x": 0, "y": 0}
    if fr != page.main_frame:
        off = fr.frame_element().bounding_box() or off
    found = fr.evaluate(FIND_DATES_JS)
    for a in found:                       # first pair of dates on the same line = the slider
        row = sorted([b for b in found if abs(b["y"] - a["y"]) < 25], key=lambda b: b["x"])
        if len(row) >= 2:
            return [{"t": d["t"], "x": d["x"] + off["x"], "y": d["y"] + off["y"]} for d in (row[0], row[-1])]
    return []


def type_date(page, fr, idx, value):
    d = slider_dates(page, fr)
    page.mouse.click(d[idx]["x"], d[idx]["y"])
    page.wait_for_timeout(900)
    page.keyboard.press("Control+A")
    page.keyboard.type(value)
    page.keyboard.press("Enter")
    settle(page)


def set_range(page, fr, kind):
    today = now_bh().date()
    if len(slider_dates(page, fr)) < 2:
        raise RuntimeError("date slider not found")
    type_date(page, fr, 1, mdy(today))            # Tableau stops it at the latest day with data
    d = slider_dates(page, fr)
    try:
        end = datetime.strptime(d[1]["t"], "%m/%d/%Y").date()
    except Exception:
        end = today - timedelta(days=1)
    if kind == "prevmonth":                      # the full month before the latest data month
        end = end.replace(day=1) - timedelta(days=1)
        type_date(page, fr, 1, mdy(end))
    start = end.replace(day=1) if kind in ("mtd", "prevmonth") else end - timedelta(days=6)
    type_date(page, fr, 0, mdy(start))
    d = slider_dates(page, fr)
    log(f"   date range now: {d[0]['t'] if d else '?'} → {d[1]['t'] if d else '?'}")
    if d and d[0]["t"] != mdy(start):
        raise RuntimeError(f"slider did not move (shows {d[0]['t']})")
    return end


def debug_snapshot(page, name):
    Path("inspect").mkdir(exist_ok=True)
    try:
        page.screenshot(path=f"inspect/{name}_screen.png", full_page=True)
    except Exception:
        pass


def pivot(rows):
    """Tableau 'Measure Names / Measure Values' → one column per measure. Drops 'All' total rows."""
    rows = [r for r in rows if "All" not in r[:1]]
    h = rows[0]
    if "Measure Names" not in h or "Measure Values" not in h:
        return rows
    mi, vi = h.index("Measure Names"), h.index("Measure Values")
    keys = [i for i in range(len(h)) if i not in (mi, vi)]
    measures, table = [], {}
    for r in rows[1:]:
        k = tuple(r[i] for i in keys)
        if r[mi] not in measures:
            measures.append(r[mi])
        table.setdefault(k, {})[r[mi]] = r[vi]
    return [[h[i] for i in keys] + measures] + [list(k) + [d.get(m, "") for m in measures] for k, d in table.items()]


def toolbar_frame(page):
    sel = '[data-tb-test-id="viz-viewer-toolbar-button-download"], [data-tb-test-id="download-ToolbarButton"]'
    for _ in range(30):
        for fr in [page.main_frame, *page.frames]:
            try:
                if fr.locator(sel).count():
                    return fr
            except Exception:
                pass
        page.wait_for_timeout(1000)
    raise RuntimeError("Download button not found")


def download_crosstab(page, fr, sheet_name):
    fr.locator('[data-tb-test-id="viz-viewer-toolbar-button-download"], [data-tb-test-id="download-ToolbarButton"]').first.click()
    page.wait_for_timeout(1000)
    fr.locator('[data-tb-test-id*="download-crosstab"]').first.click()
    page.wait_for_timeout(2000)
    if sheet_name:
        fr.get_by_text(sheet_name, exact=True).last.click()
    csv_opt = fr.locator('[data-tb-test-id*="radio-csv"]')
    if csv_opt.count():
        csv_opt.first.click()
    with page.expect_download(timeout=180000) as dl:
        fr.locator('[data-tb-test-id*="export-crosstab-export"], button:has-text("Download")').last.click()
    return Path(dl.value.path()).read_bytes()


def parse(raw):
    text = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8-sig")
    delim = "\t" if text.split("\n", 1)[0].count("\t") > text.split("\n", 1)[0].count(",") else ","
    return [r for r in csv.reader(io.StringIO(text), delimiter=delim) if any(c.strip() for c in r)]


def fallback_csv(ctx, v):
    """Old way: default view as CSV (uses the slider as saved by the report owner)."""
    params = {**T.get("filters", {}), ":refresh": "yes"}
    r = ctx.request.get(view_url(v, embed=False).split("?")[0] + ".csv?" + urlencode(params), timeout=180000)
    body = r.body()
    return parse(body) if r.ok and not body.lstrip()[:1] == b"<" else []


def where(page):
    """One short line about the page we ended up on (for the run log)."""
    try:
        u = re.sub(r"[?#].*", "", page.url)
        t = re.sub(r"\s+", " ", page.evaluate("document.body ? document.body.innerText : ''"))[:160]
        return f"page: {u} | title: {page.title()[:60]} | frames: {len(page.frames)} | text: {t}"
    except Exception as e:
        return f"page: ? ({e})"


def main(inspect=False):
    stamp = now_bh().strftime("%Y-%m-%d %H:%M")
    got = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.getenv("HEADED") != "1")
        ctx = browser.new_context(storage_state=load_session("tableau"), viewport={"width": 1700, "height": 1100}, accept_downloads=True)
        page = ctx.new_page()
        ensure_login(page, view_url(T["views"][0]),
                     lambda pg: "tableau.deliveryhero.net" in pg.url and not any(x in pg.url for x in ("okta.com", "cloudflareaccess", "login")))
        save_session("tableau", ctx.storage_state())
        for v in T["views"]:
            log(f'{v["name"]}:')
            rows, upto = [], ""
            if v.get("slider"):
                try:
                    page.goto(view_url(v), wait_until="domcontentloaded", timeout=90000)
                    settle(page)
                    fr = viz_frame(page)
                    if not fr:
                        raise RuntimeError("date slider not found")
                    upto = str(set_range(page, fr, v.get("range", "mtd")))
                    rows = parse(download_crosstab(page, fr, v.get("sheet", "")))
                except Exception as e:
                    log(f"   !! slider/download step failed ({str(e).splitlines()[0][:150]}); using the default range instead")
                    log("      " + where(page))
                    debug_snapshot(page, v["name"])
                    upto, rows = "", []
            if not rows and v.get("crosstab"):
                try:
                    page.goto(view_url(v), wait_until="domcontentloaded", timeout=90000)
                    settle(page)
                    fr = toolbar_frame(page)
                    rows = parse(download_crosstab(page, fr, v.get("sheet", "")))
                except Exception as e:
                    log(f"   !! crosstab download failed ({str(e).splitlines()[0][:150]})")
                    debug_snapshot(page, v["name"])
            if not rows:
                rows = fallback_csv(ctx, v)
            rows = pivot(rows) if rows else rows
            if not rows:
                log("   !! nothing downloaded; check the view name in config.json")
                continue
            got[v["name"]] = (rows, upto)
            log(f"   {len(rows) - 1} rows · columns: {rows[0]}")
        save_session("tableau", ctx.storage_state())
        browser.close()

    if inspect:
        Path("inspect").mkdir(exist_ok=True)
        for n, (rows, _) in got.items():
            with open(f"inspect/{n}.csv", "w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(rows)
        log("Saved to the 'inspect' folder. Nothing was written to Google Sheets.")
        return
    if not got:
        raise SystemExit("Nothing downloaded")

    db = open_db()
    for v in T["views"]:
        if v["name"] not in got:
            continue
        rows, upto = got[v["name"]]
        header = rows[0] + ["Data_Up_To", "Downloaded_At"]
        data = [x + [upto, stamp] for x in rows[1:]]
        ws = sheet(db, "TB_" + v["name"], len(header))
        if v.get("mode") == "history" and v.get("date_column") in rows[0]:
            dc = rows[0].index(v["date_column"])
            new_dates = {x[dc] for x in data}
            old = ws.get_all_values()
            data = [x for x in old[1:] if old and old[0] == header and x[dc] not in new_dates] + data
            keep_days = T.get("keep_hist_days", 120)             # cap history so the sheet stays fast to read
            cutoff = (now_bh() - timedelta(days=keep_days)).date()
            def _d(s):
                try:
                    mm, dd, yy = str(s).split("/"); return date(int(yy), int(mm), int(dd))
                except Exception:
                    return None                                   # unparseable date -> keep the row, don't lose data
            before = len(data)
            data = [x for x in data if (_d(x[dc]) is None or _d(x[dc]) >= cutoff)]
            if len(data) < before:
                log(f'   trimmed {before - len(data)} rows older than {keep_days} days')
        write_table(ws, header, data)
        log(f'Saved TB_{v["name"]} ({len(data)} rows, data up to {upto or "unknown"})')


if __name__ == "__main__":
    main(inspect="--inspect" in sys.argv)
