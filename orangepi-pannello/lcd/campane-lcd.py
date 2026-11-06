#!/usr/bin/env python3
# Pannello campane sullo schermo LCD integrato (ILI9806G 480x800, usato in orizzontale 800x480)
# dell'Orange Pi 2G-IoT. Riproduce la schermata "Home" del pannello web (panel/index.html).
# Disegna nel framebuffer /dev/fb0 e forza l'invio al pannello (FBIOPAN_DISPLAY): il pannello
# MCU non si aggiorna da solo. Dati: API dell'ESP32 tramite il proxy nginx locale (127.0.0.1:8080).
# Uso di prova sul PC:  python campane-lcd.py --preview out.png
import json, math, os, sys, time, urllib.request
from datetime import datetime, timedelta
from PIL import Image, ImageDraw, ImageFont, ImageMath

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.environ.get("LCD_FONTS", os.path.join(HERE, "fonts"))
API = "http://127.0.0.1:8080"
ROTATE = int(os.environ.get("LCD_ROTATE", "90"))  # 90 o 270
W, H = 800, 480
SS = 2  # sovracampionamento per lo sfondo (bordi e icone lisci)

# colori del pannello web
BG, RAIL, CARD, CARD2 = "#12100E", "#1A1714", "#1C1916", "#262220"
LINE, LINE2, TEXT, MUTED = "#2E2923", "#3A342D", "#F2EBDD", "#B9B0A0"
BRASS, BRASSDK, GREEN, RED, WARN = "#D9A84E", "#1A1409", "#6FBF73", "#C8372D", "#E0A53A"
TABOFF, TABON = "#A89F8F", "#2E2616"

GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
MESI = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio",
        "agosto", "settembre", "ottobre", "novembre", "dicembre"]

_fc = {}


def F(name, size):
    k = (name, size)
    if k not in _fc:
        _fc[k] = ImageFont.truetype(os.path.join(FONTS, name + ".ttf"), size)
    return _fc[k]


def tsize(d, s, f):
    if hasattr(d, "textbbox"):
        b = d.textbbox((0, 0), s, font=f)
        return b[2] - b[0], b[3] - b[1]
    return d.textsize(s, font=f)


# ---------- primitive (funzionano anche con Pillow 3.1 dell'Orange Pi) ----------
def rrect(d, box, r, fill, outline=None, width=1):
    x0, y0, x1, y1 = box
    if outline:
        _rr(d, (x0, y0, x1, y1), r, outline)
        x0 += width; y0 += width; x1 -= width; y1 -= width; r = max(0, r - width)
    _rr(d, (x0, y0, x1, y1), r, fill)


def _rr(d, box, r, fill):
    x0, y0, x1, y1 = box
    r = min(r, (x1 - x0) // 2, (y1 - y0) // 2)
    d.rectangle((x0 + r, y0, x1 - r, y1), fill=fill)
    d.rectangle((x0, y0 + r, x1, y1 - r), fill=fill)
    for cx, cy in ((x0, y0), (x1 - 2 * r, y0), (x0, y1 - 2 * r), (x1 - 2 * r, y1 - 2 * r)):
        d.ellipse((cx, cy, cx + 2 * r, cy + 2 * r), fill=fill)


def bez(p0, p1, p2, p3, n=14):
    pts = []
    for i in range(n + 1):
        t = i / float(n)
        a, b, c, e = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t ** 3
        pts.append((a * p0[0] + b * p1[0] + c * p2[0] + e * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + e * p3[1]))
    return pts


def arcpts(cx, cy, r, a0, a1, n=16):
    return [(cx + r * math.cos(math.radians(a0 + (a1 - a0) * i / float(n))),
             cy + r * math.sin(math.radians(a0 + (a1 - a0) * i / float(n)))) for i in range(n + 1)]


BELL = bez((7, 19), (7, 17), (8, 16), (8, 13)) + arcpts(12, 13, 4, 180, 360)[1:] + bez((16, 13), (16, 16), (17, 17), (17, 19))[1:]
ICONS = {
    "logo": [[(12, 3), (12, 5)], [(6, 19), (18, 19)], BELL, arcpts(12, 19.5, 1.5, 0, 180)],
    "home": [[(4, 11), (12, 4), (20, 11)], [(6, 10), (6, 19), (18, 19), (18, 10)]],
    "music": [[(9, 18), (9, 6), (19, 4), (19, 16)], arcpts(6.5, 18, 2.5, 0, 360), arcpts(16.5, 16, 2.5, 0, 360)],
    "cal": [[(6, 5), (18, 5)] + arcpts(18, 7, 2, -90, 0)[1:] + [(20, 18)] + arcpts(18, 18, 2, 0, 90)[1:] + [(6, 20)]
            + arcpts(6, 18, 2, 90, 180)[1:] + [(4, 7)] + arcpts(6, 7, 2, 180, 270)[1:],
            [(4, 10), (20, 10)], [(9, 3), (9, 7)], [(15, 3), (15, 7)]],
    "sys": [arcpts(12, 12, 3, 0, 360), [(12, 3), (12, 6)], [(12, 18), (12, 21)], [(3, 12), (6, 12)], [(18, 12), (21, 12)],
            [(5.6, 5.6), (7.7, 7.7)], [(16.3, 16.3), (18.4, 18.4)], [(18.4, 5.6), (16.3, 7.7)], [(7.7, 16.3), (5.6, 18.4)]],
    "cross": [[(12, 3), (12, 21)], [(7, 8), (17, 8)]],
    "bellw": [BELL + [(7, 19)], [(12, 3), (12, 5)], bez((4, 9), (4.5, 7.5), (5.2, 6.5), (6, 6)), bez((20, 9), (19.5, 7.5), (18.8, 6.5), (18, 6))],
    "bell": [BELL + [(7, 19)], [(12, 3), (12, 5)]],
}


def icon(d, name, x, y, size, color, stroke=1.7):
    """Disegna un'icona (viewBox 24x24) con l'angolo in alto a sinistra in x,y."""
    k = size / 24.0
    w = max(1, int(round(stroke * k)))
    for poly in ICONS[name]:
        pts = [(x + px * k, y + py * k) for px, py in poly]
        d.line(pts, fill=color, width=w)
        for px, py in pts:
            d.ellipse((px - w / 2.0, py - w / 2.0, px + w / 2.0, py + w / 2.0), fill=color)


def spaced(d, x, y, text, f, fill, spacing):
    for ch in text:
        d.text((x, y), ch, font=f, fill=fill)
        x += (f.getsize(ch)[0] if hasattr(f, "getsize") else int(f.getlength(ch))) + spacing


TABS = [("home", "Home", 60), ("melodie", "Melodie", 130), ("orari", "Orari", 200), ("sistema", "Sistema", 270)]
TAB_ICON = {"home": "home", "melodie": "music", "orari": "cal", "sistema": "sys"}


def build_background(tab="home"):
    """Parti fisse, disegnate a risoluzione doppia e poi ridotte."""
    s = SS
    img = Image.new("RGB", (W * s, H * s), BG)
    d = ImageDraw.Draw(img)
    # barra laterale
    d.rectangle((0, 0, 92 * s, H * s), fill=RAIL)
    d.rectangle((92 * s, 0, 92 * s + s - 1, H * s), fill=LINE)
    icon(d, "logo", 31 * s, 18 * s, 30 * s, BRASS, 1.6)
    for key, lab, y0 in TABS:
        col = BRASS if key == tab else TABOFF
        if key == tab:
            rrect(d, (8 * s, y0 * s, 84 * s, (y0 + 64) * s), 12 * s, TABON)
        icon(d, TAB_ICON[key], 33 * s, (y0 + 9) * s, 26 * s, col)
        f = F("Barlow-SemiBold", 13 * s)
        tw = tsize(d, lab, f)[0]
        d.text(((46 * s) - tw // 2, (y0 + 38) * s), lab, font=f, fill=col)
    # intestazione
    d.rectangle((93 * s, 52 * s, W * s, 52 * s + s - 1), fill=LINE)
    titles = {"home": "CONTROLLO CAMPANE", "melodie": "MELODIE", "orari": "ORARI", "sistema": "SISTEMA"}
    spaced(d, 110 * s, 13 * s, titles[tab], F("BarlowSemiCondensed-Bold", 22 * s), BRASS, int(0.07 * 22 * s))
    if tab != "home":
        return img.resize((W, H), Image.LANCZOS)
    # scheda orologio
    rrect(d, (110 * s, 66 * s, 400 * s, 388 * s), 14 * s, CARD, LINE, s)
    d.rectangle((128 * s, 288 * s, 382 * s, 288 * s + s - 1), fill=LINE)
    spaced(d, 128 * s, 301 * s, "PROSSIMO EVENTO", F("Barlow-Medium", 12 * s), TABOFF, int(0.1 * 12 * s))
    # FUNERALE
    rrect(d, (414 * s, 66 * s, 782 * s, 221 * s), 16 * s, CARD2, LINE2, s)
    d.ellipse((436 * s, 111 * s, 500 * s, 175 * s), fill=LINE2)
    d.ellipse((437 * s, 112 * s, 499 * s, 174 * s), fill=RAIL)
    icon(d, "cross", 452 * s, 127 * s, 32 * s, BRASS, 1.6)
    spaced(d, 520 * s, 108 * s, "FUNERALE", F("BarlowCondensed-Bold", 38 * s), TEXT, int(0.04 * 38 * s))
    # CHIAMATA MESSA
    rrect(d, (414 * s, 234 * s, 782 * s, 387 * s), 16 * s, BRASS)
    d.ellipse((436 * s, 279 * s, 500 * s, 343 * s), fill=BRASSDK)
    icon(d, "bellw", 452 * s, 295 * s, 32 * s, BRASS)
    fb = F("BarlowCondensed-Bold", 38 * s)
    spaced(d, 518 * s, 254 * s, "CHIAMATA", fb, BRASSDK, int(0.04 * 38 * s))
    spaced(d, 518 * s, 293 * s, "MESSA", fb, BRASSDK, int(0.04 * 38 * s))
    # STOP EMERGENZA
    rrect(d, (414 * s, 400 * s, 782 * s, 464 * s), 14 * s, RED)
    rrect(d, (490 * s, 426 * s, 502 * s, 438 * s), 2 * s, "#FFFFFF")
    spaced(d, 521 * s, 417 * s, "STOP EMERGENZA", F("BarlowSemiCondensed-Bold", 22 * s), "#FFFFFF", int(0.04 * 22 * s))
    return img.resize((W, H), Image.LANCZOS)


def build_switch(on):
    s = SS
    w, h = 290, 64
    img = Image.new("RGB", (w * s, h * s), BG)
    d = ImageDraw.Draw(img)
    rrect(d, (0, 0, w * s - 1, h * s - 1), 14 * s, "#16241A" if on else "#2A2112", "#2F5A31" if on else "#5A4A2C", s)
    icon(d, "bell", 18 * s, 21 * s, 22 * s, TEXT)
    d.text((50 * s, 20 * s), "Campane attive" if on else "Campane disattivate", font=F("Barlow-SemiBold", 18 * s), fill=TEXT)
    tx, ty = (w - 16 - 54) * s, 17 * s
    rrect(d, (tx, ty, tx + 54 * s, ty + 30 * s), 15 * s, GREEN if on else "#4A4238")
    kx = tx + (27 if on else 3) * s
    d.ellipse((kx, ty + 3 * s, kx + 24 * s, ty + 27 * s), fill="#10210F" if on else "#D8D0C0")
    return img.resize((w, h), Image.LANCZOS)


def dot(color):
    img = Image.new("RGB", (36, 36), BG)
    ImageDraw.Draw(img).ellipse((0, 0, 35, 35), fill=color)
    return img.resize((9, 9), Image.LANCZOS)


# ---------- dati ----------
def api(path, timeout=6):
    with urllib.request.urlopen(API + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


class Data:
    def __init__(self):
        self.status, self.weekly, self.events, self.melodies = None, [], [], []
        self.fail, self.t_status, self.t_sched = 0, 0, 0

    def refresh(self):
        now = time.time()
        if now - self.t_status > 15:
            self.t_status = now
            try:
                self.status = api("/api/status"); self.fail = 0
            except Exception:
                self.fail += 1
        if now - self.t_sched > 300 or ((not self.melodies or not self.weekly) and now - self.t_sched > 45):
            self.t_sched = now
            for path, attr, key in (("/api/melodies", "melodies", "melodies"),
                                    ("/api/weekly-schedules", "weekly", "schedules"),
                                    ("/api/special-events", "events", "events")):
                try:
                    d = api(path, timeout=10)
                    setattr(self, attr, d.get(key, []) if isinstance(d, dict) else d)
                except Exception:
                    pass

    @property
    def online(self):
        return self.status is not None and self.fail < 2


def mel(data, idx):
    for m in data.melodies or []:
        if isinstance(m, dict) and m.get("index") == idx:
            return m
    return None


def next_event(data, now):
    best = None
    base = now.replace(second=0, microsecond=0)
    for e in data.weekly or []:
        if not isinstance(e, dict) or not e.get("isActive"):
            continue
        for add in range(8):
            day = base + timedelta(days=add)
            if (day.weekday() + 1) % 7 != e.get("dayOfWeek"):  # ESP32: 0 = domenica
                continue
            t = day.replace(hour=e.get("hour", 0), minute=e.get("minute", 0))
            if t >= base:
                if not best or t < best[0]:
                    best = (t, e)
                break
    for e in data.events or []:
        if not isinstance(e, dict) or not e.get("isActive"):
            continue
        years = [now.year, now.year + 1] if e.get("isRecurring") else [e.get("year", now.year)]
        for y in years:
            try:
                t = datetime(y, e["month"], e["day"], e.get("hour", 0), e.get("minute", 0))
            except Exception:
                break
            if t >= base:
                if not best or t < best[0]:
                    best = (t, e)
                break
    return best


# ---------- schermata ----------
def api_post(path, body=None, timeout=8):
    data = json.dumps(body).encode() if body is not None else b""
    req = urllib.request.Request(API + path, data=data, method="POST",
                                 headers={"Content-Type": "application/json"} if body is not None else {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        t = r.read().decode("utf-8", "replace")
    try:
        return json.loads(t)
    except Exception:
        return None


def pad2(n):
    return "%02d" % n


GIORNI_ESP = ["Domenica", "Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato"]  # 0 = domenica


class State:
    def __init__(self):
        self.tab = "home"
        self.modal = None      # dict(title, text, yes, action)
        self.toast = None      # (testo, errore, scadenza)
        self.hits = []         # [(box, azione)] ricostruita a ogni disegno
        self.scroll = 0        # prima riga visibile nelle liste


class Painter:
    def __init__(self):
        self.bgs = dict((t[0], build_background(t[0])) for t in TABS)
        self.sw = {True: build_switch(True), False: build_switch(False)}
        self.dots = dict((c, dot(c)) for c in (GREEN, RED, WARN, "#6b6358"))

    # --- parti comuni ---
    def chips(self, img, d, data, local=True):
        st = data.status or {}
        ok = data.online
        fc = F("Barlow-Medium", 14)
        if ok:
            esp = (GREEN, "ESP32 online")
        elif data.fail >= 2:
            esp = (RED, "ESP32 offline")
        else:
            esp = ("#6b6358", "ESP32…")
        chips = [esp, (GREEN, "Locale" if local else "Remoto")]
        temp = ("%d °C" % round(st["esp32Temperature"])) if ok and st.get("esp32Temperature") else ""
        x = 782
        if temp:
            x -= tsize(d, temp, fc)[0]
            d.text((x, 17), temp, font=fc, fill=MUTED)
            x -= 14
        for col, txt in reversed(chips):
            x -= tsize(d, txt, fc)[0]
            d.text((x, 17), txt, font=fc, fill=MUTED)
            x -= 15
            img.paste(self.dots[col], (x, 22))
            x -= 14

    def button(self, d, box, label, fill=CARD2, fg=TEXT, outline=LINE2, size=17):
        rrect(d, box, 10, fill, outline, 1 if outline else 1)
        f = F("Barlow-SemiBold", size)
        tw, th = tsize(d, label, f)
        d.text(((box[0] + box[2] - tw) // 2, (box[1] + box[3] - th) // 2 - 3), label, font=f, fill=fg)

    # --- schede ---
    def home(self, img, d, data, now, st):
        s = data.status or {}
        ok = data.online
        d.text((125, 72), now.strftime("%H:%M"), font=F("BarlowCondensed-SemiBold", 88), fill=TEXT)
        d.text((129, 171), "%s %d %s" % (GIORNI[now.weekday()], now.day, MESI[now.month - 1]), font=F("Barlow-Medium", 17), fill=MUTED)
        nx = next_event(data, now)
        fb = F("BarlowSemiCondensed-Bold", 27)
        if nx:
            t, e = nx
            m = mel(data, e.get("melodyIndex"))
            name = (m.get("name") if m else None) or ("Melodia %s" % e.get("melodyIndex"))
            if name.isupper():
                name = name.capitalize()
            txt = "%s · %s" % (t.strftime("%H:%M"), name)
            while tsize(d, txt, fb)[0] > 254 and len(txt) > 8:
                txt = txt[:-2] + "…"
            d.text((128, 318), txt, font=fb, fill=TEXT)
            diff = int((t - now.replace(second=0, microsecond=0)).total_seconds() // 60)
            if diff <= 0:
                sub = "adesso"
            elif diff < 60:
                sub = "tra %d minut%s" % (diff, "o" if diff == 1 else "i")
            elif diff < 1440:
                sub = "tra %d h %d min" % (diff // 60, diff % 60)
            else:
                sub = "%s %d %s" % (GIORNI[t.weekday()], t.day, MESI[t.month - 1])
            d.text((128, 354), sub, font=F("Barlow-Medium", 14), fill=MUTED)
        else:
            d.text((128, 318), "Nessuno programmato" if (ok or data.weekly) else "—", font=fb, fill=TEXT)
        fs = F("Barlow-Medium", 15)
        for idx, x, y, col in ((0, 520, 158, MUTED), (1, 518, 345, "#3F300E")):
            m = mel(data, idx)
            sub = ("%d colpi · %d s" % (m.get("noteCount", 0), round(m.get("duration", 0) / 1000.0))) if m else ("melodia %d" % idx)
            d.text((x, y), sub, font=fs, fill=col)
        img.paste(self.sw[bool(s.get("bellsEnabled"))], (110, 400))
        st.hits += [((414, 66, 782, 221), ("play", 0, "FUNERALE")),
                    ((414, 234, 782, 387), ("play", 1, "CHIAMATA MESSA")),
                    ((110, 400, 400, 464), ("toggle",)),
                    ((414, 400, 782, 464), ("stop",))]

    def melodie(self, img, d, data, now, st):
        rows = [m for m in (data.melodies or []) if isinstance(m, dict)]
        self.list_rows(d, st, rows, lambda m: (m.get("name") or "Melodia %d" % m.get("index", 0),
                                               "%d · %d colpi · %d s" % (m.get("index", 0), m.get("noteCount", 0), round(m.get("duration", 0) / 1000.0))),
                       lambda m: ("Prova", ("play", m.get("index", 0), m.get("name") or "melodia")), "Nessuna melodia (ESP32 non raggiungibile?)")

    def orari(self, img, d, data, now, st):
        rows = sorted([e for e in (data.weekly or []) if isinstance(e, dict)],
                      key=lambda e: ((e.get("dayOfWeek", 0) + 6) % 7, e.get("hour", 0), e.get("minute", 0)))
        rows += [e for e in (data.events or []) if isinstance(e, dict)]

        def txt(e):
            m = mel(data, e.get("melodyIndex"))
            nm = (m.get("name") if m else None) or "Melodia %s" % e.get("melodyIndex")
            if "dayOfWeek" in e:
                quando = GIORNI_ESP[e.get("dayOfWeek", 0) % 7]
            else:
                quando = "%d/%d%s" % (e.get("day", 0), e.get("month", 0), "" if e.get("isRecurring") else "/%s" % e.get("year", ""))
            return ("%s:%s · %s" % (pad2(e.get("hour", 0)), pad2(e.get("minute", 0)), nm),
                    "%s · %s" % (quando, "attivo" if e.get("isActive") else "disattivato"))
        self.list_rows(d, st, rows, txt, None, "Nessun orario programmato")
        d.text((110, 452), "Per aggiungere o modificare gli orari usa il pannello da telefono o PC.", font=F("Barlow-Medium", 13), fill=MUTED)

    def sistema(self, img, d, data, now, st):
        s = data.status or {}
        si = lambda b: "sì" if b else "no"
        righe = [("ESP32", "online" if data.online else "non raggiungibile"),
                 ("Firmware", s.get("firmwareVersion", "—")),
                 ("Wi-Fi ESP32", si(s.get("wifiConnected"))),
                 ("Ora sincronizzata (NTP)", si(s.get("ntpSynced"))),
                 ("Orologio RTC", si(s.get("rtcConnected"))),
                 ("Temperatura ESP32", ("%d °C" % round(s["esp32Temperature"])) if s.get("esp32Temperature") else "—"),
                 ("Ora Orange Pi", now.strftime("%H:%M:%S")),
                 ("IP Orange Pi", self.ip())]
        rrect(d, (110, 66, 560, 464), 14, CARD, LINE, 1)
        y = 82
        for k, v in righe:
            d.text((128, y), k, font=F("Barlow-Medium", 17), fill=MUTED)
            fv = F("Barlow-SemiBold", 17)
            d.text((542 - tsize(d, v, fv)[0], y), v, font=fv, fill=TEXT)
            y += 47
            if y < 440:
                d.rectangle((128, y - 12, 542, y - 12), fill=LINE)
        self.button(d, (576, 66, 782, 160), "Sincronizza ora")
        self.button(d, (576, 176, 782, 270), "Aggiorna dati")
        st.hits += [((576, 66, 782, 160), ("ntp",)), ((576, 176, 782, 270), ("reload",))]

    _ip = (0, "")

    def ip(self):
        if time.time() - self._ip[0] > 60:
            try:
                import socket
                sk = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sk.connect(("192.168.0.1", 80)); v = sk.getsockname()[0]; sk.close()
            except Exception:
                v = "—"
            self._ip = (time.time(), v)
        return self._ip[1]

    def list_rows(self, d, st, rows, text_fn, btn_fn, empty):
        top, rh, per = 66, 62, 6
        if not rows:
            d.text((300, 230), empty, font=F("Barlow-Medium", 18), fill=MUTED)
            return
        st.scroll = max(0, min(st.scroll, max(0, len(rows) - per)))
        for i, r in enumerate(rows[st.scroll:st.scroll + per]):
            y = top + i * (rh + 8)
            rrect(d, (110, y, 700 if len(rows) > per else 782, y + rh), 12, CARD, LINE, 1)
            a, b = text_fn(r)
            d.text((128, y + 7), a, font=F("Barlow-SemiBold", 20), fill=TEXT)
            d.text((128, y + 34), b, font=F("Barlow-Medium", 14), fill=MUTED)
            if btn_fn:
                lab, act = btn_fn(r)
                bx = (690 if len(rows) > per else 772) - 96
                self.button(d, (bx - 10, y + 10, bx + 86, y + rh - 10), lab)
                st.hits.append(((bx - 30, y, bx + 96, y + rh), act))
        if len(rows) > per:  # frecce di scorrimento
            self.button(d, (712, 66, 782, 200), "▲", size=22)
            self.button(d, (712, 330, 782, 464), "▼", size=22)
            st.hits += [((706, 60, 790, 206), ("scroll", -per)), ((706, 324, 790, 470), ("scroll", per))]

    # --- sovrapposizioni ---
    def modal(self, img, d, st):
        m = st.modal
        dark = Image.new("RGB", (W, H), "#000000")
        img.paste(Image.blend(img, dark, 0.55), (0, 0))
        d = ImageDraw.Draw(img)
        box = (180, 110, 700, 370)
        rrect(d, box, 18, "#1E1B18", LINE2, 1)
        d.text((206, 136), m["title"], font=F("BarlowSemiCondensed-Bold", 28), fill=TEXT)
        d.text((206, 182), m["text"], font=F("Barlow-Medium", 18), fill=MUTED)
        no, yes = (206, 280, 430, 346), (450, 280, 674, 346)
        self.button(d, no, "Annulla", size=20)
        rrect(d, yes, 10, BRASS)
        f = F("Barlow-SemiBold", 20)
        tw = tsize(d, m["yes"], f)[0]
        d.text(((yes[0] + yes[2] - tw) // 2, 300), m["yes"], font=f, fill=BRASSDK)
        st.hits = [(no, ("modal", False)), (yes, ("modal", True))]

    def toast(self, img, d, st):
        msg, err, until = st.toast
        if time.time() > until:
            st.toast = None
            return
        f = F("Barlow-SemiBold", 18)
        tw = tsize(d, msg, f)[0]
        x0 = 92 + (W - 92 - tw) // 2 - 22
        rrect(d, (x0, 400, x0 + tw + 44, 452), 12, RED if err else "#2B3A2C", None)
        d.text((x0 + 22, 412), msg, font=f, fill="#FFFFFF")

    def render(self, data, now, st):
        img = self.bgs[st.tab].copy()
        d = ImageDraw.Draw(img)
        st.hits = [((0, 60 + i * 70, 92, 124 + i * 70), ("tab", t[0])) for i, t in enumerate(TABS)]
        self.chips(img, d, data)
        getattr(self, st.tab)(img, d, data, now, st)
        if data.fail >= 2:
            d.rectangle((93, 53, W, 88), fill="#3A1512")
            d.rectangle((93, 88, W, 88), fill="#7A2A22")
            d.text((111, 61), "ESP32 non raggiungibile: riprovo…", font=F("Barlow-Medium", 15), fill="#FFD9D5")
        if st.modal:
            self.modal(img, d, st)
        if st.toast:
            self.toast(img, ImageDraw.Draw(img), st)
        return img


# ---------- touch ----------
class Touch:
    """Legge il GSL168x e produce eventi ('tap', x, y) in coordinate orizzontali o ('key', n)."""

    def __init__(self, events):
        import threading
        self.events = events
        self.cal = self.load_cal()
        threading.Thread(target=self.run, daemon=True).start()

    @staticmethod
    def load_cal():
        p = os.path.join(HERE, "touch-calib.json")
        c = json.load(open(p))
        pts = [(t["raw"][0], t["raw"][1], t["screen"][0], t["screen"][1]) for t in c["targets"]]

        def fit(k):  # minimi quadrati: s = a*rx + b*ry + c
            A = [[0.0] * 3 for _ in range(3)]; B = [0.0] * 3
            for rx, ry, sx, sy in pts:
                v = (rx, ry, 1.0); tgt = sx if k == 0 else sy
                for i in range(3):
                    B[i] += v[i] * tgt
                    for j in range(3):
                        A[i][j] += v[i] * v[j]
            for i in range(3):  # Gauss
                piv = max(range(i, 3), key=lambda r: abs(A[r][i])); A[i], A[piv] = A[piv], A[i]; B[i], B[piv] = B[piv], B[i]
                for r in range(3):
                    if r != i:
                        f = A[r][i] / A[i][i]
                        A[r] = [A[r][j] - f * A[i][j] for j in range(3)]; B[r] -= f * B[i]
            return [B[i] / A[i][i] for i in range(3)]
        keys = sorted((k["raw"][1], n) for n, k in enumerate(c["keys"]))
        return {"x": fit(0), "y": fit(1), "keys": c["keys"], "key_rx": min(k["raw"][0] for k in c["keys"]) - 40}

    def map(self, rx, ry):
        a, b, c = self.cal["x"]; e, f, g = self.cal["y"]
        return a * rx + b * ry + c, e * rx + f * ry + g

    def run(self):
        spec = __import__("importlib.util").util.spec_from_file_location("gsl_touch", os.path.join(HERE, "gsl_touch.py"))
        gt = __import__("importlib.util").util.module_from_spec(spec); spec.loader.exec_module(gt)
        while True:
            try:
                g = gt.GSL()
                print("touch:", "ok" if g.init() else "verifica firmware fallita", flush=True)
                pts = []
                while True:
                    p = g.read()
                    if p:
                        pts.append((p[0][1], p[0][2] & 0x0fff))
                    elif pts:
                        rx, ry = pts[min(len(pts) - 1, 1)]
                        if rx >= self.cal["key_rx"]:
                            n = min(range(len(self.cal["keys"])), key=lambda i: abs(self.cal["keys"][i]["raw"][1] - ry))
                            self.events.put(("key", n))
                        else:
                            x, y = self.map(rx, ry)
                            self.events.put(("tap", x, y))
                        pts = []
                    time.sleep(0.03)
            except Exception as ex:
                print("touch errore:", ex, flush=True)
                time.sleep(3)


class Screen:
    FBIOGET_VSCREENINFO, FBIOPAN_DISPLAY = 0x4600, 0x4606

    def __init__(self, dev="/dev/fb0"):
        import fcntl, struct
        self.fcntl, self.struct = fcntl, struct
        self.fd = os.open(dev, os.O_RDWR)
        self.var = bytearray(fcntl.ioctl(self.fd, self.FBIOGET_VSCREENINFO, bytes(160)))

    def show(self, img):
        if ROTATE in (90, 270):
            img = img.transpose(Image.ROTATE_90 if ROTATE == 90 else Image.ROTATE_270)
        r, g, b = img.convert("RGB").split()
        px = ImageMath.eval("((r>>3)<<11) | ((g>>2)<<5) | (b>>3)", r=r, g=g, b=b)
        b32 = px.tobytes("raw", "I")  # 32 bit little-endian: i 2 byte bassi sono il pixel RGB565
        data = bytearray(len(b32) // 2)
        data[0::2] = b32[0::4]
        data[1::2] = b32[1::4]
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, data)
        self.struct.pack_into("I", self.var, 20, 0)
        self.fcntl.ioctl(self.fd, self.FBIOPAN_DISPLAY, bytes(self.var))


# ---------- azioni ----------
def do_action(act, st, data, run_bg):
    kind = act[0]
    if kind == "tab":
        st.tab, st.modal, st.scroll = act[1], None, 0
    elif kind == "scroll":
        st.scroll += act[1]
    elif kind == "modal":
        m, st.modal = st.modal, None
        if act[1] and m:
            run_bg(m["action"])
    elif kind == "play":
        if data.status and not data.status.get("bellsEnabled"):
            st.toast = ("Le campane sono disattivate. Attivale prima.", True, time.time() + 3.5)
            return
        idx, name = act[1], act[2]
        st.modal = {"title": "Avviare %s?" % name, "text": "Le campane suoneranno subito.", "yes": "Avvia",
                    "action": (lambda: api_post("/api/test-melody", {"melodyId": idx}), "%s avviata" % name)}
    elif kind == "toggle":
        if not data.status:
            return
        want = not data.status.get("bellsEnabled")

        def go():
            api_post("/api/toggle-bells", {"enabled": want})
            data.status["bellsEnabled"] = want
        run_bg((go, "Campane attivate" if want else "Campane disattivate"))
    elif kind == "stop":
        run_bg((lambda: api_post("/api/emergency-stop"), "STOP eseguito"))
    elif kind == "ntp":
        run_bg((lambda: api_post("/api/ntp-resync"), "Ora sincronizzata"))
    elif kind == "reload":
        data.t_status = data.t_sched = 0
        st.toast = ("Aggiornamento dati…", False, time.time() + 2)


def main():
    import queue, threading
    p = Painter()
    data = Data()
    st = State()
    if len(sys.argv) > 2 and sys.argv[1] == "--preview":
        data.status = {"bellsEnabled": True, "esp32Temperature": 42, "firmwareVersion": "v2.3.9", "wifiConnected": True}
        data.melodies = [{"index": 0, "name": "Funerale", "noteCount": 30, "duration": 90000},
                         {"index": 1, "name": "Chiamata messa", "noteCount": 88, "duration": 40000}]
        data.weekly = [{"isActive": True, "dayOfWeek": 4, "hour": 18, "minute": 0, "melodyIndex": 1}]
        st.tab = sys.argv[3] if len(sys.argv) > 3 else "home"
        if len(sys.argv) > 4:
            do_action(("play", 1, "CHIAMATA MESSA"), st, data, None)
        p.render(data, datetime(2026, 11, 5, 17, 42), st).save(sys.argv[2])
        return
    scr = Screen()
    events = queue.Queue()

    def run_bg(job):
        fn, ok_msg = job

        def w():
            try:
                fn(); st.toast = (ok_msg, False, time.time() + 3)
            except Exception as ex:
                st.toast = ("Errore: %s" % (getattr(ex, "reason", None) or ex), True, time.time() + 4)
            data.t_status = 0
            events.put(("redraw",))
        threading.Thread(target=w, daemon=True).start()

    try:
        Touch(events)
    except Exception as ex:
        print("touch non disponibile:", ex, flush=True)
    last_draw = 0
    while True:
        try:
            ev = events.get(timeout=max(0.2, 10 - (time.time() - last_draw)))
        except queue.Empty:
            ev = None
        try:
            if ev and ev[0] == "tap":
                x, y = ev[1], ev[2]
                for box, act in reversed(st.hits):
                    if box[0] - 6 <= x <= box[2] + 6 and box[1] - 6 <= y <= box[3] + 6:
                        do_action(act, st, data, run_bg)
                        break
            elif ev and ev[0] == "key":
                n = ev[1]
                if n == 1:            # centrale: Home
                    st.tab, st.modal, st.scroll = "home", None, 0
                elif n == 2:          # destro: Indietro
                    if st.modal:
                        st.modal = None
                    else:
                        st.tab, st.scroll = "home", 0
                else:                 # sinistro: scheda successiva
                    names = [t[0] for t in TABS]
                    st.tab, st.modal, st.scroll = names[(names.index(st.tab) + 1) % len(names)], None, 0
            if ev is None or time.time() - last_draw > 9:
                data.refresh()
            scr.show(p.render(data, datetime.now(), st))
            last_draw = time.time() if ev is None else last_draw
            if st.toast:  # fa sparire il messaggio a tempo
                threading.Timer(max(0.1, st.toast[2] - time.time()) + 0.1, lambda: events.put(("redraw",))).start()
        except Exception as ex:
            print("errore:", ex, flush=True)
            time.sleep(1)


if __name__ == "__main__":
    main()
