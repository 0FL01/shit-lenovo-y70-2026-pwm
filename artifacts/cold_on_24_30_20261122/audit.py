#!/usr/bin/env python3
"""Offline selected-live-DT audit; no ADB, downloads or writes to the panel."""
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '06-tools'))
from audit_pwm_archive import parse_packets


def audit():
    panel = ROOT / 'artifacts/device_tree/selected_boe_v4'
    timings = panel / 'qcom,mdss-dsi-display-timings'
    result = {'status': 'reported', 'scope': 'archived live DT; not DDIC readback or optical Hz',
              'packet_indices': 'zero-based', 'modes': []}
    optional = ('qcom,cmd-on-commands', 'qcom,mdss-dsi-post-panel-on-command',
                'qcom,mdss-dsi-pan-dfps-send-command')
    result['optional_properties_present'] = {
        name: sorted(str(p.relative_to(panel)) for p in panel.rglob(name)) for name in optional}
    for name in ('timing@0', 'timing@4', 'timing@5'):
        mode = timings / name
        item = {'timing': name,
                'nominal_fps': int.from_bytes((mode / 'qcom,mdss-dsi-panel-framerate').read_bytes(), 'big'),
                'programs': {}}
        for command in ('on', 'timing-switch'):
            path = mode / f'qcom,mdss-dsi-{command}-command'
            packets = parse_packets(path.read_bytes())
            selected = [p for p in packets if not p['is_page_selector'] and
                        ((p['page'] == 0x2d and p['opcode'] in (0x98, 0x99, 0xa0)) or
                         (p['page'] == 0x4f and p['opcode'] == 0x8a))]
            writes = [{'packet': p['index'], 'offset': p['offset'],
                       'address': f"{p['page']:02X}:{p['opcode']:02X}",
                       'data': p['data']} for p in selected]
            item['programs'][command] = {
                'bytes': path.stat().st_size, 'packets': len(packets), 'writes': writes,
                'last_explicit_payload': {p['address']: p['data'] for p in writes}}
        result['modes'].append(item)
    result['dc_4f_8a_writes'] = {}
    for state in ('on', 'off'):
        packets = parse_packets((panel / f'qcom,mdss-dsi-dc-{state}-command').read_bytes())
        result['dc_4f_8a_writes'][state] = [p['payload'] for p in packets
                                          if p['page'] == 0x4f and p['opcode'] == 0x8a
                                          and not p['is_page_selector']]
    return result


if __name__ == '__main__':
    print(json.dumps(audit(), ensure_ascii=False, indent=2) + '\n', end='')
