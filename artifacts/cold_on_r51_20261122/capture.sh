#!/system/bin/sh
# R51 local trace owner; no settings, screen or panel writes here.
set -eu -o pipefail
umask 077
P=/data/adb/legion-r51-trace
T=/sys/kernel/tracing
G=legion_r51
I=$T/instances/$G
made=0 probes= reader=
no_match(){ if grep "$@"; then return 1; else [ "$?" = 1 ]; fi; }
[ "$(id -u)" = 0 ] && [ "$0" = "$P/capture.sh" ] && [ "$(stat -c '%u:%a' "$P")" = 0:700 ] || exit 2
[ "$(getenforce)" = Enforcing ] && [ "$(getprop ro.boot.hardware.sku)" = XT2611-1 ] || exit 2
[ "$(getprop ro.build.display.id)" = W3WWS36.65-64-4-1 ] || exit 2
[ "$(cat /sys/class/drm/card0-DSI-1/panelId)" = 0x00000000000000d2 ] || exit 2
printf '%s\n' '1bec69faec736e7288f38e4cb83314c37c60d33e6b383213316fd880aa0b1804  /vendor/lib/modules/msm_drm.ko' | sha256sum -c -s || exit 2

cleanup(){
    rc=$? complete=0; trap - EXIT; trap '' HUP INT TERM
    if [ "$made" = 1 ]; then
        if [ -n "$reader" ]; then
            printf 'R51 CLOSE_FENCE\n' > "$I/trace_marker" || rc=1
            printf '0\n' > "$I/tracing_on" || rc=1
            for n in 1 2 3 4 5 6 7 8 9 10; do
                if grep -Eq ': (tracing_mark_write|print): R51 CLOSE_FENCE$' "$P/trace"; then complete=1; break; fi
                sleep .1
            done
            kill "$reader" 2>/dev/null || :; wait "$reader" 2>/dev/null || :
            [ "$complete" = 1 ] || rc=1
            health final > "$P/health" || rc=1
        else
            printf '0\n' > "$I/tracing_on" || rc=1
        fi
        rmdir "$I" || rc=1
        for p in $probes; do printf '%s\n' "-:$G/$p" >> "$T/kprobe_events" || rc=1; done
        [ ! -e "$I" ] && no_match -Fq "$G/" "$T/kprobe_events" && no_match -Eq '^[[:space:]]*r51_' "$T/kprobe_profile" || rc=1
    fi
    printf 'TRACE_CLEANUP rc=%s complete=%s\n' "$rc" "$complete" > "$P/done.tmp"
    mv "$P/done.tmp" "$P/done"
    exit "$rc"
}

health(){
    for stats in "$I"/per_cpu/cpu*/stats; do
        cpu=${stats%/stats}; printf '%s\n' "${cpu##*/}" || return 1
        cat "$stats" || return 1
    done
    awk '$1 ~ /^r51_/ {print "PROBE", $1, $2, $3}' "$T/kprobe_profile" || return 1
    printf 'HEALTH %s ONLINE %s\n' "$1" "$(cat /sys/devices/system/cpu/online)"
}

add(){
    printf '%s\n' "$2" >> "$T/kprobe_events"
    probes="$1 $probes"
    printf '1\n' > "$I/events/$G/$1/enable"
}

case "${1-}" in
    --health) [ -f "$P/ready" ] && [ ! -e "$P/done" ] && [ "$(cat "$I/tracing_on")" = 1 ] || exit 2
              health live; exit $? ;;
    '') ;;
    *) exit 2 ;;
esac
[ ! -e "$I" ] && [ ! -L "$I" ] && no_match -Fq "$G/" "$T/kprobe_events" && no_match -Eq '^[[:space:]]*r51_' "$T/kprobe_profile" || exit 2
mkdir -m700 "$P/owner.once"
trap cleanup EXIT
trap 'exit 30' HUP INT TERM
mkdir "$I"; made=1
printf '0\n' > "$I/tracing_on"
printf 'mono\n' > "$I/trace_clock"
printf '256\n' > "$I/buffer_size_kb"
[ "$(cat "$I/current_tracer")" = nop ]
# ARM64 args from the exact module: display+288 -> panel+1432 -> mode.
# Mode refresh +44, flags +164; mipi_dsi_msg type +1/len +8/buf +16.
# Bytes beyond tx_len are never interpreted. Four bytes are enough to identify
# selectors and the selected fingerprints; this is not full-payload capture.
MSG='type=+1($arg2):x8 len=+8($arg2):u64 a=+0(+16($arg2)):x8 b=+1(+16($arg2)):x8 c=+2(+16($arg2)):x8 d=+3(+16($arg2)):x8'
PANEL='fps=+44(+1432($arg1)):u32 flags=+164(+1432($arg1)):x32'
DISPLAY='fps=+44(+1432(+288($arg1))):u32 flags=+164(+1432(+288($arg1))):x32'
add r51_wire "p:$G/r51_wire msm_drm:dsi_host_transfer_sub $MSG"
add r51_wire_ret "r64:$G/r51_wire_ret msm_drm:dsi_host_transfer_sub rc=\$retval:s32"
add r51_ctrl "p:$G/r51_ctrl msm_drm:dsi_ctrl_cmd_transfer $MSG"
add r51_ctrl_ret "r64:$G/r51_ctrl_ret msm_drm:dsi_ctrl_cmd_transfer rc=\$retval:s32"
add r51_hfi "p:$G/r51_hfi msm_drm:dsi_hfi_host_transfer_sub"
add r51_setmode "p:$G/r51_setmode msm_drm:dsi_display_set_mode request=+44(\$arg2):u32 reqflags=+164(\$arg2):x32 $DISPLAY"
add r51_setmode_ret "r64:$G/r51_setmode_ret msm_drm:dsi_display_set_mode rc=\$retval:s32"
add r51_display "p:$G/r51_display msm_drm:dsi_display_enable $DISPLAY"
add r51_enable "p:$G/r51_enable msm_drm:dsi_panel_enable $PANEL"
add r51_disable "p:$G/r51_disable msm_drm:dsi_panel_disable"
add r51_nolp "p:$G/r51_nolp msm_drm:dsi_panel_set_nolp"
add r51_switch "p:$G/r51_switch msm_drm:dsi_panel_switch $PANEL"
add r51_set "p:$G/r51_set msm_drm:dsi_panel_tx_cmd_set kind=\$arg2:u32 $PANEL"
add r51_set_ret "r64:$G/r51_set_ret msm_drm:dsi_panel_tx_cmd_set rc=\$retval:s32"
health initial > "$P/initial-health"
cat "$I/trace_pipe" > "$P/trace" & reader=$!
printf '1\n' > "$I/tracing_on"
printf 'R51 OPEN\n' > "$I/trace_marker"
touch "$P/ready"
read -r n rest < /proc/uptime; due=$((${n%%.*}+540))
while :; do
    read -r n rest < /proc/uptime
    [ ! -e "$P/close" ] && [ "${n%%.*}" -lt "$due" ] || break
    sleep .25
done
