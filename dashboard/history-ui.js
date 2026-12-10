// Read-only event browsing and session-authorized alarm acknowledgement.
let historyPage = 'home';
let eventRevision = 0, eventBusy = false, eventRows = [], eventCursor = null, eventFilters = {};
let alarmRevision = 0, alarmBusy = false, alarmActive = [], alarmHistory = [], alarmReadAt = 0, alarmAsOf = null, alarmFilters = {};
let ackBusy = false;
let eventExportReady=false, alarmExportReady=false, alarmExportRun=null;

const EVENT_MESSAGE_VI = {
    'Machine run started on observed STOP to RUN': 'Máy bắt đầu chạy',
    'Machine run ended on observed RUN to STOP': 'Máy dừng chạy',
    'Machine run ended on observed STOP': 'Máy dừng chạy',
    'Gateway collection opened': 'Mở phiên thu thập Gateway',
    'Gateway collection explicitly closed': 'Đóng phiên thu thập Gateway',
    'Login succeeded': 'Đăng nhập thành công',
    'Login rejected': 'Đăng nhập thất bại',
    'Login failed': 'Đăng nhập thất bại',
    'Alarm acknowledged': 'Đã xác nhận cảnh báo',
    'Alarm cleared': 'Cảnh báo đã được xóa'
};

function translateEventMessage(e) {
    if (!e) return '—';
    const msg = e.message;
    if (e.event_type === 'MACHINE_RUN_STARTED') {
        if (e.metadata?.flow_id === 'flypick-live') {
            return 'Bật máy bằng PowerShell (Script liên tục Fly-Pick)';
        }
        return 'Bật máy bằng HMI / Nút nhấn vật lý (Tiếp điểm M500)';
    }
    if (e.event_type === 'MACHINE_RUN_ENDED') {
        return 'Tắt máy (Dừng chu trình)';
    }
    return EVENT_MESSAGE_VI[msg] ?? msg;
}

function cell(row, value, secondary) {
    const td=document.createElement('td');
    td.textContent=value == null || value === '' ? '—' : String(value);
    if (secondary != null && secondary !== '') {
        const sub=document.createElement('span'); sub.className='cell-secondary'; sub.textContent=String(secondary); td.appendChild(sub);
    }
    row.appendChild(td); return td;
}
function cellBadge(row, value, tone='unknown') {
    const td=document.createElement('td'), span=document.createElement('span');
    span.className='badge '+tone; span.textContent=value;td.appendChild(span);row.appendChild(td);return td;
}
function historySource(source) { return ['REAL','SIMULATION','SYSTEM'].includes(source) ? source : 'UNKNOWN'; }
function resetHistoryUI() {
    resetExportUI();eventExportReady=false;alarmExportReady=false;alarmExportRun=null;
    resetRunHistory();
    eventRevision++; alarmRevision++; eventBusy=false; alarmBusy=false;
    eventRows=[]; eventCursor=null; eventFilters={}; alarmActive=[]; alarmHistory=[]; alarmFilters={};
    for (const id of ['event-rows','active-rows','history-rows']) byId(id).replaceChildren();
    for (const id of ['event-start','event-end','event-category','event-type','event-source','event-run']) byId(id).value='';
    for (const id of ['alarms-start','alarms-end','alarms-severity']) { const el=byId(id); if(el) el.value=''; }
    text('event-count','0 dòng'); text('events-status','Chưa tải lịch sử');
    text('alarms-status','Chưa tải alarm');text('ack-status','');
    text('alarms-scope','Chưa có phạm vi');text('active-count','—');
    text('active-empty','');text('history-empty','');
    byId('events-more').disabled=true;byId('events-refresh').disabled=false;byId('alarms-refresh').disabled=false;
}
function syncHistoryRole() {
    byId('event-auth-option').hidden=authUser?.role!=='MANAGER';
    byId('event-auth-option').disabled=authUser?.role!=='MANAGER';
    renderAlarmRows();
}
function historyNavigate(page) {
    historyPage=page;
    if (!authUser) return;
    if (page==='events') loadEvents(false);
    if (page==='alarms') loadAlarms();
    if (page==='history') loadRunHistory();
}
function readEventFilters() {
    const params={};
    for (const [id,key] of [['event-category','category'],['event-type','event_type'],['event-source','source'],['event-run','machine_run_id']]) {
        const value=byId(id).value.trim();if(value)params[key]=value;
    }
    for (const [id,key] of [['event-start','start'],['event-end','end']]) {
        const value=byId(id).value;
        if(value){const date=new Date(value);if(!Number.isFinite(date.getTime()))throw new Error('Thời gian không hợp lệ.');params[key]=date.toISOString();}
    }
    if(params.start && params.end && params.start>params.end)throw new Error('Từ phải trước hoặc bằng Đến.');
    if(params.event_type && !/^[A-Z][A-Z0-9_]{0,79}$/.test(params.event_type))throw new Error('Event type dùng chữ hoa, số và dấu _.');
    if(params.machine_run_id && !/^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(params.machine_run_id))throw new Error('Machine run phải là UUID.');
    return params;
}
function applyEvents(event) {
    event?.preventDefault();
    try { eventFilters=readEventFilters();return loadEvents(false); }
    catch(error){text('events-status',error.message);}
}
function renderEvents() {
    const body=byId('event-rows');body.replaceChildren();
    for(const e of eventRows){
        const row=document.createElement('tr');
        cell(row,timeLabel(e.timestamp));
        cell(row,e.category,e.event_type);
        cell(row,translateEventMessage(e));
        cellBadge(row,historySource(e.source),'info');
        const actorRaw = e.actor_name ?? e.actor_id;
        const actor = actorRaw ? (window.userDisplayName ? window.userDisplayName(actorRaw) : actorRaw) :
            (e.metadata?.flow_id === 'flypick-live' && authUser ? (window.userDisplayName ? window.userDisplayName(authUser.username) : authUser.username) : '—');
        cell(row,actor);
        body.appendChild(row);
    }
    text('event-count',eventRows.length+' dòng');
    byId('events-more').disabled=eventBusy || !eventCursor || eventRows.length>=500;refreshExportButtons();
}
async function loadEvents(more=false) {
    if(!authUser || (more && (eventBusy || !eventCursor || eventRows.length>=500)))return;
    const revision=++eventRevision, generation=authGeneration;
    const params=new URLSearchParams({...eventFilters,limit:'50'});
    if(more)params.set('cursor',eventCursor);
    else {eventRows=[];eventCursor=null;eventExportReady=false;renderEvents();}
    eventBusy=true;byId('events-more').disabled=true;text('events-status','Đang tải event…');
    try{
        const data=await requestJSON('/events?'+params.toString());
        if(revision!==eventRevision || generation!==authGeneration || !authUser)return;
        if(!Array.isArray(data.items) || data.items.length>50 || (data.next_cursor!=null && typeof data.next_cursor!=='string') ||
            data.items.some(e=>!e || typeof e.event_id!=='string' || typeof e.message!=='string'))throw new Error('Event response không hợp lệ.');
        const seen=new Set(eventRows.map(e=>e.event_id));
        eventRows=(more ? [...eventRows,...data.items.filter(e=>!seen.has(e.event_id))] : data.items).slice(0,500);
        eventCursor=data.next_cursor ?? null;eventExportReady=true;
        text('events-status',!eventRows.length ? 'Không có event phù hợp.' : eventRows.length>=500 ?
            'Đã hiển thị 500 dòng. Thu hẹp bộ lọc hoặc Refresh để đọc lại.' : 'Lịch sử immutable • Newest first • Không tự cập nhật khi đang đọc trang.');
        renderEvents();
    }catch(error){
        if(revision!==eventRevision || generation!==authGeneration)return;
        text('events-status','Không tải được event: '+error.message+(more ? ' • Giữ trang đã tải; có thể thử Load more lại.' : ''));
    }finally{
        if(revision===eventRevision){eventBusy=false;renderEvents();}
    }
}
function alarmState(a) {
    const states=['ACTIVE_UNACKNOWLEDGED','ACTIVE_ACKNOWLEDGED','CLEARED_UNACKNOWLEDGED','CLOSED'];
    return states.includes(a.state) ? a.state : 'UNKNOWN';
}
function filterAlarmList(items) {
    if (!alarmFilters.severity && !alarmFilters.start && !alarmFilters.end) return items;
    return items.filter(a => {
        if (alarmFilters.severity && a.severity !== alarmFilters.severity) return false;
        if (alarmFilters.start) {
            const ts = Date.parse(a.raised_at);
            if (Number.isFinite(ts) && ts < Date.parse(alarmFilters.start)) return false;
        }
        if (alarmFilters.end) {
            const ts = Date.parse(a.raised_at);
            if (Number.isFinite(ts) && ts > Date.parse(alarmFilters.end)) return false;
        }
        return true;
    });
}
function renderAlarmRows() {
    const filteredActive = filterAlarmList(alarmActive);
    const filteredHistory = filterAlarmList(alarmHistory);
    for(const [id,rows,active] of [['active-rows',filteredActive,true],['history-rows',filteredHistory,false]]){
        const body=byId(id);if(!body)continue;body.replaceChildren();
        for(const a of rows){
            const row=document.createElement('tr');
            const severity=['CRITICAL','WARNING'].includes(a.severity) ? a.severity : 'UNKNOWN';
            cellBadge(row,severity,severity==='CRITICAL' ? 'critical' : severity==='WARNING' ? 'warning' : 'unknown');
            const state=alarmState(a);
            const stateCell=cellBadge(row,state,state==='ACTIVE_ACKNOWLEDGED' ? 'info' : 'unknown');
            const marker=document.createElement('span');marker.className='cell-secondary';
            const age=(Date.parse(alarmAsOf)-Date.parse(a.last_observed_at))/1000 + Math.max(0,performance.now()-alarmReadAt)/1000;
            const threshold=snapshotData?.current_machine?.stale_after_seconds;
            const quality=a.condition_quality==='KNOWN' && Number.isFinite(age) && age>=0 && Number.isFinite(threshold) && age<=threshold ? 'KNOWN' : 'UNKNOWN';
            marker.textContent=active ? 'Condition '+quality+(a.acknowledged_at ? ' • ACK ≠ CLEAR' : '') : 'CLEARED • Không còn active';
            stateCell.appendChild(marker);
            cell(row,a.code ?? a.alarm_code,a.description);
            cellBadge(row,historySource(a.source),'info');cell(row,timeLabel(a.raised_at));
            cell(row,a.acknowledged_at ? timeLabel(a.acknowledged_at) : null,a.acknowledged_by);
            cell(row,a.machine_run_id);
            if(active){
                const action=document.createElement('td');row.appendChild(action);
                if(authUser?.role==='MANAGER' && !a.acknowledged_at && a.alarm_instance_id && state==='ACTIVE_UNACKNOWLEDGED'){
                    const button=document.createElement('button');button.type='button';button.textContent=ackBusy ? 'Đang ACK…' : 'ACK';
                    button.disabled=ackBusy || alarmBusy;
                    button.addEventListener('click',()=>acknowledgeAlarm(a.alarm_instance_id));
                    action.appendChild(button);
                }else action.textContent=a.acknowledged_at ? 'Đã ACK' : '—';
            }else cell(row,a.cleared_at ? timeLabel(a.cleared_at) : null);
            body.appendChild(row);
        }
    }
}
async function loadAlarms() {
    if(!authUser)return;
    const revision=++alarmRevision,generation=authGeneration;
    const rid=snapshotData?.run?.id;
    const suffix=rid ? '?run_id='+encodeURIComponent(rid) : '';
    alarmExportReady=true;refreshExportButtons();alarmBusy=true;byId('alarms-refresh').disabled=true;text('alarms-status','Đang tải active/history…');renderAlarmRows();
    const start=performance.now();
    try{
        const [active,history]=await Promise.all([requestJSON('/alarms/active'+suffix),requestJSON('/alarms/history'+suffix)]);
        if(revision!==alarmRevision || generation!==authGeneration || !authUser)return;
        if(!Array.isArray(active.items)||!Array.isArray(history.items) || active.items.some(a=>!a || a.cleared_at!=null) ||
            history.items.some(a=>!a) || JSON.stringify(active.alarm_scope)!==JSON.stringify(history.alarm_scope))throw new Error('Alarm response/phạm vi không khớp.');
        alarmActive=active.items;
        alarmHistory=history.items.filter(a=>a.cleared_at!=null);
        alarmReadAt=start; alarmAsOf=active.as_of;alarmExportRun=rid ?? null;alarmExportReady=true;
        text('active-count',alarmActive.length+' active');
        text('active-empty',alarmActive.length ? '' : 'Không có active alarm được lưu trong phạm vi này; không xác nhận máy NORMAL.');
        text('history-empty',(alarmHistory.length ? '' : 'Chưa có cleared alarm trong kết quả. ')+'Chỉ các instance đã CLEAR trong tối đa 100 instance gần nhất của API.');
        text('alarms-scope',active.alarm_scope ? historySource(active.alarm_scope.source)+' • Flow '+(active.alarm_scope.flow_id ?? '—') : 'Chưa có collection/flow');
        text('alarms-status','Đã đọc lúc '+timeLabel(active.as_of)+' • Trạng thái đã lưu, condition có thể UNKNOWN.');
        renderAlarmRows();
    }catch(error){
        if(revision!==alarmRevision || generation!==authGeneration)return;
        alarmActive=[];alarmHistory=[];text('active-count','—');text('alarms-scope','UNKNOWN');
        text('active-empty','Không đọc được active alarms.');text('history-empty','Không đọc được history.');
        text('alarms-status',error.message);renderAlarmRows();
    }finally{
        if(revision===alarmRevision){alarmBusy=false;byId('alarms-refresh').disabled=false;renderAlarmRows();refreshExportButtons();}
    }
}
async function acknowledgeAlarm(id) {
    if(authUser?.role!=='MANAGER' || ackBusy || alarmBusy ||
        !alarmActive.some(a=>a.alarm_instance_id===id && !a.acknowledged_at && a.cleared_at==null))return;
    const generation=authGeneration;
    ackBusy=true;renderAlarmRows();text('ack-status','Đang gửi ACK…');
    try{
        await requestJSON('/alarms/'+encodeURIComponent(id)+'/ack',{method:'POST'});
        if(generation!==authGeneration || !authUser)return;
        text('ack-status','ACK thành công. ACK không CLEAR; đang đọc lại trạng thái từ backend.');
        await loadAlarms();
        loadDashboard();
    }catch(error){if(generation===authGeneration)text('ack-status','ACK chưa được xác nhận: '+error.message+' Có thể thử lại; backend giữ ACK đầu tiên.');}
    finally{ackBusy=false;renderAlarmRows();}
}
function initHistoryUI() {
    byId('events-filter').addEventListener('submit',applyEvents);
    byId('events-refresh').addEventListener('click',()=>loadEvents(false));
    byId('events-more').addEventListener('click',()=>loadEvents(true));
    byId('events-reset').addEventListener('click',()=>{
        for(const id of ['event-start','event-end','event-category','event-type','event-source','event-run'])byId(id).value='';
        eventFilters={};loadEvents(false);
    });
    const af = byId('alarms-filter');
    if (af) {
        af.addEventListener('submit', (ev) => {
            ev.preventDefault();
            alarmFilters = {};
            const sev = byId('alarms-severity')?.value?.trim();
            if (sev) alarmFilters.severity = sev;
            const st = byId('alarms-start')?.value;
            if (st) {
                const d = new Date(st);
                if (Number.isFinite(d.getTime())) alarmFilters.start = d.toISOString();
            }
            const en = byId('alarms-end')?.value;
            if (en) {
                const d = new Date(en);
                if (Number.isFinite(d.getTime())) alarmFilters.end = d.toISOString();
            }
            if (alarmFilters.start && alarmFilters.end && alarmFilters.start > alarmFilters.end) {
                text('alarms-status', 'Thời gian Từ phải trước hoặc bằng Đến.');
                return;
            }
            renderAlarmRows();
        });
    }
    const ar = byId('alarms-reset');
    if (ar) {
        ar.addEventListener('click', () => {
            if (byId('alarms-start')) byId('alarms-start').value = '';
            if (byId('alarms-end')) byId('alarms-end').value = '';
            if (byId('alarms-severity')) byId('alarms-severity').value = '';
            alarmFilters = {};
            renderAlarmRows();
        });
    }
    byId('alarms-refresh').addEventListener('click',()=>loadAlarms());
    setInterval(()=>{if(authUser && historyPage==='alarms' && !alarmBusy && !ackBusy)loadAlarms();},5000);
    setInterval(()=>{if(authUser && historyPage==='alarms')renderAlarmRows();},1000);
}
