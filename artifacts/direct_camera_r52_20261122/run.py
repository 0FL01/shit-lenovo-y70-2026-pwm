#!/usr/bin/env python3
"""R52 bounded experiment. Reuses R50 transport, RAW/state gates and transfer."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import shlex
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from direct_camera_r50_20261122.run import (Bench, PRIVATE, BL, DRM, ESD, HOME, HTML, PATH_RE, Stop,
                                           OpticalError, WindowTime, b64, need)
from build_probe import D, build, lease

S = D+'/lease.once'
PILOT = 120
CAMERA_WINDOW_GUARD = r'''set -eu
deadline=$1; runtime=$2; script=$3; count=$4
read -r now rest < /proc/uptime
[ "$((${now%%.*}+runtime+2))" -lt "$deadline" ] || exit 4
exec timeout -k 1 "$runtime" /system/bin/sh -c "$script" r52 "$count"
'''


class R52(Bench):
    def __init__(self, archive):
        super().__init__(archive)
        self.roi = (450, 1070, 465, 510)  # qualified on fresh stock; fallback is stock-only
        self.sleep_sent = self.wake_pending = False

    def preflight(self):
        self.recon()
        self.root('set -eu; for x in '+D+' /data/adb/legion-r50-probe /data/adb/legion-r51-trace; do '
                  'test ! -e "$x" && test ! -L "$x" || exit 2; done; test ! -e /sys/kernel/tracing/instances/legion_r51',
                  'stage-absence')
        self.save('original-settings.json', json.dumps(self.orig_keys)+'\n')

    def stage(self):
        # If an unexpected stage exists mkdir fails; no replacement or deletion.
        self.root(f'umask 077; test ! -L {D} && mkdir -m 700 {D}', 'mkdir-r52')
        self.staged = True
        self.root(f'mkdir -m 700 {D}/audit', 'mkdir-audit')
        for name, text in (('probe.sh',build()), ('lease.sh',lease())):
            dest = f'{D}/{name}'
            self.save(name,text)
            self.root(f'umask 077; set -e -C; printf %s {b64(text.encode())} | base64 -d > {dest}; chmod 700 {dest}', 'upload-'+name)
            need(self.root(f'test "$(stat -c %u:%a:%h {dest})" = 0:700:1 && cat {dest}', 'exact-'+name, raw=True)[1]==text.encode(),
                 'on-device executable differs byte for byte')
        self.audit('opening')

    def audit(self, label):
        d=D+'/audit'
        code=(f'set -eu; if grep -Fq " {D}/" /proc/self/mountinfo; then exit 2; else test "$?" = 1 || exit 2; fi; '
              f'mount -o rprivate none /; mount -t debugfs -o nosuid,nodev,noexec debugfs {d}; '
              f'trap "umount {d}" EXIT; tr -d "\\000" < {d}/{ESD}')
        val=self.root('unshare -m /system/bin/sh -c '+shlex.quote(code),'audit-'+label)[1]
        need(val=='reg_read','independent ESD not reg_read')
        self.save(label+'.audit',val+'\n')

    def proof(self, action, *, direct=False, label=None):
        need(action in ('enter','dry-revert','candidate','revert','stock','stock-check','recover-stock'), 'unsupported proof')
        need(not direct or action in ('stock-check','recover-stock'),'only stock verification can run from host')
        cmd = f'{D}/probe.sh {action} {self.epoch}' if direct else f'cat {S}/{action}.log'
        text = self.root(cmd,'proof-'+action,43 if direct else 12)[1]
        self.save((label or action)+'.native',text+'\n')
        need(f'R52_OK action={action} epoch={self.epoch} page=0 esd=reg_read' in text.splitlines(),
             'native route not proved: '+action)

    def rest(self, slot, minimum):
        if slot=='S':
            return
        need(slot in ('A','B','R'),'unknown lease slot')
        rc,o=self.root(f'''set -eu
test ! -e {S}/hold && test ! -e {S}/done || exit 3
read -r now rem < /proc/uptime; due=$(cat {S}/{slot}.due)
printf '%s\\n' "$((due-${{now%%.*}}))"
''','time-'+slot,ok=(0,3))
        need(rc==0 and re.fullmatch(r'-?\d+',o),'lease HOLD/done or invalid deadline')
        secs=int(o)
        if secs<minimum:
            raise WindowTime(f'{slot}: {secs}s left, need {minimum}s')
        return secs

    def mark(self, key):
        need(key in ('go','return','finish'),'unsupported lease request')
        self.root(f'umask 077; set -C; printf "%s\\n" {self.epoch} > {S}/{key}','request-'+key)
        self.log('REQUEST '+key)

    def wait(self, key, secs):
        need(key in ('A.due','B.due','R.due','done'),'unsupported lease receipt path')
        return self.root(f'''i=0; while [ "$i" -lt {secs} ]; do
    test ! -f {S}/hold || exit 3
    test ! -f {S}/{key} || exit 0
    sleep 1; i=$((i+1))
done; exit 4''','wait-'+key,secs+8,ok=(0,3,4))[0]

    def launch(self):
        self.owner=True
        self.root(f'''set -eu; umask 077
test ! -e {S} && test ! -e {D}/worker.log || exit 3
setsid {D}/lease.sh {self.epoch} </dev/null >{D}/worker.log 2>&1 &''','launch-lease')
        need(self.wait('A.due',65)==0,'A lease not proved')
        self.proof('enter'); self.proof('dry-revert')

    def off(self):
        epoch,state=self.power()
        need(state in ('Asleep','Dozing'),'sleep not independently admitted')
        status=self.root(f'cat {DRM}/dpms {BL}/bl_power {BL}/brightness; getenforce','off-native')[1].splitlines()
        need(status==['Off','4','0','Enforcing'],'physical OFF and BL0 not proved')
        disp=self.t('timeout 4 dumpsys display','off-display')
        need(re.findall(r'^\s*mCommittedState=(\w+)',disp,re.M)==['OFF'] and self.power()==(epoch,state), 'Android display OFF not stable')
        return epoch

    def sleep(self):
        need(not self.sleep_sent and not self.wake_pending,'prior sleep/wake outcome uncertain')
        old,state=self.power()
        need(state=='Awake','not Awake before requested SLEEP')
        self.sleep_sent=True
        self.t('input keyevent KEYCODE_SLEEP','r52-sleep')
        time.sleep(2.5)
        need(self.off()==old,'sleep epoch changed')
        return old

    def resume(self, old):
        need(not self.wake_pending and self.off()==old,'not OFF in expected wake epoch')
        self.wake_pending=True
        self.wake(old)
        self.wake_pending=False
        self.sleep_sent=False

    def execute(self):
        if self.asfound_dim:
            self.t('input keyevent KEYCODE_SHIFT_LEFT','undim')
            time.sleep(1.5)
        self.target_state('admission',bl=6692,active=True,regular=False)
        self.stage(); self.camera_start()
        self.settings_touched=True
        self.t('set -e; settings put system min_refresh_rate 120.0; settings put system peak_refresh_rate 120.0','force-120')
        time.sleep(1.4)
        need(self.keys()[2:4]==('120.0','120.0'),'fixed 120 request not verified')
        self.target_state('force-120',bl=6692,active=True)
        self.applier_touched=True
        need(self.panel('stop')=='stopped: stock registers verified' and
             self.panel('status').splitlines()==['inactive','stopped: stock registers verified'],'known applier did not verify stop')
        self.stop_verified=True
        self.resume(self.sleep())
        self.scene(255); self.setbl(512)
        self.target_state('stock-entry',bl=512,rgb=255)
        self.direct_probe_uncertain=True
        self.proof('stock-check',direct=True,label='initial-stock')
        self.direct_probe_uncertain=False
        self.white_black('S')
        self.freeze_roi()
        self.qualify_reference('S')
        self.scene(255)
        self.launch()
        self.white_black('A',pilot=True)
        a=self.qualify_reference('A')
        pilot_a=self.sample(f'cal_Ap{PILOT}_25000',25000000,False)
        self.log(f'RAW_PILOT_A RGB={PILOT} grossDN={pilot_a:.4f}')
        need(self.keys()[2:4]==('120.0','120.0'),'fixed rates drifted before arming B')
        self.rest('A',16); self.mark('go')
        need(self.wait('B.due',46)==0,'candidate did not complete reliable native I/O/readback')
        self.proof('candidate')
        self.capture_b_then_return(a)

    def white_black(self, slot, *, pilot=False):
        n=3 if slot=='S' else 4
        self.window(f'day_{slot}_4000',slot,4000000,255,n)
        self.window(f'cal_{slot}_25000',slot,25000000,255,3)
        if pilot:
            self.window(f'cal_Ap{PILOT}_25000','A',25000000,PILOT,2)
        self.window(f'black_{slot}_25000',slot,25000000,0,2)

    def qualify_reference(self, slot):
        self.sample(f'day_{slot}_4000',4000000,True)
        net=self.sample(f'cal_{slot}_25000',25000000,True)-self.sample(f'black_{slot}_25000',25000000,False)
        need(net>=20,'white net reference not above signal floor')
        return net

    def capture_b_then_return(self, a):
        try:
            self.capture_b(a)
        except (WindowTime,OpticalError) as exc:
            self.log(f'B_OPTICS_INCOMPLETE {exc}; retain same-wake optical return if verified')
        self.mark('return')
        need(self.wait('R.due',48)==0,'reversal did not admit optical return')
        self.proof('revert'); self.audit('reverted')
        self.white_black('R')
        self.mark('finish')

    def b_window(self, label, ns, rgb, count):
        # Map the target-local remaining interval to a *conservative* camera
        # uptime deadline. If either RPC or the launch runs slowly, the camera
        # itself refuses the shutter instead of relying on host-side timeout.
        began=time.monotonic()
        self.scene(rgb); self.expo(ns)
        self.target_state(label+'-pre',bl=512,rgb=rgb)
        start=time.monotonic()
        due=start+self.rest('B',1)-1
        v=self.c('cut -d " " -f 1 /proc/uptime','camera-uptime')
        if not re.fullmatch(r'\d+\.\d+',v):
            raise OpticalError('camera uptime not parseable')
        deadline=math.floor(float(v)+due-time.monotonic()-1)
        runtime=8*count
        if deadline<=float(v)+runtime+3:
            raise WindowTime(f'{label}: insufficient time for complete timed {count}-release burst')
        script=(PRIVATE/'direct-r47-20261121'/'burst.sh').read_text()
        cmd='sh -c '+shlex.quote(CAMERA_WINDOW_GUARD)+' guard '+shlex.join([str(deadline),str(runtime),script,str(count)])
        text=self.c(cmd,label+'-burst',runtime+8)
        self.save(label+'.burst',text+'\n')
        lines=[x.split() for x in text.splitlines()]
        if len(lines)!=count:
            raise OpticalError(f'{label}: partial releases')
        keys=[]
        for i,line in enumerate(lines,1):
            if (len(line)!=2 or not line[0].isdigit() or not PATH_RE.fullmatch(line[1]) or
                not 1_000_000<int(line[0])<=35_000_000 or line[1] in self.seen):
                raise OpticalError(f'{label}: invalid or duplicate release')
            size,path=line; key=f'{label}__{i}'
            self.seen.add(path); self.queue[key]=(int(size),path); keys.append(key)
        self.save('queue.json',json.dumps(self.queue,indent=2))
        if self.expns()!=ns:
            raise OpticalError(f'{label}: shutter changed')
        self.target_state(label+'-post',bl=512,rgb=rgb)
        self.rest('B',1)
        self.bound[label]=dict(slot='B',epoch=self.epoch,code=rgb,ns=ns,frames=keys,elapsed=round(time.monotonic()-began,3))
        self.save('windows.json',json.dumps(self.bound,indent=2))
        self.log(f'BOUND {label} RGB={rgb} ns={ns} n={count} seconds={self.bound[label]["elapsed"]}')

    @staticmethod
    def fit(code, signal, target):
        if signal<=2:
            return 255  # low-signal pilot: treat white as a bounded possibility, not a match
        before=((code/255+.055)/1.055)**2.4
        return min(255,max(16,round(255*(1.055*(before*target/signal)**(1/2.4)-.055))))

    def capture_b(self, a):
        self.rest('B',26)
        self.b_window('black_B_25000',25000000,0,2)
        dark=self.sample('black_B_25000',25000000,False)
        code=PILOT
        for trial in range(2):
            self.rest('B',58)
            label=f'cal_Bp{code}_25000'
            self.b_window(label,25000000,code,1)
            net=self.sample(label,25000000,False)-dark
            self.log(f'RAW_PILOT_B RGB={code} netDN={net:.4f} vsAwhite={100*(net/a-1):+.2f}%')
            if abs(net/a-1)<=.05:
                break
            fitted=self.fit(code,net,a)
            if fitted==code or f'cal_Bp{fitted}_25000' in self.bound:
                break
            code=fitted
            if trial==1 or self.rest('B',1)<77:
                break  # collect the estimated final code; only the actual RAW can qualify it
        self.rest('B',49)
        self.b_window(f'cal_Bg{code}_25000',25000000,code,3)
        self.rest('B',26)
        self.b_window(f'day_Bg{code}_4000',4000000,code,3)

    def stock_after_failure(self, reason):
        need(self.pin()==self.boot and self.panel('status').splitlines()==['inactive','stopped: stock registers verified'],
             'old boot/applier not confirmed inactive')
        self.audit(reason+'-pre')
        self.resume(self.off())  # owner already requested SLEEP; proof is independent
        self.setbl(512)
        # Only prior stock seal from the current boot admits read-only recovery.
        self.proof('recover-stock',direct=True)
        self.audit(reason+'-post')
        self.log('NATIVE_HOLD_RECOVERED via verified OFF and one fresh WAKE; no candidate/revert retry')

    def owner_stock(self):
        if not self.owner:
            return
        _,state=self.root(f'''set -eu
if [ -e {S}/done ]; then echo done; elif [ -e {S}/hold ]; then echo hold; else
    umask 077; set -C
    for key in abort go return finish; do [ -e {S}/$key ] || printf "%s\\n" {self.epoch} > {S}/$key; done
    echo closing
fi''','owner-close')
        rc=self.wait('done',105) if state=='closing' else 3 if state=='hold' else 0 if state=='done' else 4
        self.save('worker.log',self.root(f'cat {D}/worker.log','worker-log')[1]+'\n')
        for name in ('enter','dry-revert','candidate','revert','stock','stock-check'):
            src=f'{S}/{name}.log'
            value=self.root(f'if [ -f {src} ]; then cat {src}; fi','collect-'+name)[1]
            if value:
                self.save('owner-'+name+'.native',value+'\n')
        for name in ('candidate','revert'):
            src=f'{D}/{name}.once/io.log'
            value=self.root(f'if [ -f {src} ]; then cat {src}; fi','collect-journal-'+name)[1]
            if value:
                self.save(name+'.journal',value+'\n')
        if rc==3:
            self.stock_after_failure('hold')
        else:
            need(rc==0,'owner not proved stopped; do not wake/restart')
            self.proof('stock'); self.proof('stock-check'); self.audit('finalstock')

    def restore_target(self):
        if not (self.settings_touched or self.staged):
            return
        need(not self.wake_pending,'prior WAKE not proved; no SLEEP/START/WAKE retry')
        self.owner_stock()
        if self.applier_touched:
            need(self.stop_verified,'initial stop not verified; do not restart')
        if self.direct_probe_uncertain:
            # An uncertain selector/readback must not be followed by a data write
            # or blind reuse of the same wake. Recovery is a new stock observation.
            self.audit('early-failure-guard')
            self.resume(self.sleep())
            self.setbl(512)
            rc=self.root(f'test -f {D}/stock.epoch','initial-seal',ok=(0,1))[0]
            self.proof('recover-stock' if rc==0 else 'stock-check',direct=True,label='cold-verified-stock')
            self.audit('early-recovered')
        if self.settings_touched:
            for _ in range(5):
                if HTML not in self.top():
                    break
                self.t('input keyevent KEYCODE_BACK','leave-owned-html'); time.sleep(.45)
            need(HOME in self.top(),'original Settings not observed')
            self.t(f'cmd display set-brightness {self.orig_float}','restore-android-BL')
            self.t('set -e; settings put system min_refresh_rate 120.0; settings put system peak_refresh_rate 0','restore-rate')
            self.setbl(6692)
            need(self.keys()==self.orig_keys,'original Settings not restored')
        if self.applier_touched:
            need(self.pin()==self.boot and self.panel('status').splitlines()==['inactive','stopped: stock registers verified'],
                 'restore identity or old applier stop changed')
            old=self.sleep() if self.power()[1]=='Awake' else self.off()
            need(self.off()==old,'physical OFF before START not held')
            self.panel('start'); self.resume(old)
            for _ in range(10):
                if self.panel('status').splitlines()==['running',f'active: verified wake={self.epoch}']:
                    break
                time.sleep(.8)
            self.target_state('restored',bl=6692,active=True,regular=False,allow_dim=True)
            self.audit('restored')
            need(self.keys()==self.orig_keys,'final Settings differ')
            self.log('R52_RETURN verified original Settings and applier on new wake')
        if self.staged:
            self.unstage()

    def unstage(self):
        files=('probe.sh lease.sh core.tx stock.epoch worker.log candidate.once/io.log candidate.once/observed '
               'revert.once/io.log revert.once/observed lease.once/done lease.once/hold lease.once/abort lease.once/go '
               'lease.once/return lease.once/finish lease.once/reverted lease.once/sleep.once/off '
               'lease.once/sleep.once/unverified lease.once/DRY.due lease.once/A.due lease.once/B.due lease.once/R.due lease.once/B.tx_before '
               'lease.once/enter.log lease.once/dry-revert.log lease.once/candidate.log lease.once/revert.log '
               'lease.once/stock.log lease.once/stock-check.log')
        dirs='candidate.once revert.once lease.once/sleep.once lease.once audit debugfs'
        self.root(f'''set -eu; cd {D}; test "$(stat -c %u:%a .)" = 0:700
if grep -Fq " {D}/" /proc/self/mountinfo; then exit 2; else test "$?" = 1 || exit 2; fi
test -z "$(find . -type l)"; n=1
for x in {files}; do if [ -e "$x" ]; then test -f "$x" && test "$(stat -c %u:%h "$x")" = 0:1 || exit 3; n=$((n+1)); fi; done
for x in {dirs}; do if [ -e "$x" ]; then test -d "$x" && test "$(stat -c %u:%a "$x")" = 0:700 || exit 3; n=$((n+1)); fi; done
test "$(find . | wc -l)" -eq "$n"
for x in {files}; do [ ! -e "$x" ] || rm "$x"; done
for x in {dirs}; do [ ! -e "$x" ] || rmdir "$x"; done
cd /; rmdir {D}; test ! -e {D}
''','unstage')
        self.log('R52_STAGING_REMOVED')


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    mode=ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--run',action='store_true'); mode.add_argument('--recon',action='store_true')
    a=ap.parse_args(); os.umask(0o077)
    if a.recon:
        R52(None).preflight(); return
    p=PRIVATE/'direct-r52-20261122'
    need(PRIVATE.stat().st_mode & 0o777 == 0o700,'private archive permission')
    p.mkdir(mode=0o700); (p/'frames').mkdir(mode=0o700)
    bench=R52(p); bench.preflight()
    try:
        bench.execute()
    finally:
        bench.restore()


if __name__=='__main__':
    try:
        main()
    except (Stop,ValueError,OSError) as exc:
        sys.exit(f'R52 stopped: {exc}')
