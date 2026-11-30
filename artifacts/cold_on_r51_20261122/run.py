#!/usr/bin/env python3
"""Single R51 experiment; existing-socket transport, no raw DDIC command."""
import argparse
from hashlib import blake2b
import io
import json
import os
from pathlib import Path
import re
import shlex
from statistics import median
import sys
import time

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from direct_camera_r50_20261122.run import Bench, PRIVATE, DRM, BL, HTML, HOME, Stop, b64, need
from direct_camera_r42_20261121.measure import row_notch
from direct_camera_r42_20261121.geometry import read_native
from direct_camera_r48_20261121.field import qualify
from direct_camera_r48_20261121.measure import native_orientation
from decode import catalog, visible, read, health, prove_hot

P = '/data/adb/legion-r51-trace'
T = '/sys/kernel/tracing'
G = 'legion_r51'
I = f'{T}/instances/{G}'
PREF0 = 'User preferred display mode: 1440 3168 120.00001'
PREF24 = 'User preferred display mode: 1440 3168 24.000002'
AOD = ('doze_always_on', 'doze_enabled')
MODE = {120: 0, 24: 7}
ROI = (450, 1070, 465, 510)
NO_OWNED = 'stopped: no owned ready wake; no DDIC write'
NO_MATCH = 'no_match(){ if grep "$@"; then return 1; else [ "$?" = 1 ]; fi; }; '
TRACE_ABSENCE = (NO_MATCH + f'test ! -e {I} && test ! -L {I} && no_match -Fq {G}/ {T}/kprobe_events && '
                 f'no_match -Eq "^[[:space:]]*r51_" {T}/kprobe_profile || exit 2')


class R51(Bench):
    def __init__(self, archive):
        super().__init__(archive)
        self.staged51 = self.owner51 = self.aod_touched = self.rate_touched = self.pref_touched = False
        self.stopped = self.stop_requested = self.slept = False
        self.wake_pending = False
        self.examined = []
        self.windows51 = {}
        self.confirmed = {}
        self.modes = catalog()

    def prefs(self):
        lines = self.t('cmd display get-user-preferred-display-mode 0; cmd display get-user-preferred-display-mode', 'prefs').splitlines()
        need(len(lines)==2, 'invalid preference getter')
        return lines

    def aod(self):
        vals = self.t('; '.join(f'settings get secure {k}' for k in AOD), 'read-aod').splitlines()
        need(len(vals)==2 and all(x in ('null','0','1') for x in vals), 'invalid saved AOD')
        return vals

    def preflight(self):
        self.recon()  # fresh roles plus exact panel/driver/applier pins in the R50 transport
        self.orig_pref = self.prefs()
        self.orig_aod = self.aod()
        need(self.orig_pref == [PREF0, 'User preferred display mode: null'], 'starting display preference changed')
        script = f'''set -eu
test ! -e {P} && test ! -L {P} || exit 2
{TRACE_ABSENCE}
awk '{{print $3,$4}}' /proc/kallsyms | grep -E '^dsi_(host_transfer_sub|ctrl_cmd_transfer|hfi_host_transfer_sub|display_set_mode|display_enable|panel_enable|panel_disable|panel_tx_cmd_set|panel_switch|panel_set_nolp) \\[msm_drm\\]' | sort
'''
        lines = self.root(script, 'trace-admission')[1].splitlines()
        need(len(lines)==10 and len(set(lines))==10, 'probe symbols absent or ambiguous')
        self.save('baseline.json', json.dumps(dict(keys=self.orig_keys, aod=self.orig_aod, prefs=self.orig_pref), indent=2))
        self.log('R51_RECON_PASS two roles, existing protocol 41, module pin, safe settings and exact trace symbols')

    def stage(self):
        self.root(f'umask 077; mkdir -m700 {P} && mkdir -m700 {P}/audit', 'make-trace-stage')
        self.staged51 = True
        raw = (HERE/'capture.sh').read_bytes()
        self.root(f'umask 077; set -e -C; printf %s {b64(raw)} | base64 -d > {P}/capture.sh; chmod 700 {P}/capture.sh', 'stage-tracer')
        _, got = self.root(f'test "$(stat -c %u:%a:%h {P}/capture.sh)" = 0:700:1 && cat {P}/capture.sh', 'exact-script', raw=True)
        need(got == raw, 'uploaded tracer changed')
        self.esd('opening')
        self.owner51 = True
        self.root(f'umask 077; set -C; setsid {P}/capture.sh </dev/null >{P}/owner.log 2>&1 &', 'launch-local-tracer')
        rc,_ = self.root(f'i=0; while [ "$i" -lt 16 ]; do test ! -f {P}/ready || exit 0; test ! -f {P}/done || exit 3; sleep .5; i=$((i+1)); done; exit 4',
                         'trace-ready', 18, ok=(0,3,4))
        need(rc==0, 'local tracer failed to become ready')

    def esd(self, label):
        k = 'qcom,mdss_dsi_mot_boe_ili97701A_682_1440x3168_dsc_cmd_v4/esd_check_mode'
        code = (f'set -eu; {NO_MATCH} no_match -Fq " {P}/" /proc/self/mountinfo || exit 2; mount -o rprivate none /; '
                f'mount -t debugfs -o nosuid,nodev,noexec debugfs {P}/audit; trap "umount {P}/audit" EXIT; '
                f'tr -d "\\000" < {P}/audit/{k}')
        val = self.root('unshare -m /system/bin/sh -c ' + shlex.quote(code), 'esd-'+label)[1]
        self.save(label + '.audit', val+'\n')
        need(val=='reg_read', 'independent ESD not reg_read')

    def mark(self, label):
        need(re.fullmatch(r'[A-Z0-9_]+',label), 'unsafe marker')
        self.root(f'test ! -e {P}/done && printf "%s\\n" "R51 {label}" > {I}/trace_marker', 'mark-'+label)

    def snapshot(self, label, endpoint):
        # Read the drained regular file, never pause tracing by opening tracefs/trace.
        need(re.fullmatch(r'[A-Z0-9_]+',endpoint),'unsafe fence name')
        self.root(f'''for k in 1 2 3 4 5 6 7 8 9 10; do
    test ! -e {P}/done || exit 2
    if grep -Eq ': (tracing_mark_write|print): R51 {endpoint}$' {P}/trace; then exit 0; fi
    sleep .1
done
exit 3''','drain-'+label,8)
        self.save(label+'.trace', self.root(f'cat {P}/trace', 'trace-'+label, 18, raw=True)[1])
        counters=self.root(f'{P}/capture.sh --health','live-health-'+label,15)[1]
        self.save(label+'.health',counters+'\n')
        health(counters,'live')
        m,e=read((self.e/(label+'.trace')).read_text())
        need(endpoint in m,'live trace fence was not archived')
        return m,e

    def policy(self, label):
        sf = self.t('timeout 5 dumpsys SurfaceFlinger', label+'-sf', 10)
        disp = self.t('timeout 5 dumpsys display', label+'-display', 10)
        self.save(label+'.sf', sf+'\n'); self.save(label+'.display', disp+'\n')
        self.save(label+'.prefs', '\n'.join(self.prefs())+'\n')
        return sf, disp

    def on(self, tag, hz, color=None):
        start = self.power()
        need(start[1]=='Awake', 'screen not Awake')
        sf, disp = self.policy(tag)
        modes = re.findall(r'activeMode=\{id=\d+, hwcId=(\d+), [^}]*vsyncRate=(\d+\.\d+) Hz',sf)
        need(modes and set(modes)=={(str(MODE[hz]),f'{hz}.00')}, f'{tag}: wrong physical HWC mode')
        need('current dynamic_range: SDR' in sf.splitlines() and
             re.findall(r'^\s*mCommittedState=(\w+)', disp,re.M)==['ON'] and
             re.findall(r'^\s*mHbmMode=(\w+)', disp,re.M)==['off'], f'{tag}: not ON/SDR/HBM-off')
        v = self.root(f'cat {DRM}/dpms {BL}/bl_power {BL}/brightness {DRM}/panelDC; getenforce; timeout 3 content call --uri content://com.motorola.android.providers.settings/global --method GET_global --arg display_dc_mode_enabled', 'on-regs')[1]
        need(v.splitlines()==['On','0','6692','0','Enforcing','Result: Bundle[{value=0}]'], f'{tag}: not fixed BL/DC/Enforcing state')
        thermal=self.t('timeout 4 dumpsys thermalservice','thermal')
        need('Thermal Status: 0' in thermal.splitlines() and 'IsStatusOverride: false' in thermal.splitlines(),'thermal gate')
        if color is not None:
            need(self.stopped and self.panel('status').splitlines()==['inactive',NO_OWNED] and HTML in self.top(), 'lost optical ownership or scene')
            with Image.open(io.BytesIO(self.t('screencap -p','rgb',raw=True))) as im:
                w,h=im.size
                need(im.convert('RGB').crop((w//4,h//4,3*w//4,3*h//4)).getextrema()==((color,color),)*3,'wrong optical scene')
        need(self.power()==start, 'unstable wake')
        return start[0]

    def rate(self, hz):
        need(hz in MODE,'unapproved rate')
        self.rate_touched = True
        self.t(f'set -e; settings put system min_refresh_rate {hz}.0; settings put system peak_refresh_rate {hz}.0','rate-'+str(hz))
        time.sleep(2)
        need(self.keys()[2:4]==(f'{hz}.0',)*2, 'rate settings readback differed')

    def off(self):
        w, s = self.power()
        need(s in ('Asleep','Dozing'), f'OFF not qualified: Android={s}')
        v=self.root(f'cat {DRM}/dpms {BL}/bl_power {BL}/brightness; getenforce', 'off-native')[1]
        need(v.splitlines()==['Off','4','0','Enforcing'], 'OFF not qualified by connector/BL')
        disp=self.t('timeout 4 dumpsys display','off-display')
        need(re.findall(r'^\s*mCommittedState=(\w+)',disp,re.M)==['OFF'] and self.power()==(w,s),'Android display not stable OFF')
        return w

    def sleep_once(self):
        need(not self.slept and not self.wake_pending and self.power()[1]=='Awake','duplicate/unqualified SLEEP')
        self.slept=True
        self.t('input keyevent KEYCODE_SLEEP','r51-sleep')
        time.sleep(2.7)
        return self.off()

    def wake_once(self, old):
        need(self.slept and not self.wake_pending and self.off()==old, 'independent OFF no longer held before WAKE')
        self.wake_pending=True
        self.wake(old)  # one standard WAKE + new awake epoch gate
        self.slept=False
        self.wake_pending=False

    def round51(self, tag, *, control=None):
        self.mark(tag+'_PRE')
        if control:
            control()
        live = self.on(tag+'-pre',24)
        old=self.sleep_once()
        need(old==live, 'unexpected epoch changed into OFF')
        self.mark(tag+'_OFF')
        self.policy(tag+'-off')
        if not self.stopped:
            self.stop_requested=True
            need(self.panel('stop')==NO_OWNED and self.panel('status').splitlines()==['inactive',NO_OWNED],
                 'applier did not stop without a DDIC write')
            self.stopped=True
        self.mark(tag+'_WAKE')
        self.wake_once(old)
        time.sleep(1.0)
        self.policy(tag+'-awake')
        self.mark(tag+'_AFTER')
        m,e=self.snapshot(tag.lower(),tag+'_AFTER')
        outcome=visible(m,e,tag,self.modes)
        self.examined.append(tag)
        self.save(tag+'.decision.json', json.dumps(outcome,indent=2))
        self.log(f'R51 {tag}: {outcome["status"]} ON={outcome["on_fps"]}, observed {outcome["on_packets"]} ON packets, switches={outcome["switch"]}')
        return outcome

    def preferred24(self):
        _, disp = self.policy('before-preferred')
        need(re.search(r'ModeRecord\{mMode=\{id=\d+, width=1440, height=3168, fps=24\.000002,',disp), 'exact 24.000002 mode not enumerated')
        self.pref_touched=True
        self.t('cmd display set-user-preferred-display-mode 1440 3168 24.000002 0','prefer-24')
        time.sleep(2)
        need(self.prefs()==[PREF24,self.orig_pref[1]], '24 preference not adopted; no repeat wake')

    def optic(self, tag):
        for part,ns,rgb,n in (('short',312500,255,4),('flat',1250000,255,3),('dark',1250000,0,2)):
            label=f'{tag}_{part}'
            self.scene(rgb)
            self.expo(ns)
            old=self.on(label+'-pre',24,rgb)
            endpoint=label.upper()+'_BEGIN'
            self.mark(endpoint)
            m,e=self.snapshot(label+'-admit',endpoint)
            if tag=='HOT':
                prove_hot(m,e,self.modes,endpoint)
            else:
                need(visible(m,e,tag,self.modes,end=endpoint)['status']=='cold24', 'cold24 no longer holds before shutter')
            keys=self.burst(label,n)
            self.mark(label.upper()+'_END')
            need(self.expns()==ns and self.on(label+'-post',24,rgb)==old, 'optical bracket not held')
            self.windows51[label]=dict(keys=keys,ns=ns,rgb=rgb,wake=old)
            self.save('windows.json',json.dumps(self.windows51,indent=2))
        self.mark(tag+'_OPTICS')

    def explore(self):
        if self.asfound_dim:
            self.t('input keyevent KEYCODE_SHIFT_LEFT','undim')
            time.sleep(1.3)
        self.target_state('admission',bl=6692,active=True,regular=False)
        self.stage()
        self.aod_touched=True
        self.t('set -e; '+'; '.join(f'settings put secure {k} 0' for k in AOD),'exclude-aod')
        need(self.aod()==['0','0'],'AOD not excluded')
        tag='BASE'
        out=self.round51(tag,control=lambda:self.rate(24))
        if out['status'] in ('on120','on120_hot24'):
            tag='PREFERRED'
            out=self.round51(tag,control=self.preferred24)
        if out['status']!='cold24':
            return
        self.cold_a=tag
        self.camera_start()
        self.optic(tag)
        m,e=self.snapshot('cold-a-optics',tag+'_OPTICS')
        need(visible(m,e,tag,self.modes,end=tag+'_OPTICS')['status']=='cold24', 'cold24 was overwritten during A; no hot capture')
        self.rate(120)
        self.on('hot-start-120',120)
        self.mark('HOT_PRE')
        self.rate(24)
        self.on('hot-achieved-24',24)
        self.optic('HOT')
        m,e=self.snapshot('hot-optics','HOT_OPTICS')
        prove_hot(m,e,self.modes,'HOT_OPTICS')
        ret=self.round51('RETURN')
        if ret['status']=='cold24':
            self.optic('RETURN')

    def close_trace(self):
        if not self.owner51:
            return
        self.root(f'umask 077; if [ ! -e {P}/done ]; then set -C; : > {P}/close; fi', 'request-trace-close')
        self.root(f'i=0; while [ "$i" -lt 15 ]; do test ! -e {P}/done || exit 0; sleep .5; i=$((i+1)); done; exit 4', 'wait-trace-done', 15)
        for name in ('done','trace','health','initial-health','owner.log'):
            text=self.root(f'if [ -f {P}/{name} ]; then cat {P}/{name}; fi','archive-'+name,25,raw=True)[1]
            self.save(name,text)
        self.verify_trace_absent()
        need((self.e/'done').read_text().strip()=='TRACE_CLEANUP rc=0 complete=1','incomplete tracer closure')
        counters=(self.e/'health').read_text()
        summary=health(counters)
        self.save('health-summary.json',json.dumps(summary,indent=2))
        m,e=read((self.e/'trace').read_text(),True,counters)
        for tag in self.examined:
            self.confirmed[tag]=visible(m,e,tag,self.modes)
        if 'RETURN_OPTICS' in m:
            cold=self.cold_a
            need(all(visible(m,e,k,self.modes,end=k+'_OPTICS')['status']=='cold24' for k in (cold,'RETURN')), 'final cold optical trace did not qualify')
            prove_hot(m,e,self.modes,'HOT_OPTICS')
            self.confirmed['optics']=[cold,'HOT','RETURN']
        self.save('confirmed.json',json.dumps(self.confirmed,indent=2))
        self.log(f'R51_TRACE_CLOSED zero drops/overruns/misses; {len(self.examined)} decoded wakes')

    def verify_trace_absent(self):
        self.root(TRACE_ABSENCE,'owned-trace-absent')

    def restore_settings(self):
        try:
            if self.rate_touched:
                self.t('set -e; settings put system min_refresh_rate 120.0; settings put system peak_refresh_rate 0','restore-rates')
        finally:
            if self.pref_touched:
                self.t('cmd display set-user-preferred-display-mode 1440 3168 120.00001 0','restore-preferred')
        need(self.prefs()==self.orig_pref and self.keys()==self.orig_keys,'settings/preferred restoration not verified')

    def restore(self):
        if not (self.rate_touched or self.aod_touched or self.stop_requested):
            return
        try:
            self.restore_settings()
            need(not self.wake_pending,'prior WAKE outcome uncertain; no START/WAKE repeat')
            self.verify_trace_absent()
            if HOME not in self.top() and self.power()[1]=='Awake':
                for _ in range(5):
                    if HTML not in self.top():
                        break
                    self.t('input keyevent KEYCODE_BACK','leave-owned-html')
                    time.sleep(.4)
                need(HOME in self.top(),'starting Settings activity not restored')
            if self.stop_requested:
                need(self.stopped and self.panel('status').splitlines()==['inactive',NO_OWNED], 'stop not proved; no START/WAKE')
                old=self.sleep_once() if self.power()[1]=='Awake' else self.off()
                need(self.slept and self.off()==old,'return OFF proof changed')
                self.panel('start')
                self.wake_once(old)
            elif self.slept and self.power()[1]!='Awake':
                self.wake_once(self.off())
        finally:
            if self.aod_touched:
                cmds=[f'settings delete secure {k}' if v=='null' else f'settings put secure {k} {v}' for k,v in zip(AOD,self.orig_aod)]
                self.t('set -e; '+'; '.join(cmds),'restore-aod')
            need(self.aod()==self.orig_aod,'AOD return not verified')
        self.epoch, state = self.power()
        need(state=='Awake' and self.pin()==self.boot, 'return awake/build identity not verified')
        for _ in range(10):
            if self.panel('status').splitlines()==['running',f'active: verified wake={self.epoch}']:
                break
            time.sleep(.8)
        self.target_state('restored',bl=6692,active=True,regular=False,allow_dim=True)
        self.esd('restored')
        self.log('R51_RETURN verified original settings/AOD/preferred/applier and Enforcing')

    def unstage(self):
        if not self.staged51:
            return
        self.verify_trace_absent()
        self.root(f'''set -eu; cd {P}; test "$(stat -c %u:%a .)" = 0:700
{NO_MATCH} no_match -Fq " {P}/" /proc/self/mountinfo || exit 3
test -z "$(find . -type l)"
files='capture.sh owner.log initial-health trace ready close health done'
dirs='audit owner.once'
n=1
for x in $files; do if [ -e "$x" ]; then test -f "$x" && test "$(stat -c %u:%h "$x")" = 0:1 || exit 3; n=$((n+1)); fi; done
for x in $dirs; do if [ -e "$x" ]; then test -d "$x" && test "$(stat -c %u:%a "$x")" = 0:700 || exit 3; n=$((n+1)); fi; done
test "$(find . | wc -l)" -eq "$n"
for x in $files; do [ ! -e "$x" ] || rm "$x"; done
for x in $dirs; do [ ! -e "$x" ] || rmdir "$x"; done
cd /; rmdir {P}; test ! -e {P}
''','unstage-r51')
        self.log('R51_STAGING_REMOVED')

    def finish(self):
        failures=[]
        for name,action in [('trace',self.close_trace),('target',self.restore),('camera',self.camera_restore),
                            ('originals',self.transfer_pending),('staging',self.unstage)]:
            try:
                action()
            except (Stop,ValueError,OSError,KeyError) as exc:
                failures.append(name)
                self.log(f'R51_{name.upper()}_UNVERIFIED {exc}')
        need(not failures,'unverified steps: '+','.join(failures))


def measure(archive):
    confirmed=json.loads((archive/'confirmed.json').read_text())
    need('optics' in confirmed,'no complete trace-qualified optical comparison')
    windows=json.loads((archive/'windows.json').read_text())
    result={}; seen=set()
    y0,y1,x0,x1=ROI
    for state in confirmed['optics']:
        release={}
        for kind,n in [('short',4),('flat',3),('dark',2)]:
            w=windows[f'{state}_{kind}']
            need(len(w['keys'])==n,'incomplete optical window')
            caps=[]; rows=[]
            for k in w['keys']:
                with native_orientation(6):
                    g,black,white=read_native(archive/'frames'/(k+'.dng'),w['ns']/1000)
                patch=g[2*(y0-20):2*(y1+20),2*(x0-20):2*(x1+20)]
                dig=blake2b(patch.tobytes(),digest_size=16).digest()
                need(dig not in seen and not ((patch==0)|(patch>=white)).any(),'duplicate or railed RAW')
                seen.add(dig)
                roi=patch[::2,::2].astype(float)-black
                caps.append((roi,0,0))
                sig=roi[20:-20,20:-20]
                mean=float(sig.mean())
                need(kind=='dark' or mean>=20,'below 20 DN')
                rows.append(dict(mean_dn=mean, **(row_notch(sig,y0,True) if kind=='short' else {})))
            if kind=='flat':
                need(all(r['status']=='PASS' for r in qualify(caps)), 'optical field gate failed')
            release[kind]=rows
        net=median(r['mean_dn'] for r in release['flat'])-median(r['mean_dn'] for r in release['dark'])
        result[state]=dict(net_dn=net,frames=release)
    niv=[x['net_dn'] for x in result.values()]
    print(json.dumps(dict(match=min(niv)>20 and all(abs(x/niv[0]-1)<=.05 for x in niv), scenes=result),indent=2,default=int))


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    mode=ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--recon',action='store_true'); mode.add_argument('--run',action='store_true'); mode.add_argument('--measure',type=Path)
    flags=ap.parse_args()
    os.umask(0o077)
    if flags.measure:
        measure(flags.measure); return
    if flags.recon:
        R51(None).preflight(); return
    e=PRIVATE/'cold-on-r51-20261122'
    need(PRIVATE.stat().st_mode & 0o777==0o700,'private archive permission')
    e.mkdir(mode=0o700); (e/'frames').mkdir(mode=0o700)
    bench=R51(e); bench.preflight()
    try:
        bench.explore()
    finally:
        bench.finish()


if __name__=='__main__':
    try:
        main()
    except (Stop,KeyError,ValueError,OSError) as exc:
        sys.exit(f'R51_STOP {exc}')
