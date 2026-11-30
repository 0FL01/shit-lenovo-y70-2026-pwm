#!/usr/bin/env python3
"""Render R52 from the verified R49 probe and R50 local lease, without edits to either."""
import argparse
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

ART = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ART))
from direct_camera_r49_20261121 import build_probe as r49

D = '/data/adb/legion-r52-probe'
# Keep the ESD supervisor OUTSIDE this gate. An expired or interrupted dispatch
# is an unproved attempt, not a reason to start another DSI transaction.
TX_GUARD = r'''set -eu
d=$1 out=$2
limit=$(cat "$d/lease.once/B.tx_before")
case "$limit" in ''|*[!0-9]*) exit 6;; esac
[ ! -e "$d/lease.once/sleep.once" ] || exit 6
read -r now rest < /proc/uptime
[ "${now%%.*}" -lt "$limit" ] || exit 6
exec dd if="$d/core.tx" of="$out" bs=4096 count=1 conv=notrunc status=none
'''


def replace_once(src, before, after):
    r49.require(src.count(before)==1, f'pinned scaffold fragment changed: {before!r}')
    return src.replace(before, after)


def build():
    out = r49.build()  # pinned inputs, packet/journal/ESD/native qualification replays
    for old, new, count in (
        ('/data/adb/legion-r49-probe',D,3), ('R49_OK','R52_OK',1),
        ('write_9e','write_80',3),
        ('    ready "$1" && stock_off && [ "$(cat "$BL/brightness")" = 512 ] && hwc_120',
         '    [ "$(getenforce)" = Enforcing ] && ready "$1" && stock_off && [ "$(cat "$BL/brightness")" = 512 ] && hwc_120',2),
    ):
        r49.require(out.count(old)==count, f'scaffold multiplicity changed: {old}')
        out = out.replace(old,new)
    for old, new in (
        ('$PAGE 0x24 0x39 0 0 0 0 0 2 0x9E $1 $PAGE 0x00', '$PAGE 0x23 0x39 0 0 0 0 0 2 0x80 $1 $PAGE 0x00'),
        ('TX_OK 24:9E=', 'TX_OK 23:80='),
        ('        a9=$(read_reg 0x23 1 0xA9 | octets 1) &&',
         '        aa=$(read_reg 0x23 1 0xAA | octets 1) &&\n        a9=$(read_reg 0x23 1 0xA9 | octets 1) &&'),
        ('9E=%s A9=%s', '9E=%s AA=%s A9=%s'),
        ('"$low" "$a9"', '"$low" "$aa" "$a9"'),
        ('case "$1/$low/$a9/$d9/$r80/$c1" in', 'case "$1/$low/$aa/$a9/$d9/$r80/$c1" in'),
        ('stock/11/0e/0e/50/0002be|A/11/8e/8e/90/000010|B/91/8e/8e/90/??????)',
         'stock/11/11/0e/0e/50/0002be|A/11/11/8e/8e/90/000010|B/11/11/8e/8e/10/??????|R/11/11/8e/8e/90/??????)'),
        ('checkA|dry-revert) before=A; after= ;;',
         'checkA)    before=A; [ ! -d "$DIR/revert.once" ] || before=R; after= ;;\n    dry-revert) before=A; after= ;;'),
        ('revert)      before=B; after=A ;;', 'revert)      before=B; after=R ;;'),
        ('stock)       before=A; after=stock ;;',
         'stock)       before=A; [ ! -d "$DIR/revert.once" ] || before=R; after=stock ;;'),
        ('candidate) write_80 0x91 ;;', 'candidate) write_80 0x10 ;;'),
        ('revert)    write_80 0x11 ;;', 'revert)    write_80 0x90 ;;'),
    ):
        out = replace_once(out,old,new)
    ordinary = '''write_80() {
    param_packets "$1" > "$DIR/core.tx" && panel_on || return 1
    if ! dd if="$DIR/core.tx" of="$DSI/tx_cmd" bs=4096 count=1 conv=notrunc status=none || ! tx_ok; then'''
    timed = '''write_80() {
    param_packets "$1" > "$DIR/core.tx" && panel_on || return 1
    if ! timeout --foreground -k 1 4 /system/bin/sh -c '''+shlex.quote(TX_GUARD)+''' guard "$DIR" "$DSI/tx_cmd" || ! tx_ok; then'''
    out = replace_once(out,ordinary,timed)
    check(out)
    return out


def lease():
    src = (ART/'direct_camera_r50_20261122'/'lease.sh').read_text()
    for before, after in (
            ('/data/adb/legion-r50-probe',D), ('R50_OK','R52_OK'),
            ('[ "$(timeout 1 cat "$bl")" = 4 ]',
             '[ "$(timeout 1 cat "$bl")" = 4 ] && [ "$(timeout 1 cat "${bl%/*}/brightness")" = 0 ]'),
            ('    cutoff=$((start_b+150))',
             '    cutoff=$((start_b+150))\n    printf \'%s\\n\' "$((start_b+140))" > "$s/B.tx_before"'),
            ('    echo "B_REVERT_VERIFIED at=$(now)"',
             '    echo "B_REVERT_VERIFIED at=$(now)"\n    end_b= # After proved reversal, a later stock fault has its own OFF proof window.')):
        src = replace_once(src,before,after)
    subprocess.run(['sh','-n'],input=src,text=True,check=True)
    return src


def check(script):
    subprocess.run(['sh','-n'],input=script,text=True,check=True)
    line, = (s for s in script.splitlines() if s.startswith('param_packets()'))
    page, = set(s for s in script.splitlines() if s.startswith('PAGE='))
    for byte in ('10','90'):
        out = r49.shell(f'{page}\n{line}\nparam_packets 0x{byte}').stdout
        wire = bytes(int(k,0) for k in out.split())
        r49.require(wire==bytes.fromhex(f'39000000000004ff5aa523 3900000000000280{byte} 39000000000004ff5aa500'),
                    'incorrect 31-byte candidate/revert')

    # Execute the emitted receipt + I/O routing, replacing only device operations.
    logic = script[script.index('octets() {'):script.index('} </dev/null',script.index('octets() {'))+len('} </dev/null')]
    mocks = r'''
qualified() { [ "$1" = 123 ]; }
read_reg() {
 case "$1/$2/$3" in
  0x24/1/0x9E) echo "${nine:-0x11}" ;; 0x23/1/0xAA) echo "${aa_in:-0x11}" ;;
  0x23/1/0xA9|0x24/1/0x9D) [ "$state" = stock ] && echo 0x0e || echo 0x8e ;;
  0x23/1/0x80) case "$state" in stock) echo 0x50;; B) echo "${b_read:-0x10}";; *) echo 0x90;; esac ;;
  0x23/3/0xC1) case "$state" in stock) echo 0x00 0x02 0xbe;; A) echo 0x00 0x00 0x10;; B) echo 0x00 0x01 0x78;; R) echo 0x00 0x02 0x01;; esac ;;
  0x00/2/0x52) echo "${dbv_in:-0x02 0x00}";; *) return 1;;
 esac
}
apply_core(){
 echo "WRITE core $*"
 case "$*" in '0x8e 0x8e 0x90') state=A;; '0x0e 0x0e 0x50') state=stock;; *) return 1;; esac
}
write_80(){
 echo "WRITE 80 $1"; [ "${ack:-0}" = 0 ] || return 6
 case "$1" in 0x10) state=B;; 0x90) state=R;; *) return 1;; esac
}
'''
    for action, cfg, rc, write, receipt in (
        ('candidate','state=A',0,'WRITE 80 0x10','profile=B'),
        ('candidate','state=A; b_read=0x50',5,'WRITE 80 0x10','80=50'),
        ('candidate','state=A; ack=6',6,'WRITE 80 0x10','profile=A'),
        ('candidate','state=A; nine=0x91',5,None,'9E=91'),
        ('candidate','state=A; aa_in=0x10',5,None,'AA=10'),
        ('candidate',"state=A; dbv_in='0x02 0x01'",5,None,'00:52=0201'),
        ('revert','state=B',0,'WRITE 80 0x90','profile=R'),
        ('revert','state=A',5,None,'profile=B'),
        ('revert','state=B; ack=6',6,'WRITE 80 0x90','profile=B'),
        ('recover-stock','state=stock',0,None,'profile=stock'),
        ('recover-stock','state=B',5,None,'profile=stock'),
        ('stock','state=A',0,'WRITE core 0x0e 0x0e 0x50','profile=stock'),
        ('stock','state=R; DIR=/not-an-r52-stage',5,None,'profile=A'),
    ):
        result = r49.shell(mocks+cfg+'\n'+logic,action,'123',check=False)
        writes = [s for s in result.stdout.splitlines() if s.startswith('WRITE ')]
        r49.require(result.returncode==rc and writes==([write] if write else []) and receipt in result.stdout,
                    f'bad replay {action}/{cfg}: {result.stdout}')
    # R route recognizes a completed revert journal (gated by R49 unchanged)
    # while admitting a different C1, preserving the optical A′ obligation.
    cache=Path.home()/'.cache/opencode-tmp/opencode'
    with TemporaryDirectory(dir=cache if cache.is_dir() else None) as tmp:
        path=Path(tmp)
        (path/'revert.once').mkdir()
        result = r49.shell(mocks+'state=R; DIR=$3\n'+logic,'stock','123',tmp)
        # Exercise the exact final dispatch body (not just the earlier I/O
        # qualification) with an advanced uptime and a watchdog handoff.
        owner=path/'lease.once'; owner.mkdir()
        (owner/'B.tx_before').write_text('140\n')
        out=path/'mock-wire'; (path/'core.tx').write_text('one-packet\n')
        for now, handoff, wanted in ((139,False,True),(140,False,False),(151,False,False),(139,True,False)):
            if handoff: (owner/'sleep.once').mkdir()
            out.unlink(missing_ok=True)
            moment=path/'uptime'; moment.write_text(f'{now}.15 0.00\n')
            p=subprocess.run(['sh','-c',TX_GUARD.replace('/proc/uptime',str(moment)),'guard',tmp,str(out)],
                             capture_output=True)
            r49.require((p.returncode==0 and out.is_file())==wanted, 'late or post-handoff native dispatch')
    r49.require('profile=R' in result.stdout and 'C1=000201' in result.stdout and 'WRITE core 0x0e' in result.stdout,
                'post-revert path lost C1 or stock route')


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--check',action='store_true'); a=ap.parse_args()
    output=build(); lease()
    if a.check:
        print('R52: R49 pins/lists/ESD/journal/wake, 31-byte 23:80, invariant/ACK/masked/C1/stock routes, R50 lease parse PASS')
    else:
        sys.stdout.write(output)
