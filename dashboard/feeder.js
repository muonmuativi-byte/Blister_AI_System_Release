// Independent Web SCADA module for the ESP32-S3 WiFi LAN blister feeder.
let feederStatusData = null;
let feederReadBusy = false;
let feederActionBusy = false;
let feederConfigDirty = false;
let feederConnDirty = false;
let feederProfilesDirty = false;
const feederProfileInputs = new Map();

const FEEDER_PRESETS = [
    { id: 'feeder-preset-600', pps: 600, period: 1667 },
    { id: 'feeder-preset-700', pps: 700, period: 1429 },
    { id: 'feeder-preset-833', pps: 833, period: 1200 },
    { id: 'feeder-preset-900', pps: 900, period: 1111 },
    { id: 'feeder-preset-1000', pps: 1000, period: 1000 },
    { id: 'feeder-preset-1100', pps: 1100, period: 909 }
];

function feederBadgeTone(state, connected) {
    if (!connected) return 'unknown';
    if (state === 'RUN') return 'run';
    if (state === 'STOPPING') return 'warning';
    if (state === 'STOP') return 'critical';
    return 'info';
}

function feederResetView(notice = 'Chưa có dữ liệu từ cơ cấu cấp thuốc.') {
    feederStatusData = null;
    feederConfigDirty = false;
    feederConnDirty = false;
    badge('feeder-home-badge', 'CHƯA KẾT NỐI', 'unknown');
    badge('feeder-source-badge', 'UNKNOWN', 'unknown');
    badge('feeder-conn-badge', 'NO_DEVICE', 'unknown');
    text('feeder-home-phase', '—');
    text('feeder-home-cycles', '—');
    text('feeder-home-pps', '—');
    text('feeder-home-interlock', 'CHỜ KẾT NỐI');
    text('feeder-page-state', 'CHƯA KẾT NỐI');
    text('feeder-page-phase', '—');
    text('feeder-page-cycles', '—');
    text('feeder-page-total-pulses', '—');
    text('feeder-page-pps', '—');
    text('feeder-page-stop-reason', '—');
    text('feeder-page-gpio7', '—');
    text('feeder-page-gpio8', '—');
    text('feeder-progress-text', '0 / — xung');
    if (byId('feeder-progress-fill')) byId('feeder-progress-fill').style.width = '0%';
    text('feeder-conn-ip', '—');
    text('feeder-conn-wifi', '—');
    text('feeder-conn-age', '—');
    text('feeder-conn-fw', '—');
    text('feeder-spacing-belt', '—');
    text('feeder-spacing-robot', '—');
    text('feeder-spacing-cycle', '—');
    text('feeder-spacing-rate', '—');
    text('feeder-spacing-pitch', '—');
    text('feeder-sync-combo', '—');
    badge('feeder-spacing-badge', 'UNKNOWN', 'unknown');
    badge('feeder-sync-state-badge', 'CHỜ ĐỒNG BỘ', 'unknown');
    text('feeder-spacing-note', 'Chưa có dữ liệu tính toán.');
    text('feeder-interlock-banner', notice);
    feederProfilesDirty = false;
    feederProfileInputs.clear();
    if (byId('feeder-speed-profile-rows')) byId('feeder-speed-profile-rows').replaceChildren();
    if (byId('feeder-event-rows')) byId('feeder-event-rows').replaceChildren();
    if (byId('btn-feeder-apply-active-profile')) byId('btn-feeder-apply-active-profile').disabled = true;
    if (byId('btn-feeder-start')) byId('btn-feeder-start').disabled = true;
    if (byId('btn-feeder-stop')) byId('btn-feeder-stop').disabled = true;
    if (byId('btn-feeder-reset')) byId('btn-feeder-reset').disabled = true;
    if (byId('btn-feeder-stop-mode')) byId('btn-feeder-stop-mode').disabled = true;
    if (byId('btn-feeder-page-start')) byId('btn-feeder-page-start').disabled = true;
    if (byId('btn-feeder-page-stop')) byId('btn-feeder-page-stop').disabled = true;
    if (byId('btn-feeder-page-reset')) byId('btn-feeder-page-reset').disabled = true;
    if (byId('btn-feeder-reboot')) byId('btn-feeder-reboot').disabled = true;
}

function renderFeederEvents(events) {
    const body = byId('feeder-event-rows');
    if (!body) return;
    body.replaceChildren();
    if (!Array.isArray(events) || !events.length) {
        const row = document.createElement('tr');
        const cell = document.createElement('td');
        cell.setAttribute('colspan', '4');
        cell.textContent = 'Chưa có sự kiện cấp thuốc được ghi nhận.';
        row.appendChild(cell);
        body.appendChild(row);
        return;
    }
    for (const item of events.slice(0, 20)) {
        const row = document.createElement('tr');
        const cols = [
            timeLabel(item.timestamp_utc),
            item.type || 'EVENT',
            item.message || '—',
            item.actor || 'SYSTEM'
        ];
        cols.forEach((val, idx) => {
            const td = document.createElement('td');
            td.textContent = String(val);
            if (idx === 1 && item.level === 'CRITICAL') td.className = 'ng';
            else if (idx === 1 && item.level === 'WARNING') td.className = 'warning';
            row.appendChild(td);
        });
        body.appendChild(row);
    }
}

function renderFeederSpeedProfiles(profiles) {
    const body = byId('feeder-speed-profile-rows');
    if (!body || feederProfilesDirty) return;
    body.replaceChildren();
    feederProfileInputs.clear();
    if (!Array.isArray(profiles) || !profiles.length) {
        const row = document.createElement('tr');
        const cell = document.createElement('td');
        cell.setAttribute('colspan', '4');
        cell.textContent = 'Chưa có bảng tốc độ cấp theo tổ hợp.';
        row.appendChild(cell);
        body.appendChild(row);
        return;
    }
    for (const item of profiles) {
        const row = document.createElement('tr');
        if (item.is_active) row.className = 'feeder-profile-active-row';

        const tdCombo = document.createElement('td');
        tdCombo.className = 'mono';
        const beltLbl = item.belt_speed_mm_min || '—';
        const robLbl = item.robot_speed_mm_min ? `${Math.round(item.robot_speed_mm_min / 1000)}k` : '—';
        tdCombo.textContent = item.is_active ? `▶ ${beltLbl} × ${robLbl}` : `${beltLbl} × ${robLbl}`;
        row.appendChild(tdCombo);

        const tdPeriod = document.createElement('td');
        const inpPeriod = document.createElement('input');
        inpPeriod.type = 'number';
        inpPeriod.min = '200';
        inpPeriod.max = '10000';
        inpPeriod.step = '10';
        inpPeriod.className = 'feeder-prof-input';
        inpPeriod.value = String(item.step_period_us);
        inpPeriod.addEventListener('input', () => { feederProfilesDirty = true; });
        tdPeriod.appendChild(inpPeriod);
        row.appendChild(tdPeriod);

        const tdGap = document.createElement('td');
        const inpGap = document.createElement('input');
        inpGap.type = 'number';
        inpGap.min = '0';
        inpGap.max = '10000';
        inpGap.step = '20';
        inpGap.className = 'feeder-prof-input';
        inpGap.value = String(item.cycle_gap_ms);
        inpGap.addEventListener('input', () => { feederProfilesDirty = true; });
        tdGap.appendChild(inpGap);
        row.appendChild(tdGap);

        const tdInfo = document.createElement('td');
        tdInfo.className = 'mono';
        const cycTxt = item.cycle_time_s != null ? `${Number(item.cycle_time_s).toFixed(2)}s` : '—';
        const pitchTxt = item.estimated_pitch_mm != null ? `${Math.round(item.estimated_pitch_mm)}mm` : '—';
        tdInfo.textContent = `${cycTxt} • ${pitchTxt}`;
        row.appendChild(tdInfo);

        feederProfileInputs.set(item.combo, { period: inpPeriod, gap: inpGap });
        body.appendChild(row);
    }
}

function updateFeederPresetHighlight(currentPeriodUs) {
    const targetPps = currentPeriodUs > 0 ? Math.round(1000000 / currentPeriodUs) : 0;
    for (const preset of FEEDER_PRESETS) {
        const btn = byId(preset.id);
        if (!btn) continue;
        const active = Math.abs(preset.period - currentPeriodUs) <= 5 || Math.abs(preset.pps - targetPps) <= 5;
        btn.className = active ? 'preset-btn active' : 'preset-btn';
    }
}

function renderFeederStatus(data) {
    feederStatusData = data;
    if (!data || typeof data !== 'object') {
        feederResetView('Không đọc được trạng thái từ API /feeder-control/status.');
        return;
    }

    const connStatus = data.connection_status || 'NO_DEVICE';
    const connected = connStatus === 'CONNECTED';
    const tel = connected && data.telemetry ? data.telemetry : null;
    const interlock = data.interlock || {};
    const spacing = data.spacing_metrics || {};

    badge('feeder-source-badge', data.source === 'REAL' ? 'REAL' : 'UNKNOWN', data.source === 'REAL' ? 'info' : 'unknown');
    badge('feeder-conn-badge', connStatus, connected ? 'run' : (connStatus === 'DISCONNECTED' ? 'critical' : 'unknown'));

    const stateStr = tel ? (tel.state || 'IDLE') : (connStatus === 'DISCONNECTED' ? 'MẤT KẾT NỐI' : 'CHƯA KẾT NỐI');
    const homeLabel = !connected
        ? stateStr
        : (tel.state === 'RUN' ? 'ĐANG CẤP (RUN)' :
           tel.state === 'STOPPING' ? 'DỪNG CHU KỲ' :
           tel.state === 'STOP' ? 'ĐÃ DỪNG (STOP)' :
           (!interlock.feeder_start_allowed ? 'CHỜ PHÂN LOẠI' : 'SẴN SÀNG (IDLE)'));
    const homeTone = !connected ? 'unknown' : (!interlock.feeder_start_allowed && tel.state !== 'RUN' ? 'warning' : feederBadgeTone(tel.state, true));
    badge('feeder-home-badge', homeLabel, homeTone);

    text('feeder-home-phase', tel ? tel.phase : '—');
    text('feeder-home-cycles', tel ? `${tel.completed_cycles} vỉ` : '—');
    text('feeder-home-pps', tel ? `${tel.measured_pps} p/s` : '—');
    if (!connected) {
        text('feeder-home-interlock', 'MẤT KẾT NỐI');
    } else if (interlock.sorter_running) {
        text('feeder-home-interlock', 'MỞ KHÓA (PL RUN)');
    } else {
        text('feeder-home-interlock', 'KHÓA (PL STOP)');
    }

    const canStart = Boolean(connected && interlock.feeder_start_allowed && !feederActionBusy);
    const canOperate = Boolean(connected && !feederActionBusy);
    if (byId('btn-feeder-start')) byId('btn-feeder-start').disabled = !canStart;
    if (byId('btn-feeder-stop')) byId('btn-feeder-stop').disabled = !canOperate;
    if (byId('btn-feeder-reset')) byId('btn-feeder-reset').disabled = !canOperate;
    if (byId('btn-feeder-stop-mode')) {
        byId('btn-feeder-stop-mode').disabled = !canOperate;
        const fullCycle = tel ? Boolean(tel.stop_after_full_cycle) : true;
        text('btn-feeder-stop-mode', fullCycle ? 'Dừng: Hết chu kỳ' : 'Dừng: Ngay lập tức');
    }

    if (byId('btn-feeder-page-start')) byId('btn-feeder-page-start').disabled = !canStart;
    if (byId('btn-feeder-page-stop')) byId('btn-feeder-page-stop').disabled = !canOperate;
    if (byId('btn-feeder-page-reset')) byId('btn-feeder-page-reset').disabled = !canOperate;
    if (byId('btn-feeder-reboot')) byId('btn-feeder-reboot').disabled = !canOperate;

    const bannerEl = byId('feeder-interlock-banner');
    if (!connected) {
        text('feeder-interlock-banner', data.last_error || 'Chưa kết nối tới ESP32-S3 qua WiFi LAN.');
        if (bannerEl) bannerEl.className = 'feeder-interlock-banner warn';
    } else if (!interlock.feeder_start_allowed) {
        text('feeder-interlock-banner', interlock.block_reason || 'Phải bật AUTO Hệ thống Phân loại trước khi bật Cơ cấu Cấp thuốc.');
        if (bannerEl) bannerEl.className = 'feeder-interlock-banner warn';
    } else {
        text('feeder-interlock-banner', 'Liên động an toàn ĐÃ MỞ KHÓA: Hệ thống Phân loại đang RUN, cho phép bật Cơ cấu Cấp thuốc.');
        if (bannerEl) bannerEl.className = 'feeder-interlock-banner ok';
    }

    text('feeder-page-state', stateStr);
    text('feeder-page-phase', tel ? tel.phase : '—');
    text('feeder-page-cycles', tel ? `${tel.completed_cycles} vỉ` : '—');
    text('feeder-page-total-pulses', tel ? Number(tel.total_pulses).toLocaleString('en-US') : '—');
    text('feeder-page-pps', tel ? `${tel.measured_pps} / ${tel.target_pps} p/s` : '—');
    text('feeder-page-stop-reason', tel ? tel.stop_reason : '—');
    text('feeder-page-gpio7', tel ? (tel.gpio7_low ? 'ĐANG NHẤN (LOW)' : 'NHẢ (HIGH)') : '—');
    text('feeder-page-gpio8', tel ? `${tel.gpio8_low ? 'NHẤN (LOW)' : 'NHẢ (HIGH)'} • Nhiễu: ${tel.noise_count}` : '—');

    const stroke = tel ? tel.stroke_pulses : 0;
    const target = tel ? Math.max(1, tel.pulses_per_stroke) : 1200;
    const pct = tel ? Math.min(100, Math.round((stroke / target) * 100)) : 0;
    text('feeder-progress-text', tel ? `${stroke} / ${tel.pulses_per_stroke} xung (${pct}%)` : '0 / — xung');
    if (byId('feeder-progress-fill')) byId('feeder-progress-fill').style.width = `${pct}%`;

    text('feeder-conn-ip', data.device_ip ? `${data.device_ip}:${data.port || 80}` : 'Chưa phát hiện');
    text('feeder-conn-wifi', tel && tel.wifi_connected ? `${tel.wifi_ssid} (${tel.wifi_rssi} dBm)` : (connected ? 'LAN' : 'Chưa kết nối'));
    text('feeder-conn-age', data.age_seconds != null ? `${data.age_seconds} s` : '—');
    text('feeder-conn-fw', tel ? tel.firmware_version : '—');

    text('feeder-spacing-belt', spacing.belt_speed_mm_min != null ? `${spacing.belt_speed_mm_min} mm/min` : 'CHƯA ĐỌC ĐƯỢC');
    text('feeder-spacing-robot', spacing.robot_speed_mm_min != null ? `${Number(spacing.robot_speed_mm_min).toLocaleString('en-US')} mm/min` : 'CHƯA ĐỌC ĐƯỢC');
    text('feeder-spacing-cycle', spacing.cycle_time_s != null ? `${spacing.cycle_time_s.toFixed(2)} s / vỉ` : '—');
    text('feeder-spacing-rate', spacing.rate_per_min != null ? `${spacing.rate_per_min.toFixed(1)} vỉ / phút` : '—');
    text('feeder-spacing-pitch', spacing.estimated_pitch_mm != null ? `${spacing.estimated_pitch_mm.toFixed(1)} mm` : '—');
    const speedSync = data.speed_sync || {};
    text('feeder-sync-combo', speedSync.active_combo || 'CHƯA XÁC ĐỊNH');
    const assess = spacing.pitch_assessment || 'UNKNOWN';
    badge('feeder-spacing-badge', assess === 'OK' ? 'ĐẠT CHUẨN' : (assess === 'TOO_CLOSE' ? 'SÁT VỈ (CẢNH BÁO)' : 'UNKNOWN'),
        assess === 'OK' ? 'run' : (assess === 'TOO_CLOSE' ? 'warning' : 'unknown'));
    text('feeder-spacing-note', spacing.assessment_note || '—');

    if (byId('feeder-chk-autosync')) byId('feeder-chk-autosync').checked = Boolean(data.auto_sync_speed);
    if (!connected) {
        badge('feeder-sync-state-badge', 'CHỜ ESP32', 'unknown');
    } else if (!speedSync.active_combo) {
        badge('feeder-sync-state-badge', 'CHỜ D58/D320', 'unknown');
    } else if (speedSync.in_sync === true) {
        badge('feeder-sync-state-badge', 'ĐÃ ĐỒNG BỘ', 'run');
    } else {
        badge('feeder-sync-state-badge', data.auto_sync_speed ? 'CHỜ ÁP DỤNG' : 'ĐANG TÙY CHỈNH TAY', 'warning');
    }
    const canApplyProfile = Boolean(connected && speedSync.active_combo && (!tel || tel.state !== 'RUN') && !feederActionBusy);
    if (byId('btn-feeder-apply-active-profile')) byId('btn-feeder-apply-active-profile').disabled = !canApplyProfile;
    renderFeederSpeedProfiles(data.speed_profiles);

    if (tel && !feederConfigDirty) {
        if (byId('feeder-input-pulses')) byId('feeder-input-pulses').value = String(tel.pulses_per_stroke);
        if (byId('feeder-input-period')) byId('feeder-input-period').value = String(tel.step_period_us);
        if (byId('feeder-input-turn-pause')) byId('feeder-input-turn-pause').value = String(tel.turn_pause_ms);
        if (byId('feeder-input-cycle-gap')) byId('feeder-input-cycle-gap').value = String(tel.cycle_gap_ms);
        if (byId('feeder-select-stop-mode')) byId('feeder-select-stop-mode').value = tel.stop_after_full_cycle ? 'true' : 'false';
        if (byId('feeder-input-hb-timeout')) byId('feeder-input-hb-timeout').value = String(tel.heartbeat_timeout_ms || 5000);
        updateFeederPresetHighlight(tel.step_period_us);
    }
    if (tel && !feederConnDirty) {
        if (byId('feeder-wifi1-ssid') && tel.wifi_slot1_ssid) byId('feeder-wifi1-ssid').value = tel.wifi_slot1_ssid;
        if (byId('feeder-wifi2-ssid') && tel.wifi_slot2_ssid) byId('feeder-wifi2-ssid').value = tel.wifi_slot2_ssid;
    }
    if (!feederConnDirty) {
        if (byId('feeder-chk-autodiscover')) byId('feeder-chk-autodiscover').checked = Boolean(data.auto_discover);
        if (byId('feeder-input-manual-ip')) byId('feeder-input-manual-ip').value = data.manual_ip || '';
        if (byId('feeder-input-port')) byId('feeder-input-port').value = String(data.port || 80);
    }

    renderFeederEvents(data.events);
}

async function loadFeederStatus() {
    if (!authUser || feederReadBusy) return;
    feederReadBusy = true;
    const generation = authGeneration;
    try {
        const data = await requestJSON('/feeder-control/status', {}, 5000);
        if (generation === authGeneration) renderFeederStatus(data);
    } catch (_) {
        if (generation === authGeneration) renderFeederStatus(null);
    } finally {
        feederReadBusy = false;
    }
}

async function runFeederAction(path, bodyObj = null) {
    if (!authUser) {
        text('feeder-action-message', 'Bạn cần đăng nhập để thao tác cơ cấu cấp thuốc.');
        return;
    }
    if (feederActionBusy) return;
    feederActionBusy = true;
    renderFeederStatus(feederStatusData);
    try {
        const opts = { method: 'POST' };
        if (bodyObj !== null) {
            opts.headers = { 'Content-Type': 'application/json' };
            opts.body = JSON.stringify(bodyObj);
        }
        const res = await requestJSON(path, opts, 6000);
        if (res?.detail) {
            text('page-message', res.detail);
            text('feeder-action-message', res.detail);
        }
        if (res?.feeder) {
            feederConfigDirty = false;
            feederConnDirty = false;
            feederProfilesDirty = false;
            renderFeederStatus(res.feeder);
        }
    } catch (err) {
        const msg = err?.message || 'Lỗi thao tác cơ cấu cấp thuốc.';
        text('feeder-action-message', msg);
        text('page-message', msg);
    } finally {
        feederActionBusy = false;
        setTimeout(loadFeederStatus, 150);
    }
}

function initFeederUI() {
    byId('btn-feeder-start')?.addEventListener('click', () => runFeederAction('/feeder-control/start'));
    byId('btn-feeder-stop')?.addEventListener('click', () => runFeederAction('/feeder-control/stop'));
    byId('btn-feeder-reset')?.addEventListener('click', () => runFeederAction('/feeder-control/reset-counters'));
    byId('btn-feeder-stop-mode')?.addEventListener('click', () => {
        const current = feederStatusData?.telemetry?.stop_after_full_cycle ?? true;
        runFeederAction('/feeder-control/stop-mode', { stop_after_full_cycle: !current });
    });

    byId('btn-feeder-page-start')?.addEventListener('click', () => runFeederAction('/feeder-control/start'));
    byId('btn-feeder-page-stop')?.addEventListener('click', () => runFeederAction('/feeder-control/stop'));
    byId('btn-feeder-page-reset')?.addEventListener('click', () => runFeederAction('/feeder-control/reset-counters'));
    byId('btn-feeder-reboot')?.addEventListener('click', () => runFeederAction('/feeder-control/reboot'));

    for (const id of ['feeder-input-pulses', 'feeder-input-period', 'feeder-input-turn-pause',
        'feeder-input-cycle-gap', 'feeder-select-stop-mode', 'feeder-input-hb-timeout']) {
        byId(id)?.addEventListener('input', () => { feederConfigDirty = true; });
        byId(id)?.addEventListener('change', () => { feederConfigDirty = true; });
    }
    for (const id of ['feeder-chk-autodiscover', 'feeder-input-manual-ip', 'feeder-input-port',
        'feeder-wifi1-ssid', 'feeder-wifi2-ssid']) {
        byId(id)?.addEventListener('input', () => { feederConnDirty = true; });
        byId(id)?.addEventListener('change', () => { feederConnDirty = true; });
    }

    for (const preset of FEEDER_PRESETS) {
        byId(preset.id)?.addEventListener('click', () => {
            feederConfigDirty = true;
            if (byId('feeder-input-period')) byId('feeder-input-period').value = String(preset.period);
            updateFeederPresetHighlight(preset.period);
        });
    }

    byId('btn-feeder-defaults')?.addEventListener('click', () => {
        feederConfigDirty = true;
        if (byId('feeder-input-pulses')) byId('feeder-input-pulses').value = '1200';
        if (byId('feeder-input-period')) byId('feeder-input-period').value = '1200';
        if (byId('feeder-input-turn-pause')) byId('feeder-input-turn-pause').value = '0';
        if (byId('feeder-input-cycle-gap')) byId('feeder-input-cycle-gap').value = '400';
        if (byId('feeder-select-stop-mode')) byId('feeder-select-stop-mode').value = 'true';
        if (byId('feeder-input-hb-timeout')) byId('feeder-input-hb-timeout').value = '5000';
        updateFeederPresetHighlight(1200);
        text('feeder-action-message', 'Đã điền thông số chuẩn Fly-Pick (3.28 s/vỉ). Bấm "Lưu & Áp dụng xuống ESP32" để gửi.');
    });

    byId('btn-feeder-apply-config')?.addEventListener('click', () => {
        const payload = {
            pulses_per_stroke: Number(byId('feeder-input-pulses')?.value || 1200),
            step_period_us: Number(byId('feeder-input-period')?.value || 1200),
            turn_pause_ms: Number(byId('feeder-input-turn-pause')?.value || 0),
            cycle_gap_ms: Number(byId('feeder-input-cycle-gap')?.value || 400),
            stop_after_full_cycle: (byId('feeder-select-stop-mode')?.value ?? 'true') === 'true',
            heartbeat_timeout_ms: Number(byId('feeder-input-hb-timeout')?.value || 5000)
        };
        runFeederAction('/feeder-control/config', payload);
    });

    byId('btn-feeder-save-conn')?.addEventListener('click', () => {
        const payload = {
            auto_discover: Boolean(byId('feeder-chk-autodiscover')?.checked),
            manual_ip: String(byId('feeder-input-manual-ip')?.value || '').trim(),
            port: Number(byId('feeder-input-port')?.value || 80)
        };
        runFeederAction('/feeder-control/connection', payload);
    });

    byId('btn-feeder-save-wifi')?.addEventListener('click', () => {
        const payload = {
            ssid1: String(byId('feeder-wifi1-ssid')?.value || '').trim(),
            pass1: String(byId('feeder-wifi1-pass')?.value || ''),
            ssid2: String(byId('feeder-wifi2-ssid')?.value || '').trim(),
            pass2: String(byId('feeder-wifi2-pass')?.value || ''),
            reconnect: true
        };
        if (byId('feeder-wifi1-pass')) byId('feeder-wifi1-pass').value = '';
        if (byId('feeder-wifi2-pass')) byId('feeder-wifi2-pass').value = '';
        runFeederAction('/feeder-control/wifi', payload);
    });

    byId('feeder-chk-autosync')?.addEventListener('change', (ev) => {
        const enabled = Boolean(ev?.target?.checked);
        runFeederAction('/feeder-control/auto-sync', { enabled });
    });

    byId('btn-feeder-apply-active-profile')?.addEventListener('click', () => {
        runFeederAction('/feeder-control/apply-speed-profile');
    });

    byId('btn-feeder-save-profiles')?.addEventListener('click', () => {
        const profiles = {};
        for (const [combo, refs] of feederProfileInputs.entries()) {
            profiles[combo] = {
                step_period_us: Number(refs.period?.value || 1200),
                cycle_gap_ms: Number(refs.gap?.value || 400)
            };
        }
        runFeederAction('/feeder-control/speed-profiles', { profiles, reset_defaults: false });
    });

    byId('btn-feeder-reset-profiles')?.addEventListener('click', () => {
        runFeederAction('/feeder-control/speed-profiles', { profiles: {}, reset_defaults: true });
    });
}
