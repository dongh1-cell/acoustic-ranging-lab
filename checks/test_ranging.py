"""Regression test using synthetic PCM and a TCP peer. No real audio hardware is opened."""
import base64
import csv
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import numpy as np
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'pc'))
from acoustics import FS, TRACK_STEP, TRACK_COUNT, TRACK_CODE, Detector, Peak, absolute, track_burst
from audio_io import AnchorAudio
from service import AnchorServer


class MemoryMic(AnchorAudio):
    def __init__(self, room, side):
        self.room,self.side=room,side
        self.cv=threading.Condition()
        self.buffer=np.zeros(FS*10,np.float32)
        self.end=0
        self.gaps=0
        self.out_at=0
        self.out_wave=np.empty(0,np.float32)
        self.route='双声道'

    def play(self,wave,guard=.025):
        return self.room.emit(self.side,wave,guard)

    def silence(self):
        self.room.silence(self.side)

    def close(self):
        if self.side==0:self.room.stop()


class Room:
    def __init__(self, track_step=TRACK_STEP):
        self.lock=threading.RLock()
        self.track_step = track_step
        self.alive=threading.Event()
        self.alive.set()
        self.mics=[MemoryMic(self,i) for i in (0,1)]
        self.events=[[],[]]
        self.drop=False
        self.mask_reply=False
        self.anchor_short_pulses = 0
        self.at=0
        self.worker=threading.Thread(target=self.pump,daemon=True)
        self.worker.start()

    def emit(self,side,wave,guard):
        with self.lock:
            mark=self.at
            short_anchor_pulse = side == 0 and len(wave) < TRACK_STEP
            if short_anchor_pulse:
                self.anchor_short_pulses += 1
            for target in (0,1):
                if self.drop and side==1 and target==0:continue
                if side==0 and target==1 and len(wave)==TRACK_COUNT*self.track_step:
                    for k in range(TRACK_COUNT):
                        distance=1+.4*np.sin(np.pi*k/(TRACK_COUNT-1))**2
                        offset = k * self.track_step
                        start=mark+round(guard*FS)+offset+round(distance*FS/343)
                        self.events[target].append((start,wave[offset:offset+self.track_step]*.43,side))
                    continue
                # Local paths 0.20/0.12 m, cross paths 1.00 m.
                samples=(28 if side==0 else 17) if side==target else 140
                gain=.82 if side==target else .43
                received = np.array(wave) * gain
                first_phone_pulse = short_anchor_pulse and target == 1 and self.anchor_short_pulses == 1
                if first_phone_pulse or (self.mask_reply and side == 1 and target == 0):
                    t = np.arange(len(wave)) / FS
                    received += .82 * np.hanning(len(wave)) * np.sin(2 * np.pi * 200 * t)
                self.events[target].append((mark+round(guard*FS)+samples,received,side))
            return mark

    def silence(self,side):
        with self.lock:
            for bucket in self.events:
                bucket[:]=[event for event in bucket if event[2]!=side]

    def pump(self):
        n=240
        rng=np.random.default_rng(42)
        due=time.monotonic()
        while self.alive.is_set():
            with self.lock:
                for idx,mic in enumerate(self.mics):
                    x=rng.normal(0,.0004,n).astype(np.float32)
                    keep=[]
                    for start,wave,side in self.events[idx]:
                        a,b=max(start,self.at),min(self.at+n,start+len(wave))
                        if b>a:x[a-self.at:b-self.at]+=wave[a-start:b-start]
                        if self.at+n<start+len(wave):keep.append((start,wave,side))
                    self.events[idx]=keep
                    mic._callback(x[:,None],np.zeros((n,1),np.float32),n,None,False)
                self.at+=n
            due+=n/FS
            time.sleep(max(0,due-time.monotonic()))

    def stop(self):
        self.alive.clear();self.worker.join(1)


class ProtocolTest(unittest.TestCase):
    def test_missing_short_reply_does_not_use_bandpass_search(self):
        audio = Mock(gaps=0)
        audio.mark.return_value = 0
        audio.play.return_value = 0
        audio.read.return_value = np.zeros(0)
        audio.find.side_effect = [Peak(100, .9), None, Peak(1400, .51)]
        peer = Mock()
        peer.recv.side_effect = [{}, dict(ok=True, up=100, down=1100)]
        server = AnchorServer(lambda *_: None)
        cfg = dict(truth=1.0, gain=.4, local_a=0., local_b=0.)
        with patch.object(server, '_result') as save_result:
            value = server._absolute(peer, audio, Mock(), cfg, 'range', 'id', 1, 1.,
                                     Detector(10, True), Detector(10, False), None)
        self.assertIsNone(value)
        self.assertEqual(audio.find.call_count, 2)
        self.assertEqual(save_result.call_args.args[2]['reason'], '电脑未找到手机下扫声')

    def test_reacquisition_rejects_jump_only_with_prior_tracking_fix(self):
        server = AnchorServer(lambda *_: None)
        cfg = dict(truth=None, gain=.4, local_a=0., local_b=0.)
        for previous, expected_valid in ((None, True), ((.79, 30_000), False)):
            with self.subTest(previous=previous):
                audio = Mock(gaps=0)
                audio.mark.return_value = 47_000
                audio.play.return_value = 47_000
                audio.read.return_value = np.zeros(0)
                audio.find.side_effect = [Peak(50_000, .9), Peak(53_240, .6)]
                peer = Mock()
                peer.recv.side_effect = [{}, dict(ok=True, up=100, down=1100)]
                with patch.object(server, '_result') as save_result:
                    value = server._absolute(peer, audio, Mock(), cfg, 'track', 'id', 6, 1.,
                                             Detector(20, True), Detector(20, False), None,
                                             previous_fix=previous)
                row = save_result.call_args.args[2]
                self.assertEqual(row['valid'], expected_valid)
                if expected_valid:
                    self.assertAlmostEqual(value[0], 8.003333, places=5)
                else:
                    self.assertIsNone(value)
                    self.assertAlmostEqual(row['candidate_distance_m'], 8.003333, places=5)
                    self.assertNotIn('distance_m', row)

    def test_reacquisition_finds_reachable_reply_after_earlier_false_peak(self):
        up, down = Detector(20, True), Detector(20, False)
        audio = MemoryMic(None, 0)
        audio.play = Mock(return_value=10_500)
        audio.mark = Mock(side_effect=[8_000, 24_000])
        samples = np.zeros(24_000, dtype=np.float32)
        for onset, chirp, gain in ((12_000, up, .60), (20_043, down, .36), (20_280, down, .55)):
            samples[onset:onset+chirp.n] += gain * chirp.cos
        audio._callback(samples[:, None], np.zeros((len(samples), 1), np.float32), len(samples), None, False)
        peer = Mock()
        peer.recv.side_effect = [{}, dict(ok=True, up=300, down=8300)]
        server = AnchorServer(lambda *_: None)
        cfg = dict(truth=None, gain=.4, local_a=0., local_b=0.)
        with patch.object(server, '_result') as save_result:
            value = server._absolute(peer, audio, Mock(), cfg, 'track', 'id', 2, 1., up, down, None,
                                     previous_fix=(1., 10_000))
        self.assertAlmostEqual(value[0], 1., delta=.02)
        self.assertAlmostEqual(save_result.call_args.args[2]['a_down'], 20_280, delta=2)

    def test_tracking_retries_startup_jump_or_skips_to_following_pulse(self):
        for retry_hits in (True, False):
            with self.subTest(retry_hits=retry_hits):
                start = 50_000
                audio = Mock(gaps=0)
                audio.play.return_value = start - 1900
                audio.find.side_effect = [
                    Peak(start, .9), Peak(start + TRACK_STEP + 69, .5),
                    Peak(start + TRACK_STEP, .6) if retry_hits else None,
                    Peak(start + 2 * TRACK_STEP, .9),
                ]
                peer = Mock()
                peer.dead.is_set.return_value = False
                peer.recv.side_effect = [
                    dict(t='track_ready', step=TRACK_STEP),
                    *[dict(t='pulse', sample=start + k * TRACK_STEP, q=.9) for k in range(3)],
                    dict(t='lost', reason='test completed'),
                ]
                server = AnchorServer(lambda *_: None)
                with patch.object(server, '_result') as save_result:
                    server._tracking(peer, audio, Mock(), dict(truth=None, gain=.4),
                                     'id', 1, 1., (1., start - 2000, start - 2000))
                rows = [call.args[2] for call in save_result.call_args_list]
                self.assertEqual([r['valid'] for r in rows[:3]], [True, retry_hits, True])
                if retry_hits:
                    self.assertAlmostEqual(rows[1]['distance_m'], 1.)
                else:
                    self.assertNotIn('distance_m', rows[1])

    def test_tracking_continues_after_one_miss_and_resets_after_two(self):
        server = AnchorServer(lambda *_: None)
        audio = Mock(gaps=0)
        audio.play.return_value = 49_000
        # Slot 4 checks the narrow and acquisition windows because down-sweep timing is still tentative.
        audio.find.side_effect = [Peak(50_000, .9), Peak(50_000 + 2 * TRACK_STEP, .9), None, None, None]
        peer = Mock()
        peer.dead.is_set.return_value = False
        peer.recv.side_effect = [
            dict(t='track_ready'),
            dict(t='pulse', sample=50_000, q=.9),
            dict(t='lost', recoverable=True, reason='手机未找到追踪扫频'),
            *[dict(t='pulse', sample=50_000 + k * TRACK_STEP, q=.9) for k in (2, 3, 4)],
        ]
        with patch.object(server, '_result') as save_result:
            last_fix = server._tracking(peer, audio, Mock(), dict(truth=None, gain=.4),
                                         'id', 1, 1., (1., 50_000, 50_000))
        outcomes = [call.args[2] for call in save_result.call_args_list]
        self.assertEqual([r['valid'] for r in outcomes], [True, False, True, False, False])
        self.assertEqual(outcomes[-1]['reason'], '电脑未找到追踪扫频')
        self.assertEqual(outcomes[-1]['b_up'], 50_000 + 4 * TRACK_STEP)
        self.assertEqual(last_fix, (1., 50_000 + 2 * TRACK_STEP))
        self.assertEqual(peer.send.call_args.args[0], 'track_end')

    def test_tracking_uses_local_cadence_when_an_early_peak_looks_valid(self):
        for interval_ms in (32, 40):
            with self.subTest(interval_ms=interval_ms):
                step = FS * interval_ms // 1000
                sync_at = 4_000
                first = sync_at - 1900
                audio = MemoryMic(None, 0)
                audio.play = Mock(return_value=first)
                audio.silence = Mock()
                x = np.zeros(sync_at + 8 * step, dtype=np.float32)
                for k in range(7):
                    detector = (Detector(16, True, (2800, 3800)) if k == 0
                                else Detector(8, TRACK_CODE[k] == '1'))
                    onset = sync_at + k * step
                    if k in (3, 5):
                        early = onset - 45
                        x[early:early+detector.n] += (.55 if k == 5 else .24) * detector.cos
                    if k != 5:
                        x[onset:onset+detector.n] += .55 * detector.cos
                audio._callback(x[:, None], np.zeros((len(x), 1), np.float32), len(x), None, False)
                peer = Mock()
                peer.dead.is_set.return_value = False
                peer.recv.side_effect = [
                    dict(t='track_ready', step=step),
                    *[dict(t='pulse', sample=sync_at + k * step, q=.9) for k in range(7)],
                    dict(t='lost', reason='test completed'),
                ]
                server = AnchorServer(lambda *_: None)
                cfg = dict(truth=None, gain=.4, track_interval_ms=interval_ms)
                with patch.object(server, '_result') as save_result:
                    server._tracking(peer, audio, Mock(), cfg, 'id', 1, 1., (1., first, first))
                rows = {call.args[2]['slot']:call.args[2] for call in save_result.call_args_list}
                self.assertTrue(rows[3]['valid'])
                self.assertAlmostEqual(rows[3]['a_up'], sync_at + 3 * step, delta=2)
                self.assertFalse(rows[5]['valid'])
                self.assertNotIn('distance_m', rows[5])
                self.assertTrue(rows[6]['valid'])

    def test_strong_late_echo_does_not_replace_direct_path(self):
        for ms in (8, 10, 20):
            detector = Detector(ms, True)
            for offset in range(4):
                for echo_gain in (.30, .40):
                    onset = 500 + offset
                    x = np.zeros(3200)
                    x[onset:onset+detector.n] += .10 * detector.cos
                    x[onset+144:onset+144+detector.n] += echo_gain * detector.cos
                    peak = detector.detect(x, 0)
                    self.assertIsNotNone(peak)
                    self.assertLess(abs(peak.sample-onset), 3, (ms, offset, echo_gain, peak))

    def test_receipts_count_only_unique_valid_results(self):
        from records import Records
        with tempfile.TemporaryDirectory() as tmp:
            log = Records('receipts', 'range', {}, Path(tmp))
            good = dict(round=1, slot=-1, kind='absolute', valid=True, distance_m=1.0)
            log.add(good)
            log.add(dict(round=2, slot=-1, kind='absolute', valid=False))
            shown = dict(r=1, k=-1, elapsed=1.0, hz=1.0)
            log.receipt(shown)
            log.receipt(shown)
            log.receipt(dict(r=2, k=-1, elapsed=1.1, hz=2.0))
            log.receipt(dict(r=99, k=-1, elapsed=1.2, hz=3.0))
            summary = log.finish('completed', 2.0)
            self.assertEqual(summary['phone_updates'], 1)
            self.assertEqual(summary['effective_hz'], .5)

    def test_distinct_audio_conditions_are_not_pooled(self):
        from records import Records
        from analyze import analyze
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for number, (route, source) in enumerate(
                    [('左声道', 'MIC'), ('右声道', 'MIC'), ('左声道', 'UNPROCESSED')]):
                config = dict(truth=1., orientation='正对', ms=20, gain=.4,
                              device='iQOO Neo10', input_name='test input',
                              output_name='test speaker', route=route,
                              actual_phone_source=source, local_a=.2, local_b=.12,
                              ratio=1., geometry_measured=True)
                log = Records(f'case{number}', 'range', config, root)
                log.add(dict(round=1,slot=-1,kind='absolute',valid=True,
                             distance_m=1.,error_m=0.,pc_elapsed_s=1.))
                log.finish('completed', 2.)
            analyze(root)
            with (root/'统计/conditions.csv').open(encoding='utf-8-sig') as stream:
                conditions = list(csv.DictReader(stream))
            self.assertEqual(len(conditions), 3)
            self.assertEqual({(r['route'],r['actual_phone_source']) for r in conditions},
                             {('左声道','MIC'),('右声道','MIC'),('左声道','UNPROCESSED')})

    def test_unresponsive_phone_releases_listener(self):
        server=AnchorServer(lambda *_:None)
        port=server.listen({},'127.0.0.1',0)
        try:
            with patch('service.HEARTBEAT_INTERVAL',.10), patch('service.PEER_TIMEOUT',.50):
                with socket.create_connection(('127.0.0.1',port),3) as sock, sock.makefile('rb') as stream:
                    sock.settimeout(2)
                    sock.sendall(b'{"t":"hello","v":1,"heartbeat":true}\n')
                    self.assertTrue(json.loads(stream.readline())['heartbeat'])
                    for _ in range(3):
                        self.assertEqual(json.loads(stream.readline())['t'],'ping')
                        sock.sendall(b'{"t":"pong"}\n')
                    while line:=stream.readline():
                        self.assertEqual(json.loads(line)['t'],'ping')
                with socket.create_connection(('127.0.0.1',port),3) as sock, sock.makefile('rb') as stream:
                    sock.settimeout(2)
                    sock.sendall(b'{"t":"hello","v":1}\n')
                    welcome=json.loads(stream.readline())
                    self.assertEqual(welcome['t'],'welcome')
                    self.assertFalse(welcome['heartbeat'])
        finally:
            server.close()
            server.job.join(2)

    def test_pilot_and_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            rooms=[]
            def audio(config):
                step = config.get('track_interval_ms', 32) * FS // 1000
                room=Room(step);rooms.append(room);return room.mics[0]
            events=[]
            server=AnchorServer(lambda name,v:events.append((name,v)),audio,root,root/'clock.json')
            config=dict(input=0,output=0,route='左声道',local_a=.2,local_b=.12,truth=1.,
                        orientation='正对',ms=20,gain=.4,track_interval_ms=40)
            port=server.listen(config,'127.0.0.1',0)
            try:
                with socket.create_connection(('127.0.0.1',port),3) as sock:
                    sock.settimeout(8)
                    with sock.makefile('rb') as stream:
                        def send(t,**x): sock.sendall((json.dumps(dict(t=t,**x))+'\n').encode())
                        def recv():return json.loads(stream.readline())
                        send('hello',v=1,device='test')
                        self.assertEqual(recv()['t'],'welcome')
                        for mode in ('pilot','track'):
                            send('start',mode=mode,source='test')
                            m=recv();self.assertEqual(m['t'],'begin')
                            sid=m['sid'];room=rooms[-1];b=room.mics[1]
                            up,down=Detector(20,True),Detector(20,False)
                            start=time.monotonic();valid=0;tracking=0;stopped=False
                            send('started',sid=sid,source='synthetic',variable_track_step=True)
                            while True:
                                m=recv();t=m['t'];r=m.get('r')
                                if t=='end':
                                    send('ended',sid=sid,elapsed=time.monotonic()-start);break
                                if t=='arm':
                                    if r == 1:
                                        self.assertEqual(room.anchor_short_pulses, 1, 'expected warm-up before round 1')
                                    room.drop=(mode=='pilot' and r==4)
                                    room.mask_reply=(mode=='pilot' and r==2)
                                    first=b.mark()
                                    send('ready',sid=sid,r=r)
                                    live=threading.Event()
                                    a=b.find(up,first,first+FS,time.monotonic()+1.5,live)
                                    self.assertIsNotNone(a)
                                    issued=b.play(down.cos*.4,.034)
                                    d=b.find(down,issued-96,issued+FS*.5,time.monotonic()+1,live)
                                    self.assertIsNotNone(d)
                                    pcm=b.read(first,b.mark())
                                    trace=base64.b64encode((pcm*32767).astype('<i2').tobytes()).decode() if mode=='pilot' else ''
                                    send('target',sid=sid,r=r,ok=True,start=first,up=a.sample,down=d.sample,
                                         q0=a.score,q1=d.score,pcm=trace)
                                elif t=='track_arm':
                                    if stopped:
                                        continue
                                    self.assertIs(m.get('allow_single_miss'), True)
                                    self.assertEqual(m.get('step'), 1920)
                                    first=b.mark()
                                    send('track_ready',sid=sid,r=r,step=room.track_step)
                                    origin=None
                                    count=m['count'] if r==1 else 22
                                    for k in range(count):
                                        if r == 1 and k == 22:
                                            send('lost',sid=sid,r=r,k=k,recoverable=True,reason='手机未找到追踪扫频')
                                            continue
                                        det=Detector(16,True,(2800,3800)) if k==0 else Detector(8,TRACK_CODE[k%len(TRACK_CODE)]=='1')
                                        cen=first if origin is None else origin+k*room.track_step
                                        lo,hi=(first,first+FS) if origin is None else (cen-360,cen+360)
                                        q=b.find(det,lo,hi,time.monotonic()+1,threading.Event())
                                        self.assertIsNotNone(q,f'slot {k}, first {first}, origin {origin}, '
                                                    f'B cursor {b.mark()}, last events {events[-7:]}')
                                        if origin is None:origin=q.sample
                                        send('pulse',sid=sid,r=r,k=k,sample=q.sample,q=q.score)
                                    if count<m['count']:
                                        send('lost',sid=sid,r=r,k=count,reason='synthetic dropout')
                                elif t=='result':
                                    if mode == 'pilot' and r == 2:
                                        self.assertTrue(m['ok'], 'low-frequency noise hid the phone reply')
                                    if mode == 'track' and r == 1 and m['k'] == 23:
                                        self.assertTrue(m['ok'], 'tracking did not recover after one missed pulse')
                                    if m['ok']:
                                        valid+=1
                                        truth=(1+.4*np.sin(np.pi*m['k']/(TRACK_COUNT-1))**2) if m['kind']=='track' else 1.
                                        self.assertAlmostEqual(m['d'],truth,delta=.025)
                                        elapsed=time.monotonic()-start
                                        send('shown',sid=sid,r=r,k=m['k'],elapsed=elapsed,hz=valid/elapsed)
                                        if m['kind']=='track': tracking+=1
                                    if mode=='track' and r>=3 and not stopped:
                                        # Recovery must reacquire an absolute fix after lost slot 22.
                                        self.assertTrue(m['ok'])
                                        self.assertEqual(m['kind'],'absolute')
                                        send('stop',sid=sid);stopped=True
                                elif t!='track_end':self.fail(str(m))
                            if mode=='pilot':self.assertEqual(valid,9)
                            else:self.assertGreaterEqual(tracking,200)
                end=time.monotonic()+3
                while server.log and time.monotonic()<end:time.sleep(.02)
                pilot=next(root.glob('*_pilot_*'))
                track=next(root.glob('*_track_*'))
                settings=json.loads((track/'settings.json').read_text(encoding='utf-8'))
                self.assertEqual((settings['track_interval_ms'], settings['track_count']), (40, TRACK_COUNT))
                with (pilot/'rounds.csv').open(encoding='utf-8-sig') as f: rows=list(csv.DictReader(f))
                self.assertEqual(len(rows),10)
                self.assertEqual(len(list(pilot.glob('*.wav'))),20)
                self.assertEqual(rows[3]['valid'],'False')
                summary=json.loads((pilot/'summary.json').read_text(encoding='utf-8'))
                self.assertEqual((summary['valid'],summary['phone_updates']),(9,9))
                self.assertTrue((root/'clock.json').is_file())
                from diagnostics import render
                render(pilot)
                self.assertEqual(len(list((pilot/'diagnostics').glob('*.png'))),10)
                from analyze import analyze
                analyze(root)
                self.assertTrue((root/'统计'/'conditions.csv').is_file())
                self.assertEqual(len(list((root/'统计').glob('*_track_*_distance_time.png'))),1)
                with (root/'统计'/'fps_30s.csv').open(encoding='utf-8-sig') as f:
                    self.assertEqual(list(csv.DictReader(f)),[])
            finally:
                server.close()
                if server.job:server.job.join(4)
                for room in rooms:room.stop()

    def test_empty_session_can_be_analyzed(self):
        from records import Records
        from analyze import analyze
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            config=dict(truth=1.,orientation='正对',ms=20,gain=.4)
            log=Records('stopped','range',config,root)
            log.finish('手动停止')
            analyze(root)
            with (root/'统计'/'conditions.csv').open(encoding='utf-8-sig') as f:
                self.assertEqual(list(csv.DictReader(f)),[])

    def test_earlier_direct_path(self):
        d=Detector(20,True)
        x=np.zeros(3200)
        x[500:500+d.n]+=.45*d.cos
        x[644:644+d.n]+=.7*d.cos
        peak=d.detect(x,0)
        self.assertLess(abs(peak.sample-500),3)
        self.assertAlmostEqual(absolute(0,8000,0,8000,.2,.12),.16)
        self.assertIsNone(d.detect(np.zeros(2000),0))
        burst=track_burst(.4)
        burst[:TRACK_STEP]=0
        self.assertIsNone(Detector(16,True,(2800,3800)).detect(burst[:5*TRACK_STEP],0))


if __name__=='__main__':unittest.main()
