"""Waveforms, first-arrival matching and the two-device ranging equations."""
from dataclasses import dataclass

import numpy as np
from scipy import signal

FS = 48000
SPEED = 343.0
TRACK_INTERVALS_MS = (32, 40)
TRACK_STEP = FS * TRACK_INTERVALS_MS[0] // 1000
TRACK_COUNT = 192
TRACK_CODE = "1101000111010110010000111110100"
PEAK_LOOKAHEAD = 240  # samples, enough to inspect a strong echo 3 ms after a candidate


def templates(ms, up, band=(4000,8000)):
    n = round(FS * ms / 1000)
    i = np.arange(n)
    t = i / FS
    f0, f1 = band if up else band[::-1]
    phase = 2 * np.pi * (f0*t + (f1-f0)*t*t/(2*(n/FS)))
    ramp = max(1, n // 10)
    window = np.sin(np.pi/2 * np.minimum(1, np.minimum(i, n-1-i)/ramp))**2
    return np.cos(phase)*window, np.sin(phase)*window


@dataclass(frozen=True)
class Peak:
    sample: float
    score: float


class Detector:
    def __init__(self, ms, up, band=(4000,8000), *, passband=None):
        self.cos, self.sin = templates(ms, up, band)
        self._fir = None
        if passband is not None:
            # Center the symmetric filter so it adds no delay to the sample index.
            self._fir = signal.firwin(49, passband, pass_zero=False, fs=FS)
            self.cos = signal.convolve(self.cos, self._fir, mode='same')
            self.sin = signal.convolve(self.sin, self._fir, mode='same')
        self.n = len(self.cos)
        self.energy = np.dot(self.cos, self.cos)

    def detect(self, raw, first):
        """first is the absolute input sample corresponding to raw[0]."""
        x = np.asarray(raw, dtype=np.float64)
        if len(x) < self.n + 3:
            return None
        if self._fir is not None:
            x = signal.convolve(x, self._fir, mode='same')
        a = signal.correlate(x, self.cos, mode='valid', method='fft')
        b = signal.correlate(x, self.sin, mode='valid', method='fft')
        mag = np.hypot(a, b)
        power = np.concatenate(([0.0], np.cumsum(x*x)))
        power = np.maximum(power[self.n:]-power[:-self.n], 1e-14)
        norm = mag / np.sqrt(self.energy * power)
        peaks = signal.find_peaks(mag)[0]
        coherent = norm[peaks] >= (.50 if self._fir is not None else .34)
        if self._fir is None:
            strong = peaks[norm[peaks] >= .8]
            last_strong = strong[-1] if strong.size else -1
            # A strong later echo can depress the normalized score of the direct path.
            coherent |= (peaks < last_strong) & (norm[peaks] >= .25)
        candidates = peaks[coherent & (mag[peaks] >= max(.003, .24*mag.max()))]
        if not candidates.size:
            return None
        k = int(candidates[0])
        left, top, right = mag[k-1:k+2]
        curvature = left-2*top+right
        offset = .5*(left-right)/curvature if curvature < 0 else 0
        return Peak(first+k+float(np.clip(offset, -.5, .5)), float(min(1, norm[k])))


def absolute(a0, a1, b0, b1, local_a, local_b, ratio=1.0):
    return SPEED/(2*FS)*((a1-a0)-ratio*(b1-b0))+(local_a+local_b)/2


def tracked(base, a, b, a0, b0, ratio):
    return base+SPEED/FS*(ratio*(b-b0)-(a-a0))


def track_burst(gain, step=TRACK_STEP):
    up, down = (templates(8, direction)[0] for direction in (True, False))
    sync = templates(16,True,(2800,3800))[0]
    samples = np.zeros(TRACK_COUNT*step, dtype=np.float32)
    for k in range(TRACK_COUNT):
        wave = sync if k==0 else (up if TRACK_CODE[k % len(TRACK_CODE)] == '1' else down)
        offset = k * step
        samples[offset:offset+len(wave)] = gain*wave
    return samples


def snr_db(raw, start, peak, n):
    """In-band excess burst power relative to an equal-length preceding guard."""
    k = round(peak-start)
    a, b = k-n-48, k-48
    if a < 0 or k+n > len(raw):
        return None
    win = np.hanning(n)
    band = (np.fft.rfftfreq(n, 1/FS) >= 4000) & (np.fft.rfftfreq(n, 1/FS) <= 8000)
    def power(x):
        return np.sum(abs(np.fft.rfft(x*win)[band])**2)
    background = power(raw[a:b])
    total = power(raw[k:k+n])
    if background <= 1e-12 or total <= background:
        return None
    return round(float(10*np.log10((total-background)/background)), 2)
