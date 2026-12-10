// Local authenticated latest-JPEG preview. No service credential or camera control in browser.
let previewActive=false, previewBusy=false, previewGeneration=0, previewController=null;
let previewURL=null, previewFrame=null, previewAt=0, previewNext=0;
let previewTimer=null, previewInterval=200, previewFailures=0;
let previewStats=null, previewState='NO_DATA';
let previewLastSuccess=null, previewBackoffAt=null, previewBackoffUntil=0;
function previewBackoffElapsed() {
    return previewBackoffAt===null ? 0 : Math.max(0,Math.min(performance.now(),previewBackoffUntil)-previewBackoffAt);
}
function finishPreviewBackoff() {
    if(previewStats) previewStats.backoff_ms+=previewBackoffElapsed();
    previewBackoffAt=null;previewBackoffUntil=0;
}
function resetCameraPreviewDiagnostics(carryInFlight=true) {
    const carried=carryInFlight && previewBusy ? 1 : 0;
    // Keep the object identity: a pending GET/decode must update the new measurement window.
    previewStats=Object.assign(previewStats || {},{since:performance.now(),requests:carried,carried_requests:carried,
        failures:0,rate_limited:0,last_429_reason:null,rate_limit:0,viewer_limit:0,busy:0,unknown_429:0,
        backoff_ms:0,display_commits:0,duplicates:0,get_samples:0,get_ms_total:0,decode_ms_total:0,
        accepted_age_ms_total:0,frame_age_ms_total:0,frame_age_ms_max:0});
    if(previewBackoffAt!==null) previewBackoffAt=performance.now();
}
function cameraPreviewDiagnostics() {
    const s=previewStats;
    if(!s) return null;
    const seconds=Math.max(0,(performance.now()-s.since)/1000), n=s.display_commits;
    return {...s,seconds,display_commits_fps:seconds ? n/seconds : null,
        get_ms_mean:s.get_samples ? s.get_ms_total/s.get_samples : null,
        decode_ms_mean:n ? s.decode_ms_total/n : null,
        accepted_age_ms_mean:n ? s.accepted_age_ms_total/n : null,
        frame_age_ms_mean:n ? s.frame_age_ms_total/n : null,
        poll_interval_ms:previewInterval,backoff_ms:s.backoff_ms+previewBackoffElapsed(),
        backoff_remaining_ms:Math.max(0,previewBackoffUntil-performance.now()),
        last_success_age_ms:previewLastSuccess===null ? null : Math.max(0,performance.now()-previewLastSuccess),
        displayed_frame_age_ms:previewFrame ? 1000*previewFrame.envelope.age_seconds+Math.max(0,performance.now()-previewAt) : null};
}
function scheduleCameraPreview() {
    clearTimeout(previewTimer);previewTimer=null;
    if(!authUser || !previewActive || previewBusy || document.hidden) return;
    // Browser timers use integer milliseconds; never truncate a fractional deadline.
    previewTimer=setTimeout(()=>{previewTimer=null;refreshCameraPreview();},Math.max(1,Math.ceil(previewNext-performance.now())));
}
function decodeCameraImage(image,signal) {
    return new Promise((resolve,reject)=>{
        const aborted=()=>reject(new Error('Preview aborted'));
        if(signal.aborted) { aborted();return; }
        signal.addEventListener('abort',aborted,{once:true});
        image.decode().then(resolve,reject).finally(()=>signal.removeEventListener('abort',aborted));
    });
}
const PREVIEW_TYPE='application/vnd.blister.preview';
function clearCameraPreview(state='NO_DATA') {
    const image=byId('camera-preview-image'); image.hidden=true; image.removeAttribute('src');
    if(previewURL) URL.revokeObjectURL(previewURL);
    previewURL=null; previewFrame=null; previewState=state;
    badge('camera-preview-state',state,state==='ERROR' ? 'critical' : 'unknown');
    text('camera-preview-placeholder',state==='NO_DATA' ? 'Chưa có frame camera được xác nhận.' : 'Không có ảnh live • '+state);
    byId('camera-preview-placeholder').hidden=false;
    text('camera-preview-count',null); text('camera-preview-fps',null);
    text('camera-preview-source','UNKNOWN'); text('camera-preview-detection','UNKNOWN');
}
function previewTransportFailure(state) {
    if(previewFrame && previewFresh(previewFrame,previewAt)) {
        previewState=state;
        badge('camera-preview-state',state,'warning');
    } else clearCameraPreview(previewFrame || previewState==='STALE' ? 'STALE' : state);
}
function previewNavigate(page) {
    finishPreviewBackoff();
    previewGeneration++; previewActive=page==='vision' || page==='overview';
    clearTimeout(previewTimer);previewTimer=null;previewNext=0;previewFailures=0;
    if(previewActive) resetCameraPreviewDiagnostics(false);
    if(previewController) previewController.abort();
    clearCameraPreview();
    if(previewActive && authUser) loadCameraPreview();
}
function previewFresh(data, at) {
    return data?.status==='LIVE' && data.envelope.status==='FRESH' &&
        data.envelope.age_seconds+Math.max(0,performance.now()-at)/1000<=data.envelope.stale_after_seconds;
}
function checkCameraPreview() {
    if(previewFrame && !previewFresh(previewFrame,previewAt)) clearCameraPreview('STALE');
    if(document.hidden) {
        finishPreviewBackoff();
        clearTimeout(previewTimer);previewTimer=null;
        if(previewController) previewController.abort();
        clearCameraPreview('PAUSED'); return;
    }
}
function refreshCameraPreview() {
    checkCameraPreview();
    loadCameraPreview();
}
function previewVisibilityChanged() {
    if(document.hidden) { previewGeneration++;checkCameraPreview(); }
    else if(previewActive) { resetCameraPreviewDiagnostics(false);previewNext=0;scheduleCameraPreview(); }
}
document.addEventListener('visibilitychange',previewVisibilityChanged);
async function loadCameraPreview() {
    if(!authUser || !previewActive || previewBusy || document.hidden) return;
    // An early timer must rearm, otherwise no request/finally remains to continue polling.
    if(performance.now()<previewNext) { scheduleCameraPreview();return; }
    finishPreviewBackoff();
    clearTimeout(previewTimer);previewTimer=null;
    previewBusy=true;
    if(!previewStats) resetCameraPreviewDiagnostics(false);
    const stats=previewStats;stats.requests++;
    const generation=previewGeneration, auth=authGeneration, started=performance.now();
    const controller=new AbortController(); previewController=controller;
    const timeout=setTimeout(()=>controller.abort(),1500);
    let candidate=null, retryDelay=0, failureState='TRANSPORT_ERROR';
    try {
        const response=await fetch('/vision/preview',{credentials:'same-origin',cache:'no-store',
            headers:{'X-SCADA-Preview':'1'},signal:controller.signal});
        if(generation!==previewGeneration || auth!==authGeneration) return;
        if(response.status===401) { showLogin('Phiên đăng nhập đã hết hạn.'); return; }
        if(response.status===403) { failureState='ACCESS_DENIED';clearCameraPreview(failureState);throw new Error('Preview access denied'); }
        const interval=Number(response.headers?.get('x-preview-interval-ms'));
        if(Number.isFinite(interval) && interval>=100 && interval<=1000) previewInterval=Math.max(200,interval);
        if(response.status===429) {
            failureState='RATE_LIMITED';
            stats.rate_limited++;
            const reason=response.headers?.get('x-preview-reason');
            stats.last_429_reason=['RATE_LIMIT','VIEWER_LIMIT','BUSY'].includes(reason) ? reason : 'UNKNOWN';
            stats[{RATE_LIMIT:'rate_limit',VIEWER_LIMIT:'viewer_limit',BUSY:'busy',UNKNOWN:'unknown_429'}[stats.last_429_reason]]++;
            const rawRetry=response.headers?.get('retry-after'), seconds=Number(rawRetry);
            const retryMs=Number.isFinite(seconds) && seconds>0 ? seconds*1000 : Date.parse(rawRetry)-Date.now();
            retryDelay=Number.isFinite(retryMs) && retryMs>0 ? Math.min(30000,Math.max(1000,retryMs)) : 1000;
            throw new Error('Preview rate limited');
        }
        if(!response.ok) throw new Error('Preview unavailable');
        let data, jpeg=null;
        const type=response.headers.get('content-type')?.split(';')[0];
        if(type===PREVIEW_TYPE) {
            const bytes=await response.arrayBuffer();
            if(bytes.byteLength<8 || bytes.byteLength>589828) throw new Error('Invalid preview size');
            const size=new DataView(bytes).getUint32(0);
            if(size<1 || size>65536 || size+4>=bytes.byteLength) throw new Error('Invalid preview metadata');
            data=JSON.parse(new TextDecoder('utf-8',{fatal:true}).decode(new Uint8Array(bytes,4,size)));
            jpeg=new Blob([bytes.slice(size+4)],{type:'image/jpeg'});
        } else if(type==='application/json') data=await response.json();
        else throw new Error('Invalid preview type');
        if(generation!==previewGeneration || auth!==authGeneration || !previewActive || document.hidden || controller.signal.aborted) return;
        if(!data || !['LIVE','NO_DATA','STALE','OFFLINE','ERROR'].includes(data.status) || !validVisionEnvelope(data.envelope)) throw new Error('Invalid preview state');
        stats.get_ms_total+=performance.now()-started;stats.get_samples++;
        const envelope=data.envelope, o=envelope.observation;
        if(data.status!=='LIVE') { previewFailures=0;clearCameraPreview(data.status); return; }
        if(!jpeg || !o || o.camera_status!=='STREAMING' || !['DETECTED','NOT_DETECTED'].includes(o.detection_status)) throw new Error('Invalid live frame');
        // Conservatively account for transfer time and old server timestamps; arrival cannot renew a frame.
        envelope.age_seconds=Math.max(envelope.age_seconds,Math.max(0,Date.now()-Date.parse(envelope.as_of))/1000);
        if(!previewFresh(data,started)) { clearCameraPreview('STALE'); return; }
        // A repeated revision is not another displayed frame and never renews age.
        if(previewFrame && previewFrame.envelope.backend_epoch===envelope.backend_epoch &&
                previewFrame.envelope.revision===envelope.revision) {
            stats.duplicates++;
            if(previewFresh(previewFrame,previewAt)) {
                previewFailures=0;previewLastSuccess=performance.now();
                previewState='LIVE';badge('camera-preview-state','LIVE','normal');
            } else clearCameraPreview('STALE');
            return;
        }
        candidate=URL.createObjectURL(jpeg);
        const decodeStarted=performance.now();
        const decoded=new Image(); decoded.src=candidate; await decodeCameraImage(decoded,controller.signal);
        if(decoded.naturalWidth>960 || decoded.naturalHeight>720 || !decoded.naturalWidth || !decoded.naturalHeight) throw new Error('Invalid image dimensions');
        if(generation!==previewGeneration || auth!==authGeneration || !previewActive || document.hidden || controller.signal.aborted) return;
        if(!previewFresh(data,started)) { clearCameraPreview('STALE'); return; }
        if(previewURL) URL.revokeObjectURL(previewURL);
        const displayedAt=performance.now(), decodeMs=displayedAt-decodeStarted;
        // Callback-to-DOM age, not exposure-to-photon latency; requires synchronized clocks.
        const ageMs=Math.max(0,Date.now()-Date.parse(o.observed_at));
        stats.display_commits++;stats.decode_ms_total+=decodeMs;stats.frame_age_ms_total+=ageMs;
        stats.accepted_age_ms_total+=Math.max(0,Date.parse(o.server_received_at)-Date.parse(o.observed_at));
        stats.frame_age_ms_max=Math.max(stats.frame_age_ms_max,ageMs);
        previewURL=candidate; candidate=null; previewFrame=data; previewAt=started;
        previewFailures=0;previewLastSuccess=performance.now();
        const image=byId('camera-preview-image');image.src=previewURL;image.hidden=false;
        image.onerror=()=>clearCameraPreview('TRANSPORT_ERROR');
        byId('camera-preview-placeholder').hidden=true;
        previewState='LIVE';badge('camera-preview-state','LIVE','normal');
        text('camera-preview-source',sourceLabel(o.source));
        text('camera-preview-detection',o.detection_status);
        text('camera-preview-count',o.detection_count);
        text('camera-preview-fps',o.fps==null ? null : o.fps.toFixed(1)+' fps (worker loop)');
    } catch (_) {
        if(generation===previewGeneration && auth===authGeneration) {
            stats.failures++;previewFailures++;
            retryDelay=Math.max(retryDelay,Math.min(5000,250*2**Math.min(previewFailures-1,5)));
            if(failureState!=='ACCESS_DENIED') previewTransportFailure(failureState);
        }
    } finally {
        if(candidate) URL.revokeObjectURL(candidate);
        clearTimeout(timeout);previewBusy=false;
        if(previewController===controller) previewController=null;
        if(generation===previewGeneration && auth===authGeneration) {
            previewNext=retryDelay ? performance.now()+retryDelay : Math.max(started+previewInterval,performance.now());
            if(retryDelay) { previewBackoffAt=performance.now();previewBackoffUntil=previewNext; }
        }
        scheduleCameraPreview(); // Start-to-start; never enqueue missed ticks.
    }
}
setInterval(checkCameraPreview,250); // Freshness watchdog only; it never starts a GET.
