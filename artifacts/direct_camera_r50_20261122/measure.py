#!/usr/bin/env python3
"""Measure only bound R50 native originals; no connection to the devices."""
import argparse
from collections import defaultdict
import csv
from hashlib import blake2b
import json
from pathlib import Path
import re
import sys

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from direct_camera_r42_20261121.geometry import read_native
from direct_camera_r48_20261121.field import qualify
from direct_camera_r48_20261121.measure import native_orientation
from direct_camera_r42_20261121.measure import row_notch


def blocks(a):
    h, w = a.shape
    return a.reshape(h//5, 5, w//5, 5).mean(axis=(1, 3))


def evaluate(archive):
    y0, y1, x0, x1 = json.loads((archive/'roi.json').read_text())
    windows = json.loads((archive/'windows.json').read_text())
    manifest = archive/'unavailable.json'
    unavailable = set(json.loads(manifest.read_text())) if manifest.is_file() else set()
    seen, frames, by_label, flats = set(), [], defaultdict(list), {}
    windows_out = []
    epochs = {w['epoch'] for w in windows.values()}
    if len(epochs) != 1:
        raise ValueError('optical windows span multiple wake epochs')
    for label, w in windows.items():
        if not re.fullmatch(r'(?:black|cal|day)_[A-Za-z0-9]+_(?:25000|4000|312)', label):
            raise ValueError('unexpected acquisition window name')
        ns = w['ns']
        kind = label.split('_', 1)[0]
        exposures = [v for v in (25000000, 4000000, 312500) if str(v//1000) == label.rsplit('_',1)[1]]
        if exposures != [ns]:
            raise ValueError('label/acquisition exposure mismatch')
        expected = [f'{label}__{i}' for i in range(1, len(w['frames'])+1)]
        if w['frames'] != expected or not expected:
            raise ValueError('frame/window binding mismatch')
        count = sum(key not in unavailable and (archive/'frames'/(key+'.dng')).is_file() for key in expected)
        summary = dict(window=label, phase=w['slot'], wake=w['epoch'], ns=ns, code=w['code'],
                       raw_count=count, expected_count=len(expected), elapsed_s=w['elapsed'])
        if count != len(expected):
            windows_out.append(dict(summary, field='INCOMPLETE_TRANSFER'))
            continue
        caps = []
        for n, key in enumerate(w['frames'], 1):
            path = archive/'frames'/(key+'.dng')
            with native_orientation(6):
                raw, black, white = read_native(path, ns/1000)
            p = raw[2*(y0-20):2*(y1+20), 2*(x0-20):2*(x1+20)]
            digest = blake2b(p.tobytes(), digest_size=16).digest()
            if digest in seen:
                raise ValueError('duplicate native ROI across releases')
            seen.add(digest)
            clip, floor = int((p >= white).sum()), int((p == 0).sum())
            g = p[::2, ::2].astype(float)-black
            caps.append((g, clip, floor))
            roi = g[20:-20, 20:-20]
            sig = float(roi.mean())
            gate = 'rails' if clip or floor else 'black' if kind == 'black' else 'ok' if sig >= 20 else 'below_20dn'
            vals = dict(window=label, release=n, ns=ns, code=w['code'], mean_g1_dn=sig,
                        clip_gated=clip, floor_gated=floor, gate=gate)
            if gate == 'ok' and kind == 'day':
                vals.update(row_notch(roi, y0, True))
            b = blocks(roi)
            by_label[label].append((vals, b))
            frames.append(vals)
        field = 'NA'
        if kind == 'cal':
            field = 'PASS' if len(caps) == 3 and all(r['status']=='PASS' for r in qualify(caps)) else 'FAIL'
            if field == 'PASS':
                flats[label] = [b for _, b in by_label[label]]
        windows_out.append(dict(summary, field=field))

    def med(label, gate):
        values = [v['mean_g1_dn'] for v,b in by_label.get(label, []) if v['gate'] == gate]
        expected = 2 if gate == 'black' else 3
        return float(np.median(values)) if len(values) == expected and len(by_label[label]) == expected else None

    levels = {}
    for label in (w for w in windows if w.startswith('cal_')):
        scene = label.split('_')[1]
        baseline = 'B' if scene.startswith('Bg') else scene
        raw_mean, dark = med(label, 'ok'), med(f'black_{baseline}_25000', 'black')
        levels[scene] = [raw_mean, dark, (raw_mean-dark if raw_mean is not None and dark is not None else None)]
    a = levels.get('A', [None]*3)[2]
    ret = levels.get('R', [None]*3)[2]
    match_out = []
    for scene, (raw_mean, dark, net) in levels.items():
        rel = 100*(net/a-1) if net is not None and a and a > 0 else None
        ref = lambda s: f'cal_{s}_25000' in flats
        match_out.append(dict(scene=scene, code=windows[f'cal_{scene}_25000']['code'], raw_g1_dn=raw_mean,
                              black_g1_dn=dark, net_g1_dn=net, pct_from_A=rel,
                              match=('PASS' if rel is not None and abs(rel) <= 5 and ref(scene) and ref('A')
                                     and ref('R') and ret is not None and abs(ret/a-1) <= .05 else 'NOT_QUALIFIED')))

    def residual(row, obs, flat):
        if not np.isfinite(flat).all() or (flat <= 0).any():
            row['flat_gate'] = 'INVALID_DENOMINATOR'
            return
        ratio = obs / flat
        p01, p90 = np.percentile(ratio.mean(axis=1), (1, 90))
        p05, p95 = np.percentile(ratio, (5, 95))
        if not np.isfinite([p01, p90, p05, p95]).all() or p90 <= 0 or p95+p05 <= 0:
            row['flat_gate'] = 'INVALID_RATIO'
            return
        row['flat_gate'] = 'PASS'
        row.update(flat_row_dip_pct=100*(1-p01/p90), flat_block_contrast_pct=100*(p95-p05)/(p95+p05))

    for label, fs in by_label.items():
        kind, scene, token = label.split('_')
        flat = flats.get(f'cal_{scene}_25000')
        for i, (row, obs) in enumerate(fs):
            if row['gate'] != 'ok' or flat is None:
                continue
            if kind == 'cal':
                residual(row, obs, np.median([b for j, b in enumerate(flat) if i != j], axis=0))
            elif token == '4000':
                residual(row, obs, np.median(flat, axis=0))
    return windows_out, frames, match_out


def write(p, rows):
    if not rows:
        return
    with p.open('w', newline='') as f:
        writer = csv.DictWriter(f, dict.fromkeys(k for r in rows for k in r), lineterminator='\n')
        writer.writeheader()
        for row in rows:
            writer.writerow({k: format(v, '.8g') if isinstance(v, (float, np.floating)) else v for k, v in row.items()})


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('archive', type=Path)
    ap.add_argument('output', type=Path)
    args = ap.parse_args()
    for label, rows in zip(('windows', 'frames', 'match'), evaluate(args.archive)):
        write(args.output/(label+'.csv'), rows)


if __name__ == '__main__':
    main()
