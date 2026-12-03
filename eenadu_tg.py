#!/usr/bin/env python3
"""Eenadu e-paper -> one PDF per edition -> Telegram. Runs on an Android phone (Termux).

Setup: put TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in ~/.epaper.env (see README steps).
Usage:  python eenadu_tg.py                    # all editions, today
        python eenadu_tg.py --only Guntur      # test with one/few editions
        python eenadu_tg.py --list             # just list editions
        python eenadu_tg.py --date 03/12/2026
"""
import argparse
import datetime
import io
import json
import os
import re
import sys
import time
import urllib.request

import requests

try:
    from PIL import Image
except ImportError:  # works without Pillow too (no logo banner / recompression)
    Image = None

BASE = "https://epaper.eenadu.net"
PAPER = "Eenadu"
PAPER_TE = "ఈనాడు"
LOGO = BASE + "//img/logo.png"
QUALITY = "high"          # xhigh / high / low
TG_LIMIT = 48 * 1024 * 1024
WAIT_RETRIES, WAIT_MIN = 2, 15
EXCLUDE = (r"magazine|sunday|calendar|special|supplement|metro|delhi|bangalore|bengaluru|"
           r"chennai|mumbai|odisha|karnataka|tamil|vasundhara|sukhibhava|chaduvu|eetv|thursday")
# Used only if the site's edition list can't be read. Add more as {"eid": .., "name": .., "group": ..}
FALLBACK_EDITIONS = [{"eid": "489", "name": "Alluri Seetaramaraju", "group": "Andhra Pradesh"}]

UA = ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Mobile Safari/537.36")
FIELDS = {"xhigh": "XHighResolution", "high": "HighResolution", "low": "LowResolution"}
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
S = requests.Session()
S.headers.update({"User-Agent": UA, "Referer": BASE + "/"})


def log(*a):
    print(*a, flush=True)


def load_env():
    p = os.path.expanduser("~/.epaper.env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


def get(url, tries=3, **kw):
    last = None
    for i in range(tries):
        try:
            r = S.get(url, timeout=90, **kw)
            if r.ok:
                return r
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = e
        time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


# ---------------------------------------------------------------- editions
def _clean(s):
    return re.sub(r"[\sㅤ​ ]+", " ", str(s or "")).strip()


def flatten(data):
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


EDITIONS_FILE = os.path.join(HERE, "editions.json")


def scan(date, rng):
    """One-time: find which edition ids have a paper on `date` (public page-list API), save them."""
    a, b = (int(x) for x in rng.split("-"))
    found = []
    log(f"scanning edition ids {a}-{b} for {date} (takes a few minutes)...")
    for eid in range(a, b + 1):
        try:
            r = S.get(f"{BASE}/Home/GetAllpages?editionid={eid}&editiondate={date}", timeout=30)
            data = r.json() if r.ok else []
        except Exception:  # noqa: BLE001
            data = []
        if isinstance(data, list) and data and isinstance(data[0], dict):
            name = _clean(data[0].get("EditionName") or data[0].get("mobDisplayName") or f"Edition {eid}")
            found.append({"eid": str(eid), "name": name.title(), "group": "", "pages": len(data)})
            log(f"  {eid:>5}  {name}  ({len(data)} pages)")
        if eid % 50 == 0:
            log(f"  ... checked up to {eid}, found {len(found)}")
        time.sleep(0.25)
    with open(EDITIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(found, f, ensure_ascii=False, indent=1)
    log(f"saved {len(found)} editions to {EDITIONS_FILE}")
    return found


def editions():
    if os.path.exists(EDITIONS_FILE):
        with open(EDITIONS_FILE, encoding="utf-8") as f:
            eds = json.load(f)
        if eds:
            return eds
    try:
        r = get(BASE + "/Home/GetEditionsHierarchy", tries=2,
                headers={"X-Requested-With": "XMLHttpRequest"})
        eds = flatten(r.json())
        if eds:
            return eds
    except Exception as e:  # noqa: BLE001
        log(f"  edition list not available ({e}); using FALLBACK_EDITIONS")
    return [dict(e) for e in FALLBACK_EDITIONS]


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
    name, group = ed["name"], ed["group"]
    region = _region(group) or _region(name)
    if re.search(r"(?<![a-z])main(?![a-z])", f"{group} {name}", re.I) or \
            re.fullmatch(r"(andhra pradesh|telangana|hyderabad)( edition)?", name.strip(), re.I):
        return "MAIN", _region(name) or region
    if re.search(r"andhra", group, re.I):
        return "AP", "AP"
    if re.search(r"telangana|hyderabad", group, re.I):
        return "TG", "TG"
    return (region or "OTHER"), region


def order(eds):
    secs = [s for s, _ in SECTIONS]

    def key(ed):
        sec, reg = classify(ed)
        return (secs.index(sec), {"AP": 0, "TG": 1}.get(reg, 2) if sec == "MAIN" else 0,
                ed["name"].lower())
    return sorted(eds, key=key)


def title(ed):
    name = ed["name"]
    if re.search(r"main", ed["group"], re.I) and not re.search(r"main", name, re.I):
        name += " Main"
    keep = {"NTR", "YSR", "SPSR", "TS", "AP", "I", "II", "III"}
    return " ".join(w.upper() if w.upper() in keep else w.capitalize()
                    for w in re.sub(r"[^A-Za-z0-9]+", " ", name).split()) or f"Edition {ed['eid']}"


def display_name(ed):
    sec = classify(ed)[0]
    return f"{sec} {title(ed)}" if sec in ("AP", "TG") else title(ed)


# ---------------------------------------------------------------- pdf
def jpeg_size(b):
    i = 2
    while i < len(b):
        if b[i] != 0xFF:
            i += 1
            continue
        m = b[i + 1]
        if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(b[i + 5:i + 7], "big")
            w = int.from_bytes(b[i + 7:i + 9], "big")
            return w, h
        i += 2 + int.from_bytes(b[i + 2:i + 4], "big")
    raise ValueError("not a JPEG")


def jpegs_to_pdf(jpegs):
    """Minimal PDF writer: embeds JPEG bytes as-is (no quality loss, no extra library)."""
    objs = []
    n = len(jpegs)
    kids = " ".join(f"{3 + 3 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    for i, j in enumerate(jpegs):
        w, h = jpeg_size(j)
        pw, ph = 595.0, 595.0 * h / w
        page, img, cont = 3 + 3 * i, 4 + 3 * i, 5 + 3 * i
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {pw:.2f} {ph:.2f}] "
                    f"/Resources << /XObject << /Im{i} {img} 0 R >> >> /Contents {cont} 0 R >>".encode())
        objs.append(f"<< /Type /XObject /Subtype /Image /Width {w} /Height {h} /ColorSpace /DeviceRGB "
                    f"/BitsPerComponent 8 /Filter /DCTDecode /Length {len(j)} >>\nstream\n".encode()
                    + j + b"\nendstream")
        c = f"q {pw:.2f} 0 0 {ph:.2f} 0 0 cm /Im{i} Do Q".encode()
        objs.append(f"<< /Length {len(c)} >>\nstream\n".encode() + c + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offs = []
    for k, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{k} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for o in offs:
        out += f"{o:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def to_rgb_jpeg(b, scale=1.0, q=None):
    im = Image.open(io.BytesIO(b))
    if im.format == "JPEG" and im.mode == "RGB" and scale == 1.0 and q is None:
        return b
    im = im.convert("RGB")
    if scale < 1:
        im = im.resize((int(im.width * scale), int(im.height * scale)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=q or 90, optimize=True)
    return buf.getvalue()


def build_pdf(images):
    if Image:
        images = [to_rgb_jpeg(b) for b in images]
    pdf = jpegs_to_pdf(images)
    if len(pdf) <= TG_LIMIT or not Image:
        return pdf
    steps = [(1.0, 80), (1.0, 70), (0.85, 70), (0.75, 65), (0.65, 60), (0.55, 55)]
    scale = 0.55
    while True:
        for sc, q in steps:
            log(f"      {len(pdf) / 2**20:.1f} MB > 50MB, compressing (scale {sc}, q {q})")
            pdf = jpegs_to_pdf([to_rgb_jpeg(b, sc, q) for b in images])
            if len(pdf) <= TG_LIMIT:
                return pdf
        scale = round(scale * 0.85, 3)
        if scale < 0.15:
            raise RuntimeError("could not compress PDF under 50 MB")
        steps = [(scale, 50)]


# ---------------------------------------------------------------- telegram
class Telegram:
    def __init__(self, token, chat):
        self.url, self.chat = f"https://api.telegram.org/bot{token}/", chat

    def _post(self, method, data, files=None):
        for i in range(4):
            try:
                r = requests.post(self.url + method, data=data, files=files, timeout=300)
                if r.ok:
                    time.sleep(1.2)
                    return True
                log(f"  Telegram {method} HTTP {r.status_code}: {r.text[:200]}")
                if r.status_code == 429:
                    time.sleep(int(r.json().get("parameters", {}).get("retry_after", 10)) + 1)
                    continue
                return False
            except requests.RequestException as e:
                log(f"  Telegram error: {e}")
                time.sleep(5 * (i + 1))
        return False

    def message(self, t):
        return self._post("sendMessage", {"chat_id": self.chat, "text": t[:4000]})

    def document(self, fn, blob):
        return self._post("sendDocument", {"chat_id": self.chat},
                          {"document": (fn, blob, "application/pdf")})

    def photo(self, blob, cap):
        return self._post("sendPhoto", {"chat_id": self.chat, "caption": cap[:1000]},
                          {"photo": ("banner.jpg", blob, "image/jpeg")})


def banner():
    if not Image:
        return None
    for u in (LOGO, BASE + "//img/logo/logo.png"):
        try:
            logo = Image.open(io.BytesIO(get(u, tries=2).content)).convert("RGBA")
        except Exception as e:  # noqa: BLE001
            log(f"  logo failed: {e}")
            continue
        W, H = 1280, 400
        s = min(W * 0.8 / logo.width, H * 0.7 / logo.height)
        logo = logo.resize((max(1, int(logo.width * s)), max(1, int(logo.height * s))), Image.LANCZOS)
        c = Image.new("RGB", (W, H), "white")
        c.paste(logo, ((W - logo.width) // 2, (H - logo.height) // 2), logo)
        b = io.BytesIO()
        c.save(b, "JPEG", quality=90)
        return b.getvalue()
    return None


# ---------------------------------------------------------------- main
def pages_of(eid, date):
    r = get(f"{BASE}/Home/GetAllpages?editionid={eid}&editiondate={date}", tries=2)
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError("page list is not JSON")
    if not isinstance(data, list):
        raise RuntimeError(f"unexpected page list: {str(data)[:150]}")
    data.sort(key=lambda p: int(re.sub(r"\D", "", str(p.get("PageNo") or 0)) or 0))
    return data


def images_of(pages):
    order_q = [QUALITY] + [q for q in ("xhigh", "high", "low") if q != QUALITY]
    out = []
    for p in pages:
        for q in order_q:
            u = p.get(FIELDS[q])
            if not u:
                continue
            try:
                out.append(get(u, tries=2).content)
                break
            except Exception as e:  # noqa: BLE001
                log(f"      {q} failed page {p.get('PageNo')}: {e}")
        else:
            log(f"      page {p.get('PageNo')} SKIPPED")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--only", help="e.g. Guntur,Krishna")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--scan", nargs="?", const="1-800", help="one-time edition id scan, e.g. 1-800")
    a = ap.parse_args()
    load_env()
    date = a.date or datetime.datetime.utcnow().__add__(
        datetime.timedelta(hours=5, minutes=30)).strftime("%d/%m/%Y")
    if not re.fullmatch(r"\d{2}/\d{2}/\d{4}", date):
        sys.exit("date must be DD/MM/YYYY")
    if a.scan:
        scan(date, a.scan)
        return
    only = [o.strip().lower() for o in (a.only or "").split(",") if o.strip()]
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    tg = Telegram(token, chat) if token and chat and not a.list else None
    if not tg and not a.list:
        log("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing in ~/.epaper.env: PDFs only saved in out/")

    log(f"===== {PAPER} {date}")
    all_eds = editions()
    eds = order([e for e in all_eds if not re.search(EXCLUDE, f"{e['group']} {e['name']}", re.I)
                 and (not only or any(o in e["name"].lower() for o in only))])
    log(f"  {len(all_eds)} editions, {len(eds)} selected")
    if a.list:
        for e in order(all_eds):
            log(f"   {'*' if e in eds else ' '} {classify(e)[0]:<5} {e['eid']:>5}  {e['group']:<22} {e['name']}")
        return

    got, failed, pending = {}, [], list(eds)
    for attempt in range(WAIT_RETRIES + 1):
        still = []
        for e in pending:
            try:
                pg = pages_of(e["eid"], date)
                (got.__setitem__(e["eid"], pg) if pg else still.append(e))
            except Exception as ex:  # noqa: BLE001
                log(f"  [{e['eid']}] {e['name']}: {ex}")
                failed.append((e, str(ex)))
        pending = still
        if not pending or attempt == WAIT_RETRIES or (not got and attempt > 0):
            break
        log(f"  {len(pending)} not published yet; waiting {WAIT_MIN} min")
        time.sleep(WAIT_MIN * 60)

    ready = [e for e in eds if e["eid"] in got]
    if tg and ready:
        head = f"━━━━━━━━━━━━━━\n📰 {PAPER_TE} — {date}\n━━━━━━━━━━━━━━"
        b = banner()
        if not (b and tg.photo(b, head)):
            tg.message(head)
    titles, current, done = dict(SECTIONS), None, []
    os.makedirs(OUT, exist_ok=True)
    for e in ready:
        sec = classify(e)[0]
        if sec != current:
            current = sec
            if tg:
                tg.message(f"{titles[sec]} — {PAPER_TE}")
        log(f"  [{e['eid']}] {e['name']}")
        try:
            imgs = images_of(got[e["eid"]])
            if not imgs:
                raise RuntimeError("no page image downloaded")
            pdf = build_pdf(imgs)
            fn = f"{display_name(e)} | {PAPER} | {date.replace('/', chr(0x2215))} | {len(imgs)} pages.pdf"
            safe = re.sub(r"[^A-Za-z0-9]+", "_", f"{display_name(e)}_{PAPER}_{date}") + ".pdf"
            with open(os.path.join(OUT, safe), "wb") as f:
                f.write(pdf)
            log(f"    -> {fn} ({len(pdf) // 1024} KB)")
            if tg and not tg.document(fn, pdf):
                raise RuntimeError("Telegram upload failed")
            done.append(e)
        except Exception as ex:  # noqa: BLE001
            log(f"    ERROR {ex}")
            failed.append((e, str(ex)))

    lines = [f"{'✅' if not failed and not pending else '⚠️'} {PAPER_TE}: {len(done)}/{len(eds)} ఎడిషన్లు పంపబడ్డాయి"]
    if pending:
        lines.append("  ఇంకా రాలేదు: " + ", ".join(e["name"] for e in pending))
    for e, err in failed:
        lines.append(f"  ❌ {e['name']}: {err[:150]}")
    text = "\n".join(lines)
    log(text)
    if tg:
        tg.message(text)


if __name__ == "__main__":
    main()
