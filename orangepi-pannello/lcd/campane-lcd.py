#!/usr/bin/env python3
# Pannello campane sullo schermo LCD integrato (ILI9806G 480x800, usato in orizzontale 800x480)
# dell'Orange Pi 2G-IoT, con touch (vedi gsl_touch.py).
# Disegna nel framebuffer /dev/fb0 e forza l'invio al pannello (FBIOPAN_DISPLAY): il pannello
# MCU non si aggiorna da solo. Dati: API dell'ESP32 tramite il proxy nginx locale (127.0.0.1:8080).
#
# Lo schermo ha una retroilluminazione molto bassa: i temi usano contrasto forte, colori saturi
# e niente grigi tenui. Temi: "chiaro" (predefinito) e "contrasto" (nero/bianco).
#
# Prove sul PC:
#   python campane-lcd.py --gallery cartella      -> tutte le schermate, in entrambi i temi
import json, math, os, sys, time, urllib.request
from datetime import datetime, timedelta
from PIL import Image, ImageChops, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONTS = os.environ.get("LCD_FONTS", os.path.join(HERE, "fonts"))
API = "http://127.0.0.1:8080"
ROTATE = int(os.environ.get("LCD_ROTATE", "90"))  # 90 o 270
THEME_FILE = os.path.join(HERE, "lcd-theme.txt")
IDLE_STANDBY = 180   # secondi senza tocchi prima della schermata di riposo
W, H = 800, 480
SS = 2  # sovracampionamento per le parti fisse (bordi e icone lisci)

THEMES = {
    # Sfondo chiaro: sfrutta al massimo la poca luce dello schermo.
    "chiaro": dict(
        bg="#EFE7D8", rail="#2A2119", card="#FFFFFF", line="#B8A88C", text="#120D07", muted="#4A3F30",
        accent="#8F5200", tab_on_bg="#F4A900", tab_on_fg="#120D07", tab_off="#F1E6D2", logo="#F4B53A",
        fun_bg="#2A2119", fun_fg="#FFFFFF", fun_sub="#F1E6D2", fun_ic_bg="#120D07", fun_ic="#F4B53A",
        mes_bg="#F4A900", mes_fg="#120D07", mes_sub="#3A2600", mes_ic_bg="#120D07", mes_ic="#F4B53A",
        stop_bg="#D61F1F", stop_fg="#FFFFFF", ok="#0F8A3E", bad="#D61F1F", warn="#C77700",
        on_bg="#D7F2DF", on_line="#0F8A3E", on_track="#0F8A3E", on_knob="#FFFFFF",
        off_bg="#FBE0DD", off_line="#D61F1F", off_track="#8C7F6C", off_knob="#FFFFFF",
        btn_bg="#FFFFFF", btn_line="#6E604C", btn_fg="#120D07", pri_bg="#F4A900", pri_fg="#120D07",
        sheet="#FFFFFF", shade=0.45, seg_on="#2A2119", seg_on_fg="#FFFFFF",
        ban_bg="#D61F1F", ban_fg="#FFFFFF", toast_ok="#0F8A3E", toast_err="#D61F1F", dot_off="#8C7F6C"),
    # Nero puro e bianco puro, colori accesi: massimo contrasto.
    "contrasto": dict(
        bg="#000000", rail="#141414", card="#1A1A1A", line="#5A5A5A", text="#FFFFFF", muted="#DADADA",
        accent="#FFB627", tab_on_bg="#FFB627", tab_on_fg="#000000", tab_off="#E6E6E6", logo="#FFB627",
        fun_bg="#2B2B2B", fun_fg="#FFFFFF", fun_sub="#E6E6E6", fun_ic_bg="#000000", fun_ic="#FFB627",
        mes_bg="#FFB627", mes_fg="#000000", mes_sub="#2E1C00", mes_ic_bg="#000000", mes_ic="#FFB627",
        stop_bg="#FF2D20", stop_fg="#FFFFFF", ok="#2EE27A", bad="#FF4436", warn="#FFB627",
        on_bg="#0B2E17", on_line="#2EE27A", on_track="#2EE27A", on_knob="#000000",
        off_bg="#3A0E0A", off_line="#FF4436", off_track="#777777", off_knob="#FFFFFF",
        btn_bg="#2B2B2B", btn_line="#9A9A9A", btn_fg="#FFFFFF", pri_bg="#FFB627", pri_fg="#000000",
        sheet="#1C1C1C", shade=0.6, seg_on="#FFB627", seg_on_fg="#000000",
        ban_bg="#FF2D20", ban_fg="#FFFFFF", toast_ok="#0F8A3E", toast_err="#D61F1F", dot_off="#777777"),
}
T = dict(THEMES["chiaro"])

GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
GIORNI_ESP = ["Domenica", "Lunedì", "Martedì", "Mercoledì", "Giovedì", "Venerdì", "Sabato"]  # ESP32: 0 = domenica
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


def textw(f, s):
    return f.getsize(s)[0] if hasattr(f, "getsize") else int(f.getlength(s))


def fit(d, s, f, maxw):
    while textw(f, s) > maxw and len(s) > 4:
        s = s[:-2] + "…"
    return s


def mmss(sec):
    sec = int(round(sec))
    return "%d s" % sec if sec < 60 else "%d min %02d s" % (sec // 60, sec % 60)


def wrap(text, f, maxw):
    """Divide il testo in righe che stanno in maxw pixel."""
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if textw(f, t) <= maxw or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines


_versetti = None


def versetti():
    global _versetti
    if _versetti is None:
        try:
            _versetti = json.load(open(os.path.join(HERE, "versetti.json"), encoding="utf-8"))["verses"]
        except Exception:
            _versetti = [{"text": "Questo è il giorno che l’Eterno ha fatto; festeggiamo e rallegriamoci in esso.", "ref": "Salmo 118:24"}]
    return _versetti


def pad2(n):
    return "%02d" % n


# ---------- primitive (funzionano anche con Pillow 3.1 dell'Orange Pi) ----------
def rrect(d, box, r, fill, outline=None, width=1):
    x0, y0, x1, y1 = [int(v) for v in box]
    if outline:
        _rr(d, (x0, y0, x1, y1), r, outline)
        x0 += width; y0 += width; x1 -= width; y1 -= width; r = max(0, r - width)
    _rr(d, (x0, y0, x1, y1), r, fill)


def _rr(d, box, r, fill):
    x0, y0, x1, y1 = box
    r = int(min(r, (x1 - x0) // 2, (y1 - y0) // 2))
    if r <= 0:
        d.rectangle(box, fill=fill); return
    d.rectangle((x0 + r, y0, x1 - r, y1), fill=fill)
    d.rectangle((x0, y0 + r, x1, y1 - r), fill=fill)
    for cx, cy in ((x0, y0), (x1 - 2 * r, y0), (x0, y1 - 2 * r), (x1 - 2 * r, y1 - 2 * r)):
        d.ellipse((cx, cy, cx + 2 * r, cy + 2 * r), fill=fill)


def ctext(d, box, s, f, fill, dy=0):
    tw, th = tsize(d, s, f)
    d.text(((box[0] + box[2] - tw) // 2, (box[1] + box[3] - th) // 2 - 4 + dy), s, font=f, fill=fill)


def spaced(d, x, y, text, f, fill, spacing):
    for ch in text:
        d.text((x, y), ch, font=f, fill=fill)
        x += textw(f, ch) + spacing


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
    "wifi": [arcpts(12, 18, 12, 225, 315), arcpts(12, 18, 8, 225, 315), arcpts(12, 18, 4, 225, 315), arcpts(12, 18, 0.6, 0, 360)],
    "play": [[(8, 5), (8, 19), (19, 12), (8, 5)]],
    "warn": [[(12, 3), (22, 20), (2, 20), (12, 3)], [(12, 9), (12, 14)], arcpts(12, 17, 0.5, 0, 360)],
}


def icon(d, name, x, y, size, color, stroke=1.8):
    """Disegna un'icona (viewBox 24x24) con l'angolo in alto a sinistra in x,y."""
    k = size / 24.0
    w = max(1, int(round(stroke * k)))
    for poly in ICONS[name]:
        pts = [(x + px * k, y + py * k) for px, py in poly]
        d.line(pts, fill=color, width=w)
        for px, py in pts:
            d.ellipse((px - w / 2.0, py - w / 2.0, px + w / 2.0, py + w / 2.0), fill=color)


def hires(w, h, draw_fn, bg=None):
    """Disegna a risoluzione doppia e riduce: bordi e icone lisci anche su Pillow vecchio."""
    img = Image.new("RGB", (w * SS, h * SS), bg or T["bg"])
    draw_fn(ImageDraw.Draw(img), SS)
    return img.resize((w, h), Image.LANCZOS)


# ---------- parti fisse ----------
TABS = [("home", "Home", 60), ("melodie", "Melodie", 132), ("orari", "Orari", 204), ("sistema", "Sistema", 276)]
TAB_ICON = {"home": "home", "melodie": "music", "orari": "cal", "sistema": "sys"}
TITLES = {"home": "CONTROLLO CAMPANE", "melodie": "MELODIE", "orari": "ORARI", "sistema": "SISTEMA",
          "playing": "STA SUONANDO", "offline": "ATTENZIONE", "standby": ""}


def build_frame(tab):
    def draw(d, s):
        d.rectangle((0, 0, 92 * s, H * s), fill=T["rail"])
        icon(d, "logo", 31 * s, 16 * s, 30 * s, T["logo"], 1.8)
        for key, lab, y0 in TABS:
            on = key == tab
            if on:
                rrect(d, (8 * s, y0 * s, 84 * s, (y0 + 66) * s), 12 * s, T["tab_on_bg"])
            col = T["tab_on_fg"] if on else T["tab_off"]
            icon(d, TAB_ICON[key], 33 * s, (y0 + 9) * s, 26 * s, col, 2.0)
            f = F("Barlow-Bold" if on else "Barlow-SemiBold", 14 * s)
            d.text(((46 * s) - textw(f, lab) // 2, (y0 + 39) * s), lab, font=f, fill=col)
        d.rectangle((93 * s, 52 * s, W * s, 52 * s + s), fill=T["line"])
        if TITLES.get(tab):
            spaced(d, 110 * s, 12 * s, TITLES[tab], F("BarlowSemiCondensed-Bold", 23 * s), T["accent"], int(0.06 * 23 * s))
        if tab == "home":
            # orologio
            rrect(d, (110 * s, 66 * s, 400 * s, 388 * s), 16 * s, T["card"], T["line"], s)
            d.rectangle((128 * s, 286 * s, 382 * s, 286 * s + s), fill=T["line"])
            spaced(d, 128 * s, 298 * s, "PROSSIMO EVENTO", F("Barlow-Bold", 13 * s), T["muted"], int(0.1 * 13 * s))
            # FUNERALE
            rrect(d, (414 * s, 66 * s, 782 * s, 221 * s), 16 * s, T["fun_bg"])
            d.ellipse((434 * s, 109 * s, 502 * s, 177 * s), fill=T["fun_ic_bg"])
            icon(d, "cross", 451 * s, 126 * s, 34 * s, T["fun_ic"], 2.0)
            spaced(d, 522 * s, 104 * s, "FUNERALE", F("BarlowCondensed-Bold", 42 * s), T["fun_fg"], int(0.04 * 42 * s))
            # CHIAMATA MESSA
            rrect(d, (414 * s, 234 * s, 782 * s, 387 * s), 16 * s, T["mes_bg"])
            d.ellipse((434 * s, 277 * s, 502 * s, 345 * s), fill=T["mes_ic_bg"])
            icon(d, "bellw", 451 * s, 294 * s, 34 * s, T["mes_ic"], 2.0)
            fb = F("BarlowCondensed-Bold", 40 * s)
            spaced(d, 520 * s, 250 * s, "CHIAMATA", fb, T["mes_fg"], int(0.04 * 40 * s))
            spaced(d, 520 * s, 290 * s, "MESSA", fb, T["mes_fg"], int(0.04 * 40 * s))
            # STOP
            rrect(d, (414 * s, 400 * s, 782 * s, 464 * s), 14 * s, T["stop_bg"])
            rrect(d, (486 * s, 422 * s, 504 * s, 440 * s), 3 * s, T["stop_fg"])
            spaced(d, 520 * s, 414 * s, "STOP EMERGENZA", F("BarlowSemiCondensed-Bold", 25 * s), T["stop_fg"], int(0.04 * 25 * s))
    return hires(W, H, draw)


def build_switch(on, w=290, h=64, label=True):
    def draw(d, s):
        rrect(d, (0, 0, w * s - 1, h * s - 1), 14 * s, T["on_bg" if on else "off_bg"], T["on_line" if on else "off_line"], 2 * s)
        if label:
            icon(d, "bell", 16 * s, 20 * s, 24 * s, T["text"], 2.0)
            d.text((50 * s, 17 * s), "Campane attive" if on else "Campane spente", font=F("Barlow-Bold", 20 * s), fill=T["text"])
        tw_, th_ = 58, 32
        tx, ty = (w - 14 - tw_) * s, ((h - th_) // 2) * s
        rrect(d, (tx, ty, tx + tw_ * s, ty + th_ * s), (th_ // 2) * s, T["on_track" if on else "off_track"])
        kx = tx + ((tw_ - th_ + 3) if on else 3) * s
        d.ellipse((kx, ty + 3 * s, kx + (th_ - 6) * s, ty + (th_ - 3) * s), fill=T["on_knob" if on else "off_knob"])
    return hires(w, h, draw)


def build_toggle(on):
    def draw(d, s):
        rrect(d, (0, 0, 58 * s, 32 * s), 16 * s, T["on_track" if on else "off_track"])
        kx = (29 if on else 3) * s
        d.ellipse((kx, 3 * s, kx + 26 * s, 29 * s), fill=T["on_knob" if on else "off_knob"])
    return hires(58, 32, draw, bg=T["card"])


def build_dot(color, bg=None):
    def draw(d, s):
        d.ellipse((0, 0, 12 * s - 1, 12 * s - 1), fill=color)
    return hires(12, 12, draw, bg=bg or T["bg"])


# ---------- dati ----------
def api(path, timeout=6):
    with urllib.request.urlopen(API + path, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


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


class Data:
    def __init__(self):
        self.status, self.weekly, self.events, self.melodies = None, [], [], []
        self.fail, self.t_status, self.t_sched, self.last_ok = 0, 0, 0, None
        self.play_started = None
        self.started_hint = None   # ora di avvio, se l'abbiamo avviata noi dal pannello
        self.real_cache = {}

    def refresh(self):
        now = time.time()
        playing = bool((self.status or {}).get("isPlaying"))
        if now - self.t_status > (2 if playing else 4):
            self.t_status = now
            try:
                self.status = api("/api/status"); self.fail = 0; self.last_ok = datetime.now()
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
        # durata reale: servono le note di ogni melodia (al massimo 2 richieste per giro)
        todo = [m for m in (self.melodies or []) if isinstance(m, dict) and "realMs" not in m]
        for m in todo[:2]:
            k = (m.get("index"), m.get("noteCount"), m.get("duration"))
            if k in self.real_cache:
                m["realMs"] = self.real_cache[k]; continue
            try:
                det = api("/api/melody?index=%d" % m.get("index", 0), timeout=10)
                self.real_cache[k] = m["realMs"] = real_ms(det.get("notes") or [])
            except Exception:
                break
        for m in self.melodies or []:
            k = (m.get("index"), m.get("noteCount"), m.get("duration"))
            if isinstance(m, dict) and "realMs" not in m and k in self.real_cache:
                m["realMs"] = self.real_cache[k]
        if self.playing and self.play_started is None:
            # visto adesso: e' partita in media mezzo intervallo di controllo fa
            self.play_started = self.started_hint or (time.time() - 1.0)
            self.started_hint = None
        elif not self.playing:
            self.play_started = None

    @property
    def online(self):
        return self.status is not None and self.fail < 2

    @property
    def playing(self):
        return self.online and bool(self.status.get("isPlaying"))


def real_ms(notes):
    """Durata reale come la esegue il firmware (BellController::update): ogni colpo parte
    'delay' ms dopo l'inizio del precedente, ma non prima che il precedente sia finito (+5 ms)."""
    t, prev = 0, None
    for n in notes:
        dl, du = int(n.get("delay", 0)), int(n.get("duration", 0))
        t += dl if prev is None else max(dl, prev + 5)
        prev = du
    return t + (prev or 0) + 5 if notes else 0


def dur_s(m):
    """Secondi reali della melodia (se noti), altrimenti la somma dei colpi data dalla centralina."""
    return (m.get("realMs") or m.get("duration", 0)) / 1000.0


def mel(data, idx):
    for m in data.melodies or []:
        if isinstance(m, dict) and m.get("index") == idx:
            return m
    return None


def mel_by_name(data, name):
    for m in data.melodies or []:
        if isinstance(m, dict) and (m.get("name") or "").lower() == (name or "").lower():
            return m
    return None


def nice(name):
    return name.capitalize() if name and name.isupper() else (name or "")


def next_event(data, now):
    best = None
    base = now.replace(second=0, microsecond=0)
    for e in data.weekly or []:
        if not isinstance(e, dict) or not e.get("isActive"):
            continue
        for add in range(8):
            day = base + timedelta(days=add)
            if (day.weekday() + 1) % 7 != e.get("dayOfWeek"):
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


def when_text(t, now):
    diff = int((t - now.replace(second=0, microsecond=0)).total_seconds() // 60)
    if diff <= 0:
        return "adesso"
    if diff < 60:
        return "tra %d minut%s" % (diff, "o" if diff == 1 else "i")
    if diff < 1440:
        return "tra %d h %d min" % (diff // 60, diff % 60)
    return "%s %d %s" % (GIORNI[t.weekday()], t.day, MESI[t.month - 1])


# ---------- schermate ----------
class State:
    def __init__(self):
        self.tab = "home"
        self.modal = None      # dict(title, text, yes, action)
        self.toast = None      # (testo, errore, scadenza)
        self.hits = []         # [(box, azione)] ricostruita a ogni disegno
        self.scroll = 0
        self.sched = "w"       # orari: "w" settimanali, "e" speciali
        self.last_touch = time.time()
        self.standby = False
        self.verse = None      # versetto mostrato nella schermata nascosta


class Painter:
    def __init__(self, theme="chiaro"):
        self.set_theme(theme)

    def set_theme(self, theme):
        self.theme = theme if theme in THEMES else "chiaro"
        T.clear(); T.update(THEMES[self.theme])
        self.frames = dict((t, build_frame(t)) for t in [x[0] for x in TABS] + ["playing", "offline"])
        self.sw = {True: build_switch(True), False: build_switch(False)}
        self.tog = {True: build_toggle(True), False: build_toggle(False)}
        self.dots = {}

    def dot(self, color, bg=None):
        k = (color, bg)
        if k not in self.dots:
            self.dots[k] = build_dot(color, bg)
        return self.dots[k]

    # --- parti comuni ---
    def chips(self, img, d, data):
        st = data.status or {}
        fc = F("Barlow-SemiBold", 16)
        if data.online:
            esp = (T["ok"], "Centralina collegata")
        elif data.fail >= 2:
            esp = (T["bad"], "Centralina scollegata")
        else:
            esp = (T["dot_off"], "Centralina…")
        temp = ("%d °C" % round(st["esp32Temperature"])) if data.online and st.get("esp32Temperature") else ""
        x = 782
        if temp:
            x -= textw(fc, temp)
            d.text((x, 15), temp, font=fc, fill=T["muted"])
            x -= 18
        x -= textw(fc, esp[1])
        d.text((x, 15), esp[1], font=fc, fill=T["text"])
        img.paste(self.dot(esp[0]), (x - 18, 21))
        # indirizzo dell'Orange Pi (per aprire il pannello dalla rete locale)
        ip = self.ip()
        if ip and ip != "—":
            x -= 18 + 22
            fi = F("Barlow-Bold", 16)
            x -= textw(fi, ip)
            d.text((x, 15), ip, font=fi, fill=T["accent"])
            x -= textw(fc, "IP ") + 2
            d.text((x, 15), "IP", font=fc, fill=T["muted"])

    def button(self, d, box, label, primary=False, size=19, danger=False):
        if danger:
            rrect(d, box, 12, T["stop_bg"])
            fg = T["stop_fg"]
        elif primary:
            rrect(d, box, 12, T["pri_bg"])
            fg = T["pri_fg"]
        else:
            rrect(d, box, 12, T["btn_bg"], T["btn_line"], 2)
            fg = T["btn_fg"]
        ctext(d, box, label, F("Barlow-Bold", size), fg)

    # --- Home ---
    def home(self, img, d, data, now, st):
        s = data.status or {}
        d.text((124, 70), now.strftime("%H:%M"), font=F("BarlowCondensed-Bold", 96), fill=T["text"])
        d.text((128, 180), "%s %d %s" % (GIORNI[now.weekday()], now.day, MESI[now.month - 1]), font=F("Barlow-SemiBold", 20), fill=T["muted"])
        nx = next_event(data, now)
        fb = F("BarlowSemiCondensed-Bold", 26)
        if nx:
            t, e = nx
            m = mel(data, e.get("melodyIndex"))
            name = nice((m.get("name") if m else None) or "Melodia %s" % e.get("melodyIndex"))
            d.text((128, 316), fit(d, "%s · %s" % (t.strftime("%H:%M"), name), fb, 256), font=fb, fill=T["text"])
            d.text((128, 353), when_text(t, now), font=F("Barlow-SemiBold", 17), fill=T["accent"])
        else:
            d.text((128, 316), "Nessuno" if (data.online or data.weekly) else "—", font=fb, fill=T["text"])
        fs = F("Barlow-SemiBold", 17)
        for idx, x, y, col in ((0, 522, 154, T["fun_sub"]), (1, 520, 342, T["mes_sub"])):
            m = mel(data, idx)
            sub = ("%d colpi · %s" % (m.get("noteCount", 0), mmss(dur_s(m)))) if m else "melodia %d" % idx
            d.text((x, y), sub, font=fs, fill=col)
        img.paste(self.sw[bool(s.get("bellsEnabled"))], (110, 400))
        st.hits += [((414, 66, 782, 221), ("play", 0, "FUNERALE")),
                    ((414, 234, 782, 387), ("play", 1, "CHIAMATA MESSA")),
                    ((110, 400, 400, 464), ("toggle",)),
                    ((414, 400, 782, 464), ("stop",))]

    # --- Sta suonando ---
    def playing(self, img, d, data, now, st):
        s = data.status or {}
        name = nice(s.get("playingName") or "Melodia")
        m = mel_by_name(data, s.get("playingName"))
        dur = dur_s(m) if m else 0
        el = time.time() - (data.play_started or time.time())
        rrect(d, (110, 66, 782, 300), 18, T["mes_bg"])
        d.ellipse((136, 96, 216, 176), fill=T["mes_ic_bg"])
        icon(d, "bellw", 156, 116, 40, T["mes_ic"], 2.0)
        spaced(d, 238, 92, "IN CORSO", F("Barlow-Bold", 17), T["mes_sub"], 2)
        d.text((236, 112), fit(d, name.upper(), F("BarlowCondensed-Bold", 58), 520), font=F("BarlowCondensed-Bold", 58), fill=T["mes_fg"])
        if m:
            d.text((238, 180), "%d colpi · durata %s" % (m.get("noteCount", 0), mmss(dur)), font=F("Barlow-SemiBold", 18), fill=T["mes_sub"])
        # avanzamento
        bx0, bx1, by = 136, 756, 236
        rrect(d, (bx0, by, bx1, by + 22), 11, T["mes_ic_bg"])
        if dur > 0:
            el = min(el, dur)   # non contare oltre la durata: la centralina sta chiudendo
        frac = min(1.0, el / dur) if dur > 0 else 0
        if frac > 0.02:
            rrect(d, (bx0 + 3, by + 3, bx0 + 3 + int((bx1 - bx0 - 6) * frac), by + 19), 8, T["mes_ic"])
        tt = "%d:%02d" % (int(el) // 60, int(el) % 60) + ((" / %d:%02d" % (int(dur) // 60, int(dur) % 60)) if dur else "")
        d.text((136, 264), tt, font=F("Barlow-Bold", 18), fill=T["mes_fg"])
        # grande STOP
        rrect(d, (110, 316, 782, 464), 18, T["stop_bg"])
        rrect(d, (300, 368, 344, 412), 6, T["stop_fg"])
        d.text((370, 352), "STOP", font=F("BarlowCondensed-Bold", 64), fill=T["stop_fg"])
        st.hits += [((110, 316, 782, 464), ("stop",))]

    # --- Melodie ---
    def melodie(self, img, d, data, now, st):
        rows = [m for m in (data.melodies or []) if isinstance(m, dict)]

        def row(dd, m, box):
            dd.text((box[0] + 20, box[1] + 9), fit(dd, nice(m.get("name") or "Melodia"), F("Barlow-Bold", 23), 440), font=F("Barlow-Bold", 23), fill=T["text"])
            dd.text((box[0] + 20, box[1] + 40), "n. %d · %d colpi · %s" % (m.get("index", 0), m.get("noteCount", 0), mmss(dur_s(m))), font=F("Barlow-SemiBold", 16), fill=T["muted"])
            b = (box[2] - 140, box[1] + 12, box[2] - 14, box[3] - 12)
            self.button(dd, b, "Prova", primary=True)
            st.hits.append(((b[0] - 20, box[1], box[2], box[3]), ("play", m.get("index", 0), nice(m.get("name") or "melodia"))))
        self.list_rows(d, st, rows, row, 70, "Nessuna melodia: centralina non raggiungibile?")

    # --- Orari ---
    def orari(self, img, d, data, now, st):
        segs = [("w", "Settimanali"), ("e", "Speciali")]
        for i, (k, lab) in enumerate(segs):
            box = (110 + i * 170, 64, 270 + i * 170, 106)
            if st.sched == k:
                rrect(d, box, 21, T["seg_on"])
                ctext(d, box, lab, F("Barlow-Bold", 18), T["seg_on_fg"])
            else:
                rrect(d, box, 21, T["btn_bg"], T["btn_line"], 2)
                ctext(d, box, lab, F("Barlow-Bold", 18), T["btn_fg"])
            st.hits.append((box, ("sched", k)))
        d.text((470, 74), "Nuovi orari: dal telefono o PC", font=F("Barlow-SemiBold", 15), fill=T["muted"])
        if st.sched == "w":
            rows = sorted([e for e in (data.weekly or []) if isinstance(e, dict)],
                          key=lambda e: ((e.get("dayOfWeek", 0) + 6) % 7, e.get("hour", 0), e.get("minute", 0)))
        else:
            rows = [e for e in (data.events or []) if isinstance(e, dict)]

        def row(dd, e, box):
            m = mel(data, e.get("melodyIndex"))
            nm = nice((m.get("name") if m else None) or "Melodia %s" % e.get("melodyIndex"))
            active = bool(e.get("isActive"))
            col = T["text"] if active else T["muted"]
            dd.text((box[0] + 20, box[1] + 6), "%s:%s" % (pad2(e.get("hour", 0)), pad2(e.get("minute", 0))), font=F("BarlowCondensed-Bold", 40), fill=col)
            if "dayOfWeek" in e:
                quando = GIORNI_ESP[e.get("dayOfWeek", 0) % 7]
            else:
                quando = "%d %s%s" % (e.get("day", 0), MESI[max(0, e.get("month", 1) - 1)], " · ogni anno" if e.get("isRecurring") else " %s" % e.get("year", ""))
            dd.text((box[0] + 130, box[1] + 9), fit(dd, nm, F("Barlow-Bold", 21), 360), font=F("Barlow-Bold", 21), fill=col)
            dd.text((box[0] + 130, box[1] + 38), quando + ("" if active else "  ·  disattivato"), font=F("Barlow-SemiBold", 16), fill=T["muted"])
            img.paste(self.tog[active], (box[2] - 78, box[1] + 18))
            st.hits.append(((box[2] - 110, box[1], box[2], box[3]), ("sched_toggle", st.sched, e)))
        self.list_rows(d, st, rows, row, 66, "Nessun orario settimanale." if st.sched == "w" else "Nessun evento speciale.", top=118, per=5)

    # --- Sistema ---
    def sistema(self, img, d, data, now, st):
        s = data.status or {}
        si = lambda b: "sì" if b else "no"
        righe = [("Centralina", "collegata" if data.online else "non raggiungibile", data.online),
                 ("Wi-Fi centralina", si(s.get("wifiConnected")), s.get("wifiConnected")),
                 ("Ora da internet (NTP)", si(s.get("ntpSynced")), s.get("ntpSynced")),
                 ("Orologio RTC", si(s.get("rtcConnected")), s.get("rtcConnected")),
                 ("Temperatura centralina", ("%d °C" % round(s["esp32Temperature"])) if s.get("esp32Temperature") else "—", not s.get("temperatureWarning")),
                 ("Firmware", s.get("firmwareVersion", "—"), None),
                 ("Indirizzo pannello", self.ip(), None)]
        rrect(d, (110, 66, 560, 464), 16, T["card"], T["line"], 2)
        y = 80
        for k, v, good in righe:
            d.text((128, y), k, font=F("Barlow-SemiBold", 18), fill=T["muted"])
            fv = F("Barlow-Bold", 19)
            col = T["text"] if good is None else (T["ok"] if good else T["bad"])
            d.text((542 - textw(fv, v), y), v, font=fv, fill=col)
            y += 55
            if y < 440:
                d.rectangle((128, y - 14, 542, y - 13), fill=T["line"])
        btns = [((576, 66, 782, 154), "Sincronizza ora", ("ntp",)),
                ((576, 168, 782, 256), "Aggiorna dati", ("reload",)),
                ((576, 270, 782, 358), "Tema: " + ("contrasto" if self.theme == "chiaro" else "chiaro"), ("theme",))]
        for box, lab, act in btns:
            self.button(d, box, lab, size=18)
            st.hits.append((box, act))
        d.text((580, 380), "Ultimo dato ricevuto:", font=F("Barlow-SemiBold", 15), fill=T["muted"])
        d.text((580, 402), data.last_ok.strftime("%H:%M:%S") if data.last_ok else "—", font=F("Barlow-Bold", 20), fill=T["text"])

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

    def list_rows(self, d, st, rows, row_fn, rh, empty, top=66, per=None):
        per = per or max(1, (464 - top + 8) // (rh + 8))
        if not rows:
            ctext(d, (92, top, W, 464), empty, F("Barlow-SemiBold", 20), T["muted"])
            return
        st.scroll = max(0, min(st.scroll, max(0, len(rows) - per)))
        right = 700 if len(rows) > per else 782
        for i, r in enumerate(rows[st.scroll:st.scroll + per]):
            y = top + i * (rh + 8)
            box = (110, y, right, y + rh)
            rrect(d, box, 14, T["card"], T["line"], 2)
            row_fn(d, r, box)
        if len(rows) > per:
            self.button(d, (712, top, 782, top + 150), "▲", size=26)
            self.button(d, (712, 464 - 150, 782, 464), "▼", size=26)
            st.hits += [((706, top - 6, 790, top + 156), ("scroll", -per)), ((706, 308, 790, 470), ("scroll", per))]

    # --- schermate a tutto schermo ---
    def offline(self, img, d, data, now, st):
        rrect(d, (110, 66, 782, 464), 18, T["ban_bg"])
        icon(d, "warn", 140, 92, 64, T["ban_fg"], 2.0)
        d.text((224, 92), "CENTRALINA NON RAGGIUNGIBILE", font=F("BarlowCondensed-Bold", 44), fill=T["ban_fg"])
        last = data.last_ok.strftime("%H:%M") if data.last_ok else "mai"
        lines = ["Ultimo contatto: %s" % last,
                 "Le campane continuano a suonare in orario:",
                 "gli orari sono salvati nella centralina.",
                 "Controlla corrente e Wi-Fi della centralina."]
        y = 172
        for i, l in enumerate(lines):
            d.text((144, y), l, font=F("Barlow-Bold" if i == 0 else "Barlow-SemiBold", 22), fill=T["ban_fg"])
            y += 38 if i == 0 else 32
        b = (144, 370, 440, 440)
        rrect(d, b, 14, T["ban_fg"])
        ctext(d, b, "Riprova adesso", F("Barlow-Bold", 22), T["ban_bg"])
        st.hits += [(b, ("reload",))]

    def standby(self, img, d, data, now, st):
        s = data.status or {}
        ctext(d, (0, 20, W, 210), now.strftime("%H:%M"), F("BarlowCondensed-Bold", 180), T["text"], dy=-10)
        ctext(d, (0, 248, W, 290), "%s %d %s" % (GIORNI[now.weekday()], now.day, MESI[now.month - 1]), F("Barlow-SemiBold", 28), T["muted"])
        nx = next_event(data, now)
        box = (150, 316, 650, 392)
        rrect(d, box, 18, T["card"], T["line"], 2)
        if nx:
            t, e = nx
            m = mel(data, e.get("melodyIndex"))
            name = nice((m.get("name") if m else None) or "Melodia")
            ctext(d, (box[0], box[1] + 2, box[2], box[1] + 46), fit(d, "Prossimo: %s · %s" % (t.strftime("%H:%M"), name), F("Barlow-Bold", 24), 460), F("Barlow-Bold", 24), T["text"])
            ctext(d, (box[0], box[1] + 40, box[2], box[3]), when_text(t, now), F("Barlow-SemiBold", 18), T["accent"])
        else:
            ctext(d, box, "Nessun evento programmato", F("Barlow-Bold", 24), T["text"])
        on = bool(s.get("bellsEnabled"))
        lab = ("Campane attive" if on else "Campane spente") if data.online else ("Centralina non raggiungibile" if data.fail >= 2 else "…")
        col = (T["ok"] if on else T["bad"]) if data.online else T["bad"]
        f = F("Barlow-Bold", 20)
        x = (W - textw(f, lab)) // 2
        img.paste(self.dot(col), (x - 22, 424))
        d.text((x, 414), lab, font=f, fill=col)
        ctext(d, (0, 448, W, 478), "tocca lo schermo", F("Barlow-SemiBold", 15), T["muted"])

    def versetto(self, img, d, data, now, st):
        v = st.verse or versetti()[0]
        icon(d, "cross", W // 2 - 20, 26, 40, T["accent"], 2.2)
        maxw = 660
        for size in (40, 36, 32, 29, 26):
            f = F("BarlowSemiCondensed-Bold", size)
            lines = wrap("«" + v["text"] + "»", f, maxw)
            lh = int(size * 1.28)
            if len(lines) * lh <= 270:
                break
        y = 92 + (290 - len(lines) * lh) // 2
        for ln in lines:  # stessa linea di base per ogni riga
            d.text(((W - textw(f, ln)) // 2, y), ln, font=f, fill=T["text"])
            y += lh
        fr = F("Barlow-Bold", 24)
        ctext(d, (0, 392, W, 428), v["ref"], fr, T["accent"])
        ctext(d, (0, 444, W, 474), "tocca per tornare  ·  tasto destro: un’altra frase", F("Barlow-SemiBold", 15), T["muted"])

    # --- sovrapposizioni ---
    def modal(self, img, st):
        m = st.modal
        img.paste(Image.blend(img, Image.new("RGB", (W, H), "#000000"), T["shade"]), (0, 0))
        d = ImageDraw.Draw(img)
        box = (170, 100, 710, 380)
        rrect(d, box, 20, T["sheet"], T["line"], 2)
        d.text((198, 126), m["title"], font=F("BarlowSemiCondensed-Bold", 32), fill=T["text"])
        d.text((198, 178), m["text"], font=F("Barlow-SemiBold", 21), fill=T["muted"])
        no, yes = (198, 284, 432, 356), (448, 284, 682, 356)
        self.button(d, no, "Annulla", size=22)
        self.button(d, yes, m["yes"], primary=not m.get("danger"), danger=m.get("danger"), size=22)
        st.hits = [(no, ("modal", False)), (yes, ("modal", True))]

    def toast(self, img, st):
        msg, err, until = st.toast
        if time.time() > until:
            st.toast = None
            return
        d = ImageDraw.Draw(img)
        f = F("Barlow-Bold", 20)
        tw = textw(f, msg)
        x0 = 92 + (W - 92 - tw) // 2 - 24
        rrect(d, (x0, 396, x0 + tw + 48, 452), 14, T["toast_err"] if err else T["toast_ok"])
        d.text((x0 + 24, 409), msg, font=f, fill="#FFFFFF")

    def screen_name(self, data, st):
        if data.playing:  # ha la precedenza su tutto, anche sul riposo: si vede la barra e lo STOP
            st.verse = None
            return "playing"
        if st.standby:
            return "standby"
        if st.verse:
            return "versetto"
        if data.fail >= 3 and not st.modal:
            return "offline"
        return st.tab

    def render(self, data, now, st):
        name = self.screen_name(data, st)
        if name in ("standby", "versetto"):
            img = Image.new("RGB", (W, H), T["bg"])
            d = ImageDraw.Draw(img)
            st.hits = [((0, 0, W, H), ("wake",))]
            getattr(self, name)(img, d, data, now, st)
            return img
        img = self.frames[name].copy()
        d = ImageDraw.Draw(img)
        st.hits = [((0, y0, 92, y0 + 66), ("tab", k)) for k, _, y0 in TABS]
        self.chips(img, d, data)
        getattr(self, name)(img, d, data, now, st)
        if data.fail >= 2 and name not in ("offline",):
            d.rectangle((93, 53, W, 90), fill=T["ban_bg"])
            d.text((112, 58), "Centralina non raggiungibile: riprovo…", font=F("Barlow-Bold", 19), fill=T["ban_fg"])
        if st.modal:
            self.modal(img, st)
        if st.toast:
            self.toast(img, st)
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
        c = json.load(open(os.path.join(HERE, "touch-calib.json")))
        pts = [(t["raw"][0], t["raw"][1], t["screen"][0], t["screen"][1]) for t in c["targets"]]

        def lsq(k):  # minimi quadrati: s = a*rx + b*ry + c
            A = [[0.0] * 3 for _ in range(3)]; B = [0.0] * 3
            for rx, ry, sx, sy in pts:
                v = (rx, ry, 1.0); tgt = sx if k == 0 else sy
                for i in range(3):
                    B[i] += v[i] * tgt
                    for j in range(3):
                        A[i][j] += v[i] * v[j]
            for i in range(3):
                piv = max(range(i, 3), key=lambda r: abs(A[r][i])); A[i], A[piv] = A[piv], A[i]; B[i], B[piv] = B[piv], B[i]
                for r in range(3):
                    if r != i:
                        f = A[r][i] / A[i][i]
                        A[r] = [A[r][j] - f * A[i][j] for j in range(3)]; B[r] -= f * B[i]
            return [B[i] / A[i][i] for i in range(3)]
        return {"x": lsq(0), "y": lsq(1), "keys": c["keys"], "key_rx": min(k["raw"][0] for k in c["keys"]) - 40}

    def map(self, rx, ry):
        a, b, c = self.cal["x"]; e, f, g = self.cal["y"]
        return a * rx + b * ry + c, e * rx + f * ry + g

    def run(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("gsl_touch", os.path.join(HERE, "gsl_touch.py"))
        gt = importlib.util.module_from_spec(spec); spec.loader.exec_module(gt)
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


# Conversione RGB888 -> RGB565 little-endian con tabelle (tutto in C dentro Pillow):
# byte alto = RRRRRGGG, byte basso = GGGBBBBB. Circa 10 volte piu' veloce di ImageMath.
_LUT = {
    "hi_r": [v & 0xF8 for v in range(256)], "hi_g": [v >> 5 for v in range(256)],
    "lo_g": [(v << 3) & 0xE0 for v in range(256)], "lo_b": [v >> 3 for v in range(256)],
}


def rgb565(img):
    r, g, b = img.convert("RGB").split()
    hi = ImageChops.add(r.point(_LUT["hi_r"]), g.point(_LUT["hi_g"]))
    lo = ImageChops.add(g.point(_LUT["lo_g"]), b.point(_LUT["lo_b"]))
    return Image.merge("LA", (lo, hi)).tobytes()  # per pixel: basso, alto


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
        os.lseek(self.fd, 0, os.SEEK_SET)
        os.write(self.fd, rgb565(img))
        self.struct.pack_into("I", self.var, 20, 0)
        self.fcntl.ioctl(self.fd, self.FBIOPAN_DISPLAY, bytes(self.var))


# ---------- azioni ----------
def do_action(act, st, data, run_bg, painter):
    kind = act[0]
    if kind == "wake":
        st.standby = False; st.verse = None; st.tab = "home"
    elif kind == "tab":
        st.tab, st.modal, st.scroll = act[1], None, 0
    elif kind == "scroll":
        st.scroll += act[1]
    elif kind == "sched":
        st.sched, st.scroll = act[1], 0
    elif kind == "modal":
        m, st.modal = st.modal, None
        if act[1] and m:
            run_bg(m["action"])
    elif kind == "play":
        if data.status and not data.status.get("bellsEnabled"):
            st.toast = ("Campane spente: attivale prima", True, time.time() + 3.5)
            return
        idx, name = act[1], act[2]
        st.modal = {"title": "Avviare %s?" % name, "text": "Le campane suoneranno subito.", "yes": "Avvia",
                    "action": (lambda: (api_post("/api/test-melody", {"melodyId": idx}), setattr(data, "started_hint", time.time())), "%s avviata" % name)}
    elif kind == "toggle":
        if not data.status:
            return
        want = not data.status.get("bellsEnabled")

        def go():
            api_post("/api/toggle-bells", {"enabled": want})
            data.status["bellsEnabled"] = want
        if want:
            run_bg((go, "Campane attivate"))
        else:
            st.modal = {"title": "Spegnere le campane?", "text": "Gli orari programmati non suoneranno.", "yes": "Spegni",
                        "danger": True, "action": (go, "Campane spente")}
    elif kind == "sched_toggle":
        mode, e = act[1], act[2]
        lst = list(data.weekly if mode == "w" else data.events)
        new = [dict(x, isActive=not x.get("isActive")) if x is e else x for x in lst]

        def go():
            if mode == "w":
                api_post("/api/weekly-schedules", {"schedules": new}); data.weekly = new
            else:
                api_post("/api/special-events", {"events": new}); data.events = new
        run_bg((go, "Orario %s" % ("attivato" if not e.get("isActive") else "disattivato")))
    elif kind == "stop":
        run_bg((lambda: api_post("/api/emergency-stop"), "STOP eseguito"))
    elif kind == "ntp":
        run_bg((lambda: api_post("/api/ntp-resync"), "Ora sincronizzata"))
    elif kind == "reload":
        data.t_status = data.t_sched = 0
        st.toast = ("Aggiorno i dati…", False, time.time() + 2)
    elif kind == "theme":
        painter.set_theme("contrasto" if painter.theme == "chiaro" else "chiaro")
        try:
            open(THEME_FILE, "w").write(painter.theme)
        except Exception:
            pass


def sample_data():
    data = Data()
    data.status = {"bellsEnabled": True, "esp32Temperature": 42, "firmwareVersion": "v2.3.9", "wifiConnected": True,
                   "ntpSynced": True, "rtcConnected": True}
    data.last_ok = datetime(2026, 11, 5, 17, 42, 5)
    data.melodies = [{"index": 0, "name": "FUNERALE", "noteCount": 30, "duration": 90000},
                     {"index": 1, "name": "CHIAMATA MESSA", "noteCount": 88, "duration": 18000, "realMs": 97000},
                     {"index": 2, "name": "Angelus", "noteCount": 33, "duration": 60000},
                     {"index": 3, "name": "Festa grande", "noteCount": 120, "duration": 75000}]
    data.weekly = [{"isActive": True, "dayOfWeek": 0, "hour": 10, "minute": 45, "melodyIndex": 1},
                   {"isActive": True, "dayOfWeek": 4, "hour": 18, "minute": 0, "melodyIndex": 1},
                   {"isActive": False, "dayOfWeek": 6, "hour": 17, "minute": 30, "melodyIndex": 1},
                   {"isActive": True, "dayOfWeek": 1, "hour": 12, "minute": 0, "melodyIndex": 2}]
    data.events = [{"isActive": True, "day": 24, "month": 12, "hour": 23, "minute": 30, "melodyIndex": 3, "isRecurring": True}]
    return data


def gallery(outdir):
    os.makedirs(outdir, exist_ok=True)
    now = datetime(2026, 11, 5, 17, 42)
    shots = []
    for theme in ("chiaro", "contrasto"):
        p = Painter(theme)
        for name in ("home", "conferma", "playing", "melodie", "orari", "sistema", "offline", "standby", "versetto"):
            data, st = sample_data(), State()
            if name == "conferma":
                do_action(("play", 1, "CHIAMATA MESSA"), st, data, None, p)
            elif name == "playing":
                data.status.update(isPlaying=True, playingName="CHIAMATA MESSA"); data.play_started = time.time() - 17
            elif name == "offline":
                data.fail = 3
            elif name == "standby":
                st.standby = True
            elif name == "versetto":
                st.verse = max(versetti(), key=lambda v: len(v["text"]))
            elif name != "home":
                st.tab = name
            img = p.render(data, now, st)
            fn = os.path.join(outdir, "%s-%s.png" % (theme, name))
            img.save(fn); shots.append(fn)
    return shots


def main():
    import queue, threading
    if len(sys.argv) > 2 and sys.argv[1] == "--gallery":
        for f in gallery(sys.argv[2]):
            print(f)
        return
    theme = "chiaro"
    try:
        theme = open(THEME_FILE).read().strip() or theme
    except Exception:
        pass
    theme = os.environ.get("LCD_THEME", theme)
    p = Painter(theme)
    data = Data()
    st = State()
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

    def poller():  # aggiorna i dati in sottofondo e chiede un ridisegno quando cambiano
        last = None
        while True:
            try:
                data.refresh()
                sig = (json.dumps(data.status, sort_keys=True), data.fail, len(data.weekly or []), len(data.events or []),
                       sum(1 for m in data.melodies or [] if "realMs" in m))
                if sig != last:
                    last = sig; events.put(("redraw",))
            except Exception as ex:
                print("dati errore:", ex, flush=True)
            time.sleep(0.5)
    threading.Thread(target=poller, daemon=True).start()
    try:
        Touch(events)
    except Exception as ex:
        print("touch non disponibile:", ex, flush=True)
    last_draw = 0
    while True:
        playing = data.playing
        try:
            ev = events.get(timeout=max(0.2, (1 if playing else 10) - (time.time() - last_draw)))
        except queue.Empty:
            ev = None
        try:
            if ev and ev[0] in ("tap", "key"):
                st.last_touch = time.time()
                if st.standby and not data.playing:  # il primo tocco sveglia soltanto
                    st.standby = False; st.tab = "home"; ev = ("redraw",)
            if ev and ev[0] == "tap":
                x, y = ev[1], ev[2]
                for box, act in reversed(st.hits):
                    if box[0] - 6 <= x <= box[2] + 6 and box[1] - 6 <= y <= box[3] + 6:
                        do_action(act, st, data, run_bg, p)
                        break
            elif ev and ev[0] == "key":
                n = ev[1]
                if n == 1:            # centrale: Home
                    st.tab, st.modal, st.scroll, st.verse = "home", None, 0, None
                elif n == 2:          # destro: Indietro; dalla Home apre un versetto (chicca nascosta)
                    if st.modal:
                        st.modal = None
                    elif st.verse or (st.tab == "home" and not data.playing):
                        import random
                        scelte = [v for v in versetti() if v is not st.verse] or versetti()
                        st.verse = random.choice(scelte)
                    else:
                        st.tab, st.scroll = "home", 0
                else:                 # sinistro: scheda successiva
                    st.verse = None
                    names = [t[0] for t in TABS]
                    st.tab, st.modal, st.scroll = names[(names.index(st.tab) + 1) % len(names)], None, 0
            if not st.standby and not st.modal and not data.playing and time.time() - st.last_touch > IDLE_STANDBY:
                st.standby = True
            scr.show(p.render(data, datetime.now(), st))
            if ev is None:
                last_draw = time.time()
            if st.toast:
                threading.Timer(max(0.1, st.toast[2] - time.time()) + 0.1, lambda: events.put(("redraw",))).start()
        except Exception as ex:
            print("errore:", ex, flush=True)
            time.sleep(1)


if __name__ == "__main__":
    main()
