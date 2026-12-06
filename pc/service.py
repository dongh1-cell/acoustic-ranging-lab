"""Local TCP control, per-device sample pairing and persistent experiment results."""
import json
import math
from pathlib import Path
import queue
import socket
import threading
import time
import uuid

import numpy as np
from acoustics import (FS, SPEED, TRACK_INTERVALS_MS, TRACK_STEP, TRACK_COUNT, TRACK_CODE,
                       Detector, absolute, tracked, track_burst, snr_db)
from audio_io import AnchorAudio, CaptureGap
from records import ROOT, Records

PORT = 48765
MODES = ('pilot','range','track')
HEARTBEAT_INTERVAL = 3
PEER_TIMEOUT = 12
TRACK_ANCHOR_RADIUS = FS // 2000  # 0.5 ms on each side of the local expected peak


def motion_margin(sample, previous_sample):
    elapsed = max(0., (sample - previous_sample) / FS)
    return .15 + 5 * elapsed


def plausible_motion(distance, sample, previous_fix):
    previous_distance, previous_sample = previous_fix
    return abs(distance - previous_distance) <= motion_margin(sample, previous_sample)


class Peer:
    def __init__(self, sock, server):
        self.sock, self.server = sock, server
        self.q = queue.Queue(256)
        self.dead = threading.Event()
        self.heartbeat = False
        self.last_message = time.monotonic()
        self.send_lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def send(self, typ, **fields):
        packet = (json.dumps(dict(t=typ,**fields),ensure_ascii=False,allow_nan=False)+'\n').encode()
        with self.send_lock:
            self.sock.sendall(packet)

    def _read(self):
        try:
            with self.sock.makefile('rb') as stream:
                while True:
                    line = stream.readline(400001)
                    if not line or len(line)>400000:
                        break
                    msg=json.loads(line)
                    if not isinstance(msg,dict):
                        break
                    typ=msg['t']
                    self.last_message=time.monotonic()
                    if typ=='pong':
                        continue
                    if typ=='stop' and msg.get('sid')==self.server.sid:
                        self.server.cancel.set()
                    elif typ=='shown':
                        log=self.server.log
                        if log and msg.get('sid')==self.server.sid:
                            hz = log.receipt(msg)
                            if hz is not None:
                                self.server.notify('fps', hz)
                    else:
                        self.q.put_nowait(msg)
        except (OSError,ValueError,TypeError,KeyError,queue.Full):
            pass
        finally:
            self.dead.set()
            self.server.cancel.set()

    def recv(self, types, timeout, sid=None, r=None, k=None, interruptible=True):
        until=time.monotonic()+timeout
        while True:
            if self.dead.is_set():
                raise ConnectionError('手机已断开')
            if self.heartbeat and time.monotonic()-self.last_message >= PEER_TIMEOUT:
                self.dead.set()
                self.close()
                raise ConnectionError('手机连接超时')
            if interruptible and self.server.cancel.is_set():
                raise InterruptedError('测距已停止')
            remain=until-time.monotonic()
            if remain<=0:
                raise TimeoutError('等待手机 '+ '/'.join(types)+' 超时')
            try:
                m=self.q.get(timeout=min(.08,remain))
            except queue.Empty:
                continue
            if sid is not None and m.get('sid')!=sid:
                continue
            if m['t']=='fault' and 'ended' not in types:
                raise RuntimeError(str(m.get('reason','手机端错误'))[:200])
            if m['t'] not in types or (r is not None and m.get('r')!=r):
                continue
            if k is not None and m.get('k')!=k:
                raise ValueError('手机追踪轮号不连续')
            return m

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class AnchorServer:
    def __init__(self, notify, audio_factory=AnchorAudio, output=None, prefs=None):
        self.notify, self.audio_factory, self.output = notify, audio_factory, output
        self.cal_file = Path(prefs) if prefs else ROOT/'.local'/'clock.json'
        self.listener=None
        self.peer=None
        self.config={}
        self.cancel=threading.Event()
        self.shutdown=threading.Event()
        self.sid=''
        self.log=None
        self.job=None

    def listen(self, config, host='0.0.0.0', port=PORT):
        if self.listener:
            raise ValueError('已在监听')
        sock=socket.socket()
        try:
            if hasattr(socket,'SO_EXCLUSIVEADDRUSE'):
                sock.setsockopt(socket.SOL_SOCKET,socket.SO_EXCLUSIVEADDRUSE,1)
            sock.bind((host,port))
            sock.listen(1)
            sock.settimeout(.4)
        except BaseException:
            sock.close()
            raise
        self.config=dict(config)
        self.listener=sock
        self.shutdown.clear()
        self.job=threading.Thread(target=self._serve,args=(sock,),daemon=True)
        self.job.start()
        return sock.getsockname()[1]

    def close(self):
        self.shutdown.set()
        self.cancel.set()
        if self.peer:
            self.peer.close()
        if self.listener:
            self.listener.close()

    def _serve(self, listener):
        try:
            while not self.shutdown.is_set():
                try:
                    sock, addr=listener.accept()
                except socket.timeout:
                    continue
                sock.setsockopt(socket.IPPROTO_TCP,socket.TCP_NODELAY,1)
                p=Peer(sock,self)
                self.peer=p
                try:
                    hello=p.recv(('hello',),5,interruptible=False)
                    if hello.get('v')!=1:
                        raise ValueError('电脑与手机协议版本不同')
                    device=str(hello.get('device','Android'))[:100]
                    p.heartbeat=hello.get('heartbeat') is True
                    p.send('welcome',v=1,heartbeat=p.heartbeat)
                    self.notify('connection','手机已连接 · '+device+' · '+addr[0])
                    while not self.shutdown.is_set():
                        try:
                            request=p.recv(('start',),HEARTBEAT_INTERVAL,interruptible=False)
                        except TimeoutError:
                            if p.heartbeat:
                                p.send('ping')
                            continue
                        self._session(p,request,device)
                except (OSError,ValueError,RuntimeError,KeyError) as e:
                    self.notify('state',str(e))
                finally:
                    p.close()
                    p.reader.join(1)
                    self.peer=None
                    if not self.shutdown.is_set():
                        self.notify('connection','正在监听 · 等待手机连接')
        except OSError as e:
            if not self.shutdown.is_set():
                self.notify('state',str(e))
        finally:
            listener.close()
            self.listener=None
            if not self.shutdown.is_set():
                self.notify('connection','监听已结束')
                self.notify('listener_closed',None)

    def _session(self,p,req,device):
        mode=req.get('mode')
        if mode not in MODES:
            p.send('error',reason='未知模式')
            return
        cfg=dict(self.config)
        cfg.update(device=device,mic_source=str(req.get('source','auto'))[:32])
        interval_ms = cfg.pop('track_interval_ms', TRACK_INTERVALS_MS[0])
        if mode == 'track':
            cfg.update(track_interval_ms=interval_ms, track_count=TRACK_COUNT,
                       track_anchor_window_samples=TRACK_ANCHOR_RADIUS)
        if mode == 'pilot' and cfg['truth'] is None:
            cfg['truth']=1.
        self.cancel.clear()
        self.sid=uuid.uuid4().hex
        sid=self.sid
        self.started_at=time.monotonic()
        audio=None
        status='完成'
        duration=None
        log=None
        announced=False
        try:
            log=Records(sid,mode,cfg,self.output)
            self.log=log
            self.notify('folder',log.path)
            self.notify('reset',mode)
            audio=self.audio_factory(cfg)
            p.send('begin',sid=sid,mode=mode,ms=cfg['ms'],gain=cfg['gain'],fs=FS)
            announced=True
            started=p.recv(('started',),8,sid)
            if (mode == 'track' and interval_ms != TRACK_INTERVALS_MS[0]
                    and started.get('variable_track_step') is not True):
                raise ValueError('40 ms 追踪需要手机安装声波测距 1.5 或更新版本')
            # PortAudio device numbers can change when a Bluetooth headset connects.
            routes=[str(cfg.get(k+'_name',cfg[k])).split(' · ',1)[-1] for k in ('input','output')]
            key=json.dumps([device,started.get('source'),*routes,cfg['route']],ensure_ascii=False)
            ratio=1.
            try:
                calibration=json.loads(self.cal_file.read_text(encoding='utf-8'))
                if calibration['key']==key and .998<=float(calibration['ratio'])<=1.002:
                    ratio=float(calibration['ratio'])
            except (OSError,ValueError,KeyError):
                pass
            log.config.update(actual_phone_source=started.get('source'), ratio=ratio)
            if 'buffer_frames' in started:
                log.config['phone_recording_buffer_frames'] = started['buffer_frames']
            log.save_config()
            self.notify('state',mode)
            up,down=Detector(cfg['ms'],True),Detector(cfg['ms'],False)
            # The short chirp needs a separately validated in-band threshold.
            reply_fallback = Detector(20, False, passband=(3200, 8800)) if cfg['ms'] == 20 else None
            if not self.cancel.wait(.12):
                # The phone is already recording. Let the audio paths settle before arming round 1.
                audio.play(up.cos * cfg['gain'], guard=.030)
                log.config['startup_warmup'] = {'chirp_ms': cfg['ms'], 'wait_ms': 200}
                log.save_config()
                self.cancel.wait(.20)
            r=0
            previous_fix = None
            while not self.cancel.is_set() and (mode!='pilot' or r<10):
                r+=1
                start=time.monotonic()
                value=self._absolute(p,audio,log,cfg,mode,sid,r,ratio,up,down,reply_fallback,
                                     previous_fix=previous_fix)
                if mode=='track' and value is not None and not self.cancel.is_set():
                    previous_fix = self._tracking(p,audio,log,cfg,sid,r,ratio,value)
                period=.55 if mode=='pilot' else .18  # minimum gap; if the round takes longer, next starts immediately
                if mode!='pilot' or r<10:
                    self.cancel.wait(max(0,period-(time.monotonic()-start)))
            if self.cancel.is_set():
                status='手动停止或连接中断'
            if mode=='pilot' and r==10:
                good=[v for v in log.rows if v.get('valid')]
                if len(good)>=6 and good[-1]['b_up']-good[0]['b_up']>2*FS:
                    x=np.array([v['b_up'] for v in good])
                    y=np.array([v['a_up'] for v in good])
                    slope=float(np.polyfit(x-x[0],y-y[0],1)[0])
                    if .998<=slope<=1.002:
                        self.cal_file.parent.mkdir(parents=True,exist_ok=True)
                        self.cal_file.write_text(json.dumps(dict(key=key,ratio=slope)),encoding='utf-8')
                        log.config['stationary_calibration_ppm']=(slope-1)*1e6
                        log.save_config()
        except Exception as e:
            status=str(e) or type(e).__name__
        finally:
            if audio:
                try:
                    audio.close()
                except Exception as e:
                    status=f'{status} · 关闭音频时出错 {e}'
            if announced and not p.dead.is_set():
                try:
                    p.send('end',sid=sid,status=status)
                    done=p.recv(('ended',),3,sid,interruptible=False)
                    elapsed=float(done['elapsed'])
                    if math.isfinite(elapsed) and elapsed>0:
                        duration=elapsed
                except (OSError,ValueError,RuntimeError,KeyError):
                    pass
            elif not p.dead.is_set():
                try:
                    p.send('error',reason=status)
                except OSError:
                    pass
            try:
                if log:
                    result=log.finish(status,duration)
                    self.notify('finished',(status,result,log.path))
                else:
                    self.notify('state',status)
            except OSError as e:
                self.notify('save_error','结果保存失败 · '+str(e))
            finally:
                self.log=None
                self.sid=''

    def _absolute(self,p,audio,log,cfg,mode,sid,r,ratio,up,down,reply_fallback,*,previous_fix=None):
        mark=audio.mark()
        gap=audio.gaps
        row=dict(round=r,slot=-1,kind='absolute',valid=False,truth_m=cfg['truth'],a_wav_start=mark)
        target={}
        base=None
        try:
            p.send('arm',sid=sid,r=r)
            p.recv(('ready',),2,sid,r)
            emit=audio.play(up.cos*cfg['gain'],guard=.030)
            a0=audio.find(up,emit-96,emit+FS*.42,time.monotonic()+.85,self.cancel)
            if a0:
                row.update(a_up=a0.sample,a_score=a0.score)
            target=p.recv(('target',),2.6,sid,r)
            row.update(b_wav_start=target.get('start'),b_up=target.get('up'),b_down=target.get('down'),
                       b_score=target.get('q0'),b_reply_score=target.get('q1'),b_remote_snr_db=target.get('snr'))
            if not target.get('ok'):
                raise ValueError(str(target.get('reason','手机缺峰')))
            if not a0:
                raise ValueError('电脑未找到本机上扫声')
            b0,b1=float(target['up']),float(target['down'])
            if not (0 < b1-b0 < FS*1.4):
                raise ValueError('手机应答间隔异常')
            predicted=a0.sample+ratio*(b1-b0)-FS*(cfg['local_a']+cfg['local_b'])/SPEED
            lo, hi = predicted - FS*.003, predicted + FS*.155
            if previous_fix is not None:
                previous_distance, previous_sample = previous_fix
                margin = motion_margin(a0.sample, previous_sample)
                roundtrip_samples_per_m = 2 * FS / SPEED
                # Give the peak finder neighboring samples at the physical search boundaries.
                lo = max(lo, predicted + max(0., previous_distance - margin)*roundtrip_samples_per_m - 2)
                hi = min(hi, predicted + min(26., previous_distance + margin)*roundtrip_samples_per_m + 2)
            row['reply_window_ms'] = (hi - lo) * 1000 / FS
            a1 = audio.find(down, lo, hi, time.monotonic()+.65, self.cancel)
            if not a1 and reply_fallback is not None:
                a1 = audio.find(reply_fallback, lo, hi, time.monotonic()+.10, self.cancel)
            if not a1:
                reason = ('重新定距未在预期时窗找到手机下扫声' if previous_fix is not None
                          else '电脑未找到手机下扫声')
                raise ValueError(reason)
            row.update(a_down=a1.sample,a_reply_score=a1.score)
            dist=absolute(a0.sample,a1.sample,b0,b1,cfg['local_a'],cfg['local_b'],ratio)
            if audio.gaps!=gap:
                raise CaptureGap('电脑音频缓冲中断')
            if not math.isfinite(dist) or not 0<=dist<=26:
                raise ValueError('测距超出 0–26 m 搜索范围')
            if previous_fix is not None and not plausible_motion(dist, a0.sample, previous_fix):
                row['candidate_distance_m'] = dist
                raise ValueError('重新定距读数跳变，重测')
            row.update(valid=True,distance_m=dist)
            base=(dist,a0.sample,b0)
        except (ValueError,TimeoutError,CaptureGap) as e:
            row['reason']=str(e)
        finally:
            pcm=audio.read(mark,min(audio.mark(),mark+2*FS))
            if row.get('a_down') is not None:
                row['a_remote_snr_db']=snr_db(pcm,mark,row['a_down'],down.n)
            if mode=='pilot':
                log.save_audio(r,pcm,target)
            if not row.get('valid') and not row.get('reason'):
                row['reason']='测量中断'
            self._result(p,log,row,sid)
        return base

    def _result(self,p,log,row,sid):
        if log.config['truth'] is not None and row.get('valid'):
            row['error_m']=abs(row['distance_m']-log.config['truth'])
        row['pc_elapsed_s']=time.monotonic()-self.started_at
        log.add(row)
        self.notify('row',dict(row))
        if not p.dead.is_set():
            p.send('result',sid=sid,r=row['round'],k=row['slot'],ok=row['valid'],
                   d=row.get('distance_m'),reason=row.get('reason',''),kind=row['kind'])

    def _tracking(self,p,audio,log,cfg,sid,r,ratio,base):
        distance,a0,b0=base
        previous_fix = (distance, a0)
        detectors={bit:Detector(8,bit=='1') for bit in '01'}
        sync=Detector(16,True,(2800,3800))
        step = FS * cfg.get('track_interval_ms', TRACK_INTERVALS_MS[0]) // 1000
        p.send('track_arm',sid=sid,r=r,count=TRACK_COUNT,step=step,allow_single_miss=True)
        origin=None
        local_offsets = {}
        locked_chirps = set()
        gaps=audio.gaps
        missed_previous = False
        k=0
        try:
            ready = p.recv(('track_ready',),2,sid,r)
            if ready.get('step', TRACK_STEP) != step:
                raise RuntimeError('手机与电脑的追踪脉冲间隔不一致')
            mark=audio.play(track_burst(cfg['gain'],step),guard=.04)
            for k in range(TRACK_COUNT):
                m=p.recv(('pulse','lost'),1.1,sid,r,k)
                row=dict(round=r,slot=k,kind='track',valid=False,truth_m=cfg['truth'])
                bit = TRACK_CODE[k % len(TRACK_CODE)] if k else None
                expected = None
                peak = None
                if m['t'] == 'pulse':
                    row.update(b_up=m['sample'], b_score=m['q'])
                    if audio.gaps == gaps:
                        offset = k * step
                        template = sync if bit is None else detectors[bit]
                        deadline = time.monotonic() + .45
                        # The anchor speaker and mic are fixed. Track each chirp's local delay separately.
                        if bit in local_offsets:
                            expected = local_offsets[bit] + offset
                            row['a_track_expected'] = expected
                            peak = audio.find(template, expected - TRACK_ANCHOR_RADIUS,
                                              expected + TRACK_ANCHOR_RADIUS, deadline, self.cancel)
                        if peak is None and bit not in locked_chirps:
                            # A single initial match is tentative, so it cannot lock in a wrong phase.
                            nominal = mark if origin is None else origin + offset
                            lo,hi = (mark-32,mark+.42*FS) if origin is None else (nominal-360,nominal+360)
                            peak = audio.find(template, lo, hi, deadline, self.cancel)
                    if peak is not None:
                        row.update(a_up=peak.sample, a_score=peak.score)
                may_skip = False
                if audio.gaps != gaps:
                    row['reason'] = '电脑追踪录音缓冲中断'
                elif m['t'] == 'lost':
                    row['reason'] = str(m.get('reason','手机追踪丢失'))
                    may_skip = origin is not None and m.get('recoverable') is True
                elif peak is None:
                    row['reason'] = '电脑未找到追踪扫频'
                    may_skip = origin is not None
                else:
                    if origin is None:
                        origin=peak.sample
                    b_sample = float(m['sample'])
                    value = tracked(distance, peak.sample, b_sample, a0, b0, ratio)
                    if (bit is not None and expected is None and math.isfinite(value)
                            and not plausible_motion(value, peak.sample, previous_fix)):
                        # Retry a new chirp direction near the last good distance before skipping it.
                        hint = a0 + ratio*(b_sample-b0) - (previous_fix[0]-distance)*FS/SPEED
                        nominal = origin + offset
                        lo = max(nominal - 360, hint - TRACK_ANCHOR_RADIUS)
                        hi = min(nominal + 360, hint + TRACK_ANCHOR_RADIUS)
                        if lo < hi:
                            row.update(a_track_expected=hint, candidate_distance_m=value)
                            alternate = audio.find(template, lo, hi, deadline, self.cancel)
                            if audio.gaps != gaps:
                                raise CaptureGap('电脑追踪录音缓冲中断')
                            if alternate is not None:
                                revised = tracked(distance, alternate.sample, b_sample, a0, b0, ratio)
                                if 0 <= revised <= 26 and plausible_motion(revised, alternate.sample, previous_fix):
                                    peak, value = alternate, revised
                                    row.update(a_up=peak.sample, a_score=peak.score)
                    if not math.isfinite(value) or not 0<=value<=26:
                        row['reason'] = '追踪测距超出 0–26 m 搜索范围'
                    elif not plausible_motion(value, peak.sample, previous_fix):
                        row.update(reason='追踪距离跳变', candidate_distance_m=value)
                    else:
                        row.update(valid=True,distance_m=value)
                        previous_fix = (value, peak.sample)
                        if bit is not None:
                            if expected is not None and abs(peak.sample - expected) <= TRACK_ANCHOR_RADIUS:
                                locked_chirps.add(bit)
                            local_offsets[bit] = peak.sample - offset
                    may_skip = bit is not None and not row['valid']
                self._result(p,log,row,sid)
                if row['valid']:
                    missed_previous = False
                elif may_skip and not missed_previous:
                    missed_previous = True
                else:
                    break
        except (TimeoutError,ValueError,CaptureGap) as e:
            self._result(p,log,dict(round=r,slot=k,kind='track',valid=False,
                                    truth_m=cfg['truth'],reason=str(e)),sid)
        finally:
            audio.silence()
            if not p.dead.is_set():
                p.send('track_end',sid=sid,r=r)
        return previous_fix
