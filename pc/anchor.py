"""Qt Quick entry point and view model for the Windows anchor."""
import ipaddress
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import sounddevice as sd
from PySide6.QtCore import QAbstractListModel, QModelIndex, QObject, Property, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

from acoustics import FS, TRACK_INTERVALS_MS
from records import ROOT
from service import AnchorServer, PORT

MODE_LABELS = {'pilot': '1 米联调', 'range': '连续测距', 'track': '快速追踪'}
OPTIONS = {
    'route': ('左声道', '右声道', '双声道'),
    'ms': ('20', '10'),
    'track_interval_ms': tuple(str(ms) for ms in TRACK_INTERVALS_MS),
    'gain': ('0.40', '0.20', '0.60'),
    'orientation': ('正对', '侧对', '背对', '移动'),
}


def connection_addresses():
    """Prefer the Wi-Fi interface, followed by the other non-local addresses."""
    if os.name == 'nt':
        try:
            lines = subprocess.check_output(
                ['ipconfig'], creationflags=subprocess.CREATE_NO_WINDOW, timeout=3
            ).decode('oem', errors='replace').splitlines()
            wireless = False
            addresses = []
            for line in lines:
                if line and not line[0].isspace():
                    wireless = bool(re.search(r'(?:wi-?fi|wlan)\s*[:：]\s*$', line, re.I))
                if wireless and 'IPv4' in line:
                    match = re.search(r'\b(?:\d{1,3}\.){3}\d{1,3}\b', line)
                    if match and not ipaddress.ip_address(match[0]).is_link_local:
                        addresses.append(match[0])
            if addresses:
                return addresses
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    try:
        entries = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
    except OSError:
        return []
    return list(dict.fromkeys(entry[4][0] for entry in entries
                             if not entry[4][0].startswith(('127.', '169.254.'))))


class History(QAbstractListModel):
    fields = ('turn', 'distanceText', 'errorText', 'outcome', 'detail', 'valid')
    roles = {Qt.ItemDataRole.UserRole.value + i + 1: name.encode() for i, name in enumerate(fields)}

    def __init__(self, parent=None):
        super().__init__(parent)
        self._rows = []

    def roleNames(self):
        return self.roles

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._rows)

    def data(self, index, role):
        if not index.isValid() or role not in self.roles:
            return None
        return self._rows[index.row()][self.roles[role].decode()]

    def clear(self):
        self.beginResetModel()
        self._rows.clear()
        self.endResetModel()

    def add(self, row):
        turn, slot, valid = row['round'], row['slot'], row['valid']
        self.beginInsertRows(QModelIndex(), 0, 0)
        self._rows.insert(0, {
            'turn': str(turn) if slot < 0 else f'{turn}.{slot+1}',
            'distanceText': f"{row['distance_m']:.3f}" if valid else '—',
            'errorText': f"{row['error_m']:.3f}" if row.get('error_m') is not None else '—',
            'outcome': ('双向' if slot < 0 else '追踪') if valid else '无效',
            'detail': '' if valid else (row.get('reason') or '测量失败'),
            'valid': valid,
        })
        self.endInsertRows()
        if len(self._rows) > 200:
            last = len(self._rows) - 1
            self.beginRemoveRows(QModelIndex(), last, last)
            self._rows.pop()
            self.endRemoveRows()


class AnchorController(QObject):
    changed = Signal()
    addressChanged = Signal()
    readyToClose = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._events = queue.Queue()
        self._closing = threading.Event()
        self.server = AnchorServer(self._notify)
        self._history = History(self)
        self._folder = None
        self._ip = []
        self._connection = '尚未监听'
        self._connected = False
        self._listening = False
        self._busy = False
        self._stopping = False
        self._mode = ''
        self._status = '先在电脑上开始监听'
        self._distance = '—'
        self._rate = '—'
        self._preview = ''
        self._notice = ''
        self._notice_error = False
        self._notice_in_settings = False
        self._steps = []
        self._close_announced = False

        self.settings_path = ROOT / '.local' / 'anchor.json'
        self.output_root = ROOT / 'sessions'
        self._devices = list(sd.query_devices())
        self._hosts = sd.query_hostapis()
        self._choices = {}
        self._initial = self._load_settings()
        for kind in ('input', 'output'):
            self._choices[kind], selected = self._device_choices(kind)
            self._initial[kind] = selected
            self._initial[kind + 'Index'] = next(
                (i for i, item in enumerate(self._choices[kind]) if item['value'] == selected), -1
            )

        threading.Thread(target=self._watch_addresses, name='anchor-address', daemon=True).start()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._pump)
        self._timer.start(35)

    def _notify(self, kind, value):
        self._events.put((kind, value))

    def _load_settings(self):
        try:
            stored = json.loads(self.settings_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            stored = {}
        if not isinstance(stored, dict):
            stored = {}
        settings = {key: str(stored.get(key) or '') for key in ('input', 'output', 'a', 'b', 'truth')}
        for key, choices in OPTIONS.items():
            settings[key] = stored[key] if stored.get(key) in choices else choices[0]
        return settings

    def _device_choices(self, kind):
        wasapi = next((host for host in self._hosts if 'WASAPI' in host['name']), None)
        default = wasapi['default_' + kind + '_device'] if wasapi else sd.default.device[0 if kind == 'input' else 1]
        items = []
        preferred = None
        default_label = None
        saved = self._initial[kind].split(' · ', 1)[-1]
        saved_label = None
        builtin = ('麦克风阵列', 'microphone array') if kind == 'input' else ('扬声器', 'speakers')
        for index, device in enumerate(self._devices):
            if device[f'max_{kind}_channels'] <= 0:
                continue
            host = self._hosts[device['hostapi']]['name']
            name = device['name']
            key = f'{index} · {name} ({host})'
            items.append({'value': key, 'label': f'{name}  ·  {host.removeprefix("Windows ")}', 'index': index})
            if key.split(' · ', 1)[-1] == saved:
                saved_label = key
            if index == default:
                default_label = key
            if 'WASAPI' in host and 'realtek' in name.lower() and any(word in name.lower() for word in builtin):
                preferred = preferred or key
        return items, saved_label or preferred or default_label or (items[0]['value'] if items else '')

    @Property('QVariantMap', constant=True)
    def initialSettings(self):
        return self._initial

    @Property('QVariantList', constant=True)
    def inputs(self):
        return self._choices['input']

    @Property('QVariantList', constant=True)
    def outputs(self):
        return self._choices['output']

    @Property(QObject, constant=True)
    def history(self):
        return self._history

    @Property(str, notify=addressChanged)
    def address(self):
        return ' / '.join(self._ip)

    @Property(int, constant=True)
    def port(self):
        return PORT

    @Property(str, notify=changed)
    def connection(self):
        return self._connection

    @Property(bool, notify=changed)
    def connected(self):
        return self._connected

    @Property(bool, notify=changed)
    def listening(self):
        return self._listening

    @Property(bool, notify=changed)
    def busy(self):
        return self._busy

    @Property(bool, notify=changed)
    def stopping(self):
        return self._stopping

    @Property(bool, notify=changed)
    def closing(self):
        return self._closing.is_set()

    @Property(str, notify=changed)
    def status(self):
        return self._status

    @Property(str, notify=changed)
    def distance(self):
        return self._distance

    @Property(str, notify=changed)
    def rate(self):
        return self._rate

    @Property(str, notify=changed)
    def preview(self):
        return self._preview

    @Property(str, notify=changed)
    def notice(self):
        return self._notice

    @Property(bool, notify=changed)
    def noticeError(self):
        return self._notice_error

    @Property(bool, notify=changed)
    def noticeInSettings(self):
        return self._notice_in_settings

    @Property('QVariantList', notify=changed)
    def steps(self):
        return self._steps[:]

    @Slot()
    def copyAddress(self):
        if self._ip:
            QGuiApplication.clipboard().setText(self._ip[0])

    def _watch_addresses(self):
        previous = None
        while not self._closing.is_set():
            addresses = connection_addresses()
            if addresses != previous:
                self._notify('address', addresses)
                previous = addresses
            self._closing.wait(4)

    def _config(self, data):
        def number(key, label, maximum, blank=None):
            value = str(data.get(key, '')).strip()
            if not value:
                return blank
            try:
                amount = float(value)
            except ValueError:
                raise ValueError(f'「{label}」请输入数字') from None
            if not math.isfinite(amount) or not 0 <= amount <= maximum:
                raise ValueError(f'「{label}」的范围是 0 到 {maximum}')
            return amount

        def device(kind):
            for item in self._choices[kind]:
                if item['value'] == data.get(kind):
                    return item['index']
            raise ValueError('请选择有效的录音设备和播放设备')

        a = number('a', '电脑机身声路 (cm)', 150, 0)
        b = number('b', '手机机身声路 (cm)', 100, 0)
        truth = number('truth', '卷尺实距 (m)', 26)
        input_device, output_device = device('input'), device('output')
        if self._devices[input_device]['hostapi'] != self._devices[output_device]['hostapi']:
            raise ValueError('录音和播放设备请选择相同的驱动，例如都用 WASAPI')
        sd.check_input_settings(device=input_device, channels=1, samplerate=FS, dtype='float32')
        channels = min(2, self._devices[output_device]['max_output_channels'])
        sd.check_output_settings(device=output_device, channels=channels, samplerate=FS, dtype='float32')
        for key, choices in OPTIONS.items():
            if data.get(key) not in choices:
                raise ValueError('请核对声道、时长、追踪间隔、增益和朝向')
        cfg = dict(
            input=input_device, output=output_device, input_name=data['input'], output_name=data['output'],
            local_a=a / 100, local_b=b / 100, truth=truth,
            geometry_measured=bool(data['a'].strip() and data['b'].strip()),
            orientation=data['orientation'], ms=int(data['ms']), gain=float(data['gain']), route=data['route'],
            track_interval_ms=int(data['track_interval_ms']),
        )
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        return cfg

    def _show_notice(self, message='', error=False, in_settings=False):
        self._notice, self._notice_error = message, error
        self._notice_in_settings = in_settings
        self.changed.emit()

    @Slot('QVariantMap')
    def listen(self, settings):
        if self._listening or self.closing:
            return
        try:
            self.server.listen(self._config(settings))
        except (OSError, ValueError, sd.PortAudioError) as exc:
            self._show_notice(f'监听失败 · {exc}', error=True)
        else:
            self._listening = True
            self._connection = '等待手机'
            self._status = '在手机上输入电脑 IP 并连接'
            self._show_notice()

    @Slot('QVariantMap')
    def apply(self, settings):
        if self._busy or self.closing:
            return
        try:
            self.server.config = self._config(settings)
        except (OSError, ValueError, sd.PortAudioError) as exc:
            self._show_notice(str(exc), error=True, in_settings=True)
        else:
            self._show_notice('设置已保存，下次测距生效', in_settings=True)

    @Slot()
    def stop(self):
        if not self._busy or self._stopping:
            return
        self._stopping = True
        self._status = '正在结束并保存…'
        self.server.cancel.set()
        self.changed.emit()

    @Slot()
    def openResults(self):
        path = self._folder or self.output_root
        if path.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        else:
            self._show_notice('完成一次测距后可打开结果目录')

    def _pump(self):
        changed = False
        while True:
            try:
                kind, value = self._events.get_nowait()
            except queue.Empty:
                break
            if kind == 'address':
                self._ip = value
                self.addressChanged.emit()
            else:
                self._handle_event(kind, value)
                changed = True
        if changed:
            self.changed.emit()
        if self.closing and not self._close_announced and self._server_finished():
            self._close_announced = True
            self.readyToClose.emit()

    def _handle_event(self, kind, value):
        if kind == 'connection':
            self._connected = value.startswith('手机已连接')
            self._connection = value if self._connected else ('等待手机' if self._listening else value)
            if self._connected and self._mode == '':
                self._status = '在手机上选择测距模式'
            elif not self._connected and self._mode == '' and self._listening:
                self._status = '在手机上输入电脑 IP 并连接'
        elif kind == 'listener_closed':
            self._listening = self._connected = False
            self._connection = '监听已结束'
        elif kind == 'state':
            if not self._stopping or value not in MODE_LABELS:
                self._status = f'测距中 · {MODE_LABELS[value]}' if value in MODE_LABELS else value
        elif kind == 'preview':
            folder, message = value
            if self._folder == folder and not self._busy:
                self._preview = message
        elif kind == 'folder':
            self._folder = Path(value)
        elif kind == 'reset':
            self._mode = value
            self._busy, self._stopping = True, False
            self._status = '正在准备两端音频…'
            self._distance = self._rate = '—'
            self._preview = self._notice = ''
            self._steps = [0] * 10 if value == 'pilot' else []
            self._history.clear()
        elif kind == 'fps':
            self._rate = f'{value:.2f}'
        elif kind == 'row':
            self._history.add(value)
            if value['valid']:
                self._distance = f"{value['distance_m']:.3f}"
            elif self._rate == '—':
                self._rate = '0.00'
            if self._mode == 'pilot' and 1 <= value['round'] <= len(self._steps):
                self._steps[value['round'] - 1] = 1 if value['valid'] else -1
        elif kind == 'finished':
            self._busy = self._stopping = False
            status, stats, folder = value
            self._status = f"{status} · 有效 {stats['valid']}/{stats['attempted']}"
            if stats['effective_hz'] is not None:
                self._rate = f"{stats['effective_hz']:.2f}"
            if (folder / '01_A.wav').is_file():
                from diagnostics import start_preview
                self._preview = '正在生成诊断图…'
                start_preview(folder, lambda message: self._notify('preview', (folder, message)))
        elif kind == 'save_error':
            self._busy = self._stopping = False
            self._status = value

    def _server_finished(self):
        return self.server.job is None or not self.server.job.is_alive()

    @Slot(result=bool)
    def requestClose(self):
        if not self.closing:
            self._closing.set()
            self.server.close()
            self._status = '正在保存并关闭…'
            self.changed.emit()
        return self._server_finished()


def load_window(controller):
    engine = QQmlApplicationEngine()
    engine.setInitialProperties({'controller': controller})
    engine.load(QUrl.fromLocalFile(str(ROOT / 'pc' / 'ui' / 'Main.qml')))
    return engine


def main():
    os.environ.setdefault('QT_QUICK_CONTROLS_STYLE', 'Basic')
    app = QGuiApplication(sys.argv)
    app.setApplicationName('声波测距')
    controller = AnchorController(app)
    engine = load_window(controller)
    if not engine.rootObjects():
        return 1
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
