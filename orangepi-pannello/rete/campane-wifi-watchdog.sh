#!/bin/sh
# Ricollega il Wi-Fi quando cade. Se il chip RDA si blocca (nessuna rete vista,
# o 6 tentativi di fila falliti) ricarica il driver rdawfmac.
# Ogni comando ha un tempo massimo: il 14/12/2026 un nmcli rimasto appeso ha
# bloccato il watchdog per 12 minuti senza rete.
LOG=/root/wifi-watchdog.log
log() { echo "$(date '+%F %T') $*" >> $LOG; sync; }
T="timeout -s KILL"
sleep 45
log "avvio watchdog"
EMPTY=0
FAILS=0
while true; do
  GW=$(ip route | awk '/^default/{print $3; exit}')
  if [ -n "$GW" ] && ping -c 2 -W 3 "$GW" >/dev/null 2>&1; then
    FAILS=0
  else
    FAILS=$((FAILS+1))
    log "rete assente (gw='$GW', tentativo $FAILS)"
    $T 20 nmcli device wifi rescan 2>/dev/null; sleep 6
    SEEN=$($T 20 nmcli -t -f SSID device wifi list 2>/dev/null)
    if [ -z "$SEEN" ]; then
      EMPTY=$((EMPTY+1)); log "nessuna rete vista ($EMPTY)"
    else
      EMPTY=0
      # tutte le reti salvate (anche quelle aggiunte dalla pagina Sistema),
      # dalla priorita' piu' alta; il nome della connessione e' quello della rete
      LIST=$($T 15 nmcli -t -f NAME,TYPE,AUTOCONNECT-PRIORITY con show 2>/dev/null \
             | awk -F: '$2=="802-11-wireless"{print $3"\t"$1}' | sort -rn | cut -f2-)
      while IFS= read -r c; do
        [ -n "$c" ] || continue
        if echo "$SEEN" | grep -qxF "$c"; then
          if $T 60 nmcli -w 45 connection up id "$c" >> $LOG 2>&1; then
            log "collegato a $c: $(ip -4 -o addr show wlan0 | awk '{print $4}')"; FAILS=0; break
          else
            log "fallito $c"
          fi
        fi
      done <<EOF
$LIST
EOF
    fi
    if [ $EMPTY -ge 2 ] || [ $FAILS -ge 6 ]; then
      log "ricarico driver rdawfmac"
      $T 20 nmcli radio wifi off; sleep 2
      $T 30 modprobe -r rdawfmac >> $LOG 2>&1; sleep 3
      $T 30 modprobe rdawfmac >> $LOG 2>&1; sleep 8
      $T 20 nmcli radio wifi on; sleep 10
      EMPTY=0; FAILS=0
    fi
  fi
  sleep 30
done
