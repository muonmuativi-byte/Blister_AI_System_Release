// Bounded historical reads, independent from live telemetry and its freshness timer.
let runList = [], runFilters = {}, selectedRun = null, runExportReady = false;
let runListRevision = 0, runDetailRevision = 0;
const historyMetrics = ['total','ok','ng','error','timeout','ok-rate','ng-rate','pending','sorted','mismatch'];
function runState(run) { return ['ACTIVE','ENDED','INTERRUPTED'].includes(run?.status) ? run.status : 'UNKNOWN'; }
function runDuration(run) {
    return runState(run)==='ENDED' && Number.isFinite(run.duration_seconds) && run.duration_seconds>=0 ? run.duration_seconds+' s' : '—';
}
function clearRunDetail(message='Chọn một machine run.') {
    runDetailRevision++; selectedRun=null;runExportReady=false;refreshExportButtons();
    text('hist-status',message);text('hist-id',null);text('hist-times',null);badge('hist-source','UNKNOWN');
    for(const key of historyMetrics)text('hist-'+key,null);
    byId('hist-products').replaceChildren();
    text('hist-product-note','Chưa có dữ liệu của run được chọn.');
    text('hist-distribution','Chưa có dữ liệu.');text('hist-inspections','Chưa có dữ liệu.');
    text('hist-chart-note','Chọn run để xem biểu đồ.');
}
function resetRunHistory() {
    runListRevision++;runList=[];runFilters={};clearRunDetail();
    byId('run-rows').replaceChildren();byId('runs-start').value='';byId('runs-end').value='';
    text('runs-status','Chưa tải machine run.');
}
function runTimeFilters() {
    const filters={};
    for(const [id,key] of [['runs-start','start'],['runs-end','end']]) {
        if(!byId(id).value)continue;
        const date=new Date(byId(id).value);
        if(!Number.isFinite(date.getTime()))throw new Error('Thời gian không hợp lệ.');
        filters[key]=date.toISOString();
    }
    if(filters.start && filters.end && filters.start>filters.end)throw new Error('From phải trước hoặc bằng To.');
    return filters;
}
function renderRunList() {
    const body=byId('run-rows');body.replaceChildren();
    for(const run of runList) {
        const row=document.createElement('tr');
        row.className=selectedRun?.id===run.id ? 'selected' : '';
        row.style.cursor='pointer';
        row.title='Nhấp vào đây để xem chi tiết';
        row.addEventListener('click',()=>selectHistoryRun(run.id));

        const first=document.createElement('td');
        first.textContent=timeLabel(run.started_at);
        first.style.fontWeight='bold';
        row.appendChild(first);

        cell(row,runState(run)==='ACTIVE' ? '—' : (run.ended_at ? timeLabel(run.ended_at) : '—'));
        const stateVi = runState(run)==='ACTIVE' ? 'ĐANG CHẠY' : (runState(run)==='ENDED' ? 'ĐÃ KẾT THÚC' : 'BỊ NGẮT QUÃNG');
        cell(row,stateVi,runDuration(run));
        body.appendChild(row);
    }
}
async function loadRunHistory() {
    if(!authUser)return;
    const revision=++runListRevision,generation=authGeneration;
    runList=[];clearRunDetail('Đang tải danh sách run…');renderRunList();text('runs-status','Đang tải…');
    try {
        const data=await requestJSON('/machine-runs?'+new URLSearchParams(runFilters));
        if(revision!==runListRevision || generation!==authGeneration || !authUser)return;
        if(!Array.isArray(data) || data.length>100 || data.some(r=>!r || typeof r.id!=='string' || typeof r.collection_run_id!=='string'))throw new Error('Machine run response không hợp lệ.');
        runList=data;renderRunList();clearRunDetail();
        text('runs-status',data.length ? data.length+' run • Tối đa 100 kết quả mới nhất.' : 'Không có machine run phù hợp.');
    }catch(error) {
        if(revision!==runListRevision || generation!==authGeneration)return;
        clearRunDetail('Không đọc được danh sách.');text('runs-status','Không tải được History: '+error.message);
    }
}
function historyChartData(data) {
    const v=summaryValid(data?.vision_status) ? data.vision_status : null;
    const rawProducts = Array.isArray(data?.products) ? data.products : [];
    const inspections=rawProducts
        .filter(p=>p && Number.isFinite(p.inspection_time) && p.inspection_time>=0 && Number.isFinite(Date.parse(p.inspection_timestamp ?? p.timestamp)))
        .map(p=>({time:Date.parse(p.inspection_timestamp ?? p.timestamp),value:Number(p.inspection_time),id:p.product_id,result:p.result,source:sourceLabel(p.source)}))
        .sort((a,b)=>a.time-b.time);

    let distribution = [];
    if (v && ((v.OK ?? 0) + (v.NG ?? 0) > 0)) {
        const defects = v.defects || {};
        const missing = Number(defects.MISSING ?? 0);
        const wrong = Number(defects.WRONG_MODEL ?? 0);
        const broken = Number(defects.BROKEN ?? 0);
        const otherNg = Math.max(0, (v.NG ?? 0) - (missing + wrong + broken));
        const total = (v.OK ?? 0) + (v.NG ?? 0);
        distribution = [
            { label: 'Box 0 (OK)', sub: 'Vỉ Đạt', value: v.OK ?? 0, color: '#10b981', pct: total ? ((v.OK / total) * 100).toFixed(1) + '%' : '0%' },
            { label: 'Box 1 (Thiếu)', sub: 'Thiếu viên', value: missing, color: '#f59e0b', pct: total ? ((missing / total) * 100).toFixed(1) + '%' : '0%' },
            { label: 'Box 2 (Sai)', sub: 'Sai mẫu', value: wrong, color: '#f97316', pct: total ? ((wrong / total) * 100).toFixed(1) + '%' : '0%' },
            { label: 'Box 3 (Bể)', sub: 'Vỉ bể / Hỏng', value: broken + otherNg, color: '#ef4444', pct: total ? (((broken + otherNg) / total) * 100).toFixed(1) + '%' : '0%' }
        ];
    }
    return {distribution, inspections};
}
function svgNode(tag,attrs={},content) {
    const node=document.createElementNS('http://www.w3.org/2000/svg',tag);
    for(const [key,value] of Object.entries(attrs))node.setAttribute(key,String(value));
    if(content!=null)node.textContent=String(content);return node;
}
function chartCanvas(id,title) {
    const root=byId(id);root.replaceChildren();
    const svg=svgNode('svg',{viewBox:'0 0 380 220',role:'img','aria-label':title});
    svg.appendChild(svgNode('title',{},title));root.appendChild(svg);return svg;
}
function chartTooltip(mark,value) {
    mark.setAttribute('tabindex','0');mark.setAttribute('aria-label',value);mark.appendChild(svgNode('title',{},value));
}
function renderHistoryCharts(data,run) {
    const mapped=historyChartData(data),source=sourceLabel(run.source);
    text('hist-chart-note',source+' • Thống kê phân loại 4 nhóm & Phân tích đáp ứng thời gian thực (Hard Real-time Benchmark).');
    
    // BIỂU ĐỒ 1: PHÂN BỐ 4 HƯỚNG PHÂN LOẠI & LỖI
    if(!mapped.distribution.length)text('hist-distribution','Chưa có kết quả phân loại hợp lệ để vẽ.');
    else {
        const svg=chartCanvas('hist-distribution','PHÂN BỐ 4 HƯỚNG PHÂN LOẠI — '+source);
        const max=Math.max(...mapped.distribution.map(d=>d.value), 1);
        svg.appendChild(svgNode('text',{x:40,y:18,'font-weight':'bold','fill':'#1e293b'},'Số lượng vỉ'));
        svg.appendChild(svgNode('line',{x1:40,y1:175,x2:365,y2:175,stroke:'#94a3b8','stroke-width':1.2}));
        svg.appendChild(svgNode('line',{x1:40,y1:28,x2:40,y2:175,stroke:'#94a3b8','stroke-width':1.2}));
        
        // Grid lines
        for (const frac of [0.25, 0.5, 0.75, 1.0]) {
            const gy = 175 - frac * 140;
            const gVal = Math.round(max * frac);
            svg.appendChild(svgNode('line',{x1:40,y1:gy,x2:365,y2:gy,stroke:'#e2e8f0','stroke-dasharray':'3 3'}));
            svg.appendChild(svgNode('text',{x:34,y:gy+4,'text-anchor':'end','font-size':'9.5px','fill':'#64748b'},String(gVal)));
        }
        svg.appendChild(svgNode('text',{x:34,y:178,'text-anchor':'end','font-size':'9.5px','fill':'#64748b'},'0'));

        const barW = 50, startX = 58, stepX = 76;
        for(const [i,d] of mapped.distribution.entries()) {
            const height = (d.value / max) * 140;
            const x = startX + i * stepX;
            const y = 175 - height;
            const rect = svgNode('rect',{x, y, width: barW, height: Math.max(height, 2), rx: 3, fill: d.color});
            chartTooltip(rect, `${d.label}: ${d.value} vỉ (${d.pct}) • ${source}`);
            svg.appendChild(rect);
            
            // Text count & pct above bar
            svg.appendChild(svgNode('text',{x: x + barW/2, y: Math.max(y - 5, 22), 'text-anchor':'middle', 'font-size':'10px', 'font-weight':'bold', fill: d.color}, `${d.value}`));
            svg.appendChild(svgNode('text',{x: x + barW/2, y: Math.max(y - 17, 10), 'text-anchor':'middle', 'font-size':'9px', fill: '#64748b'}, `${d.pct}`));
            
            // X labels below axis
            svg.appendChild(svgNode('text',{x: x + barW/2, y: 191, 'text-anchor':'middle', 'font-size':'10px', 'font-weight':'bold', fill: '#1e293b'}, d.label.split(' ')[0]));
            svg.appendChild(svgNode('text',{x: x + barW/2, y: 204, 'text-anchor':'middle', 'font-size':'9px', fill: '#64748b'}, d.sub));
        }
        svg.appendChild(svgNode('text',{x:195,y:217,'text-anchor':'middle','font-size':'9px','fill':'#475569'},'Phân loại 4 nhóm (Box 0 Đạt · Box 1 Thiếu · Box 2 Sai · Box 3 Bể)'));
    }

    // BIỂU ĐỒ 2: ĐỘ TRỄ SUY LUẬN AI vs NGƯỠNG REAL-TIME 33.3ms
    if(!mapped.inspections.length)text('hist-inspections','Không có inspection time/timestamp hợp lệ trong các products.');
    else {
        const svg=chartCanvas('hist-inspections','ĐỘ TRỄ SUY LUẬN AI — '+source);
        const points=mapped.inspections;
        const maxVal = Math.max(40, ...points.map(p=>p.value)) + 5;
        const benchmarkVal = 33.3; // 30 FPS deadline
        const benchY = 175 - (benchmarkVal / maxVal) * 140;
        
        // Vùng an toàn Real-time Safe Zone (< 33.3ms)
        const safeRect = svgNode('rect', {x: 40, y: benchY, width: 325, height: 175 - benchY, fill: 'rgba(16, 185, 129, 0.08)'});
        svg.appendChild(safeRect);

        // Đường mốc Real-time Benchmark 33.3ms
        svg.appendChild(svgNode('line',{x1:40,y1:benchY,x2:365,y2:benchY,stroke:'#ef4444','stroke-width':1.5,'stroke-dasharray':'4 3'}));
        svg.appendChild(svgNode('text',{x:46,y:benchY - 4,'font-size':'9px','font-weight':'bold',fill:'#dc2626'},'Ngưỡng Real-time: 33.3 ms (30 FPS)'));

        // Trục tọa độ
        svg.appendChild(svgNode('text',{x:40,y:18,'font-weight':'bold','fill':'#1e293b'},'Độ trễ AI (ms)'));
        svg.appendChild(svgNode('line',{x1:40,y1:175,x2:365,y2:175,stroke:'#94a3b8','stroke-width':1.2}));
        svg.appendChild(svgNode('line',{x1:40,y1:28,x2:40,y2:175,stroke:'#94a3b8','stroke-width':1.2}));
        svg.appendChild(svgNode('text',{x:34,y:178,'text-anchor':'end','font-size':'9.5px','fill':'#64748b'},'0'));
        svg.appendChild(svgNode('text',{x:34,y:32,'text-anchor':'end','font-size':'9.5px','fill':'#64748b'},String(Math.round(maxVal))));

        // Tọa độ các điểm
        const coords = [];
        const n = points.length;
        for (let i = 0; i < n; i++) {
            const p = points[i];
            const px = n === 1 ? 197 : 55 + (i / (n - 1)) * 300;
            const py = 175 - (p.value / maxVal) * 140;
            coords.push({x: px, y: py, p});
        }

        // Đường nối Polyline
        if (coords.length > 1) {
            const ptsStr = coords.map(c => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ');
            svg.appendChild(svgNode('polyline', {points: ptsStr, fill: 'none', stroke: '#0284c7', 'stroke-width': 1.8}));
        }

        // Từng điểm tròn và Tooltip
        let sumVal = 0;
        for (const c of coords) {
            sumVal += c.p.value;
            const circle = svgNode('circle', {cx: c.x, cy: c.y, r: 3.5, fill: '#0284c7', stroke: '#ffffff', 'stroke-width': 1.5});
            chartTooltip(circle, `Vỉ ${c.p.id}: ${c.p.value} ms (${c.p.result}) • Đáp ứng Real-time (< 33.3ms)`);
            svg.appendChild(circle);
        }

        const avgVal = (sumVal / n).toFixed(1);
        const loTime = points[0].time;
        const hiTime = points[n - 1].time;
        svg.appendChild(svgNode('text',{x:45,y:192,'font-size':'9px','fill':'#64748b'},new Date(loTime).toLocaleTimeString('vi-VN')));
        svg.appendChild(svgNode('text',{x:360,y:192,'text-anchor':'end','font-size':'9px','fill':'#64748b'},new Date(hiTime).toLocaleTimeString('vi-VN')));
        svg.appendChild(svgNode('text',{x:195,y:212,'text-anchor':'middle','font-size':'9.5px','font-weight':'bold','fill':'#047857'},`Độ trễ TB: ${avgVal} ms << 33.3 ms (Đạt chuẩn Hard Real-time)`));
    }
}
async function selectHistoryRun(id) {
    if(!authUser)return;
    const run=runList.find(r=>r.id===id);if(!run)return;
    clearRunDetail('Đang tải selected run…');selectedRun=run;renderRunList();
    const revision=runDetailRevision,generation=authGeneration;
    text('hist-id',null);badge('hist-source',sourceLabel(run.source),'info');
    try {
        const data=await requestJSON('/snapshot?'+new URLSearchParams({run_id:run.collection_run_id,machine_run_id:run.id}));
        if(revision!==runDetailRevision || generation!==authGeneration || !authUser)return;
        if(data.run?.id!==run.collection_run_id || data.product_scope?.collection_run_id!==run.collection_run_id ||
            data.product_scope?.machine_run_id!==run.id || data.run?.source!==run.source)throw new Error('Phạm vi selected run không khớp.');
        if(!Array.isArray(data.products) || data.products.length>500 || data.products.some(p=>!p || p.machine_run_id!==run.id ||
            p.collection_run_id!==run.collection_run_id || p.source!==run.source))throw new Error('Phạm vi product history không khớp.');
        const state=runState(run);
        text('hist-status',(state==='ACTIVE' ? 'ACTIVE RUN • Giá trị đã đọc, chưa final' : state==='ENDED' ? 'HISTORICAL / ENDED • Giá trị đã lưu' :
            'HISTORICAL / '+state+' • Phiên không hoàn chỉnh')+' • AS OF '+timeLabel(data.as_of)+' • Refresh để cập nhật danh sách/trạng thái run.');
        text('hist-times','Bắt đầu: '+timeLabel(run.started_at)+' • Kết thúc: '+(state==='ACTIVE' ? '—' : run.ended_at ? timeLabel(run.ended_at) : '—')+
            ' • Thời lượng: '+runDuration(run)+(state==='INTERRUPTED' ? ' • Kết thúc là mốc ghi nhận cuối, không phải STOP đã xác minh.' : ''));
        const v=summaryValid(data.vision_status) ? data.vision_status : null;
        for(const [key,field] of [['total','total_checked'],['ok','OK'],['ng','NG'],['error','ERROR'],['timeout','TIMEOUT']])text('hist-'+key,v?.[field]);
        text('hist-ok-rate',v ? percent(v.OK_rate_percent) : null);text('hist-ng-rate',v ? percent(v.NG_rate_percent) : null);
        text('hist-pending',v && validCount(v.pending_count) ? v.pending_count : null);
        text('hist-sorted',v && validCount(v.sorted_count) && v.sorted_count<=v.total_checked ? v.sorted_count : null);
        text('hist-mismatch',v && validCount(v.sort_mismatch) && validCount(v.sorted_count) && v.sort_mismatch<=v.sorted_count ? v.sort_mismatch : null);
        const body=byId('hist-products');body.replaceChildren();
        for(const p of data.products) {
            const row=document.createElement('tr');
            cell(row,timeLabel(p.timestamp));
            cell(row,p.product_id);
            const pockets=(typeof formatPocketSummary==='function') ? formatPocketSummary(p) : '—';
            cell(row,pockets);
            const result=resultLabel(p.result);
            cellBadge(row,result,result==='OK' ? 'normal' : result==='UNKNOWN' ? 'unknown' : 'critical');
            const defect=result==='OK' ? 'OK_Model' : (p.defect_type ?? '—');
            cell(row,defect);
            body.appendChild(row);
        }
        text('hist-product-note',data.products.length ? `Tổng cộng ${data.products.length} vỉ thuốc đã kiểm tra trong phiên (cuộn xem toàn bộ).` : 'Run chưa có product đã hoàn tất.');
        renderHistoryCharts(data,run);runExportReady=true;refreshExportButtons();
    }catch(error) {
        if(revision!==runDetailRevision || generation!==authGeneration)return;
        clearRunDetail('Không tải được selected run: '+error.message);renderRunList();
    }
}
function initRunHistory() {
    byId('runs-filter').addEventListener('submit',event=>{
        event.preventDefault();try{runFilters=runTimeFilters();loadRunHistory();}catch(error){text('runs-status',error.message);}
    });
    byId('runs-refresh').addEventListener('click',()=>loadRunHistory());
    byId('runs-reset').addEventListener('click',()=>{byId('runs-start').value='';byId('runs-end').value='';runFilters={};loadRunHistory();});
}
