"""Summarize saved sessions without mixing pulse types or counting invalid updates."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path

import numpy as np
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg

from records import ROOT

CONDITION_FIELDS = (
    'mode', 'truth_m', 'orientation', 'ms', 'track_interval_ms', 'gain',
    'device', 'input_name', 'output_name', 'route', 'actual_phone_source',
    'local_a', 'local_b', 'ratio', 'geometry_measured',
)


def condition_values(config):
    values = dict(config, truth_m=config['truth'])
    for field, old_field in [('input_name', 'input'), ('output_name', 'output'),
                             ('actual_phone_source', 'mic_source')]:
        values[field] = values.get(field) or config.get(old_field, '')
    return tuple(values.get(field, '') for field in CONDITION_FIELDS)


def save_csv(path, rows, columns=None):
    with path.open('w',encoding='utf-8-sig',newline='') as file:
        w=csv.DictWriter(file,fieldnames=columns or list(rows[0]))
        w.writeheader();w.writerows(rows)


def plot_distances(path, rows, truth):
    timestamps=[float(r['pc_elapsed_s']) for r in rows]
    distances=[float(r['distance_m']) if r['valid']=='True' else np.nan for r in rows]
    if not np.any(np.isfinite(distances)):
        return
    fig=Figure(figsize=(8,3.5),layout='constrained')
    FigureCanvasAgg(fig)
    ax=fig.subplots()
    ax.plot(timestamps,distances,'.-',color='#276359',linewidth=1,markersize=3,label='Acoustic range')
    if truth is not None:
        ax.axhline(truth,color='.45',linestyle='--',label='Tape reference')
    ax.set(xlabel='Elapsed time at anchor (s)',ylabel='Distance (m)')
    ax.grid(alpha=.2)
    ax.legend()
    path.parent.mkdir(exist_ok=True)
    fig.savefig(path,dpi=125)


def analyze(root):
    sessions=[]
    groups=defaultdict(list)
    windows=[]
    for cfg_path in sorted(root.glob('*/settings.json')):
        folder=cfg_path.parent
        if not (folder/'summary.json').is_file():continue
        cfg=json.loads(cfg_path.read_text(encoding='utf-8'))
        summary=json.loads((folder/'summary.json').read_text(encoding='utf-8'))
        with (folder/'rounds.csv').open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f))
        pending = {(r['round'], r['slot']) for r in rows if r['valid'] == 'True'}
        displayed_times = []
        with (folder/'phone_updates.csv').open(encoding='utf-8-sig',newline='') as f:
            for update in csv.DictReader(f):
                key = (update['round'], update['slot'])
                elapsed = float(update['elapsed_s'])
                if key in pending and np.isfinite(elapsed) and elapsed > 0:
                    pending.remove(key)
                    displayed_times.append(elapsed)
        times = np.array(sorted(displayed_times))
        length=summary.get('phone_window_s') or 0
        track_interval_ms = cfg.get('track_interval_ms', '')
        summary.update(phone_updates=len(times),
                       effective_hz=int((times <= length).sum())/length if length else None)
        for i in range(int(length//30)):
            count=int(((times>=i*30)&(times<(i+1)*30)).sum())
            windows.append(dict(session=folder.name,mode=cfg['mode'],orientation=cfg['orientation'],
                                track_interval_ms=track_interval_ms,
                                start_s=i*30,end_s=(i+1)*30,valid=count,effective_hz=count/30))
        sessions.append(dict(session=folder.name,truth_m=cfg['truth'],orientation=cfg['orientation'],
                             mode=cfg['mode'],duration_ms=cfg['ms'],track_interval_ms=track_interval_ms,gain=cfg['gain'],
                             first_display_s=times[0] if len(times) else '',**summary))
        if cfg['mode'] in ('range','track'):
            plot_distances(root/'统计'/(folder.name+'_distance_time.png'),rows,cfg['truth'])
        condition = condition_values(cfg)
        for row in rows:
            groups[(*condition, row['kind'])].append(row)
    if not sessions:raise SystemExit('目录中尚无完成的测量。')
    dest=root/'统计';dest.mkdir(exist_ok=True)
    save_csv(dest/'sessions.csv',sessions)
    save_csv(dest/'fps_30s.csv',windows,('session','mode','orientation','track_interval_ms','start_s','end_s','valid','effective_hz'))
    table=[]
    hist=[]
    for key,rows in groups.items():
        setup = dict(zip((*CONDITION_FIELDS, 'kind'), key))
        valid=[r for r in rows if r['valid']=='True']
        errors=[float(r['error_m']) for r in valid if r['error_m']]
        def mean_field(name):
            values=[float(r[name]) for r in valid if r[name]]
            return float(np.mean(values)) if values else ''
        table.append(dict(setup,
                          total=len(rows),valid=len(valid),mean_error_m=float(np.mean(errors)) if errors else '',
                          variance_error_m2=float(np.var(errors,ddof=1)) if len(errors)>1 else '',
                          mean_anchor_remote_snr_db=mean_field('a_remote_snr_db'),mean_phone_remote_snr_db=mean_field('b_remote_snr_db')))
        if errors:
            label = '{mode}, {truth_m} m, {orientation}, {ms} ms, gain {gain}, {kind}'.format(**setup)
            if setup['track_interval_ms']:
                label += ', tracking interval {} ms'.format(setup['track_interval_ms'])
            label += '\n{device} / {route} / {actual_phone_source}'.format(**setup)
            hist.append((label, errors))
    save_csv(dest/'conditions.csv',table,(*CONDITION_FIELDS,'kind','total','valid',
                                          'mean_error_m','variance_error_m2','mean_anchor_remote_snr_db',
                                          'mean_phone_remote_snr_db'))
    if hist:
        from matplotlib import rc_context
        with rc_context({'font.family':'sans-serif','font.sans-serif':['Microsoft YaHei','DejaVu Sans']}):
            fig=Figure(figsize=(8,max(3,2.25*len(hist))),layout='constrained');FigureCanvasAgg(fig)
            for ax,(label,errors) in zip(fig.subplots(len(hist),1,squeeze=False).flat,hist):
                ax.hist(errors,bins=min(15,max(3,round(len(errors)**.5))),color='.35')
                ax.set(xlabel='Absolute error (m)',ylabel='Count',title=label)
            fig.savefig(dest/'absolute_error_histograms.png',dpi=120)
    print(dest)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('directory',nargs='?',type=Path,default=ROOT/'sessions')
    analyze(parser.parse_args().directory)
