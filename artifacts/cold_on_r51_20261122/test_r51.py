"""Fixtures for the trace gate and display restored from real DPMS, not its label."""
import unittest
import subprocess

from decode import catalog, switch_catalog, trace, visible, health, prove_hot, EVENTS
from run import R51, Stop, NO_MATCH

DT=catalog()


def fixture(fps, later=False, overwritten=False, intermediate=False):
    lines=[]
    def add(name, text='', task=1):
        lines.append(f' kworker-{task} [002] ..... 30.{len(lines):06}: {name}: {text}\n')
    def mark(word): add('tracing_mark_write', 'R51 '+word)
    def event(name,text=''): add('r51_'+name,text)
    def pair(name, text):
        event(name,text)
        event(name+'_ret','rc=0')
    def ops(packets):
        for ty,ln,p in packets:
            data=p.ljust(4,b'\xff')
            args=f'type={ty:#x} len={ln} '+' '.join(f'{k}={v:#x}' for k,v in zip('abcd',data))
            event('wire',args); pair('ctrl',args); event('wire_ret','rc=0')
    mark('OPEN'); mark('BASE_PRE'); event('disable'); mark('BASE_OFF'); mark('BASE_WAKE')
    pair('setmode',f'fps=24 request={fps} reqflags=0x0 flags=0x0')
    event('display',f'fps={fps} flags=0x0'); event('enable',f'fps={fps} flags=0x0')
    event('set',f'kind=1 fps={fps} flags=0x0'); ops(DT[fps,'on']); event('set_ret','rc=0')
    ops([(0x39,3,b'\x51\x1a\x24')])
    if later:
        mark('HOT_PRE')
        if intermediate:
            event('switch','fps=120 flags=0x8')
            event('set','kind=21 fps=120 flags=0x8')
            ops(switch_catalog()['timing@7']); event('set_ret','rc=0')
        pair('setmode','fps=120 request=24 reqflags=0x8 flags=0x0')
        event('switch','fps=24 flags=0x8')
        event('set','kind=21 fps=24 flags=0x8'); ops(DT[24,'timing-switch']); event('set_ret','rc=0')
        if overwritten: ops([(0x39,4,b'\xff\x5a\xa5\x2d'),(0x39,3,b'\x99\x05\x00')])
        mark('HOT_SHORT_BEGIN'); mark('HOT_OPTICS')
    mark('BASE_AFTER'); mark('CLOSE_FENCE')
    return ''.join(lines)


def outcome(blob):
    m,e=trace(blob,True)
    return visible(m,e,'BASE',DT)


class Offline(unittest.TestCase):
    def test_distinguishes_positive_cold_and_on120_switch(self):
        cold=outcome(fixture(24)); hot=outcome(fixture(120,True))
        self.assertEqual(cold['status'],'cold24')
        self.assertEqual(hot['status'],'on120_hot24')
        self.assertIn('2D:99=0400',cold['signature'])
        self.assertNotIn('2D:99=0400',hot['signature'])
        self.assertEqual(cold['signature'][-2:],hot['signature'][-2:])

    def test_reject_missing_page_byte_return_or_loss(self):
        s=fixture(24)
        variants=(s.replace('a=0xff b=0x5a c=0xa5 d=0x2d','a=0xff b=0x5a c=0xa5 d=0x00',1),
                  s.replace('r51_wire_ret: rc=0','random: not a return',1),
                  s.replace('R51 BASE_WAKE','R51 BASE_WAKE\nCPU: 2 [LOST 1 EVENTS]',1))
        for bad in variants:
            with self.assertRaises(ValueError): outcome(bad)

    def test_any_late_write_vetoes_cold(self):
        self.assertEqual(outcome(fixture(24,True))['status'],'unheld')

    def test_hot_rejects_write_before_shutter(self):
        for bad in (False,True):
            m,e=trace(fixture(120,True,bad),True)
            if bad:
                with self.assertRaises(ValueError): prove_hot(m,e,DT,'HOT_SHORT_BEGIN')
            else:
                prove_hot(m,e,DT,'HOT_SHORT_BEGIN')

    def test_all_miss_and_drop_counters_required(self):
        s=' cpu0\noverrun: 0\ncommit overrun: 0\ndropped events: 0\n'
        s+=''.join(f'PROBE r51_{k} 0 0\n' for k in EVENTS)+'HEALTH final ONLINE 0\n'
        self.assertEqual(health(s)['missed'],0)
        self.assertEqual(health(s.replace('HEALTH final','HEALTH live'),'live')['missed'],0)
        for bad in (s.replace('PROBE r51_wire_ret 0 0','PROBE r51_wire_ret 0 1'),
                    s.replace('dropped events: 0','dropped events: 1'),s.replace('commit overrun: 0\n','')):
            with self.assertRaises(ValueError): health(bad)

    def test_nominal_120_idle_is_not_a_direct_hot_control(self):
        m,e=trace(fixture(120,True,intermediate=True),True)
        with self.assertRaisesRegex(ValueError,'intermediate switch'):
            prove_hot(m,e,DT,'HOT_OPTICS')

    def test_retrospective_hot_history_keeps_special_idle_table(self):
        m,e=trace(fixture(120,True,intermediate=True),True)
        result=prove_hot(m,e,DT,'HOT_OPTICS',allow_intermediate=True)
        self.assertFalse(result['direct_120_to24'])
        self.assertEqual([x['timing'] for x in result['switch_history']],['timing@7','timing@5'])
        self.assertEqual([x['nominal_fps'] for x in result['switch_history']],[120,24])
        self.assertIn('2D:83=7700',result['switch_history'][0]['signature'])

    def test_probed_name_collision_and_grep_error_are_not_absence(self):
        for flag, text, code in ('-','    r51_enable 0 0\n',2), ('-',' unrelated_probe 3 0\n',0), ('/nonexistent/r51','',2):
            ret=subprocess.run(['sh','-c', NO_MATCH+f'no_match -Eq "^[[:space:]]*r51_" {flag} || exit 2'],
                               input=text, text=True, capture_output=True)
            self.assertEqual(ret.returncode,code)

    def test_restore_off_observation_not_just_dozing_label(self):
        class Replay:
            off=R51.off
            power=lambda self:('601','Dozing')
            t=lambda self,*_: 'mCommittedState=OFF'
            def root(self,*_): return 0,self.native
        r=Replay(); r.native='Off\n4\n0\nEnforcing'
        self.assertEqual(r.off(),'601')
        for bad in ('Off\n0\n0\nEnforcing','On\n0\n0\nEnforcing','Off\n4\n512\nEnforcing'):
            r.native=bad
            with self.assertRaises(Stop): r.off()

    def test_uncertain_wake_never_retried_but_settings_aod_restored(self):
        class Replay:
            wake_once=R51.wake_once
            restore=R51.restore
            slept=True
            wake_pending=False
            aod_touched=rate_touched=stop_requested=True
            orig_aod=['null','0']
            ops=[]
            def off(self): return '601'
            def wake(self,old): self.ops.append('WAKE'); raise Stop('uncertain')
            def restore_settings(self): self.ops.append('settings')
            def aod(self): return self.orig_aod
            def t(self,_,label): self.ops.append(label)
        r=Replay()
        with self.assertRaises(Stop): r.wake_once('601')
        with self.assertRaisesRegex(Stop,'no START/WAKE repeat'): r.restore()
        self.assertEqual(r.ops,['WAKE','settings','restore-aod'])


if __name__=='__main__': unittest.main()
