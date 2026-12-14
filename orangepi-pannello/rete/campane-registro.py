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
# - Controlla anche l'Orange Pi: carico, memoria, SD, segnale Wi-Fi; riporta nel
#   registro le cadute del suo Wi-Fi (dal log del watchdog) e si accorge se al
#   riavvio precedente si era spento all'improvviso (corrente o blocco).
# - Espone su 127.0.0.1:8091 le API lette dalla pagina /registro/ e dal pannello,
#   compresi i log di sistema (in sola lettura) per capire i problemi da remoto.
#
# Scrive poco (eventi rari + una misura ogni 5 min) per non consumare la SD.
# Compatibile con Python 3.5 (Ubuntu 16.04): niente f-string.
import json, os, re, signal, sqlite3, subprocess, sys, threading, time, urllib.parse, urllib.request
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
        CREATE TABLE IF NOT EXISTS pi(
            ts INTEGER PRIMARY KEY, carico REAL, ram_libera INTEGER, sd_libera INTEGER,
            wifi INTEGER, temp REAL, uptime INTEGER);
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
        db.execute("DELETE FROM pi WHERE ts < ?", (now - KEEP_SAMPLES_DAYS * 86400,))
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


# ---------------------------------------------------------------- Orange Pi
WD_LOG = "/root/wifi-watchdog.log"


def leggi(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def stato_pi():
    """Fotografia dell'Orange Pi (nessuna scrittura su SD)."""
    out = {}
    try:
        out["carico"] = float(leggi("/proc/loadavg", "0").split()[0])
    except ValueError:
        out["carico"] = None
    mem = {}
    for line in leggi("/proc/meminfo").splitlines():
        parts = line.split()
        if len(parts) >= 2:
            mem[parts[0].rstrip(":")] = int(parts[1])
    out["ram_totale"] = mem.get("MemTotal", 0) // 1024
    out["ram_libera"] = mem.get("MemAvailable", mem.get("MemFree", 0)) // 1024
    try:
        st = os.statvfs("/")
        out["sd_libera"] = st.f_bavail * st.f_frsize // (1024 * 1024)
        out["sd_totale"] = st.f_blocks * st.f_frsize // (1024 * 1024)
    except OSError:
        out["sd_libera"] = out["sd_totale"] = None
    out["wifi"] = None
    for line in leggi("/proc/net/wireless").splitlines()[2:]:
        parts = line.split()
        if len(parts) >= 4:
            try:
                out["wifi"] = int(float(parts[3].rstrip(".")))
            except ValueError:
                pass
    temp = None
    for z in ("/sys/class/thermal/thermal_zone0/temp", "/sys/class/thermal/thermal_zone1/temp"):
        v = leggi(z).strip()
        if v.lstrip("-").isdigit():
            temp = int(v) / (1000.0 if abs(int(v)) > 1000 else 1.0)
            break
    out["temp"] = temp
    try:
        out["uptime"] = int(float(leggi("/proc/uptime", "0").split()[0]))
    except ValueError:
        out["uptime"] = None
    rete = comando(["ip", "-4", "-o", "addr", "show", "wlan0"], 5)
    m = re.search(r"inet (\S+)", rete)
    out["ip"] = m.group(1).split("/")[0] if m else None
    out["rete"] = None
    for line in comando(["timeout", "-s", "KILL", "8", "nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"], 10).splitlines():
        if line.endswith(":wlan0"):
            out["rete"] = line[:-len(":wlan0")].replace("\\:", ":")
    return out


def misura_pi():
    s = stato_pi()
    with db_lock:
        db.execute("INSERT OR REPLACE INTO pi(ts,carico,ram_libera,sd_libera,wifi,temp,uptime) VALUES(?,?,?,?,?,?,?)",
                   (int(time.time()), s["carico"], s["ram_libera"], s["sd_libera"], s["wifi"], s["temp"], s["uptime"]))
        db.commit()
    return s


TOKEN_RE = re.compile(r"(bot)?\d{6,12}:[A-Za-z0-9_-]{25,}")


def comando(args, timeout=10):
    """Esegue un comando di sola lettura e restituisce il testo (mai i token)."""
    try:
        r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        txt = r.stdout.decode("utf-8", "replace")
    except Exception as ex:
        txt = "(non disponibile: %s)" % type(ex).__name__
    return TOKEN_RE.sub("[nascosto]", txt)


def coda_file(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 200 * n))
            righe_ = f.read().decode("utf-8", "replace").splitlines()
        return "\n".join(righe_[-n:])
    except OSError:
        return "(file non trovato)"


# Fonti dei log consultabili da remoto (solo lettura, elenco fisso)
FONTI_LOG = {
    "campane": ("Servizi campane", lambda n: comando(["journalctl", "--no-pager", "-o", "short", "-n", str(n),
                                                      "-u", "campane-seriale", "-u", "campane-registro",
                                                      "-u", "campane-wifi-watchdog"])),
    "wifi": ("Wi-Fi Orange Pi", lambda n: coda_file(WD_LOG, n)),
    "problemi": ("Avvisi ed errori di sistema", lambda n: comando(["journalctl", "--no-pager", "-o", "short", "-p", "warning", "-n", str(n)])),
    "avvii": ("Accensioni dell'Orange Pi", lambda n: comando(["journalctl", "--no-pager", "--list-boots"])),
    "precedente": ("Ultimi messaggi prima dell'ultimo spegnimento", lambda n: comando(["journalctl", "--no-pager", "-o", "short", "-b", "-1", "-n", str(n)])),
    "tunnel": ("Accesso remoto (Cloudflare)", lambda n: comando(["journalctl", "--no-pager", "-o", "short", "-n", str(n), "-u", "cloudflared"])),
    "web": ("Errori del server web", lambda n: coda_file("/var/log/nginx/error.log", n)),
}


class SeguiWatchdog:
    """Riporta nel registro le righe importanti del log del watchdog Wi-Fi."""
    def __init__(self):
        try:
            self.pos = os.path.getsize(WD_LOG)
        except OSError:
            self.pos = 0

    def giro(self):
        try:
            size = os.path.getsize(WD_LOG)
        except OSError:
            return
        if size < self.pos:
            self.pos = 0
        if size == self.pos:
            return
        with open(WD_LOG, "rb") as f:
            f.seek(self.pos)
            nuovo = f.read().decode("utf-8", "replace")
            self.pos = f.tell()
        for line in nuovo.splitlines():
            m = re.match(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)", line)
            if not m:
                continue
            testo = m.group(2)
            try:
                ts = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                ts = None
            if testo.startswith("rete assente"):
                if "tentativo 1)" in testo or "tentativo" not in testo:
                    evento("rete", "Orange Pi: Wi-Fi perso, provo a ricollegarmi", ts=ts)
            elif testo.startswith("collegato a"):
                evento("rete", "Orange Pi: Wi-Fi ricollegato (%s)" % testo[len("collegato a "):].split(":")[0], ts=ts)
            elif testo.startswith("ricarico driver"):
                evento("errore", "Orange Pi: chip Wi-Fi bloccato, riavvio il driver", ts=ts)


def controlla_avvio_precedente(up):
    """Capisce se l'Orange Pi (o il servizio) si era fermato in modo ordinato."""
    pulito = imp_get("chiuso_bene", "1") == "1"
    battito = int(imp_get("battito", "0") or 0)
    imp_set("chiuso_bene", "0")
    quando = time.strftime("%d/%m alle %H:%M", time.localtime(battito)) if battito else "?"
    if up < 300:
        if pulito:
            evento("sistema", "Orange Pi acceso (spento o riavviato normalmente)")
        else:
            evento("errore", "Orange Pi spento all'improvviso (mancanza di corrente o blocco). "
                             "Ultimo segno di vita: %s" % quando)
            telegram_async("⚠️ Campane: l'Orange Pi si e' spento all'improvviso (ultimo segno di vita %s) "
                           "ed e' ripartito. Se succede spesso controlla l'alimentatore." % quando)
    else:
        evento("sistema", "Registro avviato" if pulito else "Registro ripartito dopo un arresto imprevisto")


def chiusura(signum, frame):
    try:
        imp_set("chiuso_bene", "1")
        imp_set("battito", str(int(time.time())))
        evento("sistema", "Registro fermato (spegnimento o riavvio ordinato)")
    finally:
        os._exit(0)


# ---------------------------------------------------------------- Wi-Fi dell'Orange Pi
# Le reti si gestiscono dalla pagina Sistema -> Rete Wi-Fi (trasloco in chiesa,
# cambio router o password). La rete di soccorso CampaneSetup non si puo' togliere.
WIFI_PROTETTE = ("CampaneSetup",)
WIFI_PRIORITA_NUOVA = 25          # sopra le reti di casa, sotto la rete di soccorso
wifi_lock = threading.Lock()


def nm(args, timeout=25):
    try:
        r = subprocess.run(["timeout", "-s", "KILL", str(timeout), "nmcli"] + args,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout + 5)
        return r.returncode, r.stdout.decode("utf-8", "replace")
    except Exception as ex:
        return 1, type(ex).__name__


def nm_split(line):
    """Divide una riga di 'nmcli -t' (i due punti dentro i valori sono preceduti da una barra)."""
    parts, cur, i = [], "", 0
    while i < len(line):
        c = line[i]
        if c == "\\" and i + 1 < len(line):
            cur += line[i + 1]
            i += 2
            continue
        if c == ":":
            parts.append(cur)
            cur = ""
        else:
            cur += c
        i += 1
    parts.append(cur)
    return parts


def wifi_salvate():
    _, out = nm(["-t", "-f", "NAME,TYPE,AUTOCONNECT-PRIORITY,DEVICE", "con", "show"])
    res = []
    for line in out.splitlines():
        p = nm_split(line)
        if len(p) >= 4 and p[1] == "802-11-wireless":
            res.append({"nome": p[0], "priorita": int(p[2]) if p[2].lstrip("-").isdigit() else 0,
                        "attiva": p[3] == "wlan0", "protetta": p[0] in WIFI_PROTETTE})
    res.sort(key=lambda x: -x["priorita"])
    return res


def wifi_visibili(rescan=True):
    if rescan:
        nm(["dev", "wifi", "rescan"], 15)
        time.sleep(4)
    _, out = nm(["-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list"])
    best = {}
    for line in out.splitlines():
        p = nm_split(line)
        if len(p) < 4 or not p[0]:
            continue
        sig = int(p[1]) if p[1].isdigit() else 0
        if p[0] not in best or sig > best[p[0]]["segnale"]:
            best[p[0]] = {"ssid": p[0], "segnale": sig, "password": bool(p[2]) and p[2] != "--",
                          "in_uso": p[3] == "yes"}
    return sorted(best.values(), key=lambda x: -x["segnale"])


def wifi_collega(nome, precedente):
    """Passa alla rete scelta; se non riesce torna a quella di prima."""
    time.sleep(3)                       # lascia partire la risposta alla pagina
    with wifi_lock:
        rc, out = nm(["-w", "40", "con", "up", "id", nome], 50)
        if rc == 0:
            evento("rete", "Orange Pi: collegato alla rete Wi-Fi %s" % nome)
            return
        evento("errore", "Orange Pi: collegamento a %s non riuscito (password sbagliata o rete lontana)" % nome)
        if precedente:
            nm(["-w", "40", "con", "up", "id", precedente], 50)


def wifi_aggiungi(ssid, password, centralina, collega, origine):
    ssid = (ssid or "").strip()
    password = password or ""
    if not (1 <= len(ssid.encode("utf-8")) <= 32):
        return 400, {"errore": "Nome della rete non valido"}
    if password and not (8 <= len(password) <= 63):
        return 400, {"errore": "La password Wi-Fi deve avere da 8 a 63 caratteri"}
    if centralina and not password:
        return 400, {"errore": "La centralina si collega solo a reti con password"}
    risultato = {"ok": True, "orangepi": False, "centralina": None}
    with wifi_lock:
        esistenti = [w["nome"] for w in wifi_salvate()]
        if ssid not in esistenti:
            rc, out = nm(["con", "add", "type", "wifi", "con-name", ssid, "ifname", "wlan0", "ssid", ssid])
            if rc != 0:
                return 500, {"errore": "Rete non salvata sull'Orange Pi: " + out.strip()[-200:]}
        mod = ["con", "modify", "id", ssid, "connection.autoconnect", "yes",
               "connection.autoconnect-priority", str(WIFI_PRIORITA_NUOVA) if ssid not in esistenti else
               str(next((w["priorita"] for w in wifi_salvate() if w["nome"] == ssid), WIFI_PRIORITA_NUOVA))]
        if password:
            mod += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
        rc, out = nm(mod)
        if rc != 0:
            return 500, {"errore": "Password non salvata sull'Orange Pi: " + TOKEN_RE.sub("", out.strip()[-200:])}
        risultato["orangepi"] = True
    evento("impostazione", "Orange Pi: salvata la rete Wi-Fi %s" % ssid, origine)

    if centralina:
        try:
            body = json.dumps({"ssid": ssid, "password": password}).encode("utf-8")
            c = http.client.HTTPConnection(BRIDGE[0], BRIDGE[1], timeout=25)
            try:
                c.request("POST", "/api/configure-wifi", body,
                          {"Content-Type": "application/json", "Connection": "close", "X-Registro": "1"})
                r = c.getresponse()
                r.read()
                risultato["centralina"] = r.status == 200
            finally:
                c.close()
        except Exception as ex:
            risultato["centralina"] = False
            log("invio rete alla centralina fallito:", type(ex).__name__)
        evento("impostazione" if risultato["centralina"] else "errore",
               ("Centralina: impostata la rete Wi-Fi %s (si riavvia)" if risultato["centralina"]
                else "Centralina: rete Wi-Fi %s NON impostata") % ssid, origine)

    if collega:
        attuale = next((w["nome"] for w in wifi_salvate() if w["attiva"]), None)
        if attuale != ssid:
            threading.Thread(target=wifi_collega, args=(ssid, attuale), daemon=True).start()
            risultato["collego"] = True
    return 200, risultato


def wifi_rimuovi(nome, origine):
    with wifi_lock:
        salvate = wifi_salvate()
        w = next((x for x in salvate if x["nome"] == nome), None)
        if not w:
            return 404, {"errore": "Rete non trovata"}
        if w["protetta"]:
            return 400, {"errore": "La rete di soccorso CampaneSetup non si puo' togliere"}
        if w["attiva"]:
            return 400, {"errore": "E' la rete in uso: collegati prima a un'altra"}
        rc, out = nm(["con", "delete", "id", nome])
        if rc != 0:
            return 500, {"errore": out.strip()[-200:]}
    evento("impostazione", "Orange Pi: tolta la rete Wi-Fi %s" % nome, origine)
    return 200, {"ok": True}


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
            try:
                misura_pi()
                imp_set("battito", str(int(now)))
            except Exception as ex:
                log("misura Orange Pi fallita:", ex)
        try:
            segui_wd.giro()
        except Exception as ex:
            log("lettura log Wi-Fi fallita:", ex)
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
        if p.endswith("/pi"):
            ore = min(int((q.get("ore") or ["24"])[0]), 24 * 120)
            storia = righe("SELECT ts,carico,ram_libera,sd_libera,wifi,temp,uptime FROM pi WHERE ts>=? ORDER BY ts",
                           (int(time.time()) - ore * 3600,))
            return self._json({"ora": stato_pi(), "storia": storia})
        if p.endswith("/log"):
            fonte = (q.get("fonte") or [""])[0]
            n = max(10, min(int((q.get("righe") or ["150"])[0]), 1000))
            if fonte not in FONTI_LOG:
                return self._json({"fonti": [{"id": k, "nome": v[0]} for k, v in FONTI_LOG.items()]})
            return self._json({"fonte": fonte, "nome": FONTI_LOG[fonte][0], "testo": FONTI_LOG[fonte][1](n)})
        if p.endswith("/wifi/scansione"):
            return self._json({"reti": wifi_visibili(True)})
        if p.endswith("/wifi"):
            st = stato_pi()
            return self._json({"salvate": wifi_salvate(), "attuale": st.get("rete"), "ip": st.get("ip"),
                               "segnale": st.get("wifi")})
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
        p = urllib.parse.urlparse(self.path).path.rstrip("/")
        if self.client_address[0] != "127.0.0.1":
            return self._json({"errore": "non permesso"}, 403)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 4096:
            return self._json({"errore": "richiesta troppo grande"}, 413)
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
        except ValueError:
            return self._json({"errore": "JSON non valido"}, 400)
        # chi ha fatto la modifica (nginx passa la mail di Cloudflare o l'IP)
        mail = self.headers.get("Cf-Access-Authenticated-User-Email") or ""
        ip = self.headers.get("X-Real-IP") or ""
        origine = ("web: " + mail) if mail else (("rete locale " + ip) if ip else "")
        if p == "/comando":
            # usato dal ponte campane-seriale per registrare i comandi ricevuti
            evento("comando", d.get("testo", "?"), d.get("origine", ""))
            return self._json({"ok": True})
        if p.endswith("/wifi/aggiungi"):
            code, r = wifi_aggiungi(d.get("ssid"), d.get("password"), bool(d.get("centralina")),
                                    bool(d.get("collega")), origine)
            return self._json(r, code)
        if p.endswith("/wifi/rimuovi"):
            code, r = wifi_rimuovi(d.get("nome", ""), origine)
            return self._json(r, code)
        self._json({"errore": "non trovato"}, 404)


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


sorvegliante = Sorvegliante()
segui_wd = SeguiWatchdog()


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
    controlla_avvio_precedente(up)
    signal.signal(signal.SIGTERM, chiusura)
    signal.signal(signal.SIGINT, chiusura)
    aggiorna_chat()
    threading.Thread(target=ciclo, daemon=True).start()
    log("registro su 127.0.0.1:%d, database %s" % (PORT, DB_PATH))
    Server(("127.0.0.1", PORT), Handler).serve_forever()
