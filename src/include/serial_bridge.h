#pragma once
// Ponte seriale verso l'Orange Pi (pannello touch / tunnel Cloudflare).
// L'Orange Pi manda richieste HTTP "impacchettate" sulla UART2 e la centralina le
// gira al proprio web server su 127.0.0.1: il cavo offre esattamente le stesse API
// del Wi-Fi, senza duplicare la logica dei comandi.
//
// Collegamento (3 fili, entrambi a 3,3 V, NON collegare 3V/5V):
//   ESP32 GPIO17 (TX)  ->  Orange Pi pin 10 (RX, /dev/ttyS2)
//   ESP32 GPIO39 (RX)  <-  Orange Pi pin 8  (TX, /dev/ttyS2)
//   ESP32 GND          --  Orange Pi pin 6  (GND)
//
// Protocollo (115200 8N1):
//   richiesta : "#<id> <METODO> <percorso> <lunghezza>\n" + <lunghezza> byte di corpo
//   risposta  : "#<id> <codice HTTP> <content-type>\n"
//               poi blocchi "<n> <somma>\n" + n byte (n <= 16), chiusi da "0 0\n"
//               somma = s*31+byte su 16 bit; tutto esce a gruppi di 16 byte con 3 ms di pausa
//               (la UART dell'Orange Pi va in overrun se i byte arrivano di seguito)
//   "#0 PING / 0\n" -> "#0 200 text/plain\n" "4 <somma>\nPONG" "0 0\n"

void serialBridgeBegin();
