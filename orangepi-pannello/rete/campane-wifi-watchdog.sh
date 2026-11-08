#!/bin/sh
# Ricollega il Wi-Fi quando cade. Se il chip RDA si blocca (nessuna rete vista),
# ricarica il driver rdawfmac.
LOG=/root/wifi-watchdog.log
log() { echo "$(date '+%F %T') $*" >> $LOG; sync; }
sleep 45
log "avvio watchdog"
EMPTY=0
while true; do
  GW=$(ip route | awk '/^default/{print $3; exit}')
  if [ -z "$GW" ] || ! ping -c 2 -W 3 "$GW" >/dev/null 2>&1; then
    log "rete assente (gw='$GW')"
    nmcli device wifi rescan 2>/dev/null; sleep 6
    SEEN=$(nmcli -t -f SSID device wifi list 2>/dev/null)
    if [ -z "$SEEN" ]; then
      EMPTY=$((EMPTY+1)); log "nessuna rete vista ($EMPTY)"
      if [ $EMPTY -ge 2 ]; then
        log "ricarico driver rdawfmac"
        nmcli radio wifi off; sleep 2
        modprobe -r rdawfmac >> $LOG 2>&1; sleep 3
        modprobe rdawfmac >> $LOG 2>&1; sleep 8
        nmcli radio wifi on; sleep 10
        EMPTY=0
      fi
    else
      EMPTY=0
      for c in CampaneSetup CampaneChurch "Casa Marazzotta" stayathome; do
        if echo "$SEEN" | grep -qx "$c"; then
          if nmcli -w 45 connection up id "$c" >> $LOG 2>&1; then
            log "collegato a $c: $(ip -4 -o addr show wlan0 | awk '{print $4}')"; break
          else
            log "fallito $c"
          fi
        fi
      done
    fi
  fi
  sleep 30
done
