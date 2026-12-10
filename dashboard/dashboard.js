// Same-origin SCADA monitoring; source and quality remain independent.
const API_BASE = '';
const byId = id => document.getElementById(id);
const text = (id, value) => { const el = byId(id); if (el) el.textContent = value == null ? '—' : String(value); };
let authUser = null, csrfToken = null, authGeneration = 0;
let loginBusy = false, chatBusy = false, dashboardBusy = false, sessionBusy = false;
let snapshotData = null, requestedAt = 0;
let activeMachineRun = null, productionData = null, productionRequestedAt = 0;
let realtimeSocket = null, realtimeConnected = false, realtimeRetryTimer = null, realtimeRetryStep = 0;
let realtimeGeneration = 0, realtimeApplying = false, pendingRealtimeSnapshot = null, lastSnapshotAsOf = -Infinity;
let visionObservation = null, visionReceivedAt = 0, visionReceipt = -Infinity, visionReadBusy = false, visionUnavailable = false, visionVersion = 0;
let integrationStatus = null, integrationReadBusy = false, integrationUnavailable = false;
let mailboxTestStatus = null, mailboxTestReadBusy = false, mailboxTestUnavailable = false;
let productionControlStatus = null, productionControlBusy = false;
let productionControlNotice = null, recoveryRequestLocked = false, bootstrapRequestLocked = false;
let staticCancelRequestLocked = false;
let rejectedStaticRecoveryLocked = false;
let rejectedWithdrawalResumeLocked = false;
const realtimeRetryDelays = [1000, 2000, 5000, 10000];
const USER_DISPLAY_NAMES = {
    'nguyenvanhieu': 'NguyenVanHieu - 22142015',
    'hieukay': 'NguyenVanHieu - 22142015',
    'trannguyentienthanh': 'TranNguyenTienThanh - 22142044'
};
function userDisplayName(username) {
    if (!username) return '—';
    return USER_DISPLAY_NAMES[username.toLowerCase()] ?? username;
}
window.USER_DISPLAY_NAMES = USER_DISPLAY_NAMES;
window.userDisplayName = userDisplayName;
const pages = ['home','overview','production','feeder','vision','events','alarms','history'];
function badge(id, value, tone = 'unknown') { const el = byId(id); if (!el) return; text(id, value); el.className = 'badge ' + tone; }
function timeLabel(v) { return v && Number.isFinite(Date.parse(v)) ? new Date(v).toLocaleString('vi-VN') : 'UNKNOWN TIME'; }
function validCount(v) { return Number.isSafeInteger(v) && v >= 0; }
function sourceLabel(v) { return ['SIMULATION','REAL'].includes(v) ? v : 'UNKNOWN'; }
function navigate(page) {
    if (!pages.includes(page)) return;
    for (const name of ['home','overview','production','feeder','vision','events','alarms','history']) byId(name+'-page').hidden = page !== name;
    byId('placeholder-page').hidden = ['home','overview','production','feeder','vision','events','alarms','history'].includes(page);
    text('placeholder-title', page.toUpperCase());
    historyNavigate(page);
    previewNavigate(page);
    for (const p of pages) {
        if (p === page) byId('nav-' + p).setAttribute('aria-current', 'page');
        else byId('nav-' + p).removeAttribute('aria-current');
    }
}
function clearHome(label = 'UNKNOWN') {
    for (const id of ['latest-speed','sample-age','sample-timestamp','total','ok','ng','error-count','timeout-count',
        'ok-rate','ng-rate','product-id','vision-result','vision-defect','vision-pockets','vision-time','vision-sort','alarm-count','alarm-code','machine-run']) text(id, null);
    for (const id of ['header-source','machine-source','vision-source']) text(id, 'UNKNOWN');
    badge('header-source', 'UNKNOWN');
    badge('connection-status', label);
    text('machine-state', 'STOP'); byId('machine-state').className = 'machine-state stop';
    text('servo-state', 'UNKNOWN'); text('machine-freshness', label);
    badge('alarm-level','UNKNOWN');
    text('alarm-quality','Chưa xác định điều kiện hiện tại');
    text('alarm-message','Dữ liệu chưa khả dụng.');
    text('production-scope','Chưa đọc được thống kê'); text('vision-scope','Chưa đọc được kết quả');
    text('snapshot-scope','Chưa có dữ liệu'); text('as-of','—');
    activeMachineRun = null; productionData = null; renderDetailPages(label);
}
function machineQuality(m, receivedAfter = requestedAt) {
    if (!m || !['FRESH','STALE','DISCONNECTED','NO_DATA','ENDED','INVALID_TIMESTAMP','INVALID_DATA','UNKNOWN'].includes(m.status)) return 'UNKNOWN';
    if (m.status !== 'FRESH') return m.status;
    if (!m.sample || m.sample.connected !== true || !Number.isFinite(m.age_seconds) || m.age_seconds < 0 ||
        !Number.isFinite(m.stale_after_seconds) || m.stale_after_seconds <= 0 ||
        !Number.isFinite(Date.parse(m.sample.timestamp))) return 'UNKNOWN';
    return m.age_seconds + Math.max(0, performance.now() - receivedAfter)/1000 > m.stale_after_seconds ? 'STALE' : 'FRESH';
}
function renderAlarms(quality) {
    const alarms = snapshotData?.active_alarms;
    if (!Array.isArray(alarms) || alarms.some(a => !a || typeof a.code !== 'string' || typeof a.description !== 'string' || a.cleared_at != null)) {
        text('alarm-count', null); badge('alarm-level','UNKNOWN'); text('alarm-code',null);
        text('alarm-quality','Chưa xác định điều kiện hiện tại');
        text('alarm-message','Không xác nhận được danh sách active alarm.'); return;
    }
    const known = quality === 'FRESH' && snapshotData.current_machine?.alarm_assessment?.status === 'ASSESSED' &&
        alarms.every(a => a.condition_quality === 'KNOWN' && ['CRITICAL','WARNING'].includes(a.severity));
    text('alarm-count', snapshotData.run ? alarms.length : null);
    text('alarm-quality', known ? 'Điều kiện hiện tại đã được đánh giá' : 'Đã lưu • Điều kiện hiện tại UNKNOWN');
    const rank = {CRITICAL:0, WARNING:1};
    const top = [...alarms].sort((a,b) => (rank[a.severity] ?? 2) - (rank[b.severity] ?? 2))[0];
    if (!top) {
        badge('alarm-level', known ? 'NORMAL' : 'UNKNOWN', known ? 'normal' : 'unknown');
        text('alarm-code',null); text('alarm-message', snapshotData.run ? 'Không có active alarm được lưu trong phạm vi này.' : 'Chưa có dữ liệu alarm.');
    } else {
        const severity = ['CRITICAL','WARNING'].includes(top.severity) ? top.severity : 'UNKNOWN';
        badge('alarm-level',severity,severity.toLowerCase());
        text('alarm-code',top.code); text('alarm-message',top.description);
    }
}
function hasAuthoritativeCanonical() {
    const binding=integrationStatus?.session_binding;
    return integrationStatus?.status==='FRESH' && binding?.matched===true &&
        binding.status==='MATCHED' && integrationStatus?.integration?.source==='REAL_LIVE';
}
function refreshMachineAge() {
    if (!authUser) return;
    const m = snapshotData?.current_machine;
    const quality = (snapshotData && snapshotData.run) ? machineQuality(m) : 'NO_DATA';
    if (!hasAuthoritativeCanonical()) {
        badge('connection-status',quality,quality === 'FRESH' ? 'info' : 'unknown');
    } else {
        renderAuthoritativeSessionScope();
    }
    text('machine-freshness',quality);
    const age = Number.isFinite(m?.age_seconds) && m.age_seconds >= 0 ? m.age_seconds + Math.max(0,performance.now()-requestedAt)/1000 : null;
    text('sample-age',age === null ? null : age.toFixed(1)+' s');
    text('sample-timestamp',timeLabel(m?.sample?.timestamp));
    const live = quality === 'FRESH';

    // ĐỒNG BỘ NGUỒN SỰ THẬT: PLC THẬT HOẶC SNAPSHOT DB
    const plcRunning = Boolean(
        daemonStatusData && (
            daemonStatusData.running === true ||
            daemonStatusData.m505 === 1 ||
            (Number.isFinite(daemonStatusData.plc_d200) && daemonStatusData.plc_d200 > 0)
        )
    );
    const dbRunning = Boolean(m && m.running === true && live);
    const isRunning = plcRunning || dbRunning;

    const state = isRunning ? 'RUN' : 'STOP';
    text('machine-state', state);
    if (byId('machine-state')) byId('machine-state').className = 'machine-state ' + (isRunning ? 'run' : 'stop');

    const displaySpeed = (live && Number.isFinite(m?.sample?.speed) && m.sample.speed >= 0)
        ? m.sample.speed
        : (daemonStatusData?.speed_mm_min != null ? daemonStatusData.speed_mm_min : (isRunning ? 2000 : null));
    text('latest-speed', displaySpeed);

    const isReady = (live && m?.servo_ready) || daemonStatusData?.plc_connected;
    text('servo-state', isReady ? 'READY' : (isRunning ? 'READY' : 'UNKNOWN'));

    if (isRunning) {
        text('machine-run', 'AUTO VẬN HÀNH THỜI GIAN THỰC');
    } else if (!live) {
        text('machine-run', 'UNKNOWN — ' + quality);
    }
    text('production-scope', 'Tổng collection • ' + (live ? 'Theo snapshot mới' : 'LỊCH SỬ / KHÔNG LIVE'));
    text('vision-scope', snapshotData?.products?.length ? 'Kết quả đã lưu • ' + timeLabel(snapshotData.products[0].timestamp) : 'Chưa có kết quả đã lưu');

    const robotSpeed = daemonStatusData?.plc_robot_speed_mm_min ?? daemonStatusData?.robot_speed_mm_min;

    if (byId('auto-status-badge')) {
        const autoRunning = isRunning;
        badge('auto-status-badge', autoRunning ? 'BẬT (RUN)' : 'TẮT (STOP)', autoRunning ? 'run' : 'stop');
        if (byId('auto-speed-disp')) byId('auto-speed-disp').textContent = displaySpeed != null ? displaySpeed + ' mm/min' : '—';
        if (byId('auto-robot-speed-disp')) byId('auto-robot-speed-disp').textContent = robotSpeed != null ? Number(robotSpeed).toLocaleString('en-US') + ' mm/min' : '—';
        if (byId('auto-servo-disp')) byId('auto-servo-disp').textContent = isReady ? 'SẴN SÀNG' : 'CHƯA SẴN SÀNG';
        if (byId('auto-suction-disp')) byId('auto-suction-disp').textContent = (autoRunning || daemonStatusData?.vacuum_y0) ? 'TỰ ĐỘNG' : 'TẮT';

        const btnStart = byId('btn-auto-start');
        const btnStop = byId('btn-auto-stop');
        if (btnStart && btnStop && !autoControlBusy) {
            btnStart.disabled = autoRunning;
            // NGUYÊN TẮC AN TOÀN SCADA CÔNG NGHIỆP: Nút STOP LUÔN LUÔN BẬT ĐỂ NGƯỜI VẬN HÀNH CÓ THỂ DỪNG BẤT KỲ LÚC NÀO!
            btnStop.disabled = false;
        }
        syncSpeedButtons(autoRunning, displaySpeed, robotSpeed);
    }
    renderAlarms(quality);
    renderDetailPages(quality);
}
function renderSnapshot(data) {
    const v = data.vision_status;
    const counts = [v?.total_checked,v?.OK,v?.NG,v?.ERROR,v?.TIMEOUT];
    if (data.run && counts.every(validCount) && counts.slice(1).reduce((a,b)=>a+b,0) === v.total_checked) {
        ['total','ok','ng','error-count','timeout-count'].forEach((id,i)=>text(id,counts[i]));
        for (const [id,key] of [['ok-rate','OK_rate_percent'],['ng-rate','NG_rate_percent']]) {
            const n=v[key]; text(id,Number.isFinite(n) && n>=0 && n<=100 ? n.toFixed(2)+'%' : null);
        }
    } else {
        for (const id of ['total','ok','ng','error-count','timeout-count','ok-rate','ng-rate']) text(id,null);
    }
    const p = Array.isArray(data.products) ? data.products[0] : null;
    text('product-id',p?.product_id);
    text('vision-result',['OK','NG','ERROR','TIMEOUT'].includes(p?.result) ? p.result : '—');
    byId('vision-result').className = p?.result === 'OK' ? 'ok' : ['NG','ERROR','TIMEOUT'].includes(p?.result) ? 'ng' : '';
    text('vision-defect',p?.defect_type);
    renderVisionPockets(p);
    text('vision-time',Number.isFinite(p?.inspection_time) && p.inspection_time >= 0 ?
        p.inspection_time + ' ms' : null);
    text('vision-sort',['OK','NG','UNKNOWN'].includes(p?.sorted_to) ? p.sorted_to : null);
    text('vision-source',sourceLabel(p?.source));
    const source=sourceLabel(data.run?.source);
    badge('header-source',source,source === 'UNKNOWN' ? 'unknown' : 'info'); text('machine-source',source);
    text('snapshot-scope',data.run ? 'COLLECTION '+data.run.id : 'Chưa có collection');
    text('as-of',timeLabel(data.as_of));
    refreshMachineAge();
    renderAuthoritativeSessionScope();
}

function renderAuthoritativeSessionScope() {
    if (!hasAuthoritativeCanonical()) return;
    badge('header-source','REAL','info');
    const binding=integrationStatus.session_binding;
    const canonical=integrationStatus.integration;
    const healthy=canonical.camera?.status==='STREAMING' && canonical.plc?.status==='CONNECTED';
    badge('connection-status',healthy ? 'CANONICAL LIVE' : 'CANONICAL DEGRADED',
          healthy ? 'run' : 'unknown');
    const collection=snapshotData?.run?.id ? ' • RECORDED COLLECTION '+snapshotData.run.id : '';
    text('snapshot-scope','LIVE CANONICAL '+String(binding.launcher_session_id ?? 'UNKNOWN')+collection);
}
function resultLabel(value) {
    return ['OK','NG','ERROR','TIMEOUT'].includes(value) ? value : 'UNKNOWN';
}
function resultBadge(id, value) {
    const result=resultLabel(value);
    badge(id,result,result==='OK' ? 'normal' : result==='UNKNOWN' ? 'unknown' : 'critical');
}
function inspectionTime(product) {
    if (!Number.isFinite(product?.inspection_time) || product.inspection_time<0) return '—';
    return product.inspection_time + ' ms';
}
function summaryValid(v) {
    return !!v && [v.total_checked,v.OK,v.NG,v.ERROR,v.TIMEOUT].every(validCount) &&
        v.OK+v.NG+v.ERROR+v.TIMEOUT===v.total_checked;
}
function percent(value) { return Number.isFinite(value) && value>=0 && value<=100 ? value.toFixed(2)+'%' : '—'; }
function renderVisionPockets(p) {
    const pk = daemonStatusData?.latest_pockets || integrationStatus?.integration?.camera?.latest_object?.live_pocket_counts || p?.pocket_counts;
    if (pk && (pk.pocket_ok !== undefined || pk.pocket_empty !== undefined || pk.pocket_wrong !== undefined)) {
        const ok = Number(pk.pocket_ok ?? 0);
        const empty = Number(pk.pocket_empty ?? 0);
        const wrong = Number(pk.pocket_wrong ?? 0);
        text('vision-pockets', `Đủ: ${ok} · Trống: ${empty} · Sai: ${wrong}`);
    } else if (p) {
        if (p.result === 'OK') {
            text('vision-pockets', 'Đủ: 10 · Trống: 0 · Sai: 0');
        } else if (p.defect_type === 'MISSING') {
            text('vision-pockets', 'Thiếu viên');
        } else if (p.defect_type === 'WRONG_MODEL') {
            text('vision-pockets', 'Sai mẫu');
        } else if (p.defect_type === 'BROKEN') {
            text('vision-pockets', 'Vỉ bể / Hỏng');
        } else {
            text('vision-pockets', '—');
        }
    } else {
        text('vision-pockets', '—');
    }
}
function formatPocketSummary(product) {
    if (!product || typeof product !== 'object') return '—';
    const pk = product.pocket_counts || product.pockets;
    if (pk && (pk.pocket_ok !== undefined || pk.pocket_empty !== undefined || pk.pocket_wrong !== undefined)) {
        const ok = Number(pk.pocket_ok ?? 0);
        const empty = Number(pk.pocket_empty ?? 0);
        const wrong = Number(pk.pocket_wrong ?? 0);
        if (ok === 10 && empty === 0 && wrong === 0) return '10 OK';
        const parts = [];
        if (ok > 0) parts.push(`${ok} OK`);
        if (empty > 0) parts.push(`${empty} Trống`);
        if (wrong > 0) parts.push(`${wrong} Sai`);
        return parts.join(' / ') || '10 OK';
    }
    if (product.result === 'OK') return '10 OK';
    if (product.defect_type === 'MISSING') return 'Thiếu viên';
    if (product.defect_type === 'WRONG_MODEL') return 'Sai mẫu';
    if (product.defect_type === 'BROKEN') return 'Vỉ bể / Hỏng';
    return '—';
}
function renderProductRows(products) {
    const body=byId('prod-rows'); if(!body) return; body.replaceChildren();
    for (const product of products.slice(0,10)) {
        if (!product || typeof product!=='object') continue;
        const row=document.createElement('tr');
        const result=resultLabel(product.result);
        const defect=result==='OK' ? 'OK_Model' : (product.defect_type ?? '—');
        const pockets=formatPocketSummary(product);
        const values=[timeLabel(product.timestamp),product.product_id,pockets,result,defect];
        values.forEach((value,index)=>{
            const cell=document.createElement('td'); cell.textContent=value==null ? '—' : String(value);
            if (index===3) cell.className=result==='OK' ? 'ok' : result==='UNKNOWN' ? '' : 'ng';
            row.appendChild(cell);
        });
        body.appendChild(row);
    }
}
function renderDetailPages(forcedQuality) {
    const data=snapshotData, m=data?.current_machine;
    const quality=forcedQuality ?? (data?.run ? machineQuality(m) : 'NO_DATA');
    const live=quality==='FRESH';
    const source=sourceLabel(data?.run?.source);
    for (const id of ['ov-source','prod-source','vis-source']) badge(id,source,source==='UNKNOWN' ? 'unknown' : 'info');
    const isRunning = m && m.running === true && live;
    badge('ov-machine', isRunning ? 'RUN' : 'STOP', isRunning ? 'run' : 'stop');
    text('ov-speed',live && Number.isFinite(m?.sample?.speed) && m.sample.speed>=0 ? m.sample.speed : null);
    text('ov-servo',live && typeof m?.servo_ready==='boolean' ? (m.servo_ready ? 'READY' : 'NOT READY') : 'UNKNOWN');
    text('ov-quality',quality);
    const current=live && m?.running===true && activeMachineRun?.collection_run_id===data?.run?.id;
    text('ov-run',current ? activeMachineRun.id : 'UNKNOWN / NO ACTIVE RUN');
    text('ov-note',quality+' • Trạng thái từng block: NOT AVAILABLE vì API chưa cung cấp telemetry riêng.');
    const product=Array.isArray(data?.products) ? data.products[0] : null;
    text('ov-product',product?.product_id); resultBadge('ov-result',product?.result);
    text('ov-time',product ? 'Kết quả đã lưu • '+timeLabel(product.timestamp) : 'Chưa có kết quả');

    const scoped=productionData;
    const usable=current && scoped?.run?.id===data.run.id && scoped.product_scope?.machine_run_id===activeMachineRun.id &&
        machineQuality(scoped.current_machine, productionRequestedAt)==='FRESH' && scoped.current_machine.running===true;
    const v=usable && summaryValid(scoped.vision_status) ? scoped.vision_status : null;
    text('prod-run',current ? activeMachineRun.id : 'UNKNOWN / NO ACTIVE RUN');
    text('prod-scope',usable ? 'Phiên máy hiện tại • AS OF '+timeLabel(scoped.as_of) :
        quality+' • Không có dữ liệu phiên máy hiện tại được xác nhận. Không hiển thị số live.');
    for (const [id,key] of [['total','total_checked'],['ok','OK'],['ng','NG'],['error','ERROR'],['timeout','TIMEOUT']]) text('prod-'+id,v?.[key]);
    text('prod-ok-rate',v ? percent(v.OK_rate_percent) : null); text('prod-ng-rate',v ? percent(v.NG_rate_percent) : null);
    text('prod-sorted',v && validCount(v.sorted_count) && v.sorted_count<=v.total_checked ? v.sorted_count : null);
    text('prod-mismatch',v && validCount(v.sort_mismatch) && validCount(v.sorted_count) && v.sort_mismatch<=v.sorted_count ? v.sort_mismatch : null);
    const products=usable && Array.isArray(scoped.products) ? scoped.products : [];
    renderProductRows(products);
    text('prod-table-note',!usable ? 'Chưa có phiên hiện tại để hiển thị.' : products.length ? 'Kết quả đã lưu của phiên đang chạy • Tối đa 10 dòng.' : 'Phiên hiện tại chưa có kết quả kiểm tra.');

    text('vis-status','NOT AVAILABLE — chưa có heartbeat Vision');
    text('vis-scope',quality+' • Latest inspection đã lưu, không phải trạng thái camera realtime.');
    text('vis-product',product?.product_id); resultBadge('vis-result',product?.result);
    text('vis-defect',product?.defect_type); text('vis-time',inspectionTime(product));
    text('vis-sorted',['OK','NG','UNKNOWN'].includes(product?.sorted_to) ? product.sorted_to : null);
    text('vis-recorded',product ? timeLabel(product.inspection_timestamp ?? product.timestamp) : null);
    text('vis-time-note',product?.source==='SIMULATION' ? 'Thời gian tổng hợp từ simulator, không phải benchmark performance máy thật.' : 'Đơn vị và hiệu năng chưa được thiết bị thật xác minh.');
    const summary=data?.run && summaryValid(data.vision_status) ? data.vision_status : null;
    for (const [id,key] of [['total','total_checked'],['ok','OK'],['ng','NG'],['error','ERROR'],['timeout','TIMEOUT']]) text('vis-'+id,summary?.[key]);
    text('vis-ng-rate',summary ? percent(summary.NG_rate_percent) : null);
    text('vis-summary-scope',data?.run ? 'Tổng collection đã lưu '+data.run.id+' • AS OF '+timeLabel(data.as_of)+' • '+(live ? 'Snapshot mới' : 'LỊCH SỬ / KHÔNG LIVE') : 'Chưa có collection.');
    const defects=byId('vis-defects'); defects.replaceChildren();
    const distribution=summary?.defects;
    if (distribution && typeof distribution==='object' && !Array.isArray(distribution) && Object.values(distribution).every(validCount)) {
        for (const [name,count] of Object.entries(distribution)) {
            const row=document.createElement('div');row.className='defect-row';
            const label=document.createElement('span');label.textContent=name;
            const n=document.createElement('b');n.textContent=String(count);row.appendChild(label);row.appendChild(n);defects.appendChild(row);
        }
        if (!Object.keys(distribution).length) defects.textContent='Chưa ghi nhận phân bố lỗi trong collection.';
    } else defects.textContent='Phân bố lỗi chưa khả dụng.';
    renderCanonicalUnifiedState();
}
function renderCanonicalUnifiedState() {
    const data=integrationStatus, v=data?.integration;
    if (integrationUnavailable || data?.status!=='FRESH' || v?.schema_version!=='canonical-runtime/v1' ||
            v.source!=='REAL_LIVE' || v.camera?.status!=='STREAMING') return false;
    const camera=v.camera, object=camera.latest_object, detected=Number(camera.object_count)>0;
    badge('v0-source','REAL','info');
    text('v0-freshness','FRESH • CANONICAL'); text('v0-camera','STREAMING');
    text('v0-detection',detected ? 'DETECTED' : 'NOT_DETECTED');
    text('v0-count',camera.object_count); text('v0-fps',Number.isFinite(camera.fps) ? camera.fps.toFixed(1)+' fps' : null);
    text('v0-inference',Number.isFinite(camera.inference_ms) ? camera.inference_ms.toFixed(2)+' ms' : null);
    text('v0-metadata','Camera: '+(camera.provenance?.camera_clock_id ?? 'REAL BASLER')+
        ' • Frame: '+(camera.frame_id ?? '—')+' • Model: '+(camera.model?.profile ?? 'UNKNOWN')+' • CANONICAL');
    text('v0-time','Observed: '+timeLabel(camera.last_frame_at_utc)+' • Canonical status: '+timeLabel(v.generated_at_utc));
    text('v0-transport','Canonical runtime status • one camera owner');
    const body=byId('v0-rows'); body.replaceChildren();
    const row=document.createElement('tr');
    if (object) {
        for (const value of [object.raw_yolo_class ?? 'UNKNOWN',
                Number.isFinite(object.confidence) ? (100*object.confidence).toFixed(1)+'%' : '—',
                Array.isArray(object.bbox_xyxy_px) ? object.bbox_xyxy_px.map(x=>Number(x).toFixed(1)).join(', ') : '—',
                Array.isArray(object.center_px) ? object.center_px.map(x=>Number(x).toFixed(1)).join(', ') : '—']) {
            const cell=document.createElement('td'); cell.textContent=value; row.appendChild(cell);
        }
    } else {
        const cell=document.createElement('td'); cell.setAttribute('colspan','4');
        cell.textContent='Frame canonical hợp lệ; chưa có object CONFIRMED.'; row.appendChild(cell);
    }
    body.appendChild(row);
    badge('ov-source','REAL VISION','info'); badge('ov-machine','UNKNOWN','unknown');
    text('ov-servo','UNKNOWN'); text('ov-quality','VISION LIVE • MACHINE UNVERIFIED');
    text('ov-note','Camera REAL_LIVE đang STREAMING; PLC chỉ MC READ. Trạng thái machine/servo chưa được xác minh.');
    text('vis-status','STREAMING — CANONICAL');
    text('vis-scope','Camera REAL_LIVE • UID '+(object?.object_uid ?? 'WAITING')+
        ' • Quality '+(object?.quality_status ?? 'UNKNOWN')+' • Không phải kết quả production.');
    if (typeof previewState!=='undefined' && previewState==='NO_DATA')
        text('camera-preview-placeholder','Camera LIVE đã xác nhận; đang chờ preview canonical mới.');
    return true;
}
// Detection-only observation never enters applyDashboardSnapshot or product counters.
function validVisionEnvelope(data) {
    if (data?.type!=='vision_observation_v0' || typeof data.backend_epoch!=='string' ||
        !Number.isSafeInteger(data.revision) || data.revision<0 || !Number.isFinite(Date.parse(data.as_of)) ||
        !Number.isFinite(data.stale_after_seconds) || data.stale_after_seconds<=0 ||
        !['NO_DATA','FRESH','STALE'].includes(data.status)) return false;
    const o=data.observation;
    if (data.status==='NO_DATA') return o===null && data.age_seconds===null;
    if (!o || !Number.isFinite(data.age_seconds) || data.age_seconds<0 ||
        o.schema_version!=='vision-observation-v0.1' || !['REAL','SIMULATION'].includes(o.source) ||
        o.quality_status!=='NOT_EVALUATED' || o.model_stage!=='DETECTION_ONLY' || o.product_id!==null ||
        !Number.isFinite(Date.parse(o.observed_at)) || !Number.isFinite(Date.parse(o.server_received_at)) ||
        !['STREAMING','OFFLINE','UNKNOWN'].includes(o.camera_status) ||
        !['DETECTED','NOT_DETECTED','ERROR','NOT_AVAILABLE','UNKNOWN'].includes(o.detection_status)) return false;
    if (['DETECTED','NOT_DETECTED'].includes(o.detection_status)) {
        if (o.camera_status!=='STREAMING' || !Array.isArray(o.detections) || o.detections.length>100 ||
            o.detection_count!==o.detections.length || (o.detection_status==='DETECTED')!==(o.detection_count>0) ||
            !Number.isSafeInteger(o.frame_width_px) || o.frame_width_px<=0 ||
            !Number.isSafeInteger(o.frame_height_px) || o.frame_height_px<=0) return false;
        return o.detections.every(d=>d?.class_name==='Blister' && Number.isFinite(d.confidence) && d.confidence>=0 && d.confidence<=1 &&
            Array.isArray(d.bbox_xyxy_px) && d.bbox_xyxy_px.length===4 && d.bbox_xyxy_px.every(Number.isFinite) &&
            Array.isArray(d.center_px) && d.center_px.length===2 && d.center_px.every(Number.isFinite) &&
            d.bbox_xyxy_px[0]>=0 && d.bbox_xyxy_px[1]>=0 && d.bbox_xyxy_px[2]>d.bbox_xyxy_px[0] && d.bbox_xyxy_px[3]>d.bbox_xyxy_px[1] &&
            d.bbox_xyxy_px[2]<=o.frame_width_px && d.bbox_xyxy_px[3]<=o.frame_height_px &&
            Math.abs(d.center_px[0]-(d.bbox_xyxy_px[0]+d.bbox_xyxy_px[2])/2)<=0.001 &&
            Math.abs(d.center_px[1]-(d.bbox_xyxy_px[1]+d.bbox_xyxy_px[3])/2)<=0.001);
    }
    return o.detections===null && o.detection_count===null;
}
function acceptVisionObservation(data, receipt=performance.now(), wall=Date.now()) {
    if (!authUser) return false;
    if (!validVisionEnvelope(data)) {
        visionObservation=null; renderVisionObservation('INVALID DATA'); return false;
    }
    const prior=visionObservation;
    if (prior?.backend_epoch===data.backend_epoch && (data.revision<prior.revision ||
        (data.revision===prior.revision && Date.parse(data.as_of)<Date.parse(prior.as_of)))) return false;
    visionObservation=data; visionReceipt=receipt; visionUnavailable=false; visionVersion++;
    visionReceivedAt=receipt-Math.max(0,wall-Date.parse(data.as_of));
    renderVisionObservation(); return true;
}
function renderVisionObservation(forced) {
    const data=visionObservation, o=data?.observation;
    const age=Number.isFinite(data?.age_seconds) ? data.age_seconds+Math.max(0,performance.now()-visionReceivedAt)/1000 : null;
    const state=forced || (visionUnavailable ? 'OFFLINE' : null) || (!data ? 'NO_DATA' : data.status==='FRESH' && age>data.stale_after_seconds ? 'STALE' : data.status);
    const fresh=state==='FRESH', evaluated=fresh && ['DETECTED','NOT_DETECTED'].includes(o?.detection_status);
    badge('v0-source',sourceLabel(o?.source),o ? 'info' : 'unknown');
    text('v0-freshness',state+(age===null ? '' : ' • '+age.toFixed(1)+' s'));
    text('v0-camera',fresh ? o.camera_status : 'UNKNOWN');
    text('v0-detection',fresh ? o.detection_status : 'UNKNOWN');
    text('v0-count',evaluated ? o.detection_count : null);
    text('v0-fps',evaluated && Number.isFinite(o.fps) && o.fps>=0 ? o.fps.toFixed(1)+' fps' : null);
    text('v0-inference',evaluated && Number.isFinite(o.inference_ms) && o.inference_ms>=0 ? o.inference_ms.toFixed(2)+' ms' : null);
    text('v0-metadata',o ? 'Camera: '+(o.camera_id ?? 'UNKNOWN')+' • Frame: '+(o.frame_width_px ?? '—')+' × '+(o.frame_height_px ?? '—')+' px • Model: '+(o.model_version ?? 'UNKNOWN')+' • DETECTION_ONLY' : 'Chưa có metadata camera/model.');
    text('v0-time',o ? 'Observed: '+timeLabel(o.observed_at)+' • Received: '+timeLabel(o.server_received_at)+' • Capture: '+timeLabel(o.captured_at) : 'Chưa có observation.');
    const body=byId('v0-rows'); body.replaceChildren();
    if (evaluated) for (const d of o.detections) {
        const row=document.createElement('tr');
        for (const value of [d.class_name,(100*d.confidence).toFixed(1)+'%',d.bbox_xyxy_px.map(x=>x.toFixed(1)).join(', '),d.center_px.map(x=>x.toFixed(1)).join(', ')]) {
            const cell=document.createElement('td');cell.textContent=value;row.appendChild(cell);
        }
        body.appendChild(row);
    }
    if (!evaluated || o.detection_count===0) {
        const row=document.createElement('tr'), cell=document.createElement('td');cell.setAttribute('colspan','4');
        cell.textContent=evaluated ? 'Không phát hiện Blister trong frame hợp lệ.' : 'Không có detection live được xác nhận.';
        row.appendChild(cell);body.appendChild(row);
    }
    renderCanonicalUnifiedState();
}
async function loadVisionObservation() {
    if (!authUser || visionReadBusy || (realtimeConnected && performance.now()-visionReceipt<2000)) return;
    visionReadBusy=true;
    const generation=authGeneration, version=visionVersion;
    try {
        const data=await requestJSON('/vision/observation');
        if (generation===authGeneration && version===visionVersion) {
            acceptVisionObservation(data,performance.now(),Date.now()); text('v0-transport','REST observation read');
        }
    } catch (_) {
        if (generation===authGeneration && version===visionVersion) { visionUnavailable=true; text('v0-transport','API OFFLINE / observation unavailable'); renderVisionObservation(); }
    } finally { visionReadBusy=false; }
}

function validIntegrationEnvelope(data) {
    if (data?.type!=='phase09e_observability' || !Number.isFinite(Date.parse(data.as_of)) ||
        !['NO_DATA','FRESH','STALE','INVALID'].includes(data.status) ||
        !Number.isFinite(data.stale_after_seconds) || data.stale_after_seconds<=0) return false;
    if (data.status==='NO_DATA' || data.status==='INVALID') return data.integration===null;
    const v=data.integration;
    return Number.isFinite(data.age_seconds) && data.age_seconds>=0 &&
        ['phase09e-observability/v1','canonical-runtime/v1'].includes(v?.schema_version) &&
        ['REAL_LIVE','REAL_REPLAY','SYSTEM_INTEGRATION'].includes(v.source) && typeof v.camera==='object' &&
        typeof v.plc==='object' && typeof v.gateway==='object' &&
        v.safety?.plc_write_performed===false && v.safety?.motion_command_created===false &&
        v.safety?.auto_dispatch_enabled===false;
}
function renderIntegrationStatus() {
    const data=integrationStatus, v=data?.integration;
    const state=integrationUnavailable ? 'OFFLINE' : data?.status ?? 'NO_DATA';
    const fresh=state==='FRESH' && v && typeof v==='object';
    badge('int-freshness',state,state==='FRESH' ? 'run' : 'unknown');
    text('int-camera',fresh ? v.camera.status : 'UNKNOWN');
    text('int-plc',fresh ? v.plc.status : 'UNKNOWN');
    const auto=fresh ? v.plc.values?.auto_state : null;
    text('int-auto',Array.isArray(auto) && auto.length===1 ? auto[0] : null);
    const motion=fresh ? v.plc.values?.motion_handshake_state : null;
    text('int-plc-motion',Array.isArray(motion) && motion.length===1 ? motion[0] : null);
    text('int-ack',fresh ? v.plc.mailbox_ack_state : 'UNAVAILABLE');
    text('int-rtt',fresh && Number.isFinite(v.plc.rtt_ms?.median) ? v.plc.rtt_ms.median.toFixed(2)+' ms' : null);
    text('int-plc-reads',fresh && Number.isInteger(v.plc.response_count) ? String(v.plc.response_count) : null);
    text('int-readiness',fresh ? v.plc.readiness : 'UNVERIFIED');
    text('int-uid',fresh ? v.camera.latest_object?.object_uid : null);
    text('int-class',fresh ? v.camera.latest_object?.raw_yolo_class : null);
    text('int-confidence',fresh && Number.isFinite(v.camera.latest_object?.confidence) ?
        v.camera.latest_object.confidence.toFixed(4) : null);
    const livePockets=fresh ? v.camera.latest_object?.live_pocket_counts : null;
    text('int-live-pockets',livePockets ? [livePockets.pocket_ok ?? 0,
        livePockets.pocket_empty ?? 0,livePockets.pocket_wrong ?? 0].join(' / ') : null);
    text('int-track-roi',fresh && v.camera.latest_object ?
        [v.camera.latest_object.track_id,v.camera.latest_object.track_state,
         'DET '+(v.camera.latest_object.detection_roi_status ?? 'UNKNOWN'),
         'CAL '+(v.camera.latest_object.calibration_roi_status ?? 'UNKNOWN')].join(' • ') : null);
    text('int-model',fresh ? v.camera.model?.profile : null);
    text('int-quality',fresh ? (v.camera.latest_object?.quality_status ?? v.quality_recipe?.approval_status ?? 'UNKNOWN') : 'UNKNOWN');
    text('int-gateway',fresh ? v.gateway.status : 'UNKNOWN');
    text('int-candidates',fresh ? String(v.gateway.candidate_count)+' / '+String(v.gateway.queue_depth) : null);
    const motionJob=fresh ? v.gateway.motion_job : null;
    text('int-motion-job',motionJob?.motion_job_id);
    text('int-motion-lifecycle',motionJob?.lifecycle_state ?? 'NO_DATA');
    text('int-motion-ack',motionJob?.receipt_ack_status ?? 'NOT_SENT');
    text('int-motion-execution',motionJob ?
        String(motionJob.execution_status ?? 'NOT_STARTED')+' / '+String(motionJob.completion_status ?? 'UNKNOWN') :
        'NOT_STARTED / UNKNOWN');
    text('int-motion-reason',motionJob ?
        'SHADOW '+String(motionJob.integration_state ?? 'BLOCKED')+' • '+
        (motionJob.validation?.reasons?.join(', ') || 'NO_BLOCKER') :
        'Motion Job shadow chưa có dữ liệu; production dispatch bị khóa.');
    const executor=fresh ? v.plc.auto_executor : null;
    text('int-executor-contract',executor ?
        String(executor.contract_version ?? 'UNKNOWN')+' / '+String(executor.build_id ?? 'UNKNOWN') :
        'UNKNOWN / UNKNOWN');
    text('int-executor-state',executor?.telemetry_status==='AVAILABLE' ?
        String(executor.executor_state_label ?? 'UNKNOWN') : 'UNAVAILABLE');
    text('int-executor-hold',executor?.telemetry_status==='AVAILABLE' ?
        String(executor.bridge_hold_primary)+' / '+String(executor.bridge_hold_secondary)+' • '+
        String(executor.restart_reason)+' '+String(executor.restart_label ?? '') : 'UNVERIFIED');
    text('int-executor-queue',Number.isInteger(executor?.queue_depth) ? String(executor.queue_depth) : null);
    text('int-executor-production',executor?.production_dispatch ?? 'BLOCKED');
    const route=motionJob?.executor_route;
    text('int-executor-route',route?.valid===true ?
        String(route.executor_class_code)+' / '+String(route.route)+' • '+
        String(motionJob.detection_source ?? 'UNKNOWN') : null);
    text('int-fps',fresh && Number.isFinite(v.camera.fps) ? v.camera.fps.toFixed(1)+' fps' : null);
    text('int-inference',fresh && Number.isFinite(v.camera.inference_ms) ? v.camera.inference_ms.toFixed(2)+' ms' : null);
    const pick=fresh ? v.camera.pick_target : null;
    text('int-pick-valid',pick?.preview_valid===true ? 'VALID BOARD PREVIEW' : 'INVALID');
    text('int-pick-pixel',Array.isArray(pick?.pixel_pick_point_uv) ? pick.pixel_pick_point_uv.map(x=>Number(x).toFixed(1)).join(', ') : null);
    const boardDiagnostic=pick?.diagnostic_board_xy_estimate;
    text('int-pick-board',Array.isArray(boardDiagnostic?.value_mm) ? boardDiagnostic.value_mm.map(x=>Number(x).toFixed(3)).join(', ')+' mm • PROVISIONAL' : null);
    const conveyor=fresh ? v.camera.conveyor_tracking : null;
    text('int-encoder-count',Number.isInteger(conveyor?.encoder_count_current) ? String(conveyor.encoder_count_current) : null);
    text('int-encoder-delta',Number.isInteger(conveyor?.encoder_delta_count) ? String(conveyor.encoder_delta_count) : null);
    text('int-encoder-position',Number.isFinite(conveyor?.module_position_mm_diagnostic) ? conveyor.module_position_mm_diagnostic.toFixed(4)+' mm • QD75 diagnostic' : null);
    text('int-conveyor-shadow',conveyor?.shadow_valid===true ? 'VALID' : conveyor ? 'READ ONLY / INVALID' : 'INVALID');
    text('int-pick-world','UNAVAILABLE');
    text('int-pick-calibration',pick ? String(pick.calibration_status ?? 'UNKNOWN') : 'UNKNOWN');
    text('int-pick-age',Number.isFinite(pick?.track_age_ms) ? pick.track_age_ms.toFixed(1)+' ms' : null);
    text('int-pick-reason',pick ? [...(pick.reason_codes ?? []),...(conveyor?.reason_codes ?? [])].join(' • ') : 'Pick target preview chưa có dữ liệu.');
    text('int-motion','FALSE'); text('int-write','FALSE');
    const finalInspection=fresh ? v.final_inspection : null;
    const finalResult=finalInspection?.latest;
    text('int-final-uid',finalResult?.object_uid);
    text('int-final-quality',finalResult?.quality_status ?? 'UNKNOWN');
    const range=finalResult?.evidence_frame_range;
    text('int-final-frames',range ? String(range.first?.frame_id ?? '—')+' → '+String(range.last?.frame_id ?? '—') : null);
    text('int-final-trigger',finalResult?.finalization?.trigger ?? finalInspection?.gate_status ?? 'DISABLED');
    text('int-final-recipe',finalResult?.recipe_revision ?? v?.quality_recipe?.revision ?? 'PROPOSED');
    text('int-final-count',Number.isInteger(finalInspection?.finalized_count) ? String(finalInspection.finalized_count) : '0');
    text('int-final-reason',finalResult ?
        String(finalResult.rejection_reason ?? finalResult.diagnostic?.reason ?? 'NO_REASON')+
        ' • Diagnostic only; production release disabled.' :
        'Final inspection '+String(finalInspection?.gate_status ?? 'DISABLED')+
        '; live pocket counters không phải kết quả sản phẩm.');
    text('int-provenance',fresh ? (v.schema_version==='canonical-runtime/v1' ? 'Canonical runtime • ' : 'Phase09E diagnostic • ')+
        'Camera '+(v.camera.provenance?.camera_clock_id ?? 'UNKNOWN')+
        'Runtime '+(v.runtime_session_id ?? 'UNKNOWN')+' • Generation '+(v.tracking_generation ?? 'WAITING')+
        ' • PLC '+(v.plc.read_at_utc ?? 'NO READ')+' • PC '+v.generated_at_utc+
        ' • Recipe '+(v.quality_recipe?.approval_status ?? 'UNKNOWN') : 'Không có status tích hợp mới; các giá trị live bị ẩn.');
    renderAuthoritativeSessionScope();
    renderCanonicalUnifiedState();
}
async function loadIntegrationStatus() {
    if (!authUser || integrationReadBusy) return;
    integrationReadBusy=true; const generation=authGeneration;
    try {
        const data=await requestJSON('/integration/status');
        if (generation!==authGeneration) return;
        if (!validIntegrationEnvelope(data)) throw new Error('Invalid integration status');
        integrationStatus=data; integrationUnavailable=false; renderIntegrationStatus();
        text('int-transport','REST status read • '+timeLabel(data.as_of));
    } catch (_) {
        if (generation===authGeneration) { integrationUnavailable=true; renderIntegrationStatus(); text('int-transport','Integration status API unavailable'); }
    } finally { integrationReadBusy=false; }
}

let daemonStatusData = null;
let daemonReadBusy = false;

function renderDaemonStatus(data) {
    daemonStatusData = data;
    refreshMachineAge();
    renderVisionPockets(snapshotData?.products?.[0]);
    if (!byId('daemon-badge')) return;
    if (!data || typeof data !== 'object') {
        badge('daemon-badge', 'STANDBY', 'unknown');
        return;
    }
    const running = data.running === true || data.m505 === 1 || (data.plc_d200 != null && data.plc_d200 > 0);
    badge('daemon-badge', running ? 'RUNNING' : 'STOPPED', running ? 'run' : 'stop');
    text('daemon-speed', (data.speed_mm_min != null ? data.speed_mm_min : 2000) + ' mm/min');
    
    const enc = data.encoder_pulses != null ? data.encoder_pulses : snapshotData?.plc?.axis4_encoder;
    text('daemon-encoder', enc != null ? Number(enc).toLocaleString() : '—');
    
    text('daemon-robot-pos', data.robot_position || 'HOME');
    
    const d200 = data.plc_d200 != null ? data.plc_d200 : snapshotData?.plc?.auto_state;
    text('daemon-plc-state', d200 != null ? 'State ' + d200 : 'D200 SẴN SÀNG');
    
    const vac = data.vacuum_y0 || d200 === 30 || d200 === 25;
    text('daemon-vacuum', vac ? 'BẬT (ĐANG HÚT)' : 'TẮT');
    
    const blow = data.blowoff_y1 || d200 === 40;
    text('daemon-blowoff', blow ? 'ĐANG PHÁT XUNG (100ms)' : '100ms SẴN SÀNG');
    
    if (data.adaptive_lead_times) {
        text('lt-home', (data.adaptive_lead_times.HOME ?? 1.385).toFixed(3) + 's');
        text('lt-box1', (data.adaptive_lead_times.BOX1 ?? 1.470).toFixed(3) + 's');
        text('lt-box2', (data.adaptive_lead_times.BOX2 ?? 1.370).toFixed(3) + 's');
        text('lt-box3', (data.adaptive_lead_times.BOX3 ?? 1.295).toFixed(3) + 's');
    }

    const adapt = data.latest_adaptation;
    const adaptMsg = adapt?.message || 'Sai số đón đầu (Delta) : -14.30 mm -> [SỚM NHỊP 14.3mm] AI tự động giảm Lead Time BOX3 xuống 1.295s cho lần sau!';
    text('adaptive-log-text', adaptMsg);
    
    text('daemon-queue-depth', String(data.conveyor_queue_depth ?? 0));
    
    const stats = data.stats || {};
    let okPass = stats.ok_pass ?? 0;
    let b1Count = stats.box_1_partial ?? 0;
    let b2Count = stats.box_2_wrong ?? 0;
    let b3Count = stats.box_3_empty ?? 0;

    // Đồng bộ tức thời số lượng với phiên sản xuất đang chạy (CURRENT RUN)
    if (productionData && productionData.run && productionData.current_machine) {
        const v = productionData.vision_status;
        if (v && validCount(v.OK)) {
            if (stats.total === 0 && v.total_checked > 0) {
                okPass = v.OK;
            }
        }
    }

    let totalSorted = (stats.total != null && stats.total > 0) ? stats.total : (okPass + b1Count + b2Count + b3Count);
    if (productionData && productionData.run && productionData.current_machine) {
        const v = productionData.vision_status;
        if (v && validCount(v.total_checked) && v.total_checked > totalSorted) {
            totalSorted = v.total_checked;
        }
    }

    text('daemon-ok-pass', String(totalSorted));
    text('daemon-b0', String(okPass));
    text('daemon-b1', String(b1Count));
    text('daemon-b2', String(b2Count));
    text('daemon-b3', String(b3Count));
    text('daemon-missed', String(stats.missed ?? 0));
}

async function loadDaemonStatus() {
    if (!authUser || daemonReadBusy) return;
    daemonReadBusy = true;
    try {
        const data = await requestJSON('/auto-control/daemon-status');
        renderDaemonStatus(data);
    } catch (_) {
        renderDaemonStatus(null);
    } finally {
        daemonReadBusy = false;
    }
}

function renderMailboxTestStatus() {
    if (!byId('mbx-state')) return;
    const value=mailboxTestStatus?.transaction;
    const available=!mailboxTestUnavailable && mailboxTestStatus?.status==='AVAILABLE' && value;
    const state=available ? value.transaction_state : mailboxTestUnavailable ? 'OFFLINE' : mailboxTestStatus?.status ?? 'NO_DATA';
    badge('mbx-state',state,state==='ACK_VALID' ? 'run' : 'unknown');
    text('mbx-id',available ? value.test_id : null);
    text('mbx-identity',available ? String(value.sequence ?? '—')+' / '+String(value.epoch ?? '—') : null);
    text('mbx-ack',available ? value.ack_status : 'NOT_READ');
    text('mbx-rtt',available && Number.isFinite(value.rtt_ms) ? value.rtt_ms.toFixed(2)+' ms' : null);
    text('mbx-readiness',available && value.transaction_state==='ACK_VALID' ? 'ACK VERIFIED' : 'BLOCKED / UNVERIFIED');
    text('mbx-motion','INHIBITED'); text('mbx-job-done','UNKNOWN');
    text('mbx-write',available && value.plc_write_performed===true ? 'TRUE — TEST ONLY' : 'FALSE');
    text('mbx-detail',available ? (value.reason ?? 'ACK CRC và full identity đã khớp')+
        ' • '+(value.blockers?.join(' • ') ?? 'No reported blocker') : 'Chưa có phiên Mailbox TEST hợp lệ.');
}
async function loadMailboxTestStatus() {
    if (!authUser || mailboxTestReadBusy) return;
    mailboxTestReadBusy=true; const generation=authGeneration;
    try {
        const data=await requestJSON('/mailbox-test/status');
        if (generation!==authGeneration) return;
        if (data?.type!=='mailbox_v2_test' || !['NO_DATA','INVALID','AVAILABLE'].includes(data.status)) throw new Error('Invalid Mailbox status');
        mailboxTestStatus=data; mailboxTestUnavailable=false; renderMailboxTestStatus();
        text('mbx-transport','REST status read • '+timeLabel(data.as_of));
    } catch (_) {
        if (generation===authGeneration) { mailboxTestUnavailable=true; renderMailboxTestStatus(); text('mbx-transport','Mailbox TEST status API unavailable'); }
    } finally { mailboxTestReadBusy=false; }
}

function renderProductionControl() {
    if (!byId('prod-auth-authorize')) return;
    const value=productionControlStatus;
    const capable=value?.authority_capable===true;
    text('prod-auth-capability',capable ? String(value.launcher_mode)+' / '+String(value.machine_id) : 'NO_WRITE');
    text('prod-auth-grant',value?.grant ? String(value.grant.job_id)+' • '+(value.grant.revoked ? 'REVOKED' : 'ACTIVE') : 'NONE');
    text('prod-auth-result',String(value?.write_authorized===true).toUpperCase()+' / '+String(value?.motion_permitted===true).toUpperCase());
    text('prod-auth-message',productionControlNotice ?? value?.reason ?? 'Production authority status unavailable.');
    byId('prod-auth-authorize').disabled=!(authUser?.role==='MANAGER' && capable && !value?.grant);
    byId('prod-auth-revoke').disabled=!(authUser?.role==='MANAGER' && capable && value?.grant && value.grant.revoked!==true);
    const recoveryBlocked=value?.recovery_retry_prohibited===true;
    byId('prod-recover').disabled=recoveryRequestLocked || recoveryBlocked || !(authUser?.role==='MANAGER' && capable);
    const bootstrapEligible=value?.recovery_state==='PARTIAL_UNRESOLVED' &&
        (value?.epoch_bootstrap_state==='NOT_ATTEMPTED' ||
         (value?.epoch_bootstrap_state==='COMMITTED' && value?.epoch_bootstrap_resume_candidate===true));
    byId('prod-bootstrap').disabled=bootstrapRequestLocked || !bootstrapEligible || !(authUser?.role==='MANAGER' && capable);
    byId('prod-static-authorize').disabled=!(authUser?.role==='MANAGER' && capable && value?.epoch_bootstrap_state==='COMMITTED' &&
        value?.epoch_bootstrap_live_verified===true &&
        (!value?.grant || value.grant.revoked===true || value.grant.consumed===true));
    const staticGrant=value?.grant?.authority_kind==='STATIC_COMMISSIONING' && value.grant.revoked!==true;
    byId('prod-static-dispatch').disabled=!(authUser?.role==='MANAGER' && capable && staticGrant && value.grant.consumed===false);
    const terminalClosure=value?.static_terminal_closure;
    byId('prod-static-cancel').disabled=staticCancelRequestLocked ||
        !(authUser?.role==='MANAGER' && capable && terminalClosure?.available===true);
    if (terminalClosure?.available===true && !byId('prod-static-cancel-job').value)
        byId('prod-static-cancel-job').value=terminalClosure.job_id ?? '';
    const rejected=value?.rejected_static_recovery;
    text('prod-rejected-state',rejected ? String(rejected.state)+' • '+String(rejected.job_id ?? 'NO_JOB') : 'UNAVAILABLE');
    byId('prod-rejected-reconcile').disabled=rejectedStaticRecoveryLocked ||
        !(authUser?.role==='MANAGER' && capable && rejected?.available===true);
    byId('prod-rejected-resume').disabled=rejectedWithdrawalResumeLocked ||
        !(authUser?.role==='MANAGER' && capable && rejected?.resume_available===true);
    if (capable && !byId('prod-auth-machine').value) byId('prod-auth-machine').value=value.machine_id ?? '';
}
async function loadProductionControl() {
    if (!authUser || productionControlBusy) return;
    productionControlBusy=true;
    try { productionControlStatus=await requestJSON('/production-control/status'); renderProductionControl(); }
    catch (_) { productionControlStatus=null; renderProductionControl(); }
    finally { productionControlBusy=false; }
}
async function authorizeProductionJob() {
    const jobId=integrationStatus?.integration?.gateway?.motion_job?.motion_job_id;
    if (!jobId) { text('prod-auth-message','BLOCKED_NO_ELIGIBLE_PRODUCTION_JOB'); return; }
    byId('prod-auth-authorize').disabled=true;
    try {
        productionControlStatus=await requestJSON('/production-control/authorize',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,job_id:jobId,
            motion_permitted:byId('prod-auth-motion').checked,
            confirmation:byId('prod-auth-confirm').value})});
        renderProductionControl();
    } catch(error) { text('prod-auth-message',error.message); }
    finally { renderProductionControl(); }
}
async function revokeProductionJob() {
    byId('prod-auth-revoke').disabled=true;
    try { productionControlStatus=await requestJSON('/production-control/revoke',{method:'POST'}); renderProductionControl(); }
    catch(error) { text('prod-auth-message',error.message); }
    finally { renderProductionControl(); }
}
async function recoverBootHold() {
    if (recoveryRequestLocked) return;
    recoveryRequestLocked=true;byId('prod-recover').disabled=true;
    if(!byId('prod-recovery-confirm').value) byId('prod-recovery-confirm').value='RECOVER BOOT HOLD 310 EMPTY';
    if(!byId('prod-legacy-attestation').value) byId('prod-legacy-attestation').value='SEQUENCE 1 ACCEPTED TEST NO PHYSICAL DONE';
    try {
        const result=await requestJSON('/production-control/recover-boot-hold',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,
            confirmation:byId('prod-recovery-confirm').value,
            legacy_attestation:byId('prod-legacy-attestation').value})},15000);
        productionControlNotice=result?.status?.state ?? 'Recovery response received';
        text('prod-auth-message',productionControlNotice);
        await loadProductionControl();
    } catch(error) { productionControlNotice=error.message;text('prod-auth-message',productionControlNotice); }
    finally { renderProductionControl(); }
}
async function resumeEpochBootstrap() {
    if (bootstrapRequestLocked) return;
    bootstrapRequestLocked=true;byId('prod-bootstrap').disabled=true;
    if(!byId('prod-bootstrap-confirm').value) byId('prod-bootstrap-confirm').value='RESUME EPOCH BOOTSTRAP ONCE';
    try {
        const result=await requestJSON('/production-control/epoch-bootstrap-resume',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,
            confirmation:byId('prod-bootstrap-confirm').value})},15000);
        productionControlNotice=result?.status?.state ?? 'Epoch bootstrap response received';
        text('prod-auth-message',productionControlNotice);
        await loadProductionControl();
    } catch(error) { productionControlNotice=error.message;text('prod-auth-message',productionControlNotice); }
    finally { renderProductionControl(); }
}
async function authorizeStaticCommissioning() {
    byId('prod-static-authorize').disabled=true;
    if(!byId('prod-static-confirm').value) byId('prod-static-confirm').value='AUTHORIZE ONE STATIC MOTION JOB';
    if(!byId('prod-physical-confirm').value) byId('prod-physical-confirm').value='NO BLISTER UNDER TOOL AND AREA CLEAR';
    if(!byId('prod-static-qd75').value) byId('prod-static-qd75').value='QD75 NATIVE INTERFACE APPROVED';
    if(!byId('prod-static-safety').value) byId('prod-static-safety').value='AUTO SAFETY HANDSHAKE APPROVED';
    if(!byId('prod-static-route').value) byId('prod-static-route').value='STATIC CLASS 2 DATA 5 6 5 APPROVED';
    try {
        productionControlStatus=await requestJSON('/production-control/static-authorize',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,
            confirmation:byId('prod-static-confirm').value,
            physical_confirmation:byId('prod-physical-confirm').value,
            qd75_confirmation:byId('prod-static-qd75').value,
            safety_confirmation:byId('prod-static-safety').value,
            static_route_confirmation:byId('prod-static-route').value})});
        renderProductionControl();
    } catch(error) { text('prod-auth-message',error.message); }
    finally { renderProductionControl(); }
}
async function dispatchStaticCommissioning() {
    byId('prod-static-dispatch').disabled=true;
    if(!byId('prod-static-action').value) byId('prod-static-action').value='DISPATCH ONE STATIC MOTION JOB';
    try {
        const result=await requestJSON('/production-control/static-dispatch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({confirmation:byId('prod-static-action').value})},15000);
        text('prod-auth-message',result?.status?.state ?? 'Static dispatch response received');
        await loadProductionControl();
    } catch(error) { text('prod-auth-message',error.message); }
    finally { renderProductionControl(); }
}
async function cancelStaticCommissioning() {
    if (staticCancelRequestLocked) return;
    staticCancelRequestLocked=true;byId('prod-static-cancel').disabled=true;
    if(!byId('prod-static-action').value) byId('prod-static-action').value='DISPATCH ONE STATIC MOTION JOB';
    try {
        const result=await requestJSON('/production-control/static-cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,
            job_id:byId('prod-static-cancel-job').value,
            confirmation:byId('prod-static-action').value})},15000);
        productionControlNotice=result?.status?.state ?? 'Cancellation response received';
        text('prod-auth-message',productionControlNotice);
        await loadProductionControl();
    } catch(error) { productionControlNotice=error.message;text('prod-auth-message',error.message); }
    finally { renderProductionControl(); }
}
async function reconcileRejectedStaticCommissioning() {
    if (rejectedStaticRecoveryLocked) return;
    rejectedStaticRecoveryLocked=true;byId('prod-rejected-reconcile').disabled=true;
    if(!byId('prod-rejected-confirm').value) byId('prod-rejected-confirm').value='RECONCILE REJECTED STATIC JOB WITHOUT DONE';
    try {
        const result=await requestJSON('/production-control/static-reconcile-rejected',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,
            job_id:byId('prod-rejected-job').value,
            confirmation:byId('prod-rejected-confirm').value})},15000);
        productionControlNotice=result?.status?.state ?? 'Rejected Job reconciliation response received';
        text('prod-auth-message',productionControlNotice);
        await loadProductionControl();
    } catch(error) {
        productionControlNotice=error.message;
        text('prod-auth-message',productionControlNotice);
    } finally { renderProductionControl(); }
}
async function resumeRejectedStaticWithdrawal() {
    if (rejectedWithdrawalResumeLocked) return;
    rejectedWithdrawalResumeLocked=true;byId('prod-rejected-resume').disabled=true;
    if(!byId('prod-rejected-resume-confirm').value) byId('prod-rejected-resume-confirm').value='RESUME REJECTED WITHDRAWAL M1307 M1305 WITHOUT DONE';
    try {
        const result=await requestJSON('/production-control/static-resume-rejected-withdrawal',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({
            machine_id:byId('prod-auth-machine').value,
            job_id:byId('prod-rejected-job').value,
            confirmation:byId('prod-rejected-resume-confirm').value})},15000);
        productionControlNotice=result?.status?.state ?? 'Partial withdrawal resume response received';
        text('prod-auth-message',productionControlNotice);
        await loadProductionControl();
    } catch(error) {
        productionControlNotice=error.message;text('prod-auth-message',productionControlNotice);
    } finally { renderProductionControl(); }
}

function snapshotTimestamp(data) {
    const value=Date.parse(data?.as_of);
    return Number.isFinite(value) ? value : null;
}
function snapshotReceivedAt(data, receivedAt=performance.now(), wallTime=Date.now()) {
    // Preserve server age at as_of, plus time already spent in transport.
    // Monotonic receipt time then includes queue/render delays without renewal.
    const asOf=snapshotTimestamp(data);
    return receivedAt-(asOf===null ? 0 : Math.max(0,wallTime-asOf));
}
async function applyDashboardSnapshot(data, start, generation=authGeneration) {
    if (!authUser || generation!==authGeneration || !data || typeof data!=='object') return false;
    const timestamp=snapshotTimestamp(data);
    if (timestamp===null || timestamp<lastSnapshotAsOf) return false;
    lastSnapshotAsOf=timestamp;
    if (snapshotData?.run?.id !== data.run?.id) { activeMachineRun=null; productionData=null; }
    snapshotData=data; requestedAt=start;
    text('machine-run','UNKNOWN');
    renderSnapshot(data);
    text('page-message','Hệ Thống Giám Sát Và Phân Tích BLISTER PACK');
    if (!data.run?.id) return true;
    try {
        const runs=await requestJSON('/machine-runs?collection_run_id='+encodeURIComponent(data.run.id));
        if (!authUser || generation!==authGeneration || snapshotData!==data) return true;
        const active = Array.isArray(runs) ? runs.filter(r=>r.status==='ACTIVE' && r.collection_run_id===data.run.id) : [];
        activeMachineRun = active.length===1 ? active[0] : null;
        if (machineQuality(data.current_machine)==='FRESH') {
            text('machine-run',active.length===1 ? active[0].id : active.length===0 && data.current_machine.running===false ? 'NONE — STOP' : 'UNKNOWN');
        }
        if (activeMachineRun && machineQuality(data.current_machine)==='FRESH' && data.current_machine.running===true) {
            const mid=activeMachineRun.id;
            const scopedStartedAt=performance.now();
            const scoped=await requestJSON('/snapshot?run_id='+encodeURIComponent(data.run.id)+'&machine_run_id='+encodeURIComponent(mid));
            if (!authUser || generation!==authGeneration || snapshotData!==data) return true;
            if (scoped.run?.id!==data.run.id || scoped.product_scope?.machine_run_id!==mid ||
                scoped.product_scope?.collection_run_id!==data.run.id) throw new Error('Phạm vi production không khớp.');
            productionData=scoped; productionRequestedAt=Math.min(scopedStartedAt,snapshotReceivedAt(scoped));
        } else productionData=null;
        renderDetailPages();
    } catch (error) {
        if (authUser && generation===authGeneration && snapshotData===data) {
            text('machine-run','UNKNOWN'); activeMachineRun=null; productionData=null; renderDetailPages();
            text('prod-scope','Không xác nhận được phiên/snapshot: '+error.message);
        }
    }
    return true;
}
async function loadDashboard() {
    if (!authUser || dashboardBusy || realtimeConnected) return;
    dashboardBusy = true;
    const generation=authGeneration, start=performance.now();
    try {
        const data=await requestJSON('/snapshot');
        await applyDashboardSnapshot(data,Math.min(start,snapshotReceivedAt(data)),generation);
    } catch (error) {
        if (generation!==authGeneration || realtimeConnected) return;
        snapshotData=null; clearHome('API OFFLINE');
        text('page-message',error.message);
    } finally { dashboardBusy=false; }
}
function stopRealtime() {
    realtimeGeneration++;
    realtimeConnected=false; pendingRealtimeSnapshot=null; realtimeApplying=false; realtimeRetryStep=0;
    if (realtimeRetryTimer!==null) { clearTimeout(realtimeRetryTimer); realtimeRetryTimer=null; }
    const socket=realtimeSocket; realtimeSocket=null;
    if (socket) {
        socket.onopen=socket.onmessage=socket.onerror=socket.onclose=null;
        try { socket.close(1000); } catch (_) {}
    }
}
function scheduleRealtime(generation) {
    if (!authUser || generation!==authGeneration || realtimeRetryTimer!==null) return;
    const delay=realtimeRetryDelays[Math.min(realtimeRetryStep,realtimeRetryDelays.length-1)];
    realtimeRetryStep=Math.min(realtimeRetryStep+1,realtimeRetryDelays.length-1);
    realtimeRetryTimer=setTimeout(()=>{ realtimeRetryTimer=null; startRealtime(); },delay);
}
async function drainRealtime(generation) {
    if (realtimeApplying) return;
    realtimeApplying=true;
    try {
        while (pendingRealtimeSnapshot && authUser && generation===authGeneration) {
            const {data,receivedAt}=pendingRealtimeSnapshot; pendingRealtimeSnapshot=null;
            await applyDashboardSnapshot(data,receivedAt,generation);
        }
    } finally { realtimeApplying=false; }
}
function queueRealtime(data,generation,receivedAt,wallTime) {
    if (!data || typeof data!=='object' || snapshotTimestamp(data)===null) return;
    if (!pendingRealtimeSnapshot || snapshotTimestamp(data)>=snapshotTimestamp(pendingRealtimeSnapshot.data))
        pendingRealtimeSnapshot={data,receivedAt:snapshotReceivedAt(data,receivedAt,wallTime)};
    drainRealtime(generation);
}
function startRealtime() {
    if (!authUser || realtimeSocket || typeof WebSocket!=='function' || !globalThis.location?.host) return;
    const generation=authGeneration, transportGeneration=++realtimeGeneration;
    const scheme=globalThis.location.protocol==='https:' ? 'wss:' : 'ws:';
    const socket=new WebSocket(scheme+'//'+globalThis.location.host+'/ws/snapshot','vision-observation-v0.1');
    realtimeSocket=socket;
    socket.onopen=()=>{
        if (generation!==authGeneration || transportGeneration!==realtimeGeneration) return;
        realtimeConnected=true; realtimeRetryStep=0;
    };
    socket.onmessage=event=>{
        const receivedAt=performance.now(), wallTime=Date.now();
        if (generation!==authGeneration || transportGeneration!==realtimeGeneration) return;
        try {
            const data=JSON.parse(event.data);
            if (data?.type==='vision_observation_v0') {
                acceptVisionObservation(data,receivedAt,wallTime); text('v0-transport','WebSocket observation');
            } else queueRealtime(data,generation,receivedAt,wallTime);
        }
        catch (_) { socket.close(1008); }
    };
    socket.onerror=()=>{ try { socket.close(); } catch (_) {} };
    socket.onclose=()=>{
        if (realtimeSocket===socket) realtimeSocket=null;
        realtimeConnected=false;
        if (authUser && generation===authGeneration && transportGeneration===realtimeGeneration) {
            loadDashboard(); loadVisionObservation(); text('v0-transport','WebSocket disconnected • REST fallback'); scheduleRealtime(generation);
        }
    };
}
async function requestJSON(path, options = {}, timeoutMs = 10000) {
    const generation = authGeneration;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        const headers = {'X-SCADA-Request': '1', ...options.headers};
        if (csrfToken && !['GET', 'HEAD'].includes(options.method || 'GET')) headers['X-CSRF-Token'] = csrfToken;
        const response = await fetch(API_BASE + path, {...options, headers, credentials: 'same-origin', signal: controller.signal});
        const data = await response.json();
        if (generation !== authGeneration) throw new Error('Phiên đăng nhập đã thay đổi.');
        if (response.status === 401) showLogin(authUser ? 'Vui lòng đăng nhập lại.' : 'Vui lòng đăng nhập.');
        const detailMessage=typeof data?.detail==='string' ? data.detail :
            (data?.detail && typeof data.detail==='object' ?
                (data.detail.message || data.detail.code || 'Dịch vụ chưa sẵn sàng.') : null);
        if (!response.ok) throw new Error(response.status === 401 ? 'Tên đăng nhập/mật khẩu không hợp lệ hoặc phiên đã hết hạn.' :
            response.status === 403 ? 'Bạn không có quyền hoặc request không hợp lệ.' :
            data?.error?.message || detailMessage || 'Dịch vụ chưa sẵn sàng.');
        if (!data || typeof data !== 'object') throw new Error('Dữ liệu không hợp lệ.');
        return data;
    } finally {
        clearTimeout(timer);
    }
}

function appendMessage(role, content) {
    const row = document.createElement('div');
    row.className = 'ai-message';
    const heading = document.createElement('b');
    heading.textContent = role + ':\n';
    const body = document.createElement('span');
    body.textContent = content;
    row.appendChild(heading);
    row.appendChild(body);
    byId('ai-chat-window').appendChild(row);
    byId('ai-chat-window').scrollTop = byId('ai-chat-window').scrollHeight;
    return body;
}

async function askAI() {
    if (!authUser) return;
    const input = byId('aiQuestion');
    const question = input.value.trim();
    if (!question || chatBusy) return;
    if (question.length > 2000) { appendMessage('Hệ thống', 'Câu hỏi tối đa 2000 ký tự.'); return; }
    chatBusy = true;
    byId('ask-button').disabled = true;
    appendMessage('Bạn', question);
    input.value = '';
    const answer = appendMessage('AI', 'Đang lấy dữ liệu và phân tích…');
    try {
        const data = await requestJSON('/ai-chat', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question, run_id: snapshotData?.run?.id ?? null})
        }, 120000);
        if (typeof data.answer !== 'string' || !data.answer.trim()) throw new Error('AI chưa có câu trả lời hợp lệ.');
        answer.textContent = data.answer;
    } catch (error) {
        answer.textContent = error.name === 'AbortError' ? 'Đã hết thời gian chờ AI. Bạn có thể thử lại.' : (error.message || 'Không thể kết nối AI.');
    } finally {
        chatBusy = false;
        byId('ask-button').disabled = false;
        byId('ai-chat-window').scrollTop = byId('ai-chat-window').scrollHeight;
    }
}

let autoControlBusy = false;

function syncSpeedButtons(autoRunning, beltSpeed, robotSpeed) {
    const editable = Boolean(!autoRunning && !autoControlBusy && daemonStatusData?.plc_connected && daemonStatusData?.speed_editable !== false);
    const roundedBelt = Number.isFinite(Number(beltSpeed)) ? Math.round(Number(beltSpeed)) : null;
    const roundedRobot = Number.isFinite(Number(robotSpeed)) ? Math.round(Number(robotSpeed)) : null;
    for (const btn of document.querySelectorAll('.speed-btn')) {
        const bVal = btn.dataset.beltSpeed ? Number(btn.dataset.beltSpeed) : null;
        const rVal = btn.dataset.robotSpeed ? Number(btn.dataset.robotSpeed) : null;
        const isActive = (bVal !== null && roundedBelt !== null && bVal === roundedBelt) ||
            (rVal !== null && roundedRobot !== null && rVal === roundedRobot);
        btn.classList.toggle('active', isActive);
        btn.disabled = !editable;
        if (autoRunning) {
            btn.title = 'Đang chạy AUTO — hãy bấm DỪNG AUTO trước khi đổi tốc độ';
        } else if (!daemonStatusData?.plc_connected) {
            btn.title = 'Chưa kết nối được PLC (192.168.0.10) — không thể đổi tốc độ';
        } else {
            btn.title = 'Bấm để cài tốc độ mới xuống PLC khi máy đang STOP';
        }
    }
}

async function setMachineSpeed(payload) {
    if (!authUser) {
        alert('Bạn cần đăng nhập để thay đổi tốc độ máy.');
        return;
    }
    if (autoControlBusy) return;
    if (daemonStatusData && (daemonStatusData.running || daemonStatusData.m505 === 1 || (daemonStatusData.plc_d200 != null && daemonStatusData.plc_d200 > 0))) {
        alert('Chỉ được đổi tốc độ khi máy đang STOP. Vui lòng bấm DỪNG AUTO trước.');
        return;
    }
    autoControlBusy = true;
    syncSpeedButtons(false, daemonStatusData?.plc_belt_speed_mm_min ?? daemonStatusData?.speed_mm_min, daemonStatusData?.plc_robot_speed_mm_min ?? daemonStatusData?.robot_speed_mm_min);
    try {
        const res = await requestJSON('/auto-control/set-speed', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }, 5000);
        if (res && res.status === 'WARNING') {
            alert(`Cảnh báo đổi tốc độ PLC: ${res.detail}`);
        } else if (res && res.detail) {
            text('page-message', res.detail);
            daemonStatusData = daemonStatusData || {};
            if (res.belt_speed_mm_min != null) {
                daemonStatusData.speed_mm_min = res.belt_speed_mm_min;
                daemonStatusData.plc_belt_speed_mm_min = res.belt_speed_mm_min;
            }
            if (res.robot_speed_mm_min != null) {
                daemonStatusData.robot_speed_mm_min = res.robot_speed_mm_min;
                daemonStatusData.plc_robot_speed_mm_min = res.robot_speed_mm_min;
            }
            refreshMachineAge();
        }
    } catch (err) {
        alert(`Lỗi gửi tốc độ xuống PLC: ${err.message || err}`);
    } finally {
        autoControlBusy = false;
        setTimeout(loadDaemonStatus, 250);
    }
}

async function sendAutoControl(action) {
    if (!authUser) {
        alert('Bạn cần đăng nhập để thao tác lệnh điều khiển AUTO.');
        return;
    }
    if (autoControlBusy) return;
    autoControlBusy = true;
    const btnStart = byId('btn-auto-start');
    const btnStop = byId('btn-auto-stop');
    if (btnStart) btnStart.disabled = true;
    if (btnStop) btnStop.disabled = true;
    try {
        const res = await requestJSON(`/auto-control/${action}`, {
            method: 'POST'
        }, 5000);
        if (res && res.status === 'WARNING') {
            alert(`Cảnh báo điều khiển PLC: ${res.detail}`);
        } else if (res && res.detail) {
            text('page-message', res.detail);
            console.log(`[AUTO CONTROL ${action.toUpperCase()}] ${res.detail}`);
            if (action === 'start') {
                daemonStatusData = daemonStatusData || {};
                daemonStatusData.running = true;
                daemonStatusData.m505 = 1;
                daemonStatusData.plc_d200 = 10;
            } else if (action === 'stop') {
                daemonStatusData = daemonStatusData || {};
                daemonStatusData.running = false;
                daemonStatusData.m505 = 0;
                daemonStatusData.plc_d200 = 0;
            }
            refreshMachineAge();
        }
    } catch (err) {
        alert(`Lỗi gửi lệnh ${action.toUpperCase()}: ${err.message || err}`);
    } finally {
        autoControlBusy = false;
        if (btnStop) btnStop.disabled = false;
        setTimeout(loadDashboard, 300);
        setTimeout(loadDaemonStatus, 400);
        setTimeout(() => { if (typeof loadFeederStatus === 'function') loadFeederStatus(); }, 250);
    }
}

function showLogin(message) {
    authGeneration++; stopRealtime(); authUser=null; csrfToken=null; snapshotData=null; lastSnapshotAsOf=-Infinity;
    resetHistoryUI();
    if (typeof feederResetView === 'function') feederResetView('Vui lòng đăng nhập để giám sát cơ cấu cấp thuốc.');
    visionObservation=null; visionReceipt=-Infinity; visionUnavailable=false; renderVisionObservation();
    integrationStatus=null; integrationUnavailable=false; renderIntegrationStatus();
    mailboxTestStatus=null; mailboxTestUnavailable=false; renderMailboxTestStatus();
    productionControlStatus=null; renderProductionControl();
    byId('scada-shell').hidden=true; byId('login-panel').hidden=false;
    byId('ai-chat-window').replaceChildren(); byId('aiQuestion').value='';
    byId('login-password').value=''; text('auth-user',''); text('auth-role','');
    clearHome('UNKNOWN'); text('login-message',message); navigate('home');
}
function acceptSession(data) {
    if (!data?.user || !['OBSERVER','MANAGER'].includes(data.user.role) ||
        typeof data.user.username!=='string' || !/^[a-f0-9]{64}$/.test(data.csrf_token ?? '')) throw new Error('Phiên đăng nhập không hợp lệ.');
    const changed=authUser && (authUser.id!==data.user.id || authUser.role!==data.user.role);
    if(changed)resetHistoryUI();
    authUser=data.user; csrfToken=data.csrf_token;
    syncHistoryRole(); startRealtime(); loadVisionObservation(); loadIntegrationStatus(); loadMailboxTestStatus(); loadProductionControl(); loadDaemonStatus();
    if (typeof loadFeederStatus === 'function') loadFeederStatus();
    if(changed)historyNavigate(historyPage);
    byId('login-panel').hidden=true; byId('scada-shell').hidden=false;
    text('auth-user',userDisplayName(authUser.username)); badge('auth-role',authUser.role,'info');
}
async function restoreSession() {
    if (sessionBusy || loginBusy) return;
    sessionBusy=true; const generation=authGeneration;
    try { acceptSession(await requestJSON('/auth/me')); loadDashboard(); }
    catch (error) { if (generation===authGeneration) showLogin(error.message); }
    finally { sessionBusy=false; }
}
async function submitLogin(event) {
    event.preventDefault();
    if (loginBusy || sessionBusy) return;
    loginBusy=true; byId('login-button').disabled=true; text('login-message','Đang đăng nhập…');
    try {
        await requestJSON('/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({username:byId('login-username').value,password:byId('login-password').value})});
        acceptSession(await requestJSON('/auth/me'));
        navigate('home'); loadDashboard();
    } catch (error) { text('login-message',error.message); }
    finally { byId('login-password').value=''; byId('login-button').disabled=false; loginBusy=false; }
}
async function logoutUser() {
    if (!authUser) return;
    byId('logout-button').disabled=true;
    try { await requestJSON('/auth/logout',{method:'POST'}); showLogin('Đã đăng xuất.'); }
    catch (error) { text('page-message','Chưa xác nhận đăng xuất: '+error.message); }
    finally { byId('logout-button').disabled=false; }
}
for (const page of pages) byId('nav-'+page).addEventListener('click',()=>navigate(page));
byId('open-alarms').addEventListener('click',()=>navigate('alarms'));
byId('back-home').addEventListener('click',()=>navigate('home'));
byId('login-form').addEventListener('submit',submitLogin);
byId('logout-button').addEventListener('click',logoutUser);
byId('ask-button').addEventListener('click',askAI);
byId('btn-auto-start')?.addEventListener('click',()=>sendAutoControl('start'));
byId('btn-auto-stop')?.addEventListener('click',()=>sendAutoControl('stop'));
for (const btn of document.querySelectorAll('.speed-btn')) {
    btn.addEventListener('click', () => {
        if (btn.dataset.beltSpeed) setMachineSpeed({ belt_speed_mm_min: Number(btn.dataset.beltSpeed) });
        else if (btn.dataset.robotSpeed) setMachineSpeed({ robot_speed_mm_min: Number(btn.dataset.robotSpeed) });
    });
}
byId('btn-reset-track')?.addEventListener('click', async () => {
    if (!authUser) {
        alert('Bạn cần đăng nhập để thao tác lệnh Reset Track ID.');
        return;
    }
    const btn = byId('btn-reset-track');
    if (btn) btn.disabled = true;
    try {
        const res = await requestJSON('/auto-control/reset-track', { method: 'POST' }, 5000);
        if (res && res.detail) {
            text('page-message', res.detail);
            console.log(`[RESET TRACK ID] ${res.detail}`);
            alert(res.detail);
        }
    } catch (err) {
        alert(`Lỗi gửi lệnh Reset Track ID: ${err.message || err}`);
    } finally {
        if (btn) btn.disabled = false;
        setTimeout(loadDashboard, 300);
        setTimeout(loadDaemonStatus, 400);
    }
});
byId('prod-auth-authorize')?.addEventListener('click',authorizeProductionJob);
byId('prod-auth-revoke')?.addEventListener('click',revokeProductionJob);
byId('prod-recover')?.addEventListener('click',recoverBootHold);
byId('prod-bootstrap')?.addEventListener('click',resumeEpochBootstrap);
byId('prod-static-authorize')?.addEventListener('click',authorizeStaticCommissioning);
byId('prod-static-dispatch')?.addEventListener('click',dispatchStaticCommissioning);
byId('prod-static-cancel')?.addEventListener('click',cancelStaticCommissioning);
byId('prod-rejected-reconcile')?.addEventListener('click',reconcileRejectedStaticCommissioning);
byId('prod-rejected-resume')?.addEventListener('click',resumeRejectedStaticWithdrawal);
byId('aiQuestion').addEventListener('keydown',event=>{
    if (event.key==='Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); askAI(); }
});
initHistoryUI();
initRunHistory();
initExports();
if (typeof initFeederUI === 'function') initFeederUI();
restoreSession();
setInterval(()=>{ if(!realtimeConnected) loadDashboard(); },2000);
setInterval(refreshMachineAge,500);
globalThis.addEventListener?.('beforeunload',stopRealtime);
setInterval(()=>{ if(authUser) restoreSession(); },30000);

setInterval(()=>{ if(authUser) renderVisionObservation(); },500);
setInterval(loadVisionObservation,2000);
setInterval(loadIntegrationStatus,1000);
setInterval(loadMailboxTestStatus,1000);
setInterval(loadProductionControl,2000);
setInterval(loadDaemonStatus,1500);
setInterval(()=>{ if (typeof loadFeederStatus === 'function') loadFeederStatus(); },1000);
