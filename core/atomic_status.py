"""Single-owner, crash-safe JSON publication for local runtime status."""
from contextlib import suppress
import json
import os
from pathlib import Path
import tempfile
import time


ATOMIC_TIMING_STAGES = ('JSON_SERIALIZATION', 'TEMP_FILE_CREATE',
                        'TEMP_FILE_WRITE', 'FLUSH', 'FSYNC',
                        'ATOMIC_REPLACE', 'RETRY_WAIT',
                        'TOTAL_ATOMIC_PUBLICATION')


class AtomicPublishError(RuntimeError):
    def __init__(self, message, *, diagnostics=None):
        super().__init__(message)
        self.diagnostics = diagnostics


def _elapsed_ms(started_ns):
    return (time.perf_counter_ns() - started_ns) / 1_000_000


def _new_diagnostics(context):
    context = dict(context or {})
    return dict(schema_version='atomic-publication-timing/v1',
                publisher_identity=context.get('publisher_identity', 'UNSPECIFIED'),
                path_type=context.get('path_type', 'UNSPECIFIED'),
                runtime_session_id=context.get('runtime_session_id'),
                vision_session_id=context.get('vision_session_id'),
                frame_id=context.get('frame_id'),
                publication_reason=context.get('publication_reason'),
                durability=context.get('durability', 'DURABLE'), payload_bytes=None,
                attempt_count=0, retry_count=0, retry_wait_ms=0.0,
                success=False, errors=[],
                stages_ms={name: 0.0 for name in ATOMIC_TIMING_STAGES})


def _finish_diagnostics(value, total_started_ns):
    value['stages_ms']['TOTAL_ATOMIC_PUBLICATION'] = _elapsed_ms(total_started_ns)
    value['retry_wait_ms'] = value['stages_ms']['RETRY_WAIT']
    value['stages_ms'] = {name: round(elapsed, 3)
                          for name, elapsed in value['stages_ms'].items()}
    value['retry_wait_ms'] = round(value['retry_wait_ms'], 3)
    return value


def _atomic_json_write(path, value, *, retries, retry_delay, context=None, durable=True):
    """Write one complete JSON document and return bounded operation timings."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    diagnostics = _new_diagnostics(context)
    total_started_ns = time.perf_counter_ns()
    started_ns = time.perf_counter_ns()
    payload = json.dumps(value, indent=2, allow_nan=False).encode('utf-8')
    diagnostics['stages_ms']['JSON_SERIALIZATION'] += _elapsed_ms(started_ns)
    diagnostics['payload_bytes'] = len(payload)
    last = None
    for attempt in range(retries + 1):
        diagnostics['attempt_count'] += 1
        temporary = None
        stream = None
        try:
            started_ns = time.perf_counter_ns()
            try:
                stream = tempfile.NamedTemporaryFile(mode='wb', dir=path.parent,
                    prefix='.' + path.name + '.', suffix='.tmp', delete=False)
            finally:
                diagnostics['stages_ms']['TEMP_FILE_CREATE'] += _elapsed_ms(started_ns)
            temporary = Path(stream.name)

            started_ns = time.perf_counter_ns()
            try:
                stream.write(payload)
            finally:
                diagnostics['stages_ms']['TEMP_FILE_WRITE'] += _elapsed_ms(started_ns)

            started_ns = time.perf_counter_ns()
            try:
                stream.flush()
            finally:
                diagnostics['stages_ms']['FLUSH'] += _elapsed_ms(started_ns)

            if durable:
                started_ns = time.perf_counter_ns()
                try:
                    os.fsync(stream.fileno())
                finally:
                    diagnostics['stages_ms']['FSYNC'] += _elapsed_ms(started_ns)
            stream.close(); stream = None

            started_ns = time.perf_counter_ns()
            try:
                os.replace(temporary, path)
            finally:
                diagnostics['stages_ms']['ATOMIC_REPLACE'] += _elapsed_ms(started_ns)
            temporary = None
            diagnostics['success'] = True
            return _finish_diagnostics(diagnostics, total_started_ns)
        except OSError as exc:
            last = exc
            diagnostics['errors'].append(dict(
                attempt=attempt + 1, exception_type=type(exc).__name__,
                winerror=getattr(exc, 'winerror', None), errno=getattr(exc, 'errno', None)))
            if stream is not None:
                with suppress(OSError): stream.close()
            if temporary is not None:
                with suppress(OSError): temporary.unlink()
            transient = (isinstance(exc, PermissionError)
                         and getattr(exc, 'winerror', None) in (5, 32, 33))
            if not transient or attempt >= retries:
                break
            diagnostics['retry_count'] += 1
            started_ns = time.perf_counter_ns()
            time.sleep(min(.05, retry_delay * (attempt + 1)))
            diagnostics['stages_ms']['RETRY_WAIT'] += _elapsed_ms(started_ns)
    diagnostics = _finish_diagnostics(diagnostics, total_started_ns)
    try:
        last.atomic_diagnostics = diagnostics
    except Exception:
        pass
    raise last


class AtomicJSONPublisher:
    """Own one destination and atomically replace it with complete JSON files."""
    def __init__(self, path, *, retries=20, retry_delay=.01):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retries = retries
        self.retry_delay = retry_delay
        self._lock_path = self.path.with_name(self.path.name + '.writer.lock')
        self._stream = self._lock_path.open('a+b')
        self._locked = False
        if not self._lock_path.stat().st_size:
            self._stream.write(b'0'); self._stream.flush()
        self._stream.seek(0)
        try:
            import msvcrt
            msvcrt.locking(self._stream.fileno(), msvcrt.LK_NBLCK, 1)
            self._locked = True
        except OSError as exc:
            self._stream.close()
            raise RuntimeError(f'Status writer already owns {self.path}') from exc

    @staticmethod
    def _transient(exc):
        return isinstance(exc, PermissionError) and getattr(exc, 'winerror', None) in (5, 32, 33)

    def publish(self, value, *, context=None, durable=None):
        if durable is None:
            durable = (context or {}).get('durability') != 'ATOMIC_EPHEMERAL'
        try:
            return _atomic_json_write(self.path, value, retries=self.retries,
                                      retry_delay=self.retry_delay, context=context,
                                      durable=durable)
        except OSError as exc:
            diagnostics = getattr(exc, 'atomic_diagnostics', None)
            attempts = diagnostics['attempt_count'] if diagnostics else self.retries + 1
            raise AtomicPublishError(
                f'Atomic status publish failed after {attempts} attempts: '
                f'{type(exc).__name__} winerror={getattr(exc, "winerror", None)}',
                diagnostics=diagnostics) from exc

    def close(self):
        if self._locked:
            import msvcrt
            self._stream.seek(0)
            with suppress(OSError):
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_UNLCK, 1)
            self._locked = False
        self._stream.close()


def atomic_write_json(path, value, *, context=None, durable=None):
    """One-shot unique-temp write for non-authoritative per-session artifacts."""
    if durable is None:
        durable = (context or {}).get('durability') != 'ATOMIC_EPHEMERAL'
    return _atomic_json_write(path, value, retries=0, retry_delay=0,
                              context=context, durable=durable)


def atomic_write_bytes(path, payload):
    """Publish immutable binary content through a unique same-directory temp file."""
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent,
                prefix='.' + path.name + '.', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            with suppress(OSError): temporary.unlink()


def read_json_bounded(path, *, retries=10, retry_delay=.005):
    """Read around a short Windows replace sharing window; never wait unbounded."""
    path = Path(path)
    last = None
    for attempt in range(retries + 1):
        try:
            return json.loads(path.read_text(encoding='utf-8'))
        except (PermissionError, FileNotFoundError) as exc:
            last = exc
            if attempt >= retries:
                raise
            time.sleep(retry_delay)
    raise last


def read_bytes_bounded(path, *, retries=10, retry_delay=.005):
    path = Path(path)
    for attempt in range(retries + 1):
        try:
            return path.read_bytes()
        except (PermissionError, FileNotFoundError):
            if attempt >= retries: raise
            time.sleep(retry_delay)
