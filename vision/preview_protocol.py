"""Bounded metadata + JPEG transport. Standard library only; no image decoding."""
import json
import struct
import math
import os
import time

MEDIA_TYPE = 'application/vnd.blister.preview'
MAX_JSON = 65536
MAX_JPEG = 512 * 1024
MAX_PACKET = 4 + MAX_JSON + MAX_JPEG
MAX_WIDTH, MAX_HEIGHT = 960, 720


def jpeg_dimensions(data):
    if not isinstance(data, bytes) or not 4 <= len(data) <= MAX_JPEG or not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
        raise ValueError('Invalid bounded JPEG')
    pos = 2
    dimensions = None
    while pos < len(data)-2:
        if data[pos] != 255:
            raise ValueError('Invalid JPEG marker')
        while pos < len(data) and data[pos] == 255:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if pos+2 > len(data):
            break
        length = int.from_bytes(data[pos:pos+2], 'big')
        if length < 2 or pos+length > len(data):
            raise ValueError('Invalid JPEG segment')
        if marker in (0xc0, 0xc2):
            if length < 8 or dimensions is not None:
                raise ValueError('Invalid JPEG dimensions')
            height, width = struct.unpack('>HH', data[pos+3:pos+7])
            if not 1 <= width <= MAX_WIDTH or not 1 <= height <= MAX_HEIGHT:
                raise ValueError('Preview dimensions exceed bounds')
            dimensions = (width, height)
        if marker == 0xda:
            if dimensions is None:
                raise ValueError('JPEG frame header missing')
            return dimensions
        pos += length
    raise ValueError('JPEG scan missing')


def pack_preview(metadata, jpeg):
    jpeg_dimensions(jpeg)
    raw = json.dumps(metadata, allow_nan=False, separators=(',', ':')).encode('utf-8')
    if len(raw) > MAX_JSON:
        raise ValueError('Preview metadata too large')
    return struct.pack('>I', len(raw)) + raw + jpeg


def unpack_preview(packet):
    if not 8 <= len(packet) <= MAX_PACKET:
        raise ValueError('Invalid preview size')
    size = struct.unpack('>I', packet[:4])[0]
    if not 1 <= size <= MAX_JSON or 4+size >= len(packet):
        raise ValueError('Invalid preview metadata size')
    metadata = json.loads(packet[4:4+size])
    jpeg = packet[4+size:]
    jpeg_dimensions(jpeg)
    return metadata, jpeg


DEFAULT_PREVIEW_FPS = 5


def preview_fps(value=DEFAULT_PREVIEW_FPS):
    value = float(value)
    if not math.isfinite(value) or not 1 <= value <= 10:
        raise ValueError('Preview FPS must be between 1 and 10')
    return value


class PreviewTiming:
    """Opt-in fixed aggregates, no frame payload, identity, URL or secret logging."""
    def __init__(self, stage, *, enabled=None, clock=time.monotonic):
        self.enabled = os.getenv('BLISTER_VISION_PREVIEW_DIAGNOSTICS', 'false') == 'true' if enabled is None else enabled
        self.stage, self.clock = stage, clock
        self.started = clock()
        self.count = 0
        self.sums = {}
        self.maxima = {}

    def record(self, **numbers):
        if not self.enabled:
            return
        self.count += 1
        for key, value in numbers.items():
            if value is not None and math.isfinite(value):
                self.sums[key] = self.sums.get(key, 0) + value
                self.maxima[key] = max(self.maxima.get(key, value), value)
        elapsed = self.clock() - self.started
        if elapsed < 10:
            return
        print('PREVIEW_TIMING ' + json.dumps(dict(stage=self.stage, seconds=round(elapsed, 3),
              samples=self.count, samples_per_second=round(self.count/elapsed, 3),
              sums={k:round(v, 3) for k,v in self.sums.items()},
              maxima={k:round(v, 3) for k,v in self.maxima.items()})), flush=True)
        self.started = self.clock()
        self.count = 0
        self.sums.clear()
        self.maxima.clear()
