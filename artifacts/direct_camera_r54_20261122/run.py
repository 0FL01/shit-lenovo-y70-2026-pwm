#!/usr/bin/env python3
"""R54: same native lease as R53, 25-ms own-black pilot admission."""
import argparse
import importlib.util
import math
import os
from pathlib import Path
import re
import signal
from statistics import median
import sys
import time

import numpy as np

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('_r54_inherited', HERE.parent/'direct_camera_r53_20261122'/'run.py')
r53 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r53)
r = r53.r
from direct_camera_r50_20261122.run import RemoteExit

D = '/data/adb/legion-r54-probe'
S = D+'/lease.once'
OLD_D = r53.D
OLD_SCRIPTS = r53.probe53(), r53.lease53()

LONG, SHORT = 25000000, 4000000
PILOT, MIN_CODE, MAX_CODE = 41, 33, 49
SLOPE = 2.66
BLACK_SEC, PILOT_SEC, FLAT_SEC, SHORT_SEC = 22, 21, 26, 32
FINAL_SEC = FLAT_SEC + SHORT_SEC
PILOT_AND_FINAL_SEC = PILOT_SEC + FINAL_SEC
DARK_READ_SEC, PILOT_READ_SEC, RETURN_HEADROOM_SEC = 9, 6, 4


class ReadDeadline(Exception):
    """Local alarm for read-only RAW work, not a GuardedADB link failure."""


def expire_read(_signum, _frame):
    raise ReadDeadline


def variant(text, path_count):
    r.need(text.count(OLD_D) == path_count and text.count('R53_OK') == 1 and D not in text,
           'unexpected R53 script scaffold')
    return text.replace(OLD_D, D).replace('R53_OK', 'R54_OK')


def probe54():
    return variant(OLD_SCRIPTS[0], 3)


def lease54():
    return variant(OLD_SCRIPTS[1], 1)


# R53 and its R52 parent are private module instances in this process.
r.D, r.S, r.build, r.lease = D, S, probe54, lease54


def fit_code(net, target):
    return min(MAX_CODE, max(MIN_CODE, round(PILOT * (target/net)**(1/SLOPE))))


def matches(net, target):
    return abs(net/target-1) <= .05


class R54(r53.R53):
    def __init__(self, archive):
        super().__init__(archive)
        self.expired_pulls = set()

    def preflight(self):
        super().preflight()
        self.root(f'test ! -e {OLD_D} && test ! -L {OLD_D}', 'r53-stage-absent')

    def log(self, msg):
        super().log(msg.replace('R52_RETURN', 'R54_RETURN').replace('R52_STAGING_REMOVED', 'R54_STAGING_REMOVED'))

    def proof(self, action, *, direct=False, label=None):
        r.need(action in ('enter','dry-revert','candidate','revert','stock','stock-check','recover-stock'), 'unsupported proof')
        r.need(not direct or action in ('stock-check','recover-stock'), 'only stock verification can run from host')
        cmd = f'{D}/probe.sh {action} {self.epoch}' if direct else f'cat {S}/{action}.log'
        text = self.root(cmd, 'proof-'+action, 43 if direct else 12)[1]
        self.save((label or action)+'.native', text+'\n')
        r.need(f'R54_OK action={action} epoch={self.epoch} page=0 esd=reg_read' in text.splitlines(),
               'native route not proved: '+action)

    def execute(self):
        # R53 setup and the same recovery, but finish A with 25 ms/black.
        if self.asfound_dim:
            self.t('input keyevent KEYCODE_SHIFT_LEFT','undim')
            time.sleep(1.5)
        self.target_state('admission',bl=6692,active=True,regular=False)
        self.stage(); self.camera_start()
        self.settings_touched=True
        self.t('set -e; settings put system min_refresh_rate 120.0; settings put system peak_refresh_rate 120.0','force-120')
        time.sleep(1.4)
        r.need(self.keys()[2:4]==('120.0','120.0'),'fixed 120 request not verified')
        self.target_state('force-120',bl=6692,active=True)
        self.applier_touched=True
        r.need(self.panel('stop')=='stopped: stock registers verified' and
               self.panel('status').splitlines()==['inactive','stopped: stock registers verified'],'known applier did not verify stop')
        self.stop_verified=True
        self.resume(self.sleep())
        r.need(self.pin()==self.boot,'not the original boot after new wake')
        self.scene(255); self.setbl(512)
        self.target_state('stock-entry',bl=512,rgb=255)
        self.direct_probe_uncertain=True
        self.proof('stock-check',direct=True,label='initial-stock')
        self.direct_probe_uncertain=False
        self.white_black('S'); self.freeze_roi(); self.qualify_reference('S')
        self.scene(255); self.launch()
        self.white_black('A')
        a = self.qualify_reference('A')
        r.need(self.expns() == LONG and self.keys()[2:4]==('120.0','120.0'), 'precandidate exposure/rates differ')
        self.target_state('prepared-dark25', bl=512, rgb=0)
        self.rest('A',16); self.mark('go')
        r.need(self.wait('B.due',46)==0,'candidate did not complete reliable native I/O/readback')
        self.proof('candidate')
        self.capture_b_then_return(a)

    def b_window(self, label, ns, rgb, count):
        try:
            super().b_window(label, ns, rgb, count)
        except RemoteExit as exc:
            # A known camera-side burst rejection (including deadline) is
            # optical. Do not recast target, transport or receipt uncertainty.
            if re.fullmatch(re.escape(label+'-burst')+r': endpoint exit \d+', str(exc)):
                raise r.OpticalError(str(exc)) from exc
            raise

    def pull(self, key):
        if key in self.expired_pulls:
            raise r.OpticalError(f'{key}: online pull timed out; no retry')
        try:
            return super().pull(key)
        except ReadDeadline:
            # The alarm may fire before a .partial file even exists. Remember
            # the interrupted read explicitly for the deferred transfer pass.
            self.expired_pulls.add(key)
            raise

    def long_rois(self, label, count):
        start = time.monotonic()
        room = self.rest('B', 1)
        limit = min(DARK_READ_SEC if count==2 else PILOT_READ_SEC,
                    start + room - RETURN_HEADROOM_SEC - time.monotonic())
        if limit <= 0:
            raise r.WindowTime(f'{label}: no time for online RAW transfer and return')
        # GuardedADB.sync's socket timeout is per read, not a wall deadline.
        # Linux runner is single-threaded; the alarm unwinds the socket/file
        # contexts, across *both* black transfers and their ROI checks.
        r.need(signal.getitimer(signal.ITIMER_REAL) == (0.,0.), 'unexpected existing RAW wall timer')
        previous = signal.signal(signal.SIGALRM, expire_read)
        try:
            try:
                signal.setitimer(signal.ITIMER_REAL, limit)
                rois = [patch[20:-20,20:-20] for patch, _, _ in self.caps(label, LONG)]
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous)
        except ReadDeadline as exc:
            # A one-shot alarm can also interrupt the disarm itself. Finish
            # cleanup on that edge before returning to the optical route.
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
            raise r.WindowTime(f'{label}: online RAW wall budget expired') from exc
        if len(rois) != count:
            raise r.OpticalError(f'{label}: expected {count} guarded originals')
        return rois

    def pilot25(self, code, dark, floor, target):
        label = f'cal_Bp{code}_25000'
        self.b_window(label, LONG, code, 1)
        net = float(self.long_rois(label, 1)[0].mean()) - dark
        self.log(f'R54_PILOT code={code} net25={net:.4f} DN vsA={100*(net/target-1):+.3f}%')
        if not math.isfinite(net) or net < floor:
            raise r.OpticalError(f'{label}: below rough signal floor')
        return net

    def capture_b(self, a):
        self.rest('B', BLACK_SEC+PILOT_AND_FINAL_SEC)
        label = 'black_B_25000'
        self.b_window(label, LONG, 0, 2)
        dark_frames = self.long_rois(label, 2)
        dark = median(float(roi.mean()) for roi in dark_frames)
        rows = [roi.mean(axis=1) for roi in dark_frames]
        floor = max(2., *(4*1.4826*float(np.median(abs(row-np.median(row)))) for row in rows))
        self.log(f'R54_DARK own25={dark:.4f} DN rough_floor={floor:.3f}')

        self.rest('B', PILOT_AND_FINAL_SEC)
        code = PILOT
        net = self.pilot25(code, dark, floor, a)
        if not matches(net, a):
            code = fit_code(net, a)
            if code == PILOT:
                raise r.OpticalError('25-ms pilot outside ±5%; bounded correction does not change RGB')
            self.rest('B', PILOT_AND_FINAL_SEC)
            self.log(f'R54_CORRECTION RGB={PILOT}->{code}; must pass a second measured 25-ms pilot')
            net = self.pilot25(code, dark, floor, a)
            if not matches(net, a):
                raise r.OpticalError('second 25-ms pilot outside ±5%; no third point')

        self.rest('B', FINAL_SEC)
        self.b_window(f'cal_Bg{code}_25000', LONG, code, 3)
        self.rest('B', SHORT_SEC)
        self.b_window(f'day_Bg{code}_4000', SHORT, code, 3)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true'); mode.add_argument('--recon', action='store_true'); mode.add_argument('--run', action='store_true')
    args = ap.parse_args()
    os.umask(0o077)
    if args.check:
        probe54(); lease54()
        print('R54 R53 native/lease route preserved; only staging path and marker differ')
        return
    if args.recon:
        R54(None).preflight()
        return
    e = r.PRIVATE/'direct-r54-20261122'
    r.need(r.PRIVATE.stat().st_mode & 0o777 == 0o700, 'private archive permission')
    e.mkdir(mode=0o700); (e/'frames').mkdir(mode=0o700)
    b = R54(e); b.preflight()
    try:
        b.execute()
    finally:
        b.restore()


if __name__ == '__main__':
    try:
        main()
    except (r.Stop, ValueError, OSError) as exc:
        sys.exit(f'R54 stopped: {exc}')
