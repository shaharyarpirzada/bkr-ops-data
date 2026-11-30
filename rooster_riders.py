"""Once a day: read Rooster → Riders (active contracts) with each rider's vehicle type.

Uses the same requests Rooster's own page makes (with your logged-in session):
  1. /api/rooster/v3/employees?filter_status=active_contract   → every rider with an active contract
  2. /api/rooster/v2/vehicle-types                             → vehicle type names (Motorbike, Car, tMart…)
  3. the rider detail request the side panel makes             → each rider's Vehicle Types

Writes the tab Rooster_Riders in BKR_ERP_Database:
  Rider_ID · Name · Vehicle_Type · Contract_Status · Phone · Contract_Type · Start_Date · Updated_At

  python rooster_riders.py --inspect   → nothing written; saves what it saw in ./inspect/
"""
import json, os, re, sys
from urllib.parse import urlsplit, parse_qsl, urlencode, urlunsplit

from playwright.sync_api import sync_playwright

from common import CONFIG, ensure_login, load_session, log, now_bh, open_db, save_session, sheet, write_table

C = CONFIG["rooster"]
BASE = "https://bh.me.logisticsbackoffice.com"
PAGE_URL = C.get("riders_url", BASE + "/dashboard/rooster/workers?filter_status=active_contract&page=1&size=10")
HEADER = ["Rider_ID", "Name", "Vehicle_Type", "Contract_Status", "Phone", "Contract_Type", "Start_Date", "Updated_At"]
INSPECT = "--inspect" in sys.argv


def set_q(url, **kw):
    p = urlsplit(url)
    q = dict(parse_qsl(p.query, keep_blank_values=True))
    q.update({k: str(v) for k, v in kw.items()})
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))


def vnames(v, vt):
    """Vehicle value can be an id, a name, a list or objects → 'Motorbike' / 'Motorbike, Car'"""
    if v is None or v == "":
        return ""
    if isinstance(v, list):
        return ", ".join(dict.fromkeys(filter(None, (vnames(x, vt) for x in v))))
    if isinstance(v, dict):
        for k in ("name", "title", "label", "type", "code"):
            if v.get(k):
                return str(v[k])
        if v.get("id") is not None:
            return vt.get(str(v["id"]), "")
        return ""
    s = str(v)
    return vt.get(s, s)


def find_vehicle(o, vt):
    """Search a JSON record for anything that looks like vehicle type(s)."""
    hits = []
    def walk(x, key=""):
        if isinstance(x, dict):
            for k, val in x.items():
                kl = k.lower()
                if "vehicle" in kl and val not in (None, "", [], {}):
                    hits.append(vnames(val, vt))
                else:
                    walk(val, kl)
        elif isinstance(x, list):
            for i in x:
                walk(i, key)
    walk(o)
    return ", ".join(dict.fromkeys(h for h in hits if h))


def main():
    os.makedirs("inspect", exist_ok=True)
    stamp = now_bh().strftime("%Y-%m-%d %H:%M")
    reqs, notes = [], []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=os.getenv("HEADED") != "1")
        ctx = browser.new_context(storage_state=load_session("rooster"), viewport={"width": 1600, "height": 1200})
        page = ctx.new_page()
        page.on("request", lambda q: reqs.append((q.url, q.headers)) if q.resource_type in ("xhr", "fetch") and "/api/" in q.url else None)
        ensure_login(page, C["url"], lambda pg: "live-3pl" in pg.url and pg.locator("input[type=password]").count() == 0
                     and "Search Riders" in pg.evaluate("document.body.innerText"))
        page.goto(PAGE_URL, wait_until="domcontentloaded")
        page.wait_for_timeout(8000)
        shown = (re.search(r"(\d+) workers found", page.evaluate("document.body.innerText")) or [None, "?"])[1]
        log(f"   Riders page shows {shown} workers")

        lst = next(((u, h) for u, h in reversed(reqs) if "/rooster/v3/employees" in u and "filter_status" in u), None)
        if not lst:
            raise SystemExit("Could not find Rooster's rider list request — send Claude the inspect folder")
        list_url, hdr = lst
        hdr = {k: v for k, v in hdr.items() if not k.startswith(":") and k.lower() not in ("host", "content-length", "cookie", "referer", "user-agent")}

        class Resp:  # requests run inside the logged-in Rooster page, exactly like the page itself
            def __init__(self, d): self.status, self.text = d["s"], d["t"]; self.ok = 200 <= self.status < 300
            def json(self):
                try:
                    return json.loads(self.text)
                except Exception:
                    raise RuntimeError(f"Rooster replied HTTP {self.status}: {self.text[:200]!r}")
        def get(u):
            return Resp(page.evaluate("async ([u,h]) => { const r = await fetch(u, {headers: h, credentials: 'include'}); return {s: r.status, t: await r.text()} }", [u, hdr]))

        # 1) every rider with an active contract
        emps, pg_no, size = [], 0, 200
        while pg_no < 80:
            r = get(set_q(list_url, page=pg_no, size=size))
            if not r.ok or not r.text.strip().startswith("{"):
                if size != 10:
                    log(f"   big pages refused (HTTP {r.status}); using 10 per page")
                    size = 10
                    continue
                raise SystemExit(f"Rider list request failed: HTTP {r.status} {r.text[:200]!r}")
            j = r.json()
            emps += j.get("content", [])
            if j.get("last", True) or not j.get("content"):
                break
            pg_no += 1
        log(f"   rider list: {len(emps)} riders with an active contract")

        # 2) vehicle type names
        vt = {}
        try:
            vj = get(BASE + "/api/rooster/v2/vehicle-types?city_id=1").json()
            for v in (vj if isinstance(vj, list) else vj.get("content", vj.get("data", []))):
                vt[str(v.get("id"))] = v.get("name") or v.get("title") or str(v.get("id"))
        except Exception as e:
            notes.append(f"vehicle-types: {e}")
        log(f"   vehicle types in Rooster: {', '.join(vt.values()) or 'unknown'}")
        if INSPECT:
            json.dump({"vehicle_types": vt, "first_rider": emps[0] if emps else None}, open("inspect/rooster_riders_sample.json", "w"), indent=1, default=str)

        # 3) per-rider vehicle types — learn the side panel's request
        veh = {str(e["id"]): find_vehicle(e, vt) for e in emps}
        # known: the side panel loads Vehicle Types from /employees/{id}/vehicles
        KNOWN = BASE + "/api/rooster/v2/employees/{id}/vehicles?city_id=1&with_time_zone=Asia%2FBahrain"
        if emps and sum(1 for v in veh.values() if v) < len(emps) * 0.5:
            try:
                test = get(KNOWN.format(id=emps[0]["id"]))
                if test.ok and find_vehicle(test.json(), vt):
                    log("   vehicle request: " + KNOWN)
                    for e in emps:
                        rid = str(e["id"])
                        try:
                            r = get(KNOWN.format(id=rid))
                            if r.ok:
                                veh[rid] = find_vehicle(r.json(), vt)
                        except Exception:
                            pass
            except Exception as e:
                notes.append(f"known vehicles request: {e}")
        if emps and sum(1 for v in veh.values() if v) < len(emps) * 0.5:  # fallback: learn it from the side panel
            first = str(emps[0]["id"])
            n0 = len(reqs)
            page.keyboard.press("Escape"); page.wait_for_timeout(800)
            for how in ("name", "id", "row"):
                try:
                    if how == "name":
                        page.get_by_text(emps[0]["name"], exact=True).first.click(timeout=8000, force=True)
                    elif how == "id":
                        page.get_by_text(first).first.click(timeout=8000, force=True)
                    else:
                        page.locator("[class*=chevron], svg").filter(has=page.locator("path")).last.click(timeout=8000, force=True)
                    page.wait_for_timeout(6000)
                except Exception as e:
                    notes.append(f"panel click ({how}): {str(e)[:150]}")
                # scroll the panel so Vehicle Types loads
                try:
                    page.mouse.move(1300, 600)
                    for _ in range(6):
                        page.mouse.wheel(0, 1500); page.wait_for_timeout(500)
                except Exception:
                    pass
                if any(first in u for u, _ in reqs[n0:]) or "Vehicle Types" in page.evaluate("document.body.innerText"):
                    notes.append(f"panel opened via {how}")
                    break
            if INSPECT:
                page.screenshot(path="inspect/rooster_riders_panel.png")
                open("inspect/rooster_riders_panel_requests.txt", "w").write("\n".join(u for u, _ in reqs[n0:]))
            txt = page.evaluate("document.body.innerText")
            m = re.search(r"Vehicle Types\s*\n+([^\n]+)", txt)
            notes.append("panel shows Vehicle Types: " + (m.group(1) if m else "not visible"))
            cands = [u for u, _ in reqs[n0:] if first in u or "vehicle" in u.lower()]
            cands += [f"{BASE}/api/rooster/v2/employees/{first}?city_id=1", f"{BASE}/api/rooster/v3/employees/{first}?city_id=1",
                      f"{BASE}/api/rooster/v2/employees/{first}/vehicle-types?city_id=1", f"{BASE}/api/rooster/v2/employees/{first}/fields?city_id=1"]
            tmpl = None
            for u in dict.fromkeys(cands):
                try:
                    r = get(u)
                    body = r.json() if r.ok else None
                    found = find_vehicle(body, vt) if body is not None else ""
                    notes.append(f"{r.status} {u[:150]} → vehicle: {found or '-'}")
                    if INSPECT and body is not None:
                        open("inspect/rooster_rider_detail_" + re.sub(r"\W+", "_", urlsplit(u).path)[-60:] + ".json", "w").write(json.dumps(body, indent=1, default=str)[:20000])
                    if found:
                        tmpl = u
                        break
                except Exception as e:
                    notes.append(f"ERR {u[:150]}: {e}")
            if tmpl:
                log("   vehicle request: " + tmpl.replace(first, "{id}")[:150])
                for e in emps:
                    rid = str(e["id"])
                    try:
                        r = get(tmpl.replace(first, rid))
                        if r.ok:
                            veh[rid] = find_vehicle(r.json(), vt)
                    except Exception:
                        pass
            else:
                log("   could not find where the panel's Vehicle Types come from — see inspect/rooster_riders_notes.txt")
        save_session("rooster", ctx.storage_state())
        if INSPECT:
            page.screenshot(path="inspect/rooster_riders_screen.png")
        open("inspect/rooster_riders_notes.txt", "w").write("\n".join(notes))
        browser.close()

    rows = []
    for e in emps:
        rid = str(e["id"])
        ac = e.get("active_contract") or {}
        rows.append([rid, re.sub(r"\s*-\s*BKR\s*$", "", e.get("name") or "").strip(), veh.get(rid, ""),
                     "Active" if ac.get("currently_active") or ac.get("status") == "VALID" else (ac.get("status") or ""),
                     e.get("phone_number") or "", (ac.get("contract") or {}).get("type", ""), (ac.get("start") or "")[:10], stamp])
    with_v = sum(1 for r in rows if r[2])
    log(f"Read {len(rows)} riders; {with_v} have a vehicle type")
    from collections import Counter
    log("   vehicle mix: " + ", ".join(f"{k or 'none'} {n}" for k, n in Counter(r[2] for r in rows).most_common()))
    if INSPECT:
        for r in rows[:4]:
            log(f"   sample: {r[:5]}")
        log("Inspect mode: nothing written. Files saved in the inspect folder.")
        return
    db = open_db()
    write_table(sheet(db, "Rooster_Riders", len(HEADER)), HEADER, sorted(rows, key=lambda r: r[1]))
    log("Saved Rooster_Riders")


if __name__ == "__main__":
    main()
