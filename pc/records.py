"""Persist per-round measurements, phone display receipts, and session summaries.

Each session gets its own directory under sessions/.  Three files are written:
  rounds.csv        — one row per measurement attempt (absolute or tracking pulse)
  phone_updates.csv — receipt timestamps from the phone's "shown" acknowledgement;
                      used to compute effective Hz as seen by the phone UI
  settings.json     — device, signal, and geometry config for the session
  summary.json      — written at close: attempt/valid counts, mean error, Hz

The pending_receipts set ensures each (round, slot) pair is counted at most once
even if the phone sends a duplicate "shown" message due to retransmission.
"""
import base64
import csv
from datetime import datetime
import json
import math
from pathlib import Path
import threading
import wave

import numpy as np
from acoustics import FS

ROOT = Path(__file__).resolve().parent.parent
FIELDS = ('round','slot','kind','valid','reason','distance_m','candidate_distance_m','truth_m','error_m','a_up','a_down',
          'b_up','b_down','a_track_expected','reply_window_ms','a_score','a_reply_score','b_score','b_reply_score','a_remote_snr_db',
          'b_remote_snr_db','a_wav_start','b_wav_start','pc_elapsed_s')


def write_wave(path, pcm):
    with wave.open(str(path), 'wb') as f:
        f.setparams((1, 2, FS, 0, 'NONE', ''))
        f.writeframes(pcm)


class Records:
    def __init__(self, sid, mode, config, directory=None):
        root = Path(directory) if directory else ROOT/'sessions'
        self.path = root/(datetime.now().strftime('%Y%m%d_%H%M%S')+'_'+mode+'_'+sid[:6])
        self.path.mkdir(parents=True)
        self.config = dict(config)
        self.config.update(session=sid, mode=mode, fs=FS, start_time=datetime.now().isoformat(timespec='seconds'))
        self.csv = (self.path/'rounds.csv').open('w', encoding='utf-8-sig', newline='')
        self.writer = csv.DictWriter(self.csv, fieldnames=FIELDS)
        self.writer.writeheader()
        self.receipts = (self.path/'phone_updates.csv').open('w', encoding='utf-8-sig', newline='')
        self.receipt_writer = csv.writer(self.receipts)
        self.receipt_writer.writerow(['round','slot','elapsed_s','phone_effective_hz'])
        self.lock = threading.Lock()
        self.last_elapsed = 0.
        self.received = 0
        self.rows = []
        self.pending_receipts = set()
        self.save_config()

    def save_config(self):
        (self.path/'settings.json').write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding='utf-8')

    def add(self, row):
        self.writer.writerow({k:row.get(k, '') for k in FIELDS})
        self.csv.flush()
        with self.lock:
            self.rows.append(row.copy())
            if row.get('valid'):
                self.pending_receipts.add((row['round'], row['slot']))

    def receipt(self, msg):
        key = (msg.get('r'), msg.get('k', -1))
        elapsed = msg.get('elapsed')
        if not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed):
            return None
        with self.lock:
            if self.receipts.closed or key not in self.pending_receipts or elapsed <= self.last_elapsed:
                return None
            self.pending_receipts.remove(key)
            self.received += 1
            self.last_elapsed = elapsed
            hz = self.received / elapsed
            self.receipt_writer.writerow([*key, elapsed, hz])
            self.receipts.flush()
            return hz

    def save_audio(self, r, a_raw, b_message):
        name = f'{r:02d}'
        write_wave(self.path/(name+'_A.wav'), np.rint(np.clip(a_raw,-1,1)*32767).astype('<i2').tobytes())
        if b_message.get('pcm'):
            pcm = base64.b64decode(b_message['pcm'], validate=True)
            if len(pcm) % 2 or len(pcm)>FS*2*2:
                raise ValueError('手机录音长度异常')
            write_wave(self.path/(name+'_B.wav'), pcm)

    def finish(self, status, phone_duration=None):
        self.csv.close()
        valid = [r for r in self.rows if r.get('valid')]
        errors = [r['error_m'] for r in valid if isinstance(r.get('error_m'),(float,int))]
        with self.lock:
            self.receipts.close()
            summary = dict(status=status, attempted=len(self.rows), valid=len(valid),
                           failed=len(self.rows)-len(valid), phone_updates=self.received,
                           phone_window_s=phone_duration, effective_hz=self.received/phone_duration if phone_duration else None,
                           mean_abs_error_m=float(np.mean(errors)) if errors else None,
                           variance_abs_error_m2=float(np.var(errors,ddof=1)) if len(errors)>1 else None)
        (self.path/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
        return summary
