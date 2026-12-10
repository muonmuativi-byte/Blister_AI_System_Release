"""Latest annotated JPEG polling, four authenticated session viewers, no persistent media."""
import asyncio
import math
import re
import time
from dataclasses import dataclass
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, JSONResponse
from backend.auth import require_user
from backend.vision_observations import authorize_ingest, store_for
from backend.integration_status import load_integration_status, STATUS_PATH
from core.atomic_status import read_bytes_bounded
from core.settings import WEB_ORIGIN
from core.vision_observation import VisionObservationV0
from vision.preview_protocol import MEDIA_TYPE, MAX_PACKET, unpack_preview, pack_preview, jpeg_dimensions

router = APIRouter()
NO_CACHE = {'Cache-Control': 'no-store', 'Cross-Origin-Resource-Policy': 'same-origin'}


@router.post('/internal/vision/preview', status_code=202)
async def ingest_preview(request: Request):
    started = time.perf_counter()
    store = authorize_ingest(request)
    if request.headers.get('content-type') != MEDIA_TYPE:
        raise HTTPException(415, 'Preview packet required')
    if store.ingest_busy:
        raise HTTPException(429, 'Preview ingest busy', headers={'Retry-After':'1'})
    store.reserve_request()
    store.ingest_busy = True
    try:
        body = bytearray()
        async with asyncio.timeout(2):
            async for chunk in request.stream():
                if len(body)+len(chunk) > MAX_PACKET:
                    raise HTTPException(413, 'Preview too large')
                body.extend(chunk)
        try:
            metadata, jpeg = unpack_preview(bytes(body))
            observation = VisionObservationV0.model_validate(metadata)
            width, height = jpeg_dimensions(jpeg)
            if observation.frame_width_px is None or observation.frame_height_px is None:
                raise ValueError('Original frame dimensions missing')
            scale = min(1, 960/observation.frame_width_px, 720/observation.frame_height_px)
            expected = (max(1, int(observation.frame_width_px*scale)), max(1, int(observation.frame_height_px*scale)))
            if (width, height) != expected:
                raise ValueError('Preview dimensions do not match original frame')
            if observation.camera_status != 'STREAMING' or observation.detection_status not in ('DETECTED', 'NOT_DETECTED'):
                raise ValueError('No valid completed inference')
        except (ValueError, TypeError):
            raise HTTPException(422, 'Invalid preview packet') from None
        # Atomic on the app event loop: validate everything before modifying either topic.
        store.accept(observation)
        store.preview = (store.revision, jpeg)
        return JSONResponse({'status': 'ACCEPTED', 'revision': store.revision}, status_code=202,
                            headers={'Server-Timing': f'preview_ingest;dur={(time.perf_counter()-started)*1000:.3f}'})
    except TimeoutError:
        raise HTTPException(408, 'Preview body timeout') from None
    finally:
        store.ingest_busy = False


def preview_state(store):
    envelope = store.envelope()
    observation = envelope['observation']
    status = envelope['status']
    if status == 'FRESH':
        if observation['camera_status'] != 'STREAMING':
            status = 'OFFLINE'
        elif observation['detection_status'] == 'ERROR':
            status = 'ERROR'
        elif store.preview is None or store.preview[0] != store.revision:
            status = 'NO_DATA'
        else:
            status = 'LIVE'
    return {'status': status, 'envelope': envelope}


def preview_headers(store):
    return {**NO_CACHE, 'X-Preview-Interval-Ms': str(math.ceil(1000/store.config.preview_fps))}


def canonical_preview_state():
    """Compatibility preview sourced from the one canonical camera owner."""
    status = load_integration_status()
    value = status.get('integration')
    if status.get('status') != 'FRESH' or not value or value.get('source') not in ('REAL_LIVE', 'REAL_REPLAY'):
        return None
    camera = value.get('camera', {})
    preview = camera.get('preview') or {}
    name = preview.get('file_name')
    if (camera.get('status') not in ('STREAMING', 'REPLAY') or preview.get('status') != 'LIVE'
            or not isinstance(name, str)
            or not re.fullmatch(r'[0-9a-f-]{36}-[1-9][0-9]*\.jpg', name)):
        return None
    try:
        jpeg = read_bytes_bounded(STATUS_PATH.parent/'previews'/name)
        width, height = jpeg_dimensions(jpeg)
        if (width, height) != (960, 720):
            return None
        observed = preview['observed_at_utc']
        detections = preview.get('detections') or []
        observation = VisionObservationV0.model_validate(dict(source='REAL',
            producer_session_id=value['runtime_session_id'], sequence=preview['revision'],
            camera_id=camera.get('provenance', {}).get('camera_clock_id'),
            camera_status='STREAMING',
            detection_status='DETECTED' if detections else 'NOT_DETECTED',
            quality_status='NOT_EVALUATED', model_stage='DETECTION_ONLY',
            model_version=camera.get('model', {}).get('profile'),
            model_checksum=camera.get('model', {}).get('sha256'),
            frame_width_px=preview['width_px'], frame_height_px=preview['height_px'],
            detection_count=len(detections), detections=detections,
            frame_id=str(camera.get('frame_id')), captured_at=None,
            observed_at=observed, server_received_at=observed,
            fps=camera.get('fps'), inference_ms=camera.get('inference_ms'),
            error=None, product_id=None))
    except (OSError, KeyError, TypeError, ValueError):
        return None
    envelope = dict(type='vision_observation_v0', backend_epoch=value['runtime_session_id'],
        revision=preview['revision'], as_of=status['as_of'], status='FRESH',
        age_seconds=status['age_seconds'], stale_after_seconds=status['stale_after_seconds'],
        observation=observation.model_dump(mode='json'))
    return {'status': 'LIVE', 'envelope': envelope}, jpeg


def preview_limit_headers(store, reason, retry):
    return {**preview_headers(store), 'X-Preview-Reason': reason, 'Retry-After': str(retry)}


@dataclass
class PreviewViewer:
    last_seen: float
    updated: float
    tokens: float = 2.0


def reserve_viewer(store, key):
    # Per authenticated session: refill at configured FPS, capacity two for arrival jitter.
    # Every interval of duration t admits at most 2 + FPS*t requests. Tabs share the budget.
    now = store.clock()
    viewers = store.preview_viewers
    for expired in list(viewers):
        if now-viewers[expired].last_seen >= 5:
            del viewers[expired]
    if key not in viewers:
        if len(viewers) >= 4:
            raise HTTPException(429, 'Preview viewer limit reached',
                                headers=preview_limit_headers(store, 'VIEWER_LIMIT', 5))
        viewers[key] = PreviewViewer(now, now)
    viewer = viewers[key]
    viewer.tokens = min(2.0, viewer.tokens+max(0, now-viewer.updated)*store.config.preview_fps)
    viewer.updated = now
    # Absorb only floating-point rounding at the refill boundary, not another request.
    if viewer.tokens+1e-9 < 1.0:
        raise HTTPException(429, 'Preview rate exceeded',
                            headers=preview_limit_headers(store, 'RATE_LIMIT', 1))
    viewer.tokens = max(0.0, viewer.tokens-1.0)
    viewer.last_seen = now


class BoundedPreviewResponse(Response):
    def __init__(self, store, body):
        super().__init__(body, media_type=MEDIA_TYPE, headers=preview_headers(store))
        self.store = store

    async def __call__(self, scope, receive, send):
        if self.store.preview_sends >= 4:
            await JSONResponse({'detail':'Preview busy'}, status_code=429, headers=preview_limit_headers(self.store, 'BUSY', 1))(scope, receive, send)
            return
        self.store.preview_sends += 1
        try:
            async with asyncio.timeout(2):
                await super().__call__(scope, receive, send)
        except TimeoutError:
            return  # Client receives an incomplete response, never an old frame marked live.
        finally:
            self.store.preview_sends -= 1


@router.get('/vision/preview')
async def latest_preview(request: Request, session=Depends(require_user)):
    # Local loopback or authenticated Cloudflare Quick Tunnel origin.
    is_tunnel = WEB_ORIGIN.startswith('https://') and WEB_ORIGIN.endswith('.trycloudflare.com')
    if not is_tunnel and WEB_ORIGIN != 'http://127.0.0.1:8000':
        raise HTTPException(403, 'Local same-origin preview required')
    if request.headers.get('x-scada-preview') != '1':
        raise HTTPException(403, 'Preview header required')
    if request.headers.get('sec-fetch-site', 'same-origin') != 'same-origin':
        raise HTTPException(403, 'Same-origin preview required')
    origin = request.headers.get('origin')
    if origin and origin != WEB_ORIGIN:
        raise HTTPException(403, 'Origin mismatch')
    if not is_tunnel:
        if (request.client is None or request.client.host not in ('127.0.0.1', '::1')
                or any(h in request.headers for h in ('forwarded', 'x-forwarded-for', 'cf-connecting-ip'))):
            raise HTTPException(403, 'Local same-origin preview required')
    store = store_for(request)
    reserve_viewer(store, str(session.id))
    state = preview_state(store)
    if state['status'] != 'LIVE':
        canonical = canonical_preview_state()
        if canonical is not None:
            state, jpeg = canonical
            return BoundedPreviewResponse(store, pack_preview(state, jpeg))
        return JSONResponse(state, headers=preview_headers(store))
    return BoundedPreviewResponse(store, pack_preview(state, store.preview[1]))
