#!/usr/bin/env python3
"""R50 only; from repo root, python3 -B .../run.py --recon | --run NEW_PRIVATE_DIR."""
import argparse
import base64
from hashlib import blake2b
import io
import json
import math
import os
from pathlib import Path
import re
import shlex
from statistics import median
import subprocess
import sys
import time

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
PRIVATE = (ROOT / '../../private-bench-evidence').resolve()
sys.path[:0] = [str(ROOT / '06-tools'), str(ROOT / 'artifacts')]
from guarded_adb_socket import GuardedADB
from direct_camera_r49_20261121.build_probe import SESSION_SHA, build
from direct_camera_r42_20261121.geometry import read_native
from direct_camera_r48_20261121.field import qualify
from direct_camera_r48_20261121.measure import native_orientation

D = '/data/adb/legion-r50-probe'
S = D + '/lease.once'
SESSION = '/data/adb/legion-dc-session/recipe_session.sh'
DRM = '/sys/class/drm/card0-DSI-1'
BL = '/sys/class/backlight/panel0-backlight'
ESD = 'qcom,mdss_dsi_mot_boe_ili97701A_682_1440x3168_dsc_cmd_v4/esd_check_mode'
MODULE = '1bec69faec736e7288f38e4cb83314c37c60d33e6b383213316fd880aa0b1804'
SETTINGS = ('screen_brightness', 'screen_brightness_mode', 'min_refresh_rate', 'peak_refresh_rate',
            'reduce_bright_colors_activated', 'screen_off_timeout')
EXPECTED = ('102', '0', '120.0', '0')
HTML = 'com.android.htmlviewer/.HTMLViewerActivity'
HOME = 'com.android.settings/.SubSettings'
CAMERA = 'com.nothing.camera'
PATH_RE = re.compile(r'/sdcard/DCIM/Camera/IMG_[A-Za-z0-9_]+\.DNG')
TOP_CMD = 'timeout 4 dumpsys activity activities | grep topResumedActivity= | head -1'


class Stop(RuntimeError):
    pass


class LinkError(Stop):
    pass


class WindowTime(Stop):
    pass


class OpticalError(Stop):
    pass

class RemoteExit(Stop):
    pass


def need(ok, message):
    if not ok:
        raise Stop(message)


def existing_socket():
    # R50's new reverse-socket admission, not the SSH-bound legacy preflight.
    runtime = '/run/user/' + str(os.getuid())
    os.environ['XDG_RUNTIME_DIR'] = runtime
    subprocess.run(['systemctl', '--user', 'is-active', '--quiet', 'legion-y70-adb.socket'],
                   check=True, timeout=10)
    local = subprocess.check_output(['adb', 'version'], timeout=10).splitlines()[:2]
    need(local == [b'Android Debug Bridge version 1.0.41', b'Version 34.0.5-debian'],
         'local ADB client pin mismatch')
    a = GuardedADB('localfilesystem:' + runtime + '/legion-y70-adb/adb.sock')
    version = a.host('host:version')
    need(version == b'0029', 'existing server protocol mismatch')
    a.protocol = version
    return a


def identify(a):
    lines = [line.split() for line in a.host('host:devices-l').decode().splitlines() if line]
    need(len(lines) == 2 and all(len(l) >= 3 and l[1] == 'device' for l in lines),
         'expected exactly two authorized devices')
    roles = {}
    for line in lines:
        ids = [p.split(':', 1)[1] for p in line[2:] if p.startswith('transport_id:')]
        need(len(ids) == 1 and ids[0].isdigit() and int(ids[0]) > 0, 'bad transport enumeration')
        tid = int(ids[0])
        need(a.bind(tid) == line[0].encode(), 'identity changed during bind')
        rc, out, _ = a.shell(tid, 'getprop ro.product.manufacturer; getprop ro.product.model', 8)
        pair = tuple(out.decode().strip().lower().splitlines())
        role = {('nothing', 'a001'): 'c', ('motorola', 'motorola edge 70 max'): 't',
                ('motorola', 'xt2611-1'): 't'}.get(pair)
        need(rc == 0 and role and role not in roles, 'unexpected/manufacturer model pair')
        roles[role] = tid
    need(roles.keys() == {'t', 'c'}, 'expected distinct target and camera')
    return roles


def b64(data):
    return base64.b64encode(data).decode('ascii')


def probe_source():
    # Build and run the R49 scaffold's native checks before substituting only
    # staging path and receipt marker. Digest pins and wire lists are unchanged.
    return build().replace('/data/adb/legion-r49-probe', D).replace('R49_OK', 'R50_OK')


class Bench:
    def __init__(self, e=None):
        self.e = e
        self.adb = existing_socket()
        self.ids = identify(self.adb)
        self.closed = set()
        self.owner = False
        self.staged = False
        self.applier_touched = False
        self.stop_verified = False
        self.direct_probe_uncertain = False
        self.settings_touched = False
        self.camera_touched = False
        self.in_expert = False
        self.queue = {}
        self.seen = set()
        self.field_seen = set()
        self.bound = {}
        self.epoch = None
        self.roi = (630, 1250, 754, 799)

    def save(self, name, value):
        if self.e:
            p = self.e / name
            if isinstance(value, bytes):
                p.write_bytes(value)
            else:
                p.write_text(value)

    def log(self, msg):
        print(msg, flush=True)
        if self.e:
            with (self.e / 'acquisition.log').open('a') as f:
                print(f'{time.monotonic():.3f} {msg}', file=f)

    def sh(self, role, cmd, label, timeout=10, *, raw=False, ok=(0,)):
        need(role not in self.closed, 'role transport closed; no further operations')
        try:
            rc, out, err = self.adb.shell(self.ids[role], cmd, timeout)
        except (RuntimeError, OSError) as exc:
            self.closed.add(role)
            raise LinkError(f'{label}: {role} transport uncertain; no retry') from exc
        if rc not in ok:
            self.save(f'failed-{label}.out', out)
            self.save(f'failed-{label}.err', err)
            raise RemoteExit(f'{label}: endpoint exit {rc}')
        return rc, out if raw else out.decode(errors='replace').strip()

    def t(self, cmd, label, timeout=10, **kw):
        return self.sh('t', cmd, label, timeout, **kw)[1]

    def root(self, cmd, label, timeout=12, **kw):
        return self.sh('t', 'su -c ' + shlex.quote(cmd), label, timeout, **kw)

    def c(self, cmd, label, timeout=10, **kw):
        try:
            return self.sh('c', cmd, label, timeout, **kw)[1]
        except RemoteExit as exc:
            # Only an observed exit from the camera endpoint. LinkError still
            # means uncertain action/transport and must not be treated as a skip.
            raise OpticalError(f'{label}: camera command failed') from exc

    def top(self, role='t'):
        return self.sh(role, TOP_CMD, 'top')[1]

    def panel(self, action):
        if action == 'status':
            return self.root(self.session_status(), 'applier-status')[1]
        return self.root(f'{SESSION} {action}', 'applier-' + action, 52 if action == 'stop' else 12)[1]

    @staticmethod
    def session_status():
        d = SESSION.rsplit('/', 1)[0]
        return (f'test -f {d}/worker.lock && test ! -L {d}/worker.lock || exit 3; '
                f'{{ if flock -n 9; then echo inactive; else test "$?" = 1 || exit 3; echo running; fi; '
                f'test -f {d}/state && test ! -L {d}/state && cat {d}/state; }} 9< {d}/worker.lock')

    def keys(self):
        vals = self.t('; '.join(f'settings get {"secure" if k == "reduce_bright_colors_activated" else "system"} {k}'
                                for k in SETTINGS), 'settings').splitlines()
        need(len(vals) == len(SETTINGS), 'settings not parseable')
        return tuple(vals)

    def power(self):
        v = self.t('timeout 4 dumpsys power', 'power')
        wake = re.findall(r'^\s*mLastWakeTime=(\d+)(?: |$)', v, re.M)
        state = re.findall(r'^\s*mWakefulness=(\w+)$', v, re.M)
        change = re.findall(r'^\s*mWakefulnessChanging=(\w+)$', v, re.M)
        need(len(wake) == len(state) == len(change) == 1 and change == ['false'], 'unstable wake')
        return wake[0], state[0]

    def audit(self, tag, directory):
        # A temporary mountpoint under /data/adb belongs to this run. Recon is
        # strictly read-only and does not call audit before creating staging.
        need(directory == D + '/audit', 'unexpected audit mountpoint')
        script = (f'set -eu; ! grep -Fq " {D}/" /proc/self/mountinfo; '
                  f'mount -o rprivate none /; mount -t debugfs -o nosuid,nodev,noexec debugfs {directory}; '
                  f'trap "umount {directory}" EXIT; tr -d "\\000" < {directory}/{ESD}; echo')
        val = self.root('unshare -m /system/bin/sh -c ' + shlex.quote(script), tag)[1]
        need(val == 'reg_read', 'independent ESD mode not reg_read')
        self.save(tag + '.audit', val + '\n')

    def pin(self):
        vals = self.root(f'''set -e
getprop ro.boot.hardware.sku; getprop ro.boot.hardware.revision; getprop ro.build.display.id; getenforce
cat {DRM}/panelName {DRM}/panelId /proc/sys/kernel/random/boot_id
printf '%s\\n' '{MODULE}  /vendor/lib/modules/msm_drm.ko' | sha256sum -c -s
printf '%s\\n' '{SESSION_SHA}  {SESSION}' | sha256sum -c -s
test ! -e /data/adb/legion-r49-probe && test ! -L /data/adb/legion-r49-probe
''', 'identity-and-pins', 20)[1].splitlines()
        need(vals[:6] == ['XT2611-1', 'pvt', 'W3WWS36.65-64-4-1', 'Enforcing',
                         'boe_ili97701A_682_1440x3168_dsc_cmd_v4', '0x00000000000000d2']
             and len(vals) == 7 and re.fullmatch(r'[0-9a-f-]{36}', vals[6]), 'target pin mismatch')
        return vals[-1]

    def target_state(self, tag, *, bl, rgb=None, active=False, same_epoch=True, allow_dim=False, regular=True):
        # One shell round-trip for fixed-epoch, low overhead PRE/POST evidence.
        wake0, state = self.power()
        need(state == 'Awake' and (not same_epoch or wake0 == self.epoch), 'wake changed/asleep')
        data = self.root(f'''set -e
echo @@REG; cat {BL}/brightness {DRM}/enabled {DRM}/dpms {BL}/bl_power {DRM}/panelDC; getenforce
timeout 3 content call --uri content://com.motorola.android.providers.settings/global --method GET_global --arg display_dc_mode_enabled
echo @@SF; timeout 4 dumpsys SurfaceFlinger
echo @@DISP; timeout 4 dumpsys display
echo @@THERM; timeout 4 dumpsys thermalservice
echo @@TOP; {TOP_CMD}
echo @@SESSION; {self.session_status()}
''', tag, 18)[1]
        self.save(tag + '.state', data)
        parts = dict(zip(re.findall(r'^@@(\w+)\n', data, re.M), re.split(r'^@@\w+\n', data, flags=re.M)[1:]))
        regs = parts['REG'].splitlines()
        need(regs[1:] == ['enabled', 'On', '0', '0', 'Enforcing', 'Result: Bundle[{value=0}]'],
             f'{tag}: DPMS/DC/provider/enforcing')
        modes = re.findall(r'activeMode=\{[^}]*\}', parts['SF'])
        parsed = [re.match(r'activeMode=\{id=\d+, hwcId=(\d+), .*vsyncRate=120\.00 Hz(?:[, }])', m)
                  for m in modes]
        ids = {m[1] for m in parsed if m}
        # With the original min/peak=120.0/0, HWC 3 is the known idle mode
        # (also advertised as 120 Hz). Never admit it for any probe or window.
        need(parsed and all(parsed) and (ids == {'0'} or (not regular and ids == {'3'}))
             and '\ncurrent dynamic_range: SDR\n' in parts['SF'], f'{tag}: unqualified SDR/HWC mode')
        disp = parts['DISP']
        # Refuse dim and AOD instead of treating software/snapshot BL as a guarantee.
        reason = re.findall(r'^\s*mBrightnessReason=(.+)', disp, re.M)
        dim = allow_dim and reason == ['manual [ dim ]'] and regs[0] == '828'
        need(re.findall(r'^\s*mCommittedState=(\w+)', disp, re.M) == ['ON'] and
             re.findall(r'^\s*mHbmMode=(\w+)', disp, re.M) == ['off'] and
             (dim or (reason == ['manual'] and regs[0] == str(bl))), f'{tag}: BL/display policy')
        need('Thermal Status: 0' in parts['THERM'].splitlines() and
             'IsStatusOverride: false' in parts['THERM'].splitlines(), f'{tag}: thermal issue')
        expected = ['running', f'active: verified wake={wake0}'] if active else ['inactive', 'stopped: stock registers verified']
        need(parts['SESSION'].splitlines() == expected, f'{tag}: applier ownership mismatch')
        need((HTML if rgb is not None else HOME) in parts['TOP'], f'{tag}: unexpected top activity')
        if rgb is not None:
            with Image.open(io.BytesIO(self.t('screencap -p', tag + '-rgb', 8, raw=True))) as im:
                w, h = im.size
                bounds = im.convert('RGB').crop((w//4, h//4, 3*w//4, 3*h//4)).getextrema()
                need(bounds == ((rgb, rgb),)*3, f'{tag}: central screen is not the requested flat')
        need(self.power() == (wake0, 'Awake'), f'{tag}: wake changed during snapshot')
        return wake0, disp

    def recon(self):
        self.boot = self.pin()
        self.orig_keys = self.keys()
        need(self.orig_keys[:4] == EXPECTED and self.orig_keys[4] in ('null', '0'), 'baseline settings differ')
        self.epoch, disp = self.target_state('asfound', bl=6692, active=True, same_epoch=False,
                                             allow_dim=True, regular=False)
        self.asfound_dim = 'mBrightnessReason=manual [ dim ]' in disp
        brightness = re.findall(r'^\s*mScreenBrightness=(0\.\d+)$', disp, re.M)
        self.orig_float = '0.39799744'
        need(brightness == ['0.025906963' if self.asfound_dim else self.orig_float], 'unexpected Android brightness float')
        need(CAMERA in self.top('c'), 'camera not in expected stock app')
        screen = self.c('screencap -p', 'camera-entry', 8, raw=True)
        self.save('asfound-camera.png', screen)
        need(Image.open(io.BytesIO(screen)).size == (1080, 2392), 'unexpected camera UI dimensions')
        self.log('PRECHECK existing protocol 41, bound XT2611-1/A001, pins, Enforcing, ' +
                 ('idle dim 828 (manual 102)' if self.asfound_dim else 'BL 6692') + ', active verified')

    def tap(self, x, y, delay=.45):
        self.c(f'input tap {x} {y}', 'camera-tap')
        time.sleep(delay)

    def knob(self, tag=None):
        data = self.c('screencap -p', 'camera-knob', 8, raw=True)
        if tag:
            self.save(f'{tag}.png', data)
        try:
            im = Image.open(io.BytesIO(data)).convert('RGB')
        except (OSError, ValueError) as exc:
            raise OpticalError('invalid camera slider screenshot') from exc
        a = np.asarray(im.crop((180, 1740, 920, 1825)), dtype=int)
        xs = np.flatnonzero(((a.sum(axis=2) > 500).sum(axis=0)) > 25)
        return (int(xs[0]+xs[-1])//2+180) if xs.size and xs[-1]-xs[0]<140 else -1

    def expns(self):
        val = self.c('''timeout 5 dumpsys media.camera | awk '/exposureTime \\(e0000\\)/ && !seen {getline; gsub(/[^0-9]/, ""); print; seen=1}' ''',
                     'exposure')
        if not re.fullmatch(r'[1-9]\d{0,9}', val):
            raise OpticalError('camera exposure not parsed')
        return int(val)

    def expo(self, wanted):
        for _ in range(6):
            seen = self.expns()
            if seen == wanted:
                return
            k = self.knob()
            if k < 0:
                self.tap(540, 1620)
                k = self.knob()
            if k <= 0:
                raise OpticalError('shutter slider missing')
            steps = math.log2(wanted/seen)
            x = min(875, max(205, k + round(33*steps + math.copysign(6, steps))))
            self.c(f'input swipe {k} 1781 {x} 1781 800', 'shutter-adjust')
            time.sleep(.75)
        raise OpticalError('requested camera exposure not set')

    def camera_start(self):
        self.camera_touched = True
        self.tap(962, 1781, .6)
        self.tap(960, 1592, 1)
        self.in_expert = True
        self.tap(322, 1620, .5)
        self.c('input swipe 540 1781 914 1781 800', 'iso-adjust')
        time.sleep(.7)
        self.tap(540, 1620, .5)
        need(self.knob('expert') > 0, 'camera did not enter EXPERT shutter slider')

    def camera_restore(self):
        if not self.camera_touched:
            return
        need(self.in_expert and CAMERA in self.top('c'), 'cannot assume expert UI for camera return')
        if self.knob() < 0:
            self.tap(540, 1620, .5)
        need(self.knob() > 0, 'camera return shutter slider missing')
        self.tap(962, 1781, .6)
        self.knob('s-auto')
        self.tap(322, 1620, .5)
        self.tap(962, 1781, .6)
        self.knob('iso-auto')
        self.tap(322, 1620, .5)
        self.tap(632, 1786, 1)
        self.tap(540, 1580, .7)  # initial PHOTO 1x, not R49's PHOTO 2x
        self.knob('final-photo')
        self.log('CAMERA_RETURN_UI_RECORDED')

    def scene(self, code):
        u = b64(f'<html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
                f'<body style="background:#{code:02x}{code:02x}{code:02x};margin:0"></body></html>'.encode())
        out = self.t(f'am start -W --activity-clear-top -a android.intent.action.VIEW -n {HTML} '
                     f"-d 'data:text/html;base64,{u}' -t text/html", 'scene')
        need('Status: ok' in out.splitlines(), 'HTML launch unverified')
        self.t('input tap 720 1600', 'html-tap')
        time.sleep(.45)

    def setbl(self, value):
        self.root(f'printf "%s\\n" {value} > {BL}/brightness', 'setbl')
        time.sleep(.7)

    def burst(self, label, n):
        script = (PRIVATE / 'direct-r47-20261121' / 'burst.sh').read_text()
        # The archived file is a camera-only shutter/stable-size script, no host runner.
        out = self.c('sh -c ' + shlex.quote(script) + f' r50 {n}', label + '-burst', 4 + 8*n)
        self.save(label + '.burst', out + '\n')
        lines = [l.split() for l in out.splitlines()]
        if len(lines) != n:
            raise OpticalError(f'{label}: wrong camera release count')
        keys = []
        for i, line in enumerate(lines, 1):
            if len(line) != 2 or not line[0].isdigit() or not PATH_RE.fullmatch(line[1]):
                raise OpticalError(f'{label}: invalid DNG original record')
            size, path = line
            if path in self.seen or not 1_000_000 < int(size) <= 35_000_000:
                raise OpticalError(f'{label}: duplicate or invalid DNG')
            self.seen.add(path)
            key = f'{label}__{i}'
            self.queue[key] = (int(size), path)
            keys.append(key)
        self.save('queue.json', json.dumps(self.queue, indent=2))
        return keys

    def pull(self, key):
        size, path = self.queue[key]
        dst = self.e / 'frames' / (key + '.dng')
        if dst.exists():
            if dst.stat().st_size != size:
                raise OpticalError('finalized DNG size differs; no retry')
            return dst
        temp = dst.with_suffix('.partial')
        if temp.exists():
            raise OpticalError('prior partial retained; no retry')
        need('c' not in self.closed, 'camera transport closed; no additional pulls')
        try:
            self.adb.sync(self.ids['c'], temp, path, pull=True, timeout=12)
        except (RuntimeError, OSError) as exc:
            self.closed.add('c')
            raise LinkError('camera transfer uncertain; no retry') from exc
        if temp.stat().st_size != size:
            raise OpticalError('DNG transfer size differs; partial retained, no retry')
        temp.rename(dst)
        return dst

    def caps(self, label, ns):
        y0, y1, x0, x1 = self.roi
        caps = []
        try:
            with native_orientation(6):
                for k in self.bound[label]['frames']:
                    raw, black, white = read_native(self.pull(k), ns/1000)
                    patch = raw[2*(y0-20):2*(y1+20), 2*(x0-20):2*(x1+20)]
                    digest = blake2b(patch.tobytes(), digest_size=16).digest()
                    if digest in self.field_seen or ((patch == 0) | (patch >= white)).any():
                        raise OpticalError(f'{label}: raw patch repeated, clipped or on storage floor')
                    self.field_seen.add(digest)
                    caps.append((patch[::2, ::2].astype(float) - black, 0, 0))
        except ValueError as exc:
            raise OpticalError(f'{label}: DNG tags/format failed') from exc
        return caps

    def sample(self, label, ns, lit):
        caps = self.caps(label, ns)
        if lit and ns == 25000000 and len(caps) >= 3:
            if not all(r['status'] == 'PASS' for r in qualify(caps)):
                raise OpticalError(f'{label}: field not qualified')
        means = [float(g[20:-20, 20:-20].mean()) for g, _, _ in caps]
        if lit and min(means) < 20:
            raise OpticalError(f'{label}: below quantitative signal gate')
        self.log(f'RAW {label} n={len(means)} med={median(means):.4f}')
        return median(means)

    def freeze_roi(self):
        # Geometry selection uses only the pre-candidate stock CAL, never B.
        # Use R49 coordinates if all three stock flats qualify. Otherwise
        # choose the longest guarded rectangle near the center of the lit mask.
        label = 'cal_S_25000'
        try:
            keep = all(r['status'] == 'PASS' for r in qualify(self.caps(label, 25000000)))
        except OpticalError:
            keep = False
        finally:
            self.field_seen.clear()  # preliminary CAL check; later bind once to frozen ROI
        if not keep:
            with native_orientation(6):
                samples = []
                for k in self.bound[label]['frames']:
                    raw, black, white = read_native(self.pull(k), 25000)
                    g = raw[::2, ::2]
                    samples.append((g > black+45) & (g < white))
            h = len(g)//5*5
            lit = (np.sum(samples, axis=0) >= 2)[:h].reshape(h//5, 5, 408, 5).mean(axis=(1, 3)) >= .90
            cy, cx = np.median(np.argwhere(lit), axis=0)
            options = []
            for x in range(1, lit.shape[1]-17):
                rows = lit[:, x:x+17].all(axis=1)  # 45 cells + 20 on each side
                runs = np.flatnonzero(np.diff(np.r_[0, rows, 0]))
                for lo, hi in zip(runs[::2], runs[1::2]):
                    length = min(hi-lo, 132)
                    if length < 88:
                        continue
                    y = min(hi-length, max(lo, round(cy-length/2)))
                    options.append((-length, abs(x+8-cx)+abs(y+length/2-cy), y, x))
            need(options, 'new stock framing has no guarded ROI of at least 400×45')
            nl, _, y, x = min(options)
            self.roi = (5*y+20, 5*(y-nl)-20, 5*x+20, 5*x+65)
        self.save('roi.json', json.dumps(self.roi))
        self.log(f'ROI_FROZEN {self.roi}')

    def window(self, label, slot, ns, code, n):
        started = time.monotonic()
        self.scene(code)
        self.expo(ns)
        self.target_state(label+'-pre', bl=512, rgb=code)
        self.rest(slot, 10)
        keys = self.burst(label, n)
        if self.expns() != ns:
            raise OpticalError(f'{label}: camera exposure changed in window')
        self.target_state(label+'-post', bl=512, rgb=code)
        self.rest(slot, 1)
        self.bound[label] = dict(slot=slot, epoch=self.epoch, code=code, ns=ns, frames=keys,
                                 elapsed=round(time.monotonic()-started, 3))
        self.save('windows.json', json.dumps(self.bound, indent=2))
        self.log(f'BOUND {label} RGB={code} ns={ns} n={n} seconds={self.bound[label]["elapsed"]}')

    def mark(self, key):
        need(key in ('go', 'return', 'finish', 'abort'), 'invalid private lease request')
        self.root(f'umask 077; set -C; printf "%s\\n" {self.epoch} > {S}/{key}', 'request-'+key)
        self.log('REQUEST ' + key)

    def rest(self, slot, minimum):
        if slot == 'S':
            return
        need(slot in 'ABR', 'invalid phase')
        rc, out = self.root(f'''set -eu
test ! -e {S}/hold && test ! -e {S}/done || exit 3
read -r now rem < /proc/uptime; due=$(cat {S}/{slot}.due)
printf '%s\\n' "$((due-${{now%%.*}}))"
''', 'remaining-'+slot, ok=(0, 3))
        need(rc == 0 and re.fullmatch(r'-?\d+', out), 'owner done/HOLD or bad deadline')
        if int(out) < minimum:
            raise WindowTime(f'{slot}: {out}s left, need {minimum}s')
        return int(out)

    def wait(self, file, seconds):
        need(file in ('A.due', 'B.due', 'R.due', 'done'), 'bad lease proof name')
        return self.root(f'''i=0
while [ "$i" -lt {seconds} ]; do
    test ! -e {S}/hold || exit 3
    test ! -f {S}/{file} || exit 0
    sleep 1; i=$((i+1))
done
exit 4
''', 'wait-'+file, seconds+8, ok=(0, 3, 4))[0]

    def proof(self, action, on_device=True):
        if on_device:
            data = self.root(f'cat {S}/{action}.log', 'proof-'+action)[1]
        else:
            data = self.root(f'{D}/probe.sh {action} {self.epoch}', 'proof-'+action, 43)[1]
        self.save(action + '.native', data + '\n')
        need(f'R50_OK action={action} epoch={self.epoch} page=0 esd=reg_read' in data.splitlines(),
             'probe did not verify '+action)

    def stage(self):
        self.root(f'umask 077; set -e; test ! -L {D}; mkdir -m 700 {D}; mkdir -m 700 {D}/audit', 'mkdir-staging')
        self.staged = True
        for filename, text in (('probe.sh', probe_source()), ('lease.sh', (HERE / 'lease.sh').read_text())):
            dest = D + '/' + filename
            self.save(filename, text)
            self.root(f'umask 077; set -e -C; printf %s {b64(text.encode())} | base64 -d > {dest}; chmod 700 {dest}',
                      'stage-'+filename)
            _, got = self.root(f'test "$(stat -c %u:%a:%h {dest})" = 0:700:1 && cat {dest}',
                               'stage-verify-'+filename, raw=True)
            need(got == text.encode(), 'staged executor differs byte-for-byte')
        self.audit('opening', D+'/audit')

    def start_lease(self):
        # A lost ack is ambiguous; set the uncertainty flag before starting.
        self.owner = True
        self.root(f'''umask 077; set -e
test ! -e {S} && test ! -e {D}/worker.log
setsid {D}/lease.sh {self.epoch} </dev/null >{D}/worker.log 2>&1 &
''', 'start-lease')
        need(self.wait('A.due', 65) == 0, 'A lease not ready')
        self.proof('enter')
        self.proof('dry-revert')

    def execute(self):
        if self.asfound_dim:
            self.t('input keyevent KEYCODE_SHIFT_LEFT', 'exit-idle-dim')
            time.sleep(1.5)
        self.target_state('admission', bl=6692, active=True, regular=False)
        self.stage()
        self.camera_start()
        self.settings_touched = True
        self.t('settings put system peak_refresh_rate 120; settings put system min_refresh_rate 120', 'force-120')
        time.sleep(1.2)
        self.target_state('forced-120', bl=6692, active=True)
        self.applier_touched = True
        need(self.panel('stop') == 'stopped: stock registers verified', 'applier stop/stock unverified')
        self.stop_verified = True
        self.scene(255)
        self.setbl(512)
        self.target_state('stock-entry', bl=512, rgb=255)
        self.direct_probe_uncertain = True
        self.proof('stock-check', False)
        self.direct_probe_uncertain = False
        w = self.window
        w('day_S_4000', 'S', 4000000, 255, 3)
        w('cal_S_25000', 'S', 25000000, 255, 3)
        w('black_S_25000', 'S', 25000000, 0, 2)
        self.freeze_roi()
        for label, ns, lit in [('day_S_4000',4000000,True), ('cal_S_25000',25000000,True),
                               ('black_S_25000',25000000,False)]:
            self.sample(label, ns, lit)
        self.scene(255)
        self.start_lease()
        w('day_A_4000', 'A', 4000000, 255, 4)
        w('cal_A_25000', 'A', 25000000, 255, 3)
        w('black_A_25000', 'A', 25000000, 0, 2)
        self.sample('day_A_4000', 4000000, True)
        a = self.sample('cal_A_25000', 25000000, True) - self.sample('black_A_25000', 25000000, False)
        need(a >= 20, 'A mean light over own black not qualified')
        self.rest('A', 16)
        # B starts with 25 ms and the black scene already selected.
        self.mark('go')
        need(self.wait('B.due', 45) == 0, 'candidate does not have reliable receipt')
        self.proof('candidate')
        self.capture_b_then_return(a)

    def capture_b_then_return(self, a):
        try:
            self.capture_b(a)
        except (WindowTime, OpticalError) as exc:
            self.log(f'B_WINDOW_SKIPPED {exc}; proceeding to optical return')
        self.mark('return')
        need(self.wait('R.due', 46) == 0, 'B reversal did not admit R')
        self.proof('revert')
        self.audit('reverted', D+'/audit')
        self.window('day_R_4000', 'R', 4000000, 255, 4)
        self.window('cal_R_25000', 'R', 25000000, 255, 3)
        self.window('black_R_25000', 'R', 25000000, 0, 2)
        self.mark('finish')

    def capture_b(self, a):
        self.rest('B', 28)
        self.window('black_B_25000', 'B', 25000000, 0, 2)
        dark = self.sample('black_B_25000', 25000000, False)
        code = 75
        for trial in range(3):
            self.rest('B', 36)
            label = f'cal_Bg{code}_25000'
            self.window(label, 'B', 25000000, code, 3)
            b = self.sample(label, 25000000, True) - dark
            if b <= 0:
                raise OpticalError('B net light indistinguishable from own black')
            if abs(b/a-1) <= .05:
                break
            corrected = round((1.055 * (((code/255+.055)/1.055)**2.4 * a/b)**(1/2.4)-.055)*255)
            corrected = min(180, max(16, corrected))
            if trial == 2 or f'cal_Bg{corrected}_25000' in self.bound or self.slack_b() < 65:
                self.log('B no measured match at sampled codes')
                break
            code = corrected
        self.rest('B', 26)
        self.window(f'day_Bg{code}_4000', 'B', 4000000, code, 4)
        self.rest('B', 25)
        try:
            self.window('day_Bwhite_312', 'B', 312500, 255, 3)
        except OpticalError as exc:
            self.log(f'B optional white not qualified: {exc}')

    def slack_b(self):
        return self.rest('B', 1)

    def stock_from_owner(self):
        if not self.owner:
            return
        rc, state = self.root(f'''set -eu
if [ -e {S}/done ]; then echo done; elif [ -e {S}/hold ]; then echo hold; else
    umask 077; set -C
    for key in abort go return finish; do
        [ -e {S}/$key ] || printf "%s\\n" {self.epoch} > {S}/$key
    done
    echo closing
fi
''', 'owner-cleanup')
        if state == 'closing':
            rc = self.wait('done', 100)
        elif state == 'hold':
            rc = 3
        self.save('worker.log', self.root(f'cat {D}/worker.log', 'worker-log')[1]+'\n')
        for action in ('enter', 'dry-revert', 'candidate', 'revert', 'stock', 'stock-check'):
            v = self.root(f'if [ -f {S}/{action}.log ]; then cat {S}/{action}.log; fi', 'collect-'+action)[1]
            if v:
                self.save('owner-'+action+'.native', v+'\n')
        for action in ('candidate', 'revert'):
            v = self.root(f'if [ -f {D}/{action}.once/io.log ]; then cat {D}/{action}.once/io.log; fi', 'journal-'+action)[1]
            if v:
                self.save(action+'.journal', v+'\n')
        if rc == 3:
            # A documented HOLD is different from a lost acknowledgment.
            # Adequately cold proof is required even to issue the one WAKE.
            power = self.power()
            off = self.root(f'cat {DRM}/dpms {BL}/bl_power; getenforce', 'recovery-dpms')[1].splitlines()
            need(power[1] == 'Asleep' and off == ['Off', '4', 'Enforcing'], 'HOLD: panel not confirmed asleep/Off')
            self.audit('hold-pre-wake', D+'/audit')
            need(self.pin() == self.boot and self.panel('status').splitlines()[0] == 'inactive', 'HOLD: pins or ownership changed')
            self.wake(power[0])
            self.setbl(512)
            self.proof('recover-stock', False)  # fresh-wake read only, leaves one-shot journals sealed
            self.audit('hold-post-wake', D+'/audit')
            self.log('HOLD_RECOVERED_VIA_COLD_WAKE (not same-wake rollback)')
        else:
            need(rc == 0, 'owner not stopped/proved; do not start applier')
            self.proof('stock')
            self.proof('stock-check')
            self.audit('finalstock', D+'/audit')

    def wake(self, old_epoch):
        self.t('input keyevent KEYCODE_WAKEUP', 'wake-once')
        time.sleep(2.6)
        self.t('wm dismiss-keyguard', 'dismiss-keyguard')
        self.epoch, state = self.power()
        need(state == 'Awake' and self.epoch != old_epoch, 'new awake epoch unverified')

    def unstage(self):
        # Only files listed by the new worker and probe; never recursive rm.
        files = ('probe.sh lease.sh core.tx stock.epoch worker.log lease.once/done lease.once/hold '
                 'lease.once/abort lease.once/go lease.once/return lease.once/finish lease.once/reverted '
                 'lease.once/sleep.once/off lease.once/sleep.once/unverified '
                 'lease.once/DRY.due lease.once/A.due lease.once/B.due lease.once/R.due '
                 'lease.once/enter.log lease.once/dry-revert.log lease.once/candidate.log lease.once/revert.log '
                 'lease.once/stock.log lease.once/stock-check.log candidate.once/io.log candidate.once/observed '
                 'revert.once/io.log revert.once/observed')
        dirs = ('candidate.once revert.once lease.once/sleep.once lease.once audit debugfs')
        self.root(f'''set -eu
cd {D}; test "$(stat -c %u:%a .)" = 0:700
! grep -Fq " {D}/" /proc/self/mountinfo
test -z "$(find . -type l)"
f=0; d=1
for x in {files}; do
    if [ -e "$x" ]; then test -f "$x" && test "$(stat -c %u:%h "$x")" = 0:1 || exit 2; f=$((f+1)); fi
done
for x in {dirs}; do
    if [ -e "$x" ]; then test -d "$x" && test "$(stat -c %u:%a "$x")" = 0:700 || exit 2; d=$((d+1)); fi
done
test "$(find . -type f | wc -l)" -eq "$f" && test "$(find . -type d | wc -l)" -eq "$d"
test "$(find . | wc -l)" -eq "$((d+f))"
for x in {files}; do [ ! -e "$x" ] || rm "$x"; done
for x in {dirs}; do [ ! -e "$x" ] || rmdir "$x"; done
cd /; rmdir {D}; test ! -e {D}
''', 'unstage')
        self.log('R50_STAGING_REMOVED')

    def restore_target(self):
        if not self.settings_touched and not self.staged:
            return
        self.stock_from_owner()
        if self.applier_touched:
            need(self.stop_verified and not self.direct_probe_uncertain,
                 'applier stop/stock check uncertain; do not restart automatically')
        if self.settings_touched:
            for _ in range(5):
                top = self.top()
                if HTML not in top:
                    break
                self.t('input keyevent KEYCODE_BACK', 'leave-owned-html')
                time.sleep(.45)
            need(HOME in self.top(), 'original Settings UI not recovered')
            self.t(f'cmd display set-brightness {self.orig_float}', 'restore-android-bl')
            settings = '; '.join(f'settings put system {k} {v}' for k, v in zip(SETTINGS[2:4], self.orig_keys[2:4]))
            self.t(settings, 'restore-rates')
            self.setbl(6692)
            need(self.keys() == self.orig_keys, 'saved settings not restored')
        if self.applier_touched:
            old, state = self.power()
            need(state == 'Awake' and self.pin() == self.boot, 'pre-restore target identity/power changed')
            self.panel('start')
            self.t('input keyevent KEYCODE_SLEEP', 'session-new-epoch-sleep')
            time.sleep(1.8)
            need(self.power()[1] == 'Asleep', 'restored session sleep not observed')
            self.wake(old)
            for _ in range(10):
                if self.panel('status').splitlines() == ['running', f'active: verified wake={self.epoch}']:
                    break
                time.sleep(.8)
            self.target_state('final', bl=6692, active=True, regular=False)
            need(self.keys() == self.orig_keys, 'saved settings not restored after new wake')
            self.audit('finalsession', D+'/audit')
            self.log('TARGET_RETURN verified old settings and active original applier in fresh wake')
        if self.staged:
            self.unstage()

    def restore(self):
        failed = False
        for mode, step in (('target', self.restore_target), ('camera', self.camera_restore),
                           ('transfer', self.transfer_pending)):
            try:
                step()
            except (Stop, ValueError, OSError) as exc:
                failed = True
                self.log(f'RESTORE_{mode.upper()}_UNVERIFIED {exc}')
        if failed:
            raise Stop('one or more restore/transfer proofs unavailable; see private log')

    def transfer_pending(self):
        # Preserve the optical R first. A confirmed bad file is not a broken
        # link, and must not suppress other independently closed windows.
        priority_r = {key for w in self.bound.values() if w['slot'] == 'R' for key in w['frames']}
        unavailable = []
        for key in sorted(self.queue, key=lambda k: k not in priority_r):
            try:
                self.pull(key)
            except OpticalError as exc:
                unavailable.append(key)
                self.log(f'DNG_UNAVAILABLE {key}: {exc}')
        if unavailable:
            self.save('unavailable.json', json.dumps(unavailable))
            raise OpticalError(f'{len(unavailable)} originals not transferred; other windows preserved')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--recon', action='store_true')
    mode.add_argument('--run', type=Path)
    args = ap.parse_args()
    os.umask(0o077)
    if args.recon:
        Bench().recon()
        return
    e = args.run.resolve()
    need(e == PRIVATE / 'direct-r50-20261122' and PRIVATE.stat().st_mode & 0o777 == 0o700, 'private archive mismatch')
    e.mkdir(mode=0o700)
    (e / 'frames').mkdir(mode=0o700)
    bench = Bench(e)
    bench.recon()
    try:
        bench.execute()
    finally:
        bench.restore()


if __name__ == '__main__':
    try:
        main()
    except (Stop, ValueError, OSError, subprocess.SubprocessError) as exc:
        # Private command output and device identifiers are never printed.
        sys.exit(f'R50 stopped: {exc}')
