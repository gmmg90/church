// Ponte seriale verso l'Orange Pi: vedi include/serial_bridge.h
#include <Arduino.h>
#include <WiFi.h>
#include "include/serial_bridge.h"

namespace {

constexpr int BRIDGE_RX_PIN = 39;      // solo ingresso: va bene per ricevere
constexpr int BRIDGE_TX_PIN = 17;
constexpr uint32_t BRIDGE_BAUD = 115200;
constexpr size_t MAX_BODY = 16384;     // corpo massimo di una richiesta (es. ripristino backup)
constexpr uint32_t HEADER_TIMEOUT_MS = 2000;
constexpr uint32_t HTTP_TIMEOUT_MS = 10000;

HardwareSerial &uartLink = Serial2;

// Legge una riga terminata da '\n' (senza '\r'); false se scade il tempo
bool readLine(String &out, uint32_t timeoutMs, size_t maxLen = 300) {
  out = "";
  uint32_t t0 = millis();
  while (millis() - t0 < timeoutMs) {
    while (uartLink.available()) {
      char c = (char)uartLink.read();
      if (c == '\n') return true;
      if (c != '\r' && out.length() < maxLen) out += c;
    }
    vTaskDelay(pdMS_TO_TICKS(2));
  }
  return false;
}

// La UART dell'Orange Pi perde byte se arrivano di seguito (overrun): spedisco a
// pezzetti con una pausa e una somma di controllo, cosi' il Pi scarta e ripete.
constexpr size_t PIECE = 16;          // non piu' della coda di ricezione del Pi
constexpr uint32_t PIECE_GAP_MS = 3;

// scrive a gruppi di PIECE byte con una pausa dopo ciascuno
void writePaced(const uint8_t *p, size_t n) {
  while (n) {
    size_t k = min(n, PIECE);
    uartLink.write(p, k);
    uartLink.flush();
    vTaskDelay(pdMS_TO_TICKS(PIECE_GAP_MS));
    p += k; n -= k;
  }
}

void printfPaced(const char *fmt, ...) {
  char line[96];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(line, sizeof(line), fmt, ap);
  va_end(ap);
  if (n > 0) writePaced((const uint8_t *)line, min((size_t)n, sizeof(line) - 1));
}

void sendPiece(const uint8_t *data, size_t n) {
  uint16_t sum = 0;
  for (size_t i = 0; i < n; i++) sum = (uint16_t)(sum * 31 + data[i]);
  printfPaced("%u %u\n", (unsigned)n, (unsigned)sum);
  if (n) writePaced(data, n);
}

void sendChunk(const uint8_t *data, size_t n) {
  if (n == 0) { sendPiece(nullptr, 0); return; }
  for (size_t off = 0; off < n; off += PIECE) sendPiece(data + off, min(PIECE, n - off));
}

void replySimple(const String &id, int code, const char *text) {
  printfPaced("#%s %d text/plain\n", id.c_str(), code);
  sendChunk((const uint8_t *)text, strlen(text));
  sendChunk(nullptr, 0);
}

// Gira la richiesta al web server locale e rimanda la risposta a blocchi
void forward(const String &id, const String &method, const String &path, const uint8_t *body, size_t bodyLen) {
  WiFiClient c;
  if (!c.connect(IPAddress(127, 0, 0, 1), 80, 2000)) {
    replySimple(id, 503, "web server locale non raggiungibile");
    return;
  }
  c.setTimeout(HTTP_TIMEOUT_MS / 1000);
  c.printf("%s %s HTTP/1.1\r\nHost: centralina\r\nConnection: close\r\n", method.c_str(), path.c_str());
  if (bodyLen || method == "POST") {
    c.printf("Content-Type: application/json\r\nContent-Length: %u\r\n", (unsigned)bodyLen);
  }
  c.print("\r\n");
  if (bodyLen) c.write(body, bodyLen);

  // riga di stato + intestazioni
  uint32_t t0 = millis();
  String line, ctype = "application/json";
  int code = 502;
  bool first = true;
  while (millis() - t0 < HTTP_TIMEOUT_MS) {
    if (!c.available()) {
      if (!c.connected()) break;
      vTaskDelay(pdMS_TO_TICKS(2));
      continue;
    }
    line = c.readStringUntil('\n');
    line.trim();
    if (first) {
      int sp = line.indexOf(' ');
      if (sp > 0) code = line.substring(sp + 1, sp + 4).toInt();
      first = false;
    } else if (line.length() == 0) {
      break;  // fine intestazioni
    } else if (line.startsWith("Content-Type:") || line.startsWith("content-type:")) {
      ctype = line.substring(13);
      ctype.trim();
      int semi = ctype.indexOf(';');
      if (semi > 0) ctype = ctype.substring(0, semi);
    }
  }
  if (first) {
    c.stop();
    replySimple(id, 504, "nessuna risposta dal web server locale");
    return;
  }
  printfPaced("#%s %d %s\n", id.c_str(), code, ctype.c_str());

  // corpo, a blocchi
  uint8_t buf[512];
  t0 = millis();
  while (millis() - t0 < HTTP_TIMEOUT_MS) {
    int n = c.available();
    if (n > 0) {
      n = c.read(buf, min(n, (int)sizeof(buf)));
      if (n > 0) { sendChunk(buf, n); t0 = millis(); }
    } else if (!c.connected()) {
      break;
    } else {
      vTaskDelay(pdMS_TO_TICKS(2));
    }
  }
  c.stop();
  sendChunk(nullptr, 0);
}

void bridgeTask(void *) {
  static uint8_t body[MAX_BODY];
  String line;
  for (;;) {
    if (!readLine(line, 1000)) continue;            // aspetta una richiesta
    if (!line.startsWith("#")) continue;            // rumore sulla linea: ignora
    // "#<id> <METODO> <percorso> <lunghezza>"
    int a = line.indexOf(' '), b = line.indexOf(' ', a + 1), d = line.indexOf(' ', b + 1);
    if (a < 0 || b < 0 || d < 0) continue;
    String id = line.substring(1, a), method = line.substring(a + 1, b), path = line.substring(b + 1, d);
    long len = line.substring(d + 1).toInt();
    if (len < 0 || (size_t)len > MAX_BODY) { replySimple(id, 413, "corpo troppo grande"); continue; }

    size_t got = 0;
    uint32_t t0 = millis();
    while (got < (size_t)len && millis() - t0 < HEADER_TIMEOUT_MS) {
      int n = uartLink.available();
      if (n > 0) got += uartLink.read(body + got, min((size_t)n, (size_t)len - got));
      else vTaskDelay(pdMS_TO_TICKS(2));
    }
    if (got < (size_t)len) { replySimple(id, 408, "corpo incompleto"); continue; }

    if (method == "PING") { replySimple(id, 200, "PONG"); continue; }
    if (!path.startsWith("/")) { replySimple(id, 400, "percorso non valido"); continue; }
    forward(id, method, path, body, got);
  }
}

}  // namespace

void serialBridgeBegin() {
  uartLink.setRxBufferSize(4096);  // il corpo viene letto mentre arriva
  uartLink.begin(BRIDGE_BAUD, SERIAL_8N1, BRIDGE_RX_PIN, BRIDGE_TX_PIN);
  // core 1, priorita' bassa: non disturba relè, orari e web server (AsyncTCP su core 0)
  xTaskCreatePinnedToCore(bridgeTask, "serialBridge", 8192, nullptr, 1, nullptr, 1);
  Serial.printf("[SerialBridge] Avviato su UART2 RX=%d TX=%d %lu baud\n", BRIDGE_RX_PIN, BRIDGE_TX_PIN, (unsigned long)BRIDGE_BAUD);
}
