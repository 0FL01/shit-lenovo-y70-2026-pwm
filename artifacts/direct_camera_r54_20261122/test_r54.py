"""Replay the actual B control flow and guarded ROI reads without devices."""
import signal
import time
import unittest
from unittest.mock import patch

import numpy as np

from run import (D, LONG, OLD_D, OLD_SCRIPTS, PILOT_AND_FINAL_SEC, R54, SHORT,
                 RemoteExit, fit_code, lease54, probe54, r, r53)


class Replay(R54):
    def __init__(self, pilots, *, room=125, bad_revert=False):
        self.pilots = iter(pilots)
        self.left = room
        self.bad_revert = bad_revert
        self.ops, self.bound, self.field_seen = [], {}, set()
        self.expired_pulls = set()
        self.roi = (20,24,20,24)
        self.serial = 0

    def rest(self, _, required):
        if self.left < required:
            raise r.WindowTime(f'{self.left}s < {required}s')
        return self.left

    def b_window(self, label, ns, code, count):
        self.ops.append(('shoot', label, ns, code, count))
        self.bound[label] = {'frames': [(label, ns, i) for i in range(count)]}
        self.left -= 22 if label.startswith('black') else 21 if label.startswith('cal_Bp') else 26 if ns==LONG else 32

    def pull(self, key):
        return key

    def read(self, key, us):
        label, ns, frame = key
        self.ops.append(('raw', label, us, frame))
        assert ns == LONG and us == 25000
        dn = (50, 52)[frame] if label.startswith('black') else next(self.pilots)
        self.serial += 1
        raw = np.full((88, 88), 64+dn)
        raw[1, 1] += self.serial  # distinguish actual releases, without altering G1 mean
        return raw, 64., 1023.

    def mark(self, key): self.ops.append(key)
    def wait(self, *_): return 0
    def proof(self, action):
        self.ops.append(action)
        if self.bad_revert: raise r.Stop('reversal unproved')
    def audit(self, *_): pass
    def white_black(self, slot): self.ops.append(slot)
    def log(self, *_): pass


def route(b):
    with patch('direct_camera_r50_20261122.run.read_native', b.read):
        b.capture_b_then_return(146.)
    return b.ops


class Routing(unittest.TestCase):
    def assert_return(self, ops):
        self.assertEqual(ops[-4:], ['return', 'revert', 'R', 'finish'])
        self.assertNotIn('go', ops)

    def test_scripts_only_path_and_marker(self):
        for new, old, base in zip((probe54(),lease54()), OLD_SCRIPTS,
                                  (r53.native52.build(),r53.native52.lease())):
            self.assertEqual(new.replace(D, OLD_D).replace('R54_OK','R53_OK'), old)
            self.assertEqual(new.replace(D,r53.native52.D).replace('R54_OK','R52_OK'), base)

    def test_physical_own_black_and_long_pilot_before_independent_final(self):
        ops = route(Replay([197.]))  # without own black subtraction this misses by 35%
        self.assertEqual(ops[:-4], [
            ('shoot','black_B_25000',LONG,0,2),
            ('raw','black_B_25000',25000,0), ('raw','black_B_25000',25000,1),
            ('shoot','cal_Bp41_25000',LONG,41,1), ('raw','cal_Bp41_25000',25000,0),
            ('shoot','cal_Bg41_25000',LONG,41,3), ('shoot','day_Bg41_4000',SHORT,41,3),
        ])
        self.assert_return(ops)

    def test_correction_needs_a_second_long_original_and_no_third(self):
        code = fit_code(175.,146.)
        self.assertNotEqual(code,41)
        for next_dn in (197., 240.):
            ops = route(Replay([226., next_dn]))
            second = f'cal_Bp{code}_25000'
            self.assertIn(('shoot',second,LONG,code,1),ops)
            self.assertIn(('raw',second,25000,0),ops)
            self.assertEqual(sum(isinstance(x,tuple) and x[0]=='shoot' and x[1].startswith('cal_Bp') for x in ops),2)
            self.assertEqual(('shoot',f'cal_Bg{code}_25000',LONG,code,3) in ops, next_dn==197.)
            self.assert_return(ops)
        self.assertEqual((fit_code(1.,146.),fit_code(999.,146.)),(49,33))

    def test_rails_below_floor_and_deadline_do_not_authorize_final(self):
        for pilots, room in (([959.],125),([51.1],125),([226.],22+21+PILOT_AND_FINAL_SEC-1),([],100)):
            ops = route(Replay(pilots,room=room))
            self.assertFalse(any(isinstance(x,tuple) and x[0]=='shoot' and 'Bg' in x[1] for x in ops))
            self.assertLessEqual(sum(isinstance(x,tuple) and x[0]=='shoot' and x[1].startswith('cal_Bp') for x in ops),1)
            self.assert_return(ops)

    def test_timed_camera_rejection_is_optical_only(self):
        instance = R54.__new__(R54)
        for message, expected in (('pilot-burst: endpoint exit 4', r.OpticalError),
                                  ('pilot-pre: endpoint exit 2', RemoteExit)):
            with patch.object(r53.R53,'b_window',side_effect=RemoteExit(message)):
                with self.assertRaises(expected): instance.b_window('pilot',LONG,41,1)

    def test_cumulative_online_black_deadline_cancels_second_pull_without_retry(self):
        class Slow(Replay):
            pull = R54.pull

        b = Slow([])
        def stream(key):
            # Each pull alone fits; the second must not get a fresh timer.
            time.sleep(.06)
            return key

        with patch('run.DARK_READ_SEC', .1), patch.object(r53.R53,'pull',side_effect=stream) as pull:
            ops = route(b)
            self.assert_return(ops)
            self.assertFalse(any(isinstance(x,tuple) and 'cal_Bp' in x[1] for x in ops))
            key, = b.expired_pulls
            self.assertEqual(key, ('black_B_25000',LONG,1))
            with self.assertRaises(r.OpticalError): b.pull(key)
            self.assertEqual(pull.call_count, 2)

    def test_alarm_at_disarm_is_optical_and_restores_handler(self):
        previous = signal.getsignal(signal.SIGALRM)
        setitimer = signal.setitimer
        fired = False

        def at_disarm(timer, duration):
            nonlocal fired
            if duration == 0 and not fired:
                fired = True
                signal.raise_signal(signal.SIGALRM)
            return setitimer(timer, duration)

        with patch('run.signal.setitimer', side_effect=at_disarm):
            ops = route(Replay([]))
        self.assertTrue(fired)
        self.assert_return(ops)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL),(0.,0.))
        self.assertEqual(signal.getsignal(signal.SIGALRM),previous)

    def test_unproved_revert_does_not_admit_a_prime(self):
        b = Replay([959.],bad_revert=True)
        with self.assertRaises(r.Stop): route(b)
        self.assertEqual(b.ops[-2:],['return','revert'])
        self.assertNotIn('R',b.ops)


if __name__ == '__main__':
    unittest.main()
