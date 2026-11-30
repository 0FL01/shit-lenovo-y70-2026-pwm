#!/usr/bin/env python3
"""Read only: native chronological R51 trace, per-task returns and DT prefix proof."""
import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'06-tools'))
from audit_pwm_archive import parse_packets

PAIR = {'wire', 'ctrl', 'setmode', 'set'}
EVENTS = PAIR | {f'{k}_ret' for k in PAIR} | {'hfi', 'display', 'enable', 'disable', 'nolp', 'switch'}
LINE = re.compile(r'^\s*.*?-(\d+)\s+\[(\d+)\]\s+\S+\s+(\d+\.\d+):\s+(?:legion_r51:)?(\w+):\s*(.*)$')
DT = ROOT/'artifacts/device_tree/selected_boe_v4/qcom,mdss-dsi-display-timings'


def check(ok, why):
    if not ok:
        raise ValueError(why)


@dataclass
class Event:
    i: int
    key: tuple
    time: float
    kind: str
    fields: dict
    end: int = -1
    rc: int | None = None

    def num(self, name):
        return int(self.fields[name], 0)

    def packet(self):
        size = self.num('len')
        check(0 <= size <= 65536, 'invalid tx length')
        data = bytes(self.num(k) for k in 'abcd'[:size])
        return self.num('type'), size, data


def trace(data, complete):
    check(not re.search(r'LOST \d+ EVENTS|EVENTS DROPPED', data, re.I), 'trace_pipe reported lost events')
    if not complete and not data.endswith('\n'):
        data = data.rpartition('\n')[0]  # live regular-file snapshot can end mid-record
    markers, events, pending = {}, [], defaultdict(list)
    for i, line in enumerate(data.splitlines()):
        m = LINE.match(line)
        if not m:
            check('r51_' not in line and 'R51 ' not in line, 'unparseable R51 trace record')
            continue
        pid, cpu, stamp, name, desc = m.groups()
        if name in ('tracing_mark_write', 'print') and desc.startswith('R51 '):
            key = desc[4:].strip()
            check(key not in markers, 'duplicate scope marker')
            markers[key] = i
            if key == 'CLOSE_FENCE':
                break
            continue
        if not name.startswith('r51_') or 'OPEN' not in markers:
            continue
        kind = name[4:]
        check(kind in EVENTS, 'unexpected R51 event')
        key = (pid, cpu if pid == '0' else '')
        fields = dict(re.findall(r'\b([a-z]+)=(\S+)', desc))
        if kind.endswith('_ret'):
            active = pending[key,kind[:-4]]
            check(bool(active), f'unpaired native {kind} return')
            event = active.pop()
            event.end, event.rc = i, int(fields['rc'], 0)
        else:
            e = Event(i, key, float(stamp), kind, fields)
            events.append(e)
            if kind in PAIR:
                pending[key,kind].append(e)
    check('OPEN' in markers and (not complete or 'CLOSE_FENCE' in markers), 'trace fence missing')
    if complete:
        check(not any(pending.values()), 'unclosed native calls at end fence')
    return markers, events


def health(s, phase='final'):
    cpus = re.findall(r'^\s*cpu(\d+)$', s, re.M)
    counters = re.findall(r'^\s*(?:overrun|commit overrun|dropped events)\s*:\s*(\d+)\s*$', s, re.M)
    probes = re.findall(r'^PROBE r51_(\w+)\s+(\d+)\s+(\d+)$', s, re.M)
    check(cpus and len(cpus) == len(set(cpus)) and len(counters) == 3*len(cpus)
          and not any(map(int, counters)), 'CPU buffer drops/overruns or incomplete stats')
    check({name for name, _, _ in probes} == EVENTS and len(probes) == len(EVENTS)
          and not any(int(miss) for _, _, miss in probes), 'missing kprobe counters or nonzero misses')
    check(re.search(r'^HEALTH '+phase+r' ONLINE \S+$', s, re.M), 'health fence missing')
    return dict(cpus=len(cpus), probe_hits={k: int(n) for k,n,_ in probes}, missed=0, lost=0)


def catalog():
    modes = {}
    for info in sorted(DT.glob('timing@*')):
        h = int.from_bytes((info/'qcom,mdss-dsi-panel-framerate').read_bytes(), 'big')
        if info.name not in ('timing@0', 'timing@4', 'timing@5'):
            continue
        for name in ('on', 'timing-switch'):
            p = parse_packets((info/f'qcom,mdss-dsi-{name}-command').read_bytes())
            packets = [(bytes.fromhex(x['header'])[0], len(data), data[:4]) for x in p
                       for data in [bytes.fromhex(x['payload'])]]
            modes[h,name] = packets
    return modes


def signature(packets):
    page = None
    out = []
    for typ,n,b in packets:
        if n == 4 and b[:3] == b'\xff\x5a\xa5':
            page = b[3]
        elif page == 0x2d and n and b[0] in (0x83, 0x99, 0x98, 0xa0, 0xf2, 0xcd):
            out.append(f'2D:{b[0]:02X}={b[1:].hex().upper()}')
    return out


def in_set(events, cmd, kind, packets):
    return [e.packet() for e in events if e.kind==kind and e.key==cmd.key and cmd.i < e.i < cmd.end] == packets


def benign(packet):
    # After a qualified set accept only DCS brightness, DSC PPS and reads.
    typ,n,b = packet
    return typ in (0x04,0x06,0x14,0x24,0x0a) or (n==3 and b[:1]==b'\x51' and typ in (0x39,0x15))


def hot24_sets(events, modes):
    expected=modes[24,'timing-switch']
    return [e for e in events if e.kind=='set' and e.num('kind')==21 and e.num('fps')==24 and e.rc==0
             and all(in_set(events,e,k,expected) for k in ('wire','ctrl'))]


def switch_catalog():
    """Keep timing identities: special-idle modes also advertise nominal 120."""
    out = {}
    for info in sorted(DT.glob('timing@*')):
        packets = parse_packets((info/'qcom,mdss-dsi-timing-switch-command').read_bytes())
        out[info.name] = [(bytes.fromhex(p['header'])[0], len(data), data[:4])
                          for p in packets for data in [bytes.fromhex(p['payload'])]]
    return out


def prove_hot(markers, events, modes, endpoint, *, allow_intermediate=False):
    start, end=markers['HOT_PRE'],markers[endpoint]
    ev=[e for e in events if start<e.i<end]
    all_switches=[e for e in ev if e.kind=='switch']
    switches=[e for e in ev if e.kind=='switch' and e.num('fps')==24]
    check(len(switches)==1 and not any(e.kind in ('enable','hfi','disable','nolp') for e in ev),'hot24 mode path unproved')
    check(allow_intermediate or len(all_switches)==1, 'intermediate switch: not a direct 120-to-24 control')
    check(all(e.end<end and e.rc is not None and e.rc>=0 for e in ev if e.kind in PAIR),'unproved hot transfer')
    sets=hot24_sets(ev,modes)
    first=markers['HOT_SHORT_BEGIN']
    check(len(sets)==1 and switches[0].i < sets[0].i < sets[0].end < first,'hot24 native set not proved before shutter')
    late=[e for e in ev if e.i>sets[0].end]
    check(all(benign(e.packet()) for e in late if e.kind in ('wire','ctrl')) and
           not any(e.kind=='setmode' and e.num('request')!=24 for e in late),'hot24 overwritten before/end optics')
    all_sets=[e for e in ev if e.kind=='set' and e.num('kind')==21]
    check(len(all_sets)==len(all_switches) and all_sets[-1] is sets[0], 'unaccounted timing switch scope')
    history=[]
    candidates=switch_catalog()
    for switch,cmd in zip(all_switches,all_sets):
        check(switch.i < cmd.i < cmd.end and switch.key==cmd.key, 'timing switch/set order differs')
        matches=[name for name,packets in candidates.items()
                 if all(in_set(ev,cmd,k,packets) for k in ('wire','ctrl'))]
        check(len(matches)==1, 'unqualified or ambiguous intermediate timing table')
        history.append(dict(timing=matches[0], nominal_fps=cmd.num('fps'),
                            packets=len(candidates[matches[0]]), signature=signature(candidates[matches[0]])))
    return dict(status='hot24_held', direct_120_to24=len(all_switches)==1, switch_history=history)


def visible(m, es, tag, modes, end=None):
    end = end or tag+'_AFTER'
    a, off, w, z = [m[tag+'_'+label] if label else m[end] for label in ('PRE','OFF','WAKE','')]
    check(a < off < w < z, 'bad OFF/WAKE marker order')
    stage = [e for e in es if a < e.i < z]
    off_events = [e for e in stage if e.kind == 'disable' and e.i < off]
    after = [e for e in stage if e.i > w]
    enables = [e for e in after if e.kind == 'enable']
    displays = [e for e in after if e.kind == 'display']
    on = [e for e in after if e.kind == 'set' and e.num('kind') == 1]
    check(off_events and len(enables)==len(displays)==len(on)==1, 'missing or ambiguous full OFF/enable/ON')
    disp, enable, cmd = displays[0], enables[0], on[0]
    check(disp.i < enable.i < cmd.i < cmd.end < z and disp.key == enable.key == cmd.key
          and cmd.rc == 0 and all(e.kind != 'nolp' for e in after), 'full enable order not proved')
    prior = [e for e in stage if e.kind=='setmode' and e.end < disp.i and e.rc==0]
    mode = enable.num('fps')
    check(mode == disp.num('fps') == cmd.num('fps'), 'mode/ON scope disagrees')
    for e in stage:
        if e.kind in PAIR:
            check(e.end < z and e.rc is not None and e.rc >= 0, f'unproved/failed {e.kind} in scope')
    check(not any(e.kind=='hfi' for e in stage), 'unexpected HFI path outside observed native controller')
    ws = [e.packet() for e in after if e.kind=='wire' and e.key==cmd.key and cmd.i < e.i < cmd.end]
    cs = [e.packet() for e in after if e.kind=='ctrl' and e.key==cmd.key and cmd.i < e.i < cmd.end]
    expected = modes.get((mode,'on'))
    check(expected and ws == expected and cs == expected, 'ON topology/byte prefixes differ from selected DT')
    late_native = [e for e in after if e.i > cmd.end and e.kind in ('wire','ctrl')]
    late_wire = [e.packet() for e in late_native if e.kind=='wire']
    late_ctrl = [e.packet() for e in late_native if e.kind=='ctrl']
    switch = [e.num('fps') for e in after if e.kind=='switch' and e.i > cmd.end]
    hot24 = bool(hot24_sets([e for e in after if e.i>cmd.end],modes))
    late_other = [e for e in after if e.i>cmd.end and e.kind=='setmode' and e.num('request') != mode]
    status = 'cold24' if mode == 24 and not switch and not late_other and all(map(benign, late_wire+late_ctrl)) else (
             'on120_hot24' if mode == 120 and hot24 and 24 in switch else
             'on120' if mode==120 else 'unheld')
    # Order only; no PID, addresses or absolute clocks in this summary.
    chronology = [dict(event=e.kind, **{k:v for k,v in e.fields.items() if k in ('fps','flags','request','reqflags','kind')})
                  for e in stage if e.kind in ('disable','setmode','display','enable','set','switch','nolp')]
    return dict(status=status, on_fps=mode, on_packets=len(ws), signature=signature(ws),
                last_requested_before_enable=prior[-1].num('request') if prior else None,
                switch=switch, late_switch24_packet_match=hot24, unqualified_late_packets=sum(not benign(k) for k in late_wire),
                host_calls=sum(e.kind=='wire' for e in stage), controller_calls=sum(e.kind=='ctrl' for e in stage), chronology=chronology)


def read(data, complete=False, counters=None):
    if complete:
        health(counters)
    return trace(data, complete)


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('archive', type=Path)
    cli.add_argument('tag')
    args=cli.parse_args()
    m, es=read((args.archive/'trace').read_text(), True, (args.archive/'health').read_text())
    result=(prove_hot(m,es,catalog(),'HOT_OPTICS',allow_intermediate=True) if args.tag=='HOT'
            else visible(m,es,args.tag,catalog()))
    print(json.dumps(result, indent=2))
