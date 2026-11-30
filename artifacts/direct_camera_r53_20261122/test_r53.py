"""Offline tests of the R53 optical-only delta; no device access."""
import unittest
from unittest.mock import patch

import numpy as np

from run import R53, r, native52, probe53, lease53, D, fit_code, PilotClip, RESCUE_MARGIN


class Replay:
    capture_b=R53.capture_b
    capture_b_then_return=r.R52.capture_b_then_return

    def __init__(self, values, tight=False, bad_revert=False):
        self.values=iter(values)
        self.tight=tight
        self.bad_revert=bad_revert
        self.ops=[]

    def rest(self,slot,n):
        if self.tight and n==RESCUE_MARGIN: raise r.WindowTime('no rescue budget')
        return 120

    def pilot(self,code,dark):
        self.ops.append(('pilot',code))
        x=next(self.values)
        if isinstance(x,Exception): raise x
        return x

    def b_window(self,label,ns,code,n): self.ops.append((label,ns,code,n))
    def caps(self,*_): return [(np.full((660,85),.31),0,0)]
    def mark(self,k): self.ops.append(k)
    def proof(self,k):
        self.ops.append(k)
        if self.bad_revert: raise r.Stop('reversal unproved')
    def wait(self,*_): return 0
    def audit(self,*_): pass
    def white_black(self,slot): self.ops.append(slot)
    def log(self,*_): pass


def pilots(rr):
    return [x[1] for x in rr.ops if isinstance(x,tuple) and x[0]=='pilot']


class Safety(unittest.TestCase):
    def test_native_path_marker_only(self):
        for new,old in ((probe53(),native52.build()),(lease53(),native52.lease())):
            self.assertEqual(new.replace(D,native52.D).replace('R53_OK','R52_OK'),old)

    def test_sub20_supported_only_for_sizing(self):
        rr=Replay([9.])
        rr.capture_b_then_return(146.)
        final=fit_code(32,9.,146*4/25)
        self.assertEqual(pilots(rr),[32])
        self.assertEqual(rr.ops,[('black_Bshort_4000',4000000,0,1),('pilot',32),
            (f'day_Bg{final}_4000',4000000,final,3),(f'cal_Bg{final}_25000',25000000,final,3),
            ('black_B_25000',25000000,0,2),'return','revert','R','finish'])

    def test_at_most_one_rescue(self):
        for seq,expected in (([PilotClip('clip'),10.],[32,8]), ([0.,9.],[32,64]),
                             ([PilotClip('clip'),PilotClip('clip')],[32,8]), ([0.,.2],[32,64]),
                             ([0.,PilotClip('clip')],[32,64]), ([PilotClip('clip'),0.],[32,8])):
            rr=Replay(seq)
            rr.capture_b_then_return(146.)
            self.assertEqual(pilots(rr),expected)
            self.assertEqual(rr.ops[-4:],['return','revert','R','finish'])
            self.assertNotIn('go',rr.ops)

    def test_insufficient_rescue_margin_or_bad_original_preserves_R(self):
        for bad,tight in ((PilotClip('clip'),True),(r.OpticalError('native tags invalid'),False),(0.,True)):
            rr=Replay([bad],tight=tight)
            rr.capture_b_then_return(146.)
            self.assertEqual(pilots(rr),[32])
            self.assertEqual(rr.ops[-4:],['return','revert','R','finish'])

    def test_unproved_reversal_not_optical_A_prime(self):
        rr=Replay([r.OpticalError('optical only')],bad_revert=True)
        with self.assertRaises(r.Stop): rr.capture_b_then_return(146.)
        self.assertNotIn('R',rr.ops)
        self.assertNotIn('finish',rr.ops)

    def test_bad_raster_only_is_optical(self):
        rr=R53.__new__(R53)
        with patch.object(r.R52,'target_state',side_effect=r.Stop('pilot-pre: central screen is not the requested flat')):
            with self.assertRaises(r.OpticalError): rr.target_state('pilot-pre',bl=512,rgb=32)
        with patch.object(r.R52,'target_state',side_effect=r.Stop('pilot-pre: BL/display policy')):
            with self.assertRaises(r.Stop) as got: rr.target_state('pilot-pre',bl=512,rgb=32)
            self.assertNotIsInstance(got.exception,r.OpticalError)

    def test_old_reserve_cannot_start_rescue(self):
        rr=Replay([PilotClip('clip')]); requested=[]
        def rest(slot,minimum):
            requested.append(minimum)
            if minimum>78: raise r.WindowTime('black25 would miss')
            return 78
        rr.rest=rest
        rr.capture_b_then_return(146.)
        self.assertIn(96,requested)
        self.assertEqual(pilots(rr),[32])
        self.assertEqual(rr.ops[-4:],['return','revert','R','finish'])


if __name__=='__main__': unittest.main()
