#!/system/bin/sh
# R49's device-local worker, with time reserved for B->A and a distinct R slot.
set -eu
umask 077
d=/data/adb/legion-r50-probe
epoch=$1
case "$epoch" in ''|*[!0-9]*) exit 2;; esac
[ "$(id -u)" = 0 ] && [ "$0" = "$d/lease.sh" ] && [ "$(stat -c '%u:%a' "$d")" = 0:700 ] || exit 2
mkdir -m700 "$d/lease.once"
s=$d/lease.once
bl=/sys/class/backlight/panel0-backlight/bl_power
dpms=/sys/class/drm/card0-DSI-1/dpms
end_b=
now(){ read -r t rest < /proc/uptime; printf '%s\n' "${t%%.*}"; }
probe(){ "$d/probe.sh" "$1" "$epoch" > "$s/$1.log" 2>&1 && grep -qx "R50_OK action=$1 epoch=$epoch page=0 esd=reg_read" "$s/$1.log"; }
wait_request(){
    phase=$1; due=$2; key=$3
    echo "$due" > "$s/$phase.tmp"; mv "$s/$phase.tmp" "$s/$phase.due"
    echo "READY $phase at=$(now) due=$due"
    while [ "$(now)" -lt "$due" ]; do
        if [ -f "$s/$key" ] && [ "$(cat "$s/$key")" = "$epoch" ]; then
            echo "CLOSE $phase request at=$(now)"; return 0
        fi
        sleep .25
    done
    echo "CLOSE $phase deadline at=$(now)"; return 1
}
finish(){
    rc=$?; trap - EXIT
    if [ "$rc" != 0 ]; then
        echo "HOLD rc=$rc at=$(now); no automatic retry"
        sleep_panel "${end_b:-$(($(now)+12))}" || :
        touch "$s/hold"
    fi
    exit "$rc"
}
sleep_panel(){
    end=$1
    if mkdir -m700 "$s/sleep.once" 2>/dev/null; then
        if timeout 3 input keyevent KEYCODE_SLEEP; then echo SLEEP_SENT; else echo SLEEP_STATUS_UNCERTAIN; fi
        while [ "$(now)" -lt "$end" ]; do
            if [ "$(timeout 1 cat "$dpms")" = Off ] && [ "$(timeout 1 cat "$bl")" = 4 ]; then
                stamp=$(now)
                if [ "$stamp" -lt "$end" ]; then
                    echo "OFF_VERIFIED at=$stamp limit=$end"; touch "$s/sleep.once/off"
                    return 0
                fi
                break
            fi
            sleep .25
        done
        echo "OFF_UNVERIFIED_BY_DEADLINE at=$(now) limit=$end"
        touch "$s/sleep.once/unverified"
        return 1
    fi
    # The cutoff watcher may own off verification. Don't race another SLEEP.
    while [ "$(now)" -lt "$end" ] && [ ! -f "$s/sleep.once/off" ] && [ ! -f "$s/sleep.once/unverified" ]; do sleep .25; done
    [ -f "$s/sleep.once/off" ]
}
trap finish EXIT
probe enter
if wait_request DRY "$(($(now)+5))" unused; then exit 5; fi
probe dry-revert; echo DRY_RETURN_VERIFIED
if wait_request A "$(($(now)+250))" go && [ ! -e "$s/abort" ]; then
    start_b=$(now)
    end_b=$((start_b+165))
    echo "B_BUDGET at=$start_b max_end=$end_b"
    cutoff=$((start_b+150))
    (
        while [ "$(now)" -lt "$cutoff" ]; do
            [ ! -f "$s/reverted" ] && [ ! -f "$s/hold" ] || exit 0
            sleep .5
        done
        if [ ! -f "$s/reverted" ] && [ ! -f "$s/hold" ]; then
            echo "B_FAILSAFE_SLEEP at=$(now)"; sleep_panel "$end_b" || :
        fi
    ) &
    watcher=$!
    probe candidate
    # Stop acquisition at +125. If no reversal proof by +150, prioritize
    # screen sleep with local independent Off verification before +165.
    wait_request B "$((start_b+125))" return || :
    probe revert
    touch "$s/reverted"
    wait "$watcher"
    [ ! -e "$s/sleep.once" ] || exit 9
    echo "B_REVERT_VERIFIED at=$(now)"
    if [ ! -e "$s/abort" ]; then
        wait_request R "$(($(now)+120))" finish || :
    fi
fi
probe stock; probe stock-check; echo "STOCK_VERIFIED at=$(now)"; touch "$s/done"
