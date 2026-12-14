#!/usr/bin/env python3
# Registro storico e sorveglianza della centralina campane.
#
# - Interroga la centralina ogni 10 s (tramite il ponte campane-seriale, che usa
#   il cavo e passa da solo al Wi-Fi) e scrive su SD gli EVENTI: melodie suonate,
#   pulsante STOP, riavvii, cadute del Wi-Fi, campane abilitate/disabilitate,
#   temperatura, centralina che non risponde.
# - Ogni 5 minuti salva una MISURA (temperatura, segnale Wi-Fi, collegamento).
# - Riceve dal ponte i COMANDI arrivati dal pannello/web (chi e cosa).
# - Se la centralina non risponde per qualche minuto avvisa su Telegram, e di
#   nuovo quando torna.
# - Espone su 127.0.0.1:8091 le API lette dalla pagina /registro/.
#
# Scrive poco (eventi rari + una misura ogni 5 min) per non consumare la SD.
# Compatibile con Python 3.5 (Ubuntu 16.04): niente f-string.
import json, os, sqlite3, sys, threading, time, urllib.parse, urllib.request
import http.client
import socketserver
from http.server import BaseHTTPRequestHandler, HTTPServer

DB_PATH = os.environ.get("CAMPANE_REGISTRO_DB", "/var/lib/campane/registro.db")
CONF = "/opt/campane-setup/campane.conf"
BRIDGE = ("127.0.0.1", 8090)
PORT = 8091

POLL_S = 10                 # lettura stato
SAMPLE_S = 300              # una misura ogni 5 minuti
ALERT_AFTER_S = 180         # avviso se la centralina non risponde da 3 minuti
CABLE_ALERT_AFTER_S = 1800  # avviso se il cavo resta staccato 30 minuti
KEEP_EVENTS_DAYS = 730
KEEP_SAMPLES_DAYS = 120
TEMP_WARN = 70.0


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- database
db_lock = threading.Lock()


def db_open():
    d = os.path.dirname(DB_PATH)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    c = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=10)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.executescript("""
        CREATE TABLE IF NOT EXISTS eventi(
            id INTEGER PRIMARY KEY, ts INTEGER NOT NULL,
            tipo TEXT NOT NULL, testo TEXT NOT NULL, origine TEXT DEFAULT '');
        CREATE INDEX IF NOT EXISTS eventi_ts ON eventi(ts);
        CREATE TABLE IF NOT EXISTS misure(
            ts INTEGER PRIMARY KEY, temp REAL, rssi INTEGER,
            via TEXT, ok INTEGER, uptime INTEGER);
        CREATE TABLE IF NOT EXISTS impostazioni(chiave TEXT PRIMARY KEY, valore TEXT);
    """)
    return c


db = None


def evento(tipo, testo, origine="", ts=None):
    ts = int(ts or time.time())
    with db_lock:
        db.execute("INSERT INTO eventi(ts,tipo,testo,origine) VALUES(?,?,?,?)", (ts, tipo, testo, origine))
        db.commit()
    log("[%s] %s %s" % (tipo, testo, ("(" + origine + ")") if origine else ""))


def misura(temp, rssi, via, ok, uptime):
    with db_lock:
        db.execute("INSERT OR REPLACE INTO misure(ts,temp,rssi,via,ok,uptime) VALUES(?,?,?,?,?,?)",
                   (int(time.time()), temp, rssi, via, 1 if ok else 0, uptime))
        db.commit()


def imp_get(k, default=None):
    with db_lock:
        r = db.execute("SELECT valore FROM impostazioni WHERE chiave=?", (k,)).fetchone()
    return r[0] if r else default


def imp_set(k, v):
    with db_lock:
        db.execute("INSERT OR REPLACE INTO impostazioni(chiave,valore) VALUES(?,?)", (k, v))
        db.commit()


def pulizia():
    now = int(time.time())
    with db_lock:
        db.execute("DELETE FROM eventi WHERE ts < ?", (now - KEEP_EVENTS_DAYS * 86400,))
        db.execute("DELETE FROM misure WHERE ts < ?", (now - KEEP_SAMPLES_DAYS * 86400,))
        db.commit()


# ---------------------------------------------------------------- configurazione / Telegram
def conf():
    out = {}
    try:
        for line in open(CONF):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"')
    except OSError:
        pass
    return out


def telegram(testo):
    """Manda il messaggio agli utenti autorizzati della centralina (stesso bot).
    Usa solo sendMessage: non disturba la centralina, che legge i comandi."""
    token = conf().get("TG_TOKEN", "")
    chats = [c for c in (imp_get("tg_chats", "") or "").split(",") if c.strip()]
    if not token or not chats:
        log("Telegram non configurato: avviso non inviato")
        return False
    ok = False
    for chat in chats:
        data = urllib.parse.urlencode({"chat_id": chat.strip(), "text": testo}).encode()
        for t in range(3):
            try:
                r = urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % token, data, timeout=20)
                r.read()
                ok = True
                break
            except Exception as ex:
                # mai stampare l'URL: contiene il token
                log("Telegram: invio fallito (%s), tentativo %d" % (type(ex).__name__, t + 1))
                time.sleep(5)
    return ok


def telegram_async(testo):
    threading.Thread(target=telegram, args=(testo,), daemon=True).start()


# ---------------------------------------------------------------- lettura centralina
def get(path, timeout=20):
    c = http.client.HTTPConnection(BRIDGE[0], BRIDGE[1], timeout=timeout)
    try:
        c.request("GET", path, headers={"Connection": "close", "X-Registro": "1"})
        r = c.getresponse()
        data = r.read()
        return r.status, (r.getheader("X-Via") or ""), data
    finally:
        c.close()


def aggiorna_chat():
    """Copia gli ID Telegram autorizzati, cosi' gli avvisi partono anche a centralina spenta."""
    try:
        code, _, data = get("/api/telegram/status")
        if code == 200:
            users = json.loads(data.decode("utf-8", "replace")).get("authorizedUsers") or []
            users = [str(u).strip() for u in users if str(u).strip()]
            if users:
                imp_set("tg_chats", ",".join(users))
    except Exception:
        pass


def durata(sec):
    sec = int(sec)
    if sec < 60:
        return "%d s" % sec
    if sec < 3600:
        return "%d min %02d s" % (sec // 60, sec % 60)
    return "%d h %02d min" % (sec // 3600, (sec % 3600) // 60)


class Sorvegliante:
    def __init__(self):
        self.prev = None            # ultimo stato letto
        self.ok_since = None
        self.down_since = None
        self.alerted_down = False
        self.cable_down_since = None
        self.alerted_cable = False
        self.play_start = None
        self.last_sample = 0
        self.last_via = ""
        self.last_chat_refresh = 0
        self.last_cleanup = 0

    def giro(self):
        now = time.time()
        try:
            code, via, data = get("/api/status")
            st = json.loads(data.decode("utf-8", "replace")) if code == 200 else None
        except Exception:
            st, via = None, ""
        if st is None:
            self.non_risponde(now)
        else:
            self.risponde(now, st, via)
        if now - self.last_sample >= SAMPLE_S:
            self.last_sample = now
            if st:
                misura(st.get("esp32Temperature"), st.get("rssi"), via, True, int(st.get("uptimeMs", 0) / 1000))
            else:
                misura(None, None, "", False, None)
        if now - self.last_chat_refresh >= 3600 and st:
            self.last_chat_refresh = now
            threading.Thread(target=aggiorna_chat, daemon=True).start()
        if now - self.last_cleanup >= 86400:
            self.last_cleanup = now
            pulizia()

    def non_risponde(self, now):
        if self.down_since is None:
            self.down_since = now
            if self.prev is not None:
                evento("errore", "La centralina non risponde")
        if not self.alerted_down and now - self.down_since >= ALERT_AFTER_S:
            self.alerted_down = True
            evento("avviso", "Avviso Telegram: centralina non raggiungibile da %s" % durata(now - self.down_since))
            telegram_async("⚠️ Campane: la centralina non risponde da %s.\n"
                           "Controlla alimentazione e collegamenti." % durata(now - self.down_since))

    def risponde(self, now, st, via):
        p = self.prev
        if self.down_since is not None:
            fermo = now - self.down_since
            if p is not None or self.alerted_down:
                evento("info", "La centralina risponde di nuovo (ferma per %s)" % durata(fermo))
            if self.alerted_down:
                telegram_async("✅ Campane: la centralina risponde di nuovo (ferma per %s)." % durata(fermo))
            self.down_since = None
            self.alerted_down = False

        # collegamento usato: cavo o Wi-Fi
        if via != self.last_via and via:
            if self.last_via:
                evento("rete", "Collegamento alla centralina: %s" % ("cavo seriale" if via == "cavo" else "Wi-Fi (cavo non risponde)"))
            self.last_via = via
        if via == "wifi":
            if self.cable_down_since is None:
                self.cable_down_since = now
            if not self.alerted_cable and now - self.cable_down_since >= CABLE_ALERT_AFTER_S:
                self.alerted_cable = True
                telegram_async("ℹ️ Campane: il cavo tra Orange Pi e centralina non risponde da %s. "
                               "Funziona tutto via Wi-Fi, ma conviene controllare i fili." % durata(now - self.cable_down_since))
        elif via == "cavo":
            self.cable_down_since = None
            self.alerted_cable = False

        if p is None:
            # primo stato dopo l'avvio del servizio
            evento("sistema", "Centralina raggiungibile (firmware %s, accesa da %s)" % (
                st.get("firmwareVersion", "?"), durata(st.get("uptimeMs", 0) / 1000)))
            if st.get("isPlaying"):
                self.play_start = now
        else:
            # riavvio della centralina: uptime tornato indietro
            up, up0 = st.get("uptimeMs", 0), p.get("uptimeMs", 0)
            if up + 5000 < up0:
                evento("riavvio", "La centralina si e' riavviata (era accesa da %s)" % durata(up0 / 1000))
            # melodie
            if st.get("isPlaying") and not p.get("isPlaying"):
                self.play_start = now
                evento("melodia", "Avviata: %s" % (st.get("playingName") or "melodia"))
            elif not st.get("isPlaying") and p.get("isPlaying"):
                durata_txt = (" dopo %s" % durata(now - self.play_start)) if self.play_start else ""
                nome = p.get("playingName") or "melodia"
                fermata = st.get("stopButtonPresses", 0) > p.get("stopButtonPresses", 0)
                evento("melodia", "%s: %s%s" % ("Fermata con il pulsante STOP" if fermata else "Terminata", nome, durata_txt))
                self.play_start = None
            # pulsante STOP premuto (anche a campane ferme)
            n, n0 = st.get("stopButtonPresses"), p.get("stopButtonPresses")
            if n is not None and n0 is not None and n > n0 and not (p.get("isPlaying") and not st.get("isPlaying")):
                evento("pulsante", "Premuto il pulsante STOP" + ("" if n - n0 == 1 else " (%d volte)" % (n - n0)))
            # campane abilitate / disabilitate
            if st.get("bellsEnabled") != p.get("bellsEnabled") and st.get("bellsEnabled") is not None:
                evento("impostazione", "Campane %s" % ("ABILITATE" if st.get("bellsEnabled") else "DISABILITATE"))
            # Wi-Fi della centralina
            if st.get("wifiConnected") != p.get("wifiConnected") and st.get("wifiConnected") is not None:
                evento("rete", "Wi-Fi della centralina %s" % ("ricollegato" if st.get("wifiConnected") else "PERSO"))
            # temperatura / protezione termica
            if st.get("thermalProtection") and not p.get("thermalProtection"):
                evento("avviso", "Protezione termica ATTIVA (%.0f °C)" % (st.get("esp32Temperature") or 0))
                telegram_async("🔥 Campane: protezione termica attiva sulla centralina (%.0f °C)." % (st.get("esp32Temperature") or 0))
            elif p.get("thermalProtection") and not st.get("thermalProtection"):
                evento("info", "Protezione termica disattivata")
            t, t0 = st.get("esp32Temperature") or 0, p.get("esp32Temperature") or 0
            if t >= TEMP_WARN > t0:
                evento("avviso", "Temperatura alta: %.0f °C" % t)
        self.prev = st


# ---------------------------------------------------------------- API HTTP
def righe(q, args=()):
    with db_lock:
        cur = db.execute(q, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path.rstrip("/")
        if p.endswith("/eventi"):
            limit = min(int((q.get("limit") or ["200"])[0]), 1000)
            prima = int((q.get("prima") or ["0"])[0]) or int(time.time()) + 1
            tipo = (q.get("tipo") or [""])[0]
            if tipo:
                rows = righe("SELECT id,ts,tipo,testo,origine FROM eventi WHERE ts<? AND tipo=? ORDER BY ts DESC, id DESC LIMIT ?", (prima, tipo, limit))
            else:
                rows = righe("SELECT id,ts,tipo,testo,origine FROM eventi WHERE ts<? ORDER BY ts DESC, id DESC LIMIT ?", (prima, limit))
            return self._json({"eventi": rows})
        if p.endswith("/misure"):
            ore = min(int((q.get("ore") or ["24"])[0]), 24 * 120)
            rows = righe("SELECT ts,temp,rssi,via,ok,uptime FROM misure WHERE ts>=? ORDER BY ts", (int(time.time()) - ore * 3600,))
            return self._json({"misure": rows})
        if p.endswith("/riepilogo"):
            now = int(time.time())
            r = {}
            for nome, sec in (("oggi", now - time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))), ("7giorni", 7 * 86400), ("30giorni", 30 * 86400)):
                da = int(now - sec)
                r[nome] = {
                    "melodie": righe("SELECT COUNT(*) n FROM eventi WHERE tipo='melodia' AND testo LIKE 'Avviata%' AND ts>=?", (da,))[0]["n"],
                    "comandi": righe("SELECT COUNT(*) n FROM eventi WHERE tipo='comando' AND ts>=?", (da,))[0]["n"],
                    "errori": righe("SELECT COUNT(*) n FROM eventi WHERE tipo IN ('errore','riavvio') AND ts>=?", (da,))[0]["n"],
                }
            s = sorvegliante
            r["stato"] = {
                "raggiungibile": s.down_since is None and s.prev is not None,
                "fermaDa": int(s.down_since) if s.down_since else None,
                "via": s.last_via,
                "telegram": bool(conf().get("TG_TOKEN")) and bool(imp_get("tg_chats")),
            }
            return self._json(r)
        self._json({"errore": "non trovato"}, 404)

    def do_POST(self):
        # usato dal ponte campane-seriale per registrare i comandi ricevuti
        if self.client_address[0] != "127.0.0.1" or not self.path.rstrip("/").endswith("/comando"):
            return self._json({"errore": "non permesso"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
            evento("comando", d.get("testo", "?"), d.get("origine", ""))
            self._json({"ok": True})
        except Exception as ex:
            self._json({"errore": str(ex)}, 400)


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


sorvegliante = Sorvegliante()


def ciclo():
    while True:
        t0 = time.time()
        try:
            sorvegliante.giro()
        except Exception as ex:
            log("errore nel giro di controllo:", ex)
        time.sleep(max(1, POLL_S - (time.time() - t0)))


if __name__ == "__main__":
    db = db_open()
    if len(sys.argv) > 1 and sys.argv[1] == "--prova-telegram":
        aggiorna_chat()
        print("inviato:", telegram("🔔 Campane: prova avvisi dall'Orange Pi."))
        sys.exit(0)
    try:
        up = float(open("/proc/uptime").read().split()[0])
    except OSError:
        up = 9999
    evento("sistema", "Orange Pi acceso da poco: registro avviato" if up < 300 else "Registro avviato")
    aggiorna_chat()
    threading.Thread(target=ciclo, daemon=True).start()
    log("registro su 127.0.0.1:%d, database %s" % (PORT, DB_PATH))
    Server(("127.0.0.1", PORT), Handler).serve_forever()
