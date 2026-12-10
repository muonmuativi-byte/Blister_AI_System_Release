"""Single-worker, in-memory Vision V0 ingress. No database/product/hardware writes."""
import asyncio
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from backend.auth import require_user
from core.settings import WEB_ORIGIN
from core.vision_observation import MAX_PAYLOAD_BYTES, VisionObservationV0
from vision.preview_protocol import preview_fps, DEFAULT_PREVIEW_FPS


@dataclass(frozen=True)
class VisionIngestConfig:
    enabled: bool = False
    token: str = field(default='', repr=False)
    source: str | None = None
    preview_fps: float = DEFAULT_PREVIEW_FPS

    def __post_init__(self):
        object.__setattr__(self, 'preview_fps', preview_fps(self.preview_fps))
        if self.enabled and (not re.fullmatch(r'[A-Za-z0-9_-]{43,128}', self.token)
                             or self.source not in ('REAL', 'SIMULATION')):
            raise ValueError('Vision ingest requires a private random credential and explicit source')

    @classmethod
    def from_environment(cls):
        enabled = os.getenv('BLISTER_VISION_INGEST_ENABLED', 'false')
        if enabled not in ('true', 'false'):
            raise ValueError('Invalid Vision ingest enabled setting')
        if enabled == 'true':
            if WEB_ORIGIN != 'http://127.0.0.1:8000' or os.getenv('WEB_CONCURRENCY', '1') != '1':
                raise ValueError('Vision V0 ingest requires local mode and one ASGI worker')
        return cls(enabled == 'true', os.getenv('BLISTER_VISION_INGEST_TOKEN', ''),
                   os.getenv('BLISTER_VISION_OBSERVATION_SOURCE'),
                   preview_fps(os.getenv('BLISTER_VISION_PREVIEW_FPS', str(DEFAULT_PREVIEW_FPS))))


class ObservationStore:
    """Owned by one app event loop; no await inside state transitions."""
    def __init__(self, config=None, *, clock=time.monotonic, wall_clock=None):
        self.config = config or VisionIngestConfig()
        self.clock = clock
        self.wall_clock = wall_clock or (lambda: datetime.now(timezone.utc))
        self.epoch = str(uuid4())
        self.revision = 0
        self.latest = None
        self.received = None
        self.initial_age = 0.0
        self.next_request = float('-inf')
        self.retired = set()
        self.stale_after = 5.0
        self.listeners = set()
        self.preview = None
        self.preview_viewers = {}
        self.ingest_busy = False
        self.preview_sends = 0

    def reserve_request(self):
        now = self.clock()
        if now < self.next_request:
            raise HTTPException(429, 'Vision update rate exceeded', headers={'Retry-After': '1'})
        # 20% bounded arrival jitter headroom; producer/browser still capped at configured FPS.
        self.next_request = now + 0.8/self.config.preview_fps

    def accept(self, observation):
        now = self.wall_clock()
        age = (now - observation.observed_at).total_seconds()
        if observation.source != self.config.source or observation.server_received_at is not None:
            raise HTTPException(422, 'Invalid observation source or receive timestamp')
        if not 0 <= age <= self.stale_after:
            raise HTTPException(422, 'Observation is old or future-dated')
        previous = self.latest
        session = observation.producer_session_id
        if previous is not None:
            if session in self.retired or observation.observed_at <= previous.observed_at:
                raise HTTPException(409, 'Duplicate or out-of-order observation')
            if session == previous.producer_session_id:
                if observation.sequence <= previous.sequence:
                    raise HTTPException(409, 'Duplicate or out-of-order sequence')
                if observation.frame_id is not None and observation.frame_id == previous.frame_id:
                    raise HTTPException(409, 'Repeated frame identity')
            else:
                if len(self.retired) >= 32:
                    raise HTTPException(503, 'Producer restart capacity reached; restart backend')
                self.retired.add(previous.producer_session_id)
        self.preview = None  # A metadata-only/error update invalidates the previous image.
        self.latest = observation.model_copy(deep=True, update={'server_received_at': now})
        self.received, self.initial_age = self.clock(), age
        self.revision += 1
        for listener in tuple(self.listeners):
            listener()

    def envelope(self):
        age = None if self.latest is None else self.initial_age + max(0, self.clock()-self.received)
        return {'type': 'vision_observation_v0', 'backend_epoch': self.epoch, 'revision': self.revision,
                'as_of': self.wall_clock().isoformat(),
                'status': 'NO_DATA' if age is None else 'STALE' if age > self.stale_after else 'FRESH',
                'age_seconds': age, 'stale_after_seconds': self.stale_after,
                'observation': self.latest.model_dump(mode='json') if self.latest else None}


def store_for(request):
    store = getattr(request.app.state, 'vision_observations', None)
    if store is None:
        raise HTTPException(503, 'Vision observation service unavailable')
    return store


router = APIRouter()


def authorize_ingest(request):
    store = store_for(request)
    config = store.config
    if not config.enabled:
        raise HTTPException(503, 'Vision ingest disabled')
    auth = request.headers.get('authorization', '')
    if not auth.isascii() or not secrets.compare_digest(auth, 'Bearer ' + config.token):
        raise HTTPException(401, 'Vision service credential required')
    # Service authentication is independent of browser cookie/CSRF authentication.
    # Local-only V0 also refuses browser/proxy requests; this is defense in depth.
    if (request.client is None or request.client.host not in ('127.0.0.1', '::1')
            or any(h in request.headers for h in ('origin', 'cookie', 'forwarded', 'x-forwarded-for', 'cf-connecting-ip'))):
        raise HTTPException(403, 'Direct local service requests only')
    return store


@router.post('/internal/vision/observations', status_code=202)
async def ingest_observation(request: Request):
    store = authorize_ingest(request)
    if request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
        raise HTTPException(415, 'JSON required')
    store.reserve_request()
    body = bytearray()
    try:
        async with asyncio.timeout(2.0):
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_PAYLOAD_BYTES:
                    raise HTTPException(413, 'Observation too large')
                body.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, 'Observation body timeout') from None
    try:
        observation = VisionObservationV0.model_validate_json(bytes(body))
    except (ValidationError, ValueError):
        raise HTTPException(422, 'Invalid Vision observation') from None
    store.accept(observation)
    return {'status': 'ACCEPTED', 'revision': store.revision}


@router.get('/vision/observation', dependencies=[Depends(require_user)])
async def latest_observation(request: Request):
    return store_for(request).envelope()
