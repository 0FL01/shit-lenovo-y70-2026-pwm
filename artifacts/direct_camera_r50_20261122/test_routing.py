"""Offline regression for R49's missed A′; no devices or device mocks on ADB."""
from pathlib import Path
import subprocess
import unittest

from run import Bench, LinkError, OpticalError, RemoteExit, Stop, WindowTime, probe_source


class Replay:
    capture_b_then_return = Bench.capture_b_then_return

    def __init__(self, error=None, wait_rc=0, fail_proof=False):
        self.error = error
        self.wait_rc = wait_rc
        self.fail_proof = fail_proof
        self.ops = []

    def capture_b(self, _):
        self.ops.append('B')
        if self.error:
            raise self.error

    def log(self, _):
        pass

    def mark(self, key):
        self.ops.append(key)

    def wait(self, key, _):
        self.ops.append(key)
        return self.wait_rc

    def proof(self, action):
        self.ops.append(action)
        if self.fail_proof:
            raise Stop('unproved reply')

    def audit(self, label, *_):
        self.ops.append(label)

    def window(self, label, *_):
        self.ops.append(label)


class Routing(unittest.TestCase):
    def test_short_B_preserves_priority_R(self):
        for error in (None, WindowTime('19 < 25'), OpticalError('candidate CAL clipped')):
            r = Replay(error)
            r.capture_b_then_return(188.)
            self.assertEqual(r.ops, ['B', 'return', 'R.due', 'revert', 'reverted',
                                     'day_R_4000', 'cal_R_25000', 'black_R_25000', 'finish'])

    def test_uncertain_transport_not_an_optical_skip(self):
        r = Replay(LinkError('lost receipt'))
        with self.assertRaises(LinkError):
            r.capture_b_then_return(188.)
        self.assertEqual(r.ops, ['B'])

    def test_burst_short_or_failed_camera_still_admits_R(self):
        for output in ('25098582 /sdcard/DCIM/Camera/IMG_test.DNG', RemoteExit('shutter failed')):
            r = Replay()
            r.save = lambda *_: None

            def sh(*_, **kw):
                if isinstance(output, Exception):
                    raise output
                return 0, output

            r.c = lambda *args: Bench.c(r, *args)
            r.sh = sh
            r.capture_b = lambda _: Bench.burst(r, 'black_B_25000', 2)
            r.capture_b_then_return(188.)
            self.assertEqual(r.ops, ['return', 'R.due', 'revert', 'reverted',
                                     'day_R_4000', 'cal_R_25000', 'black_R_25000', 'finish'])

    def test_camera_exposure_missing_or_command_failed_still_admits_R(self):
        for output in ('', '0', RemoteExit('dumpsys failed'), LinkError('camera transport lost')):
            r = Replay()

            def sh(*_, **kw):
                if isinstance(output, Exception):
                    raise output
                return 0, output

            r.c = lambda *args: Bench.c(r, *args)
            r.sh = sh
            r.capture_b = lambda _: Bench.expns(r)
            if isinstance(output, LinkError):
                with self.assertRaises(LinkError):
                    r.capture_b_then_return(188.)
                self.assertEqual(r.ops, [])
            else:
                r.capture_b_then_return(188.)
                self.assertEqual(r.ops, ['return', 'R.due', 'revert', 'reverted',
                                         'day_R_4000', 'cal_R_25000', 'black_R_25000', 'finish'])

    def test_no_R_without_reversal_receipt(self):
        for r in (Replay(wait_rc=3), Replay(fail_proof=True)):
            with self.assertRaises(Stop):
                r.capture_b_then_return(188.)
            self.assertNotIn('day_R_4000', r.ops)
            self.assertNotIn('finish', r.ops)

    def test_bad_B_transfer_does_not_discard_R(self):
        r = Replay()
        r.queue = dict.fromkeys(('Bg__1', 'R__1', 'Bg__2', 'R__2'))
        r.bound = {'day_R_4000': {'slot': 'R', 'frames': ['R__1', 'R__2']}}
        r.save = lambda *_: None

        def pull(key):
            r.ops.append(key)
            if key == 'Bg__1':
                raise OpticalError('prior partial retained; no retry')

        r.pull = pull
        with self.assertRaises(OpticalError):
            Bench.transfer_pending(r)
        self.assertEqual(r.ops, ['R__1', 'R__2', 'Bg__1', 'Bg__2'])

    def test_generated_shell_and_local_owner_parse(self):
        probe = probe_source()  # R49 native rollback, readback and journal replays
        self.assertNotIn('/data/adb/legion-r49-probe', probe)
        self.assertIn('revert)    write_9e 0x11', probe)
        self.assertIn('R50_OK action=', probe)
        subprocess.run(['sh', '-n'], input=probe, text=True, check=True)
        subprocess.run(['sh', '-n', Path(__file__).with_name('lease.sh')], check=True)


if __name__ == '__main__':
    unittest.main()
