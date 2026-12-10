// Download backend-generated workbooks; no data is assembled from DOM rows.
const exportJobs=new Map();
let exportRevision=0;
function exportScope(kind) {
    if(kind==='history')return runExportReady && selectedRun ? {machine_run_id:selectedRun.id} : null;
    if(kind==='events')return eventExportReady && !eventBusy ? {...eventFilters} : null;
    if(kind==='alarms')return alarmExportReady && !alarmBusy ? (alarmExportRun ? {run_id:alarmExportRun} : {}) : null;
    return null;
}
function refreshExportButtons() {
    for(const kind of ['history','events','alarms']) {
        const button=byId(kind+'-export');button.disabled=!authUser || !exportScope(kind) || exportJobs.has(kind);
        button.textContent=exportJobs.has(kind) ? 'Đang xuất…' : 'Xuất Excel';
    }
}
function resetExportUI() {
    exportRevision++;
    for(const controller of exportJobs.values())controller.abort();
    exportJobs.clear();
    for(const kind of ['history','events','alarms'])text(kind+'-export-status','');
}
function responseFilename(header,kind) {
    const match=/filename="([A-Za-z0-9_.-]+\.xlsx)"/.exec(header || '');
    return match ? match[1] : 'Blister_'+kind+'.xlsx';
}
async function downloadReport(kind) {
    const scope=exportScope(kind);
    if(!authUser || !scope || exportJobs.has(kind))return;
    const generation=authGeneration,revision=exportRevision,role=authUser.role;
    const signature=JSON.stringify(scope),controller=new AbortController();
    exportJobs.set(kind,controller);refreshExportButtons();text(kind+'-export-status','Đang tạo workbook từ backend…');
    const timer=setTimeout(()=>controller.abort(),120000);
    const current=()=>generation===authGeneration && revision===exportRevision && authUser?.role===role;
    try {
        const response=await fetch('/exports/'+kind+'.xlsx?'+new URLSearchParams(scope),{
            credentials:'same-origin',headers:{'X-SCADA-Request':'1'},signal:controller.signal});
        if(!current())return;
        if(response.status===401){showLogin('Phiên đã hết hạn. Vui lòng đăng nhập lại.');return;}
        if(!response.ok) {
            const data=await response.json();
            throw new Error(response.status===403 ? 'Bạn không có quyền export.' : data?.detail || data?.error?.message || 'Không tạo được workbook.');
        }
        if(!response.headers.get('content-type')?.startsWith('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'))throw new Error('Response không phải workbook Excel.');
        const blob=await response.blob();
        if(!current())return;
        if(signature!==JSON.stringify(exportScope(kind)))throw new Error('Phạm vi đang xem đã thay đổi; hãy export lại.');
        const url=URL.createObjectURL(blob),link=document.createElement('a');
        link.href=url;link.download=responseFilename(response.headers.get('content-disposition'),kind);
        document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
        text(kind+'-export-status','Đã tải '+link.download);
    }catch(error) {
        if(current())text(kind+'-export-status',error.name==='AbortError' ? 'Export hết thời gian chờ. Hãy thử lại.' : error.message);
    }finally {
        clearTimeout(timer);
        if(exportJobs.get(kind)===controller)exportJobs.delete(kind);
        refreshExportButtons();
    }
}
function initExports() {
    for(const kind of ['history','events','alarms'])byId(kind+'-export').addEventListener('click',()=>downloadReport(kind));
    refreshExportButtons();
}
