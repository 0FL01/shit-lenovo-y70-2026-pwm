"""Offline regression of the same-wake optical return and uncertain power/I/O paths."""
import unittest
from unittest.mock import patch
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from run import R52, Stop, WindowTime, OpticalError, CAMERA_WINDOW_GUARD
from direct_camera_r50_20261122.run import LinkError


class Replay:
    capture_b_then_return=R52.capture_b_then_return

    def __init__(self,fault=None,wait_rc=0,proof_bad=False):
        self.ops=[]; self.fault=fault; self.wait_rc=wait_rc; self.proof_bad=proof_bad

    def capture_b(self,a):
        self.ops.append('B')
        if self.fault: raise self.fault

    def mark(self,key): self.ops.append(key)
    def wait(self,key,_): self.ops.append(key); return self.wait_rc
    def proof(self,key):
        self.ops.append(key)
        if self.proof_bad: raise Stop('no reliable return')
    def audit(self,key): self.ops.append(key)
    def white_black(self,key): self.ops.append(key)
    def log(self,*_): pass


class Cases(unittest.TestCase):
    def test_early_B_and_clipped_B_still_make_R(self):
        for error in (WindowTime('11<26'),OpticalError('clipped pilot'),None):
            r=Replay(error)
            r.capture_b_then_return(145.)
            self.assertEqual(r.ops,['B','return','R.due','revert','reverted','R','finish'])

    def test_uncertain_IO_never_enters_optical_return(self):
        for r in (Replay(LinkError('unknown I/O')),Replay(wait_rc=3),Replay(proof_bad=True)):
            with self.assertRaises(Stop): r.capture_b_then_return(145.)
            self.assertNotIn('R',r.ops)
            self.assertNotIn('finish',r.ops)

    def test_verified_dozing_is_not_a_name_only_proof(self):
        class Mock:
            off=R52.off
            power=lambda self:('88','Dozing')
            t=lambda self,*_: 'mCommittedState=OFF'
            def root(self,*_): return 0,self.v
        m=Mock()
        for v in ('Off\n0\n0\nEnforcing','On\n4\n0\nEnforcing','Off\n4\n512\nEnforcing','Off\n4\n0\nPermissive'):
            m.v=v
            with self.assertRaises(Stop): m.off()
        m.v='Off\n4\n0\nEnforcing'; self.assertEqual(m.off(),'88')

    def test_ambiguous_wake_is_not_retried(self):
        class Mock:
            resume=R52.resume
            restore_target=R52.restore_target
            wake_pending=False
            staged=True
            settings_touched=True
            wakes=0
            off=lambda self:'88'
            def wake(self,*_): self.wakes+=1; raise Stop('WAKE sent but fresh epoch not confirmed')
        m=Mock()
        with self.assertRaises(Stop): m.resume('88')
        with self.assertRaises(Stop): m.restore_target()
        with self.assertRaises(Stop): m.resume('88')
        self.assertEqual(m.wakes,1)

    def test_full_burst_reservation_after_prep(self):
        class Replay:
            b_window=R52.b_window
            def scene(self,*_): pass
            def expo(self,*_): pass
            def target_state(self,*_,**kw): pass
            def rest(self,slot,margin): return 12  # Former 10 s gate let this burst run.
            def c(self,cmd,label):
                assert label=='camera-uptime', 'camera shutter dispatched without full budget'
                return '800.50'
        with patch('run.time.monotonic',side_effect=[100.,114.,114.3]):
            with self.assertRaises(WindowTime): Replay().b_window('day_Bg120_4000',4000000,120,3)

    def test_camera_refuses_late_delivery(self):
        # Execute the emitted device-local guard against fake camera uptime.
        cache=Path.home()/'.cache/opencode-tmp/opencode'
        with TemporaryDirectory(dir=cache if cache.is_dir() else None) as tmp:
            f=Path(tmp)/'uptime'; f.write_text('114.63 0.0\n')
            src=CAMERA_WINDOW_GUARD.replace('/proc/uptime',str(f))
            src=src.replace('/system/bin/sh','sh')
            for cutoff,expected in ((125,4),(150,0)):
                p=subprocess.run(['sh','-c',src,'guard',str(cutoff),'24','echo release','3'],capture_output=True,text=True)
                self.assertEqual(p.returncode,expected)
                self.assertEqual(p.stdout,'' if expected else 'release\n')


if __name__=='__main__': unittest.main()
