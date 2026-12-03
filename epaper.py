#!/usr/bin/env python3
"""Daily Telugu e-papers -> one PDF per edition (main + every district) -> Telegram.

Usage:  python epaper.py [--paper eenadu] [--date DD/MM/YYYY] [--only Guntur,Krishna] [--list]

Papers are configured in config.json. Secrets come from environment variables:
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID and per-paper login secrets (e.g. SAKSHI_USER).
File names:  <District>_<Paper>_<DD-MM-YYYY>.pdf   e.g. Guntur_Sakshi_30-11-2026.pdf
"""
import argparse
import datetime
import io
import json
import os
import re
import sys
import time
import traceback
from zoneinfo import ZoneInfo

import img2pdf
import requests
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "out")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
FIELDS = {"xhigh": "XHighResolution", "high": "HighResolution", "low": "LowResolution"}
TG_LIMIT = 48 * 1024 * 1024  # Telegram bot upload limit is 50 MB; keep a margin


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- site session
class Site:
    """Headless browser session on one Summit-platform e-paper site."""

    _pw = None  # one Playwright instance shared by all papers in this run

    def __init__(self, base, user=None, password=None):
        from playwright.sync_api import sync_playwright
        self.base = base.rstrip("/")
        if Site._pw is None:
            Site._pw = sync_playwright().start()
        self._browser = None
        self._responses = []
        try:
            self._browser = Site._pw.chromium.launch()
            self.ctx = self._browser.new_context(user_agent=UA,
                                                 viewport={"width": 1280, "height": 900})
            self.page = self.ctx.new_page()
            self.page.on("response", lambda r: self._responses.append(r))
            if user:
                self._login(user, password)
        except Exception:
            self.close()
            raise

    # -- login
    def _click_first(self, scope, selectors, text_re):
        for sel in selectors:
            loc = scope.locator(sel).filter(has_text=text_re)
            if loc.count():
                loc.first.click()
                return True
        return False

    def _login(self, user, password):
        p = self.page
        p.goto(self.base + "/Login/LoginPage", wait_until="networkidle", timeout=90000)
        pwd = p.locator("input[type=password]:visible").first
        pwd.wait_for(timeout=30000)
        form = pwd.locator("xpath=ancestor::form[1]")
        scope = form if form.count() else p
        scope.locator("input[type=email]:visible, input[type=text]:visible, "
                      "input[type=tel]:visible, input:not([type]):visible").first.fill(user)
        pwd.fill(password)
        if not self._click_first(scope, ["button:visible", "a:visible"],
                                 re.compile(r"log\s*in|sign\s*in|submit", re.I)):
            sub = scope.locator("input[type=submit]:visible")
            sub.first.click() if sub.count() else pwd.press("Enter")
        p.wait_for_load_state("networkidle", timeout=60000)
        time.sleep(2)
        # "You are already logged in on other device ... continue?"
        self._click_first(p, ["button:visible", "a:visible", "input:visible"],
                          re.compile(r"^\s*(continue|yes|ok)\b", re.I))
        p.wait_for_load_state("networkidle", timeout=60000)
        if p.locator("input[type=password]:visible").count():
            raise RuntimeError("Login failed (still on login page) - check username/password")
        log("  logged in")

    # -- http
    def get(self, url, tries=3):
        last = None
        for i in range(tries):
            try:
                r = self.ctx.request.get(url, headers={"Referer": self.base + "/",
                                                       "X-Requested-With": "XMLHttpRequest"},
                                         timeout=90000)
                if r.ok:
                    return r.body()
                last = f"HTTP {r.status}"
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(2 * (i + 1))
        raise RuntimeError(f"{url}: {last}")

    def get_json(self, url):
        raw = self.get(url)
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise RuntimeError(f"Not JSON (login/subscription needed?): {url}")

    # -- editions
    def editions(self, date):
        """Return [{'eid', 'name', 'group'}] of every edition the site lists."""
        data = None
        try:
            data = self.get_json(self.base + "/Home/GetEditionsHierarchy")
        except Exception as e:  # noqa: BLE001
            log(f"  direct edition list failed ({e}); reading it from the reader page")
        if not _has_editions(data):
            self._responses.clear()
            self.page.goto(f"{self.base}/Home/Index?date={date}", wait_until="networkidle",
                           timeout=90000)
            time.sleep(3)
            for r in list(self._responses):
                if "json" not in (r.headers.get("content-type") or ""):
                    continue
                try:
                    cand = r.json()
                except Exception:  # noqa: BLE001
                    continue
                if _has_editions(cand):
                    data = cand
                    break
        if not _has_editions(data):
            raise RuntimeError("Could not find the edition list on the site")
        return _flatten(data)

    def pages(self, eid, date, name=""):
        api = f"{self.base}/Home/GetAllpages?editionid={eid}&editiondate={date}"
        data, err = None, None
        try:
            data = self.get_json(api)
        except Exception as e:  # noqa: BLE001
            err = e
        if not _is_page_list(data):
            # Open the public reader page (works without login on some sites, e.g.
            # epaper.andhrajyothy.com/Guntur_Main?eid=1&edate=...) and take the page
            # list the site itself loads; then retry the API with the new cookies.
            slug = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_") or "Home/Index"
            urls = [f"{self.base}/{slug}?eid={eid}&edate={date}&device=desktop&view=0",
                    f"{self.base}/Home/Index?date={date}&eid={eid}"]
            for u in urls:
                self._responses.clear()
                try:
                    self.page.goto(u, wait_until="networkidle", timeout=90000)
                    time.sleep(3)
                except Exception as e:  # noqa: BLE001
                    log(f"    reader page failed: {e}")
                    continue
                for r in list(self._responses):
                    try:
                        cand = r.json()
                    except Exception:  # noqa: BLE001
                        continue
                    if _is_page_list(cand) and str(cand[0].get("EditionID", eid)) == str(eid):
                        data = cand
                        break
                if not _is_page_list(data):
                    try:
                        data = self.get_json(api)
                    except Exception as e:  # noqa: BLE001
                        err = e
                if _is_page_list(data):
                    break
        if data == []:
            return []
        if not _is_page_list(data):
            raise RuntimeError(f"page list not available ({err or 'login/subscription needed?'})")
        data.sort(key=lambda p: int(re.sub(r"\D", "", str(p.get("PageNo") or 0)) or 0))
        return data

    def screenshot(self):
        try:
            return self.page.screenshot() if self._browser else None
        except Exception:  # noqa: BLE001
            return None

    def close(self):
        try:
            if self._browser:
                self._browser.close()
        except Exception:  # noqa: BLE001
            pass
        self._browser = None

    @classmethod
    def shutdown(cls):
        try:
            if cls._pw:
                cls._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        cls._pw = None


def _clean(s):
    return re.sub(r"[\sㅤ​ ]+", " ", str(s or "")).strip()


def _is_page_list(data):
    return isinstance(data, list) and bool(data) and isinstance(data[0], dict) and any(
        data[0].get(f) for f in FIELDS.values())


def _has_editions(data):
    return isinstance(data, list) and any(
        isinstance(g, dict) and (g.get("editionlocation") or g.get("EditionId")) for g in data)


def _flatten(data):
    out, seen = [], set()

    def walk(items, group):
        for it in items or []:
            if not isinstance(it, dict):
                continue
            g = _clean(it.get("org_location")) or group
            eid = it.get("EditionId")
            name = _clean(it.get("Editionlocation") or it.get("EditionName") or it.get("org_location"))
            if eid not in (None, "", 0, "0") and str(eid) not in seen:
                seen.add(str(eid))
                out.append({"eid": str(eid), "name": name, "group": group or g})
            walk(it.get("editionlocation") or it.get("Editionlocations"), g)

    walk(data, "")
    return out


# ---------------------------------------------------------------- naming
def file_title(ed):
    name = ed["name"]
    if re.search(r"main", ed["group"], re.I) and not re.search(r"main", name, re.I):
        name += " Main"
    keep = {"NTR", "YSR", "SPSR", "TS", "AP", "I", "II", "III"}
    words = re.sub(r"[^A-Za-z0-9]+", " ", name).split()
    return "_".join(w.upper() if w.upper() in keep else w.capitalize()
                    for w in words) or f"Edition{ed['eid']}"


# ---------------------------------------------------------------- pdf
def download_images(site, pages, quality):
    order = [quality] + [q for q in ("xhigh", "high", "low") if q != quality]
    images = []
    for p in pages:
        blob = None
        for q in order:
            u = p.get(FIELDS[q])
            if not u:
                continue
            try:
                blob = site.get(u)
                Image.open(io.BytesIO(blob)).verify()
                break
            except Exception as e:  # noqa: BLE001
                log(f"      {q} failed for page {p.get('PageNo')}: {e}")
                blob = None
        if blob:
            images.append(blob)
        else:
            log(f"      page {p.get('PageNo')} SKIPPED")
    return images


def recompress(images, scale, jpeg_q):
    out = []
    for b in images:
        im = Image.open(io.BytesIO(b)).convert("RGB")
        if scale < 1:
            im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=jpeg_q, optimize=True)
        out.append(buf.getvalue())
    return out


def build_pdfs(images, base_name):
    """Always ONE PDF per edition, compressed until it fits under the Telegram limit."""
    pdf = img2pdf.convert(images)
    if len(pdf) <= TG_LIMIT:
        return [(f"{base_name}.pdf", pdf)]
    # Try gentle settings first (always from the original images), then stronger ones.
    steps = [(1.0, 80), (1.0, 70), (0.85, 70), (0.75, 65), (0.65, 60), (0.55, 55)]
    while True:
        for scale, q in steps:
            log(f"      {len(pdf) / 2**20:.1f} MB > limit, recompressing (scale {scale}, quality {q})")
            pdf = img2pdf.convert(recompress(images, scale, q))
            if len(pdf) <= TG_LIMIT:
                return [(f"{base_name}.pdf", pdf)]
        # Extremely large edition: keep shrinking until it fits.
        last_scale = steps[-1][0]
        steps = [(round(last_scale * 0.85, 3), 50)]
        if last_scale < 0.15:
            raise RuntimeError("could not compress PDF under 50 MB")


# ---------------------------------------------------------------- telegram
class Telegram:
    def __init__(self, token, chat_id):
        self.url = f"https://api.telegram.org/bot{token}/"
        self.chat_id = chat_id

    def _post(self, method, data, files=None):
        for i in range(4):
            try:
                r = requests.post(self.url + method, data=data, files=files, timeout=300)
                if r.ok:
                    time.sleep(1.2)  # stay well under Telegram's rate limits
                    return r.json()
                log(f"  Telegram {method} HTTP {r.status_code}: {r.text[:300]}")
                if r.status_code == 429:
                    time.sleep(int(r.json().get("parameters", {}).get("retry_after", 10)) + 1)
                    continue
                return None
            except requests.RequestException as e:
                log(f"  Telegram {method} error: {e}")
                time.sleep(5 * (i + 1))
        return None

    def message(self, text):
        return self._post("sendMessage", {"chat_id": self.chat_id, "text": text[:4000]})

    def document(self, filename, blob, caption):
        data = {"chat_id": self.chat_id}
        if caption:
            data["caption"] = caption[:1000]
        return self._post("sendDocument", data,
                          files={"document": (filename, blob, "application/pdf")})

    def photo(self, blob, caption, filename="screen.png", mime="image/png"):
        return self._post("sendPhoto", {"chat_id": self.chat_id, "caption": caption[:1000]},
                          files={"photo": (filename, blob, mime)})


# ---------------------------------------------------------------- ordering
AP_WORDS = ("andhra", "srikakulam", "vizianagaram", "vijayanagaram", "visakhapatnam", "vizag",
            "anakapalli", "anakapalle", "alluri", "seetharama", "sitarama", "seetarama", "asr",
            "parvathipuram", "manyam", "east godavari", "kakinada", "konaseema", "rajahmundry",
            "rajamahendravaram", "west godavari", "eluru", "krishna", "ntr", "vijayawada", "guntur",
            "palnadu", "palanadu", "bapatla", "prakasam", "ongole", "nellore", "kurnool", "nandyal",
            "anantapur", "ananthapur", "satyasai", "sathya sai", "satya sai", "kadapa", "ysr",
            "annamayya", "annamaiah", "chittoor", "tirupati", "markapuram", "polavaram", "amaravati")
TG_WORDS = ("telangana", "hyderabad", "adilabad", "komaram", "asifabad", "mancherial", "nirmal",
            "nizamabad", "kamareddy", "karimnagar", "jagtial", "jagitial", "peddapalli", "rajanna",
            "sircilla", "medak", "sangareddy", "siddipet", "rangareddy", "ranga reddy", "medchal",
            "vikarabad", "mahabubnagar", "narayanpet", "jogulamba", "gadwal", "wanaparthy",
            "nagarkurnool", "nalgonda", "suryapet", "yadadri", "bhuvanagiri", "warangal",
            "hanamkonda", "hanamakonda", "jangaon", "jayashankar", "bhupalpally", "mahabubabad",
            "mulugu", "khammam", "bhadradri", "kothagudem", "greater hyderabad")
SECTIONS = [("MAIN", "🏛️ మెయిన్ ఎడిషన్లు"), ("AP", "🟦 ఆంధ్రప్రదేశ్ జిల్లాలు"),
            ("TG", "🟩 తెలంగాణ జిల్లాలు"), ("OTHER", "📁 ఇతర ఎడిషన్లు")]


def _region(text):
    t = text.lower()
    if any(w in t for w in TG_WORDS) and not re.search(r"\bandhra\b", t):
        return "TG"
    if any(w in t for w in AP_WORDS):
        return "AP"
    return ""


def classify(ed):
    """-> (section, region) where section is MAIN / AP / TG / OTHER."""
    name, group = ed["name"], ed["group"]
    region = _region(group) or _region(name)
    if re.search(r"(?<![a-z])main(?![a-z])", f"{group} {name}", re.I):
        return "MAIN", _region(name) or region
    if re.search(r"andhra", group, re.I):
        return "AP", "AP"
    if re.search(r"telangana|hyderabad", group, re.I):
        return "TG", "TG"
    return (region or "OTHER"), region


def order_editions(eds):
    def key(ed):
        sec, reg = classify(ed)
        sec_i = [s for s, _ in SECTIONS].index(sec)
        reg_i = {"AP": 0, "TG": 1}.get(reg, 2)
        return (sec_i, reg_i if sec == "MAIN" else 0, ed["name"].lower())
    return sorted(eds, key=key)


# ---------------------------------------------------------------- logo banner
def make_banner(site, paper):
    """Paper logo (from the paper's own site) centred on a white banner, as JPEG bytes."""
    urls = [paper["logo"]] if paper.get("logo") else []
    urls += [paper["site"].rstrip("/") + p for p in ("//img/logo/logo.png", "//img/logo.png")]
    for u in urls:
        try:
            logo = Image.open(io.BytesIO(site.get(u, tries=2))).convert("RGBA")
        except Exception as e:  # noqa: BLE001
            log(f"  logo {u} failed: {e}")
            continue
        W, H = 1280, 400
        scale = min((W * 0.8) / logo.width, (H * 0.7) / logo.height)
        logo = logo.resize((max(1, int(logo.width * scale)), max(1, int(logo.height * scale))),
                           Image.LANCZOS)
        canvas = Image.new("RGB", (W, H), "white")
        canvas.paste(logo, ((W - logo.width) // 2, (H - logo.height) // 2), logo)
        buf = io.BytesIO()
        canvas.save(buf, "JPEG", quality=90)
        return buf.getvalue()
    return None


# ---------------------------------------------------------------- main flow
def select_editions(eds, paper, only):
    inc = paper.get("include_groups")
    exc = paper.get("exclude")
    res = []
    for ed in eds:
        label = f"{ed['group']} {ed['name']}"
        if inc and not re.search(inc, ed["group"], re.I):
            continue
        if exc and re.search(exc, label, re.I):
            continue
        if only and not any(o.lower() in ed["name"].lower() for o in only):
            continue
        res.append(ed)
    return res


def display_name(ed):
    """Name shown in Telegram: 'AP Guntur', 'TG Warangal', 'Andhra Pradesh Main'."""
    sec, _ = classify(ed)
    title = file_title(ed).replace("_", " ")
    return f"{sec} {title}" if sec in ("AP", "TG") else title


def send_edition(site, ed, pages, paper, date, quality, tg, section_title):
    images = download_images(site, pages, quality)
    if not images:
        raise RuntimeError("no page image could be downloaded")
    # Saved copy (GitHub backup) needs a plain name; the Telegram file name is the pretty one.
    safe_fn, blob = build_pdfs(images, f"{file_title(ed)}_{paper['label']}_{date.replace('/', '-')}")[0]
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, safe_fn), "wb") as f:
        f.write(blob)
    # '/' cannot be used inside a file name, so the date uses the look-alike slash '∕' (U+2215).
    tg_name = (f"{display_name(ed)} | {paper['label']} | {date.replace('/', chr(0x2215))}"
               f" | {len(images)} pages.pdf")
    log(f"    -> {tg_name} ({len(blob) // 1024} KB)")
    if tg and not tg.document(tg_name, blob, ""):
        raise RuntimeError(f"Telegram upload failed for {tg_name}")
    return len(images)


def run_paper(key, paper, date, cfg, tg, only, list_only):
    label = paper["label"]
    title_te = paper.get("title_te", label)
    log(f"===== {label} {date}")
    user = pw = None
    login = paper.get("login")  # false | "optional" | "required"
    if login:
        user = os.environ.get(paper["user_secret"], "") or None
        pw = os.environ.get(paper["pass_secret"], "") or None
        if not (user and pw):
            user = pw = None
            if login == "required":
                log(f"  skipped: no login ({paper['user_secret']} / {paper['pass_secret']} secrets not set)")
                return None
            log("  no login secrets: trying without login")
    site = Site(paper["site"], user, pw)
    try:
        all_eds = site.editions(date)
        eds = order_editions(select_editions(all_eds, paper, only))
        log(f"  {len(all_eds)} editions on site, {len(eds)} selected")
        if list_only:
            for ed in order_editions(all_eds):
                mark = "*" if ed in eds else " "
                log(f"   {mark} {classify(ed)[0]:<5} {ed['eid']:>5}  {ed['group']:<22} {ed['name']}  -> {file_title(ed)}")
            return f"{label}: listed {len(all_eds)} editions"

        # Phase 1: find which editions are published (wait for late ones) BEFORE sending,
        # so everything goes out in order: main -> AP districts -> TG districts.
        pages_of, failed = {}, []
        pending = list(eds)
        retries, wait_min = int(cfg.get("wait_retries", 2)), int(cfg.get("wait_minutes", 15))
        for attempt in range(retries + 1):
            still = []
            for ed in pending:
                try:
                    pg = site.pages(ed["eid"], date, ed["name"])
                    if pg:
                        pages_of[ed["eid"]] = pg
                    else:
                        still.append(ed)
                except Exception as e:  # noqa: BLE001
                    log(f"  [{ed['eid']}] {ed['name']}: {e}")
                    failed.append((ed, str(e)))
            pending = still
            if not pending or attempt == retries or not pages_of and attempt > 0:
                break
            log(f"  {len(pending)} editions not published yet; waiting {wait_min} min")
            time.sleep(wait_min * 60)

        ready = [ed for ed in eds if ed["eid"] in pages_of]
        if tg and ready:
            header = f"━━━━━━━━━━━━━━\n📰 {title_te} — {date}\n━━━━━━━━━━━━━━"
            banner = make_banner(site, paper)
            if not (banner and tg.photo(banner, header, "banner.jpg", "image/jpeg")):
                tg.message(header)

        # Phase 2: send in order, with a header before each section.
        quality = paper.get("quality", cfg.get("quality", "high"))
        titles = dict(SECTIONS)
        done, current = [], None
        for ed in ready:
            sec = classify(ed)[0]
            if sec != current:
                current = sec
                log(f"  --- {sec}")
                if tg:
                    tg.message(f"{titles[sec]} — {title_te}")
            log(f"  [{ed['eid']}] {ed['group']} / {ed['name']}")
            try:
                send_edition(site, ed, pages_of[ed["eid"]], paper, date, quality, tg, titles[sec])
                done.append(ed)
            except Exception as e:  # noqa: BLE001
                log(f"    ERROR {e}")
                failed.append((ed, str(e)))

        ok = not failed and not pending
        lines = [f"{'✅' if ok else '⚠️'} {title_te}: {len(done)}/{len(eds)} ఎడిషన్లు పంపబడ్డాయి"]
        if pending:
            lines.append("  ఇంకా రాలేదు: " + ", ".join(e["name"] for e in pending))
        for ed, err in failed:
            lines.append(f"  ❌ {ed['name']}: {err[:120]}")
        text = "\n".join(lines)
        if tg and (ready or failed):
            tg.message(text)
        return text
    except Exception:
        shot = site.screenshot()
        if shot and tg:
            tg.photo(shot, f"⚠️ {title_te}: error సమయంలో స్క్రీన్")
        raise
    finally:
        site.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper", help="key from config.json (default: all enabled, in config order)")
    ap.add_argument("--date", help="DD/MM/YYYY (default: today IST)")
    ap.add_argument("--only", help="comma-separated edition names to send, e.g. Guntur,Krishna")
    ap.add_argument("--list", action="store_true", help="only list editions, send nothing")
    a = ap.parse_args()

    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    date = (a.date or os.environ.get("EPAPER_DATE") or "").strip() or \
        datetime.datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%d/%m/%Y")
    if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", date):
        sys.exit("date must be DD/MM/YYYY")
    only = [s.strip() for s in (a.only or "").split(",") if s.strip()]

    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    tg = Telegram(token, chat) if token and chat and not a.list else None
    if not tg and not a.list:
        log("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set: PDFs only saved in out/")

    keys = [a.paper] if a.paper else [k for k, p in cfg["papers"].items() if p.get("enabled", True)]
    summary, errors, tried = [], 0, 0
    for key in keys:  # papers one after another: Eenadu, then Sakshi, then Andhra Jyothy
        paper = cfg["papers"][key]
        try:
            res = run_paper(key, paper, date, cfg, tg, only, a.list)
            if res is None:  # skipped (no login secrets) - stay quiet
                continue
            tried += 1
            summary.append(res)
        except Exception as e:  # noqa: BLE001
            tried += 1
            errors += 1
            traceback.print_exc()
            summary.append(f"❌ {paper.get('title_te', paper['label'])}: {e}")

    Site.shutdown()
    if not summary:
        log("nothing to do")
        return
    text = f"🗞️ ఈ-పేపర్లు {date} — సారాంశం\n" + "\n".join(summary)
    log(text)
    if tg:
        tg.message(text)
    sys.exit(1 if tried and errors == tried else 0)


if __name__ == "__main__":
    main()
