"""Single full-duplex PortAudio stream. Input indices stay continuous across rounds."""
import threading
import time

import numpy as np
import sounddevice as sd

from acoustics import FS, PEAK_LOOKAHEAD


class CaptureGap(Exception):
    pass


class AnchorAudio:
    def __init__(self, config):
        self.cv = threading.Condition()
        self.buffer = np.zeros(FS*10, np.float32)
        self.end = 0
        self.gaps = 0
        self.out_wave = np.empty(0, np.float32)
        self.out_at = 0
        self.route = config['route']
        indev, outdev = config['input'], config['output']
        out_channels = min(2, int(sd.query_devices(outdev, 'output')['max_output_channels']))
        self.stream = sd.Stream(samplerate=FS, channels=(1, out_channels), dtype='float32',
                                device=(indev, outdev), latency='low', blocksize=0, callback=self._callback)
        try:
            self.stream.start()
        except Exception:
            self.stream.close()
            raise

    def _callback(self, indata, outdata, frames, times, status):
        with self.cv:
            if status:
                self.gaps += 1
            offset = self.end % len(self.buffer)
            n = min(frames, len(self.buffer)-offset)
            self.buffer[offset:offset+n] = indata[:n, 0]
            self.buffer[:frames-n] = indata[n:, 0]
            outdata.fill(0)
            left, right = max(self.end, self.out_at), min(self.end+frames, self.out_at+len(self.out_wave))
            if right > left:
                data = self.out_wave[left-self.out_at:right-self.out_at]
                section = outdata[left-self.end:right-self.end]
                if section.shape[1] == 1 or self.route == '双声道':
                    section[:] = data[:, None]
                else:
                    section[:, int(self.route == '右声道')] = data
            self.end += frames
            self.cv.notify_all()

    def mark(self):
        with self.cv:
            return self.end

    def play(self, wave, guard=.025):
        with self.cv:
            self.out_at = self.end + round(FS*guard)
            self.out_wave = np.asarray(wave, np.float32)
            return self.end

    def silence(self):
        with self.cv:
            self.out_wave = np.empty(0, np.float32)

    def read(self, a, b):
        with self.cv:
            a, b = int(a), int(min(b, self.end))
            if a < max(0, self.end-len(self.buffer)):
                raise CaptureGap('电脑录音缓冲已被覆盖')
            if b <= a:
                return np.empty(0, np.float32)
            i, count = a % len(self.buffer), b-a
            n = min(count, len(self.buffer)-i)
            return np.concatenate((self.buffer[i:i+n], self.buffer[:count-n]))

    def find(self, detector, first, last, deadline, cancel):
        """Allow each candidate its complete chirp and a small guard for peak selection."""
        cursor, last = max(0, int(first)), int(last)
        guard = PEAK_LOOKAHEAD
        while cursor <= last and time.monotonic() < deadline:
            if cancel.is_set():
                raise InterruptedError('测距已停止')
            with self.cv:
                end = self.end
                if end < cursor+detector.n+guard+3:
                    self.cv.wait(.008)
                    continue
            stop = min(last+2, end-detector.n-guard)
            if stop <= cursor:
                return None
            x = self.read(cursor, stop+detector.n+guard)
            peak = detector.detect(x, cursor)
            if peak and first <= peak.sample <= min(last, stop):
                return peak
            if stop > last:
                break
            cursor = max(cursor+1, stop-2)
        return None

    def close(self):
        try:
            self.stream.stop()
        finally:
            self.stream.close()
