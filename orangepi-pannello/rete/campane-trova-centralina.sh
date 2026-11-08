#!/bin/sh
# Se la centralina (ESP32) non risponde all'indirizzo salvato, la cerca nella rete tramite
# il suo indirizzo MAC e, se ha cambiato IP, aggiorna da solo campane.conf, nginx e la voce ARP.
# Eseguito ogni 3 minuti da campane-trova-centralina.timer.
CONF=/opt/campane-setup/campane.conf
NGINX=/etc/nginx/conf.d/campane.conf
LOG=/root/centralina.log
. "$CONF"
[ -n "$ESP_HOST" ] || exit 0

log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
risponde() { curl -s -m 6 "http://$1/api/status" 2>/dev/null | grep -q bellsEnabled; }

for tentativo in 1 2 3 4; do               # il Wi-Fi della centralina perde molti pacchetti
    risponde "$ESP_HOST" && exit 0
    sleep 5
done
[ -n "$ESP_MAC" ] || { log "centralina non risponde su $ESP_HOST (ESP_MAC non impostato)"; exit 0; }

RETE=$(ip -4 -o addr show wlan0 | awk '{print $4}' | cut -d/ -f1 | cut -d. -f1-3)
[ -n "$RETE" ] || exit 0
MAC=$(echo "$ESP_MAC" | tr 'A-F' 'a-f')

# tolgo la voce fissa, cosi' la scansione puo' trovare il MAC su un indirizzo nuovo
ip neigh del "$ESP_HOST" dev wlan0 2>/dev/null
NUOVO=""
for giro in 1 2 3; do
    for b in 0 1 2 3 4 5 6 7; do
        for i in $(seq $((b * 32 + 1)) $((b * 32 + 32))); do
            [ "$i" -le 254 ] && ping -c1 -W1 "$RETE.$i" >/dev/null 2>&1 &
        done
        wait
    done
    NUOVO=$(ip neigh show dev wlan0 | grep -i "lladdr $MAC" | awk '{print $1}' | head -1)
    [ -n "$NUOVO" ] && break
done

if [ -z "$NUOVO" ]; then
    ip neigh replace "$ESP_HOST" lladdr "$MAC" nud permanent dev wlan0
    log "centralina non trovata in rete (MAC $MAC): resta $ESP_HOST"
    exit 1
fi

ip neigh replace "$NUOVO" lladdr "$MAC" nud permanent dev wlan0
[ "$NUOVO" = "$ESP_HOST" ] && exit 0      # stesso indirizzo: era solo un disturbo del Wi-Fi

if ! risponde "$NUOVO"; then
    sleep 3
    risponde "$NUOVO" || log "trovata su $NUOVO ma non risponde ancora: aggiorno lo stesso"
fi
sed -i "s/^ESP_HOST=.*/ESP_HOST=\"$NUOVO\"/" "$CONF"
VECCHIO=$(echo "$ESP_HOST" | sed 's/\./\\./g')
sed -i "s/$VECCHIO:80/$NUOVO:80/g; s#http://$VECCHIO\([;/ ]\)#http://$NUOVO\1#g" "$NGINX"
if nginx -t >/dev/null 2>&1; then
    systemctl reload nginx
    log "centralina spostata: $ESP_HOST -> $NUOVO (configurazione aggiornata)"
else
    log "ERRORE: nginx non accetta la nuova configurazione per $NUOVO"
fi
