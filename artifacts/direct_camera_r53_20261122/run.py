#!/usr/bin/env python3
"""R53: isolated R52 executor, with a dark 4-ms B sizing route."""
import argparse
from hashlib import blake2b
import importlib.util
import os
from pathlib import Path
import re
import sys
import time

import numpy as np

HERE=Path(__file__).resolve().parent
R52_DIR=HERE.parent/'direct_camera_r52_20261122'
sys.path.insert(0,str(R52_DIR))
import build_probe as native52

# Separate module instance: all device operations in it resolve the new
# staging path, without modifying the R52 executor or its archive.
spec=importlib.util.spec_from_file_location('_r53_inherited',R52_DIR/'run.py')
r=importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
from direct_camera_r42_20261121.geometry import read_native
from direct_camera_r48_20261121.measure import native_orientation

D='/data/adb/legion-r53-probe'
S=D+'/lease.once'
PILOT=32
# Budget after the first pilot: 19s rescue+transfer, 23s short, 25s flat,
# 24s own-black admission and 5s headroom, based on R52 wall times.
RESCUE_MARGIN=96


def variant(text, path_count):
    r.need(text.count(native52.D)==path_count and text.count('R52_OK')==1,'unexpected R52 generator scaffold')
    return text.replace(native52.D,D).replace('R52_OK','R53_OK')


def probe53():
    return variant(native52.build(),3)


def lease53():
    return variant(native52.lease(),1)


r.D,r.S,r.build,r.lease=D,S,probe53,lease53


class PilotClip(r.OpticalError):
    pass


def fit_code(code, net, target):
    # A sizing heuristic only: check the selected code in separate actual
    # long/short windows, never qualify a brightness match from this model.
    x=code/255
    linear=x/12.92 if x<=.04045 else ((x+.055)/1.055)**2.4
    want=linear*target/net
    enc=want*12.92 if want<=.0031308 else 1.055*want**(1/2.4)-.055
    return min(255,max(1,round(255*enc)))


class R53(r.R52):
    def __init__(self, archive):
        super().__init__(archive)
        self.rgb_seen=None

    def preflight(self):
        super().preflight()
        self.root(f'test ! -e {native52.D} && test ! -L {native52.D}','previous-stage-absent')

    def log(self,msg):
        super().log(msg.replace('R52_RETURN','R53_RETURN').replace('R52_STAGING_REMOVED','R53_STAGING_REMOVED'))

    def scene(self,rgb):
        # Only avoid repeating the same HTML launch. The original pre/post
        # target-state gates still check the actual central RGB and activity.
        if self.rgb_seen!=rgb:
            self.rgb_seen=None
            super().scene(rgb)
            self.rgb_seen=rgb

    def target_state(self,tag,*,bl,rgb=None,**kw):
        try:
            return super().target_state(tag,bl=bl,rgb=rgb,**kw)
        except r.Stop as exc:
            # R50's exact mismatch is emitted after all state/transport gates.
            # Do not classify other Stop subclasses or other reasons as optics.
            if rgb is not None and type(exc) is r.Stop and exc.args==(f'{tag}: central screen is not the requested flat',):
                raise r.OpticalError(str(exc)) from exc
            raise

    def proof(self, action, *, direct=False, label=None):
        r.need(action in ('enter','dry-revert','candidate','revert','stock','stock-check','recover-stock'), 'unsupported proof')
        r.need(not direct or action in ('stock-check','recover-stock'),'only stock verification can run from host')
        cmd=f'{D}/probe.sh {action} {self.epoch}' if direct else f'cat {S}/{action}.log'
        text=self.root(cmd,'proof-'+action,43 if direct else 12)[1]
        self.save((label or action)+'.native',text+'\n')
        r.need(f'R53_OK action={action} epoch={self.epoch} page=0 esd=reg_read' in text.splitlines(),
               'native route not proved: '+action)

    def execute(self):
        # R52 setup and recovery contract; only the optical route after A is
        # different. No 120-special-idle acceptance at measurement brightness.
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
        a=self.qualify_reference('A')
        # Camera and raster proven ready on the safe side of 'go'.
        self.expo(4000000)
        r.need(self.expns()==4000000 and self.keys()[2:4]==('120.0','120.0'),'precandidate exposure/rates differ')
        self.target_state('prepared-dark4',bl=512,rgb=0)
        self.rest('A',16); self.mark('go')
        r.need(self.wait('B.due',46)==0,'candidate did not complete reliable native I/O/readback')
        self.proof('candidate')
        self.capture_b_then_return(a)

    def pilot(self, code, dark):
        label=f'day_Bp{code}_4000'
        self.b_window(label,4000000,code,1)
        path=self.pull(self.bound[label]['frames'][0])
        try:
            with native_orientation(6):
                raw,black,white=read_native(path,4000.)
        except (OSError,ValueError) as exc:
            raise r.OpticalError(f'{label}: invalid native tags/format') from exc
        y0,y1,x0,x1=self.roi
        patch=raw[2*(y0-20):2*(y1+20),2*(x0-20):2*(x1+20)]
        digest=blake2b(patch.tobytes(),digest_size=16).digest()
        if digest in self.field_seen or (patch==0).any():
            raise r.OpticalError(f'{label}: duplicate or storage floor, not a clip rescue')
        self.field_seen.add(digest)
        if (patch>=white).any():
            raise PilotClip(f'{label}: {int((patch>=white).sum())} guarded clipped sites')
        signal=float(patch[40:-40:2,40:-40:2].mean())-black-dark
        self.log(f'R53_PILOT code={code} net4={signal:.4f} DN (sizing only)')
        return signal

    def capture_b(self, a):
        self.rest('B',28)
        dark_label='black_Bshort_4000'
        self.b_window(dark_label,4000000,0,1)
        dark_patch,*_=self.caps(dark_label,4000000)[0]
        roi=dark_patch[20:-20,20:-20]
        dark=float(roi.mean())
        row=roi.mean(axis=1)
        floor=max(2.,4*1.4826*float(np.median(abs(row-np.median(row)))))
        self.log(f'R53_DARK own4={dark:.4f} DN rough_floor={floor:.3f}')
        self.rest('B',63)
        code=PILOT
        try:
            net=self.pilot(code,dark)
        except PilotClip as exc:
            self.log(f'R53_SIZING {exc}; at most one darker rescue')
            self.rest('B',RESCUE_MARGIN)
            code=8
            net=self.pilot(code,dark)
        else:
            if net<floor:
                self.log('R53_SIZING below rough floor; at most one brighter rescue')
                self.rest('B',RESCUE_MARGIN)
                code=64
                net=self.pilot(code,dark)
        if net<floor:
            raise r.OpticalError('neither sizing point resolved above own-black noise')
        final=fit_code(code,net,a*4/25)
        self.log(f'R53_FIT RGB={final} from pilot {code}; qualification waits for measured 25ms net')
        # Keep the primary short optical observation even if an optional RGB
        # rescue or a slow link would leave insufficient time for matching.
        self.rest('B',35)
        self.b_window(f'day_Bg{final}_4000',4000000,final,3)
        self.rest('B',36)
        self.b_window(f'cal_Bg{final}_25000',25000000,final,3)
        self.rest('B',24)
        self.b_window('black_B_25000',25000000,0,2)


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    m=ap.add_mutually_exclusive_group(required=True)
    m.add_argument('--check',action='store_true'); m.add_argument('--recon',action='store_true'); m.add_argument('--run',action='store_true')
    a=ap.parse_args(); os.umask(0o077)
    if a.check:
        probe53(); lease53(); print('R53 R52 native/lease route preserved; only staging path and marker differ'); return
    if a.recon:
        R53(None).preflight(); return
    e=r.PRIVATE/'direct-r53-20261122'
    r.need(r.PRIVATE.stat().st_mode & 0o777==0o700,'private archive permission')
    e.mkdir(mode=0o700); (e/'frames').mkdir(mode=0o700)
    b=R53(e); b.preflight()
    try:
        b.execute()
    finally:
        b.restore()


if __name__=='__main__':
    try:
        main()
    except (r.Stop,ValueError,OSError) as exc:
        sys.exit(f'R53 stopped: {exc}')
