"""Standard-library publisher for an external worker. Import/submit do no I/O.

Call start() explicitly; close() before worker exit. There is one pending value,
no replay of failed requests and no camera/YOLO dependency in this module.
"""
import ipaddress
import json
import math
import re
import threading
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler
from uuid import uuid4
from vision.preview_protocol import MEDIA_TYPE, pack_preview, preview_fps, DEFAULT_PREVIEW_FPS, PreviewTiming


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ObservationPublisher:
    def __init__(self, url, token, source, *, send=None, clock=time.monotonic, max_fps=DEFAULT_PREVIEW_FPS):
        parsed = urlsplit(url)
        try:
            local = ipaddress.ip_address(parsed.hostname).is_loopback
        except (ValueError, TypeError):
            local = False
        if (parsed.scheme != 'http' or not local or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path != '/internal/vision/observations'):
            raise ValueError('Publisher requires a direct loopback HTTP ingest URL')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', token) or source not in ('REAL', 'SIMULATION'):
            raise ValueError('Invalid publisher service configuration')
        self.url, self._token, self.source = url, token, source
        self.session_id = str(uuid4())
        self.sequence = 0
        self._send = send or self._http_send
        self.clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._pending = None
        self._thread = None
        self.next_send = float('-inf')
        self.interval = 1/preview_fps(max_fps)
        self.backoff = self.interval
        self._pending_at = None
        self.timing = PreviewTiming('publisher')
        self.last_status = 'NOT_STARTED'

    def submit(self, observation, preview_jpeg=None):
        # Snapshot caller data now; never mutate or queue references to camera buffers.
        value = dict(observation)
        if value.get('source', self.source) != self.source or value.get('product_id') is not None:
            raise ValueError('Observation source/identity conflicts with publisher')
        with self._lock:
            if self._stop.is_set():
                raise RuntimeError('Publisher is closed')
            value.update(source=self.source, producer_session_id=self.session_id,
                         sequence=self.sequence, server_received_at=None, product_id=None)
            raw = json.dumps(value, allow_nan=False, separators=(',', ':')).encode('utf-8')
            if len(raw) > 65536:
                raise ValueError('Observation too large')
            if preview_jpeg is not None:
                raw = pack_preview(value, preview_jpeg)
            self.sequence += 1
            self._pending = raw
            self._pending_at = self.clock()
        self._wake.set()

    def _http_send(self, raw):
        opener = build_opener(ProxyHandler({}), NoRedirect())
        preview = not raw.startswith(b'{')
        url = self.url.replace('/observations', '/preview') if preview else self.url
        request = Request(url, data=raw, headers={
            'Content-Type': MEDIA_TYPE if preview else 'application/json', 'Authorization': 'Bearer ' + self._token}, method='POST')
        with opener.open(request, timeout=1.0) as response:
            return response.status == 202

    def send_pending(self):
        """One send attempt; intended for the owned thread or an offline test driver."""
        if self._stop.is_set() or self.clock() < self.next_send:
            return False
        with self._lock:
            raw, self._pending = self._pending, None
            submitted_at = self._pending_at
        if raw is None:
            return False
        started = self.clock()
        http_start = time.perf_counter()
        retry_after = 0.0
        limited = False
        try:
            success = self._send(raw)
        except HTTPError as error:
            success = False
            limited = error.code == 429
            if limited:
                try:
                    retry_after = float((error.headers or {}).get('Retry-After', '1'))
                except (ValueError, TypeError):
                    retry_after = 1.0
                retry_after = min(30.0, max(1.0, retry_after)) if math.isfinite(retry_after) else 1.0
            error.close()
        except Exception:
            success = False  # Never log credential/URL/SDK exception text.
        self.last_status = 'ACCEPTED' if success else 'UNAVAILABLE'
        self.backoff = self.interval if success else min(5.0, max(0.5, self.backoff * 2))
        # Start-to-start on success; no catch-up burst after a slow request.
        self.next_send = max(started+self.interval, self.clock()) if success else self.clock()+max(self.backoff, retry_after)
        self.timing.record(accepted=int(success), failed=int(not success), rate_limited=int(limited),
                           http_ms=(time.perf_counter()-http_start)*1000,
                           queue_ms=max(0, started-submitted_at)*1000)
        return success

    def start(self):
        if self._thread is not None or self._stop.is_set():
            raise RuntimeError('Publisher already started or closed')
        self._thread = threading.Thread(target=self._run, name='vision-observation-publisher', daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.is_set():
            delay = self.next_send-self.clock()
            if delay > 0:
                self._stop.wait(delay)
                continue
            self._wake.clear()
            if not self.send_pending():
                self._wake.wait(0.2)

    def close(self):
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                raise RuntimeError('Publisher request has not finished closing')
        with self._lock:
            self._pending = None
