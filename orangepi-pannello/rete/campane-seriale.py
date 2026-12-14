#!/usr/bin/env python3
# Ponte HTTP -> cavo seriale verso la centralina (ESP32).
# Ascolta su 127.0.0.1:8090: nginx lo usa per primo e passa al Wi-Fi se il cavo
# non risponde. Protocollo descritto in src/include/serial_bridge.h del firmware.
# Compatibile con Python 3.5 (Ubuntu 16.04).
import http.client, json, os, select, socketserver, sys, termios, threading, time
from http.server import BaseHTTPRequestHandler, HTTPServer

DEV = os.environ.get("CAMPANE_SERIAL", "/dev/ttyS2")   # pin 8 (TX) e 10 (RX) del connettore
PORT = 8090
BAUD = termios.B115200
HEADER_TIMEOUT = 12.0     # alcuni comandi della centralina impiegano qualche secondo
CHUNK_TIMEOUT = 3.0


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


class Link:
    def __init__(self, dev):
        self.dev, self.fd, self.buf = dev, None, b""
        self.lock = threading.Lock()
        self.seq = 0
        self.ok = False          # ultimo PING riuscito
        self.last_ping = 0

    def open(self):
        if self.fd is not None:
            return
        fd = os.open(self.dev, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        a = termios.tcgetattr(fd)
        a[0] = 0; a[1] = 0; a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL; a[3] = 0
        a[4] = a[5] = BAUD
        a[6][termios.VMIN] = 0; a[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, a)
        termios.tcflush(fd, termios.TCIOFLUSH)
        self.fd = fd

    def _read_more(self, deadline):
        left = deadline - time.time()
        if left <= 0:
            raise TimeoutError("timeout")
        if select.select([self.fd], [], [], min(left, 0.5))[0]:
            d = os.read(self.fd, 4096)
            if d:
                self.buf += d

    def _line(self, deadline):
        while b"\n" not in self.buf:
            self._read_more(deadline)
        line, self.buf = self.buf.split(b"\n", 1)
        return line.rstrip(b"\r").decode("latin-1")

    def _bytes(self, n, deadline):
        while len(self.buf) < n:
            self._read_more(deadline)
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def request(self, method, path, body=b""):
        with self.lock:
            self.open()
            self.seq = self.seq % 99999 + 1
            rid = str(self.seq)
            termios.tcflush(self.fd, termios.TCIFLUSH)
            self.buf = b""
            os.write(self.fd, ("#%s %s %s %d\n" % (rid, method, path, len(body))).encode("latin-1") + body)
            deadline = time.time() + HEADER_TIMEOUT
            while True:  # salta eventuali risposte vecchie
                line = self._line(deadline)
                if line.startswith("#" + rid + " "):
                    break
            parts = line.split(" ", 2)
            code = int(parts[1])
            ctype = parts[2] if len(parts) > 2 else "application/octet-stream"
            data = b""
            while True:
                head = self._line(time.time() + CHUNK_TIMEOUT).split()
                n = int(head[0]) if head else 0
                if n == 0:
                    break
                if n > 64 or len(head) != 2:
                    raise ValueError("blocco non valido")
                piece = self._bytes(n, time.time() + CHUNK_TIMEOUT)
                s = 0
                for b in piece:
                    s = (s * 31 + b) & 0xFFFF
                if s != int(head[1]):
                    raise ValueError("dati rovinati sul cavo")
                data += piece
            return code, ctype, data

    def ping(self):
        try:
            code, _, data = self.request("PING", "/", b"")
            ok = code == 200 and data == b"PONG"
        except Exception:
            ok = False
        if ok != self.ok:
            log("cavo verso la centralina:", "COLLEGATO" if ok else "non risponde")
        self.ok, self.last_ping = ok, time.time()
        return ok


link = Link(DEV)
CONF = "/opt/campane-setup/campane.conf"


def esp_host():
    """Indirizzo Wi-Fi della centralina (lo aggiorna campane-trova-centralina)."""
    for line in open(CONF):
        if line.startswith("ESP_HOST="):
            return line.split("=", 1)[1].strip().strip('"')
    raise RuntimeError("ESP_HOST mancante")


def wifi_request(method, path, body):
    import http.client
    tries = 2 if method == "GET" else 1
    for t in range(tries):
        try:
            c = http.client.HTTPConnection(esp_host(), 80, timeout=6 if method == "GET" else 15)
            c.request(method, path, body=body or None,
                      headers={"Content-Type": "application/json", "Connection": "close"} if body or method == "POST" else {"Connection": "close"})
            r = c.getresponse()
            data = r.read()
            ctype = (r.getheader("Content-Type") or "application/octet-stream").split(";")[0]
            c.close()
            return r.status, ctype, data
        except Exception:
            if t == tries - 1:
                raise
            time.sleep(0.5)


NOMI_COMANDI = {
    "/api/emergency-stop": "STOP di emergenza",
    "/api/stop-melody": "Ferma melodia",
    "/api/toggle-bells": "Abilita/disabilita campane",
    "/api/test-melody": "Suona melodia",
    "/api/play-melody": "Suona melodia",
    "/api/ntp-resync": "Risincronizza ora",
    "/api/weekly-schedules": "Modifica orari settimanali",
    "/api/special-events": "Modifica eventi speciali",
    "/api/melody": "Modifica melodia",
    "/api/melodies": "Modifica melodie",
    "/api/restore": "Ripristino backup",
    "/api/configure-wifi": "Cambio rete Wi-Fi della centralina",
}


def registra_comando(method, path, body, code, headers):
    """Annota nel registro (campane-registro) un comando arrivato dal pannello o dal web."""
    if headers.get("X-Registro"):
        return  # richiesta del registro stesso: l'evento lo scrive gia' lui
    p = path.split("?", 1)[0]
    testo = NOMI_COMANDI.get(p, "%s %s" % (method, p))
    if body and p not in ("/api/restore", "/api/configure-wifi") and len(body) <= 200:
        try:
            d = json.loads(body.decode("utf-8", "replace"))
            extra = d.get("name") or d.get("melodyName")
            if extra is None and isinstance(d, dict):
                for k in ("melodyIndex", "index", "id", "enabled"):
                    if k in d:
                        extra = "%s=%s" % (k, d[k])
                        break
            if extra is not None:
                testo += " (%s)" % extra
        except Exception:
            pass
    if code >= 400:
        testo += " - ESITO %d" % code
    email = headers.get("Cf-Access-Authenticated-User-Email")
    ip = headers.get("X-Real-IP") or ""
    if email:
        origine = "web: " + email
    elif ip in ("127.0.0.1", "::1", ""):
        origine = "schermo / Orange Pi"
    else:
        origine = "rete locale " + ip

    def invia():
        try:
            c = http.client.HTTPConnection("127.0.0.1", 8091, timeout=5)
            c.request("POST", "/comando", body=json.dumps({"testo": testo, "origine": origine}).encode("utf-8"),
                      headers={"Content-Type": "application/json", "Connection": "close"})
            c.getresponse().read()
            c.close()
        except Exception:
            pass  # registro fermo: il comando e' comunque stato eseguito
    threading.Thread(target=invia, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *a):
        pass

    def _send(self, code, ctype, data, via):
        if self.command != "GET":
            registra_comando(self.command, self.path, self._body, code, self.headers)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Via", via)
        self.end_headers()
        self.wfile.write(data)

    def _go(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        self._body = body
        if link.ok:
            tries = 3 if self.command == "GET" else 1
            for t in range(tries):
                try:
                    code, ctype, data = link.request(self.command, self.path, body)
                    return self._send(code, ctype, data, "cavo")
                except ValueError as ex:      # risposta arrivata ma rovinata
                    log("errore sul cavo:", ex, self.path)
                    if self.command != "GET":  # il comando e' gia' arrivato: non lo ripeto
                        return self._send(502, "text/plain", b"risposta rovinata sul cavo", "cavo")
                except Exception as ex:       # nessuna risposta
                    link.ok = False
                    log("errore sul cavo:", ex, self.path)
                    if self.command != "GET":
                        return self._send(504, "text/plain", b"nessuna risposta sul cavo", "cavo")
                    break
        # cavo staccato (o centralina senza il firmware nuovo): uso il Wi-Fi
        try:
            code, ctype, data = wifi_request(self.command, self.path, body)
            self._send(code, ctype, data, "wifi")
        except Exception as ex:
            self._send(502, "text/plain", ("centralina non raggiungibile: %s" % ex).encode(), "wifi")

    do_GET = do_POST = do_PUT = do_DELETE = _go


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def pinger():
    while True:
        link.ping()
        time.sleep(10 if link.ok else 5)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--prova":
        print("PING:", link.ping())
        for p in sys.argv[2:] or ["/api/status"]:
            t = time.time(); c, ct, d = link.request("GET", p)
            print(p, c, ct, len(d), "byte in %.2f s" % (time.time() - t)); print(d[:300])
        sys.exit(0)
    threading.Thread(target=pinger, daemon=True).start()
    log("ponte seriale su 127.0.0.1:%d -> %s" % (PORT, DEV))
    Server(("127.0.0.1", PORT), Handler).serve_forever()
