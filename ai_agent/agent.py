import json
import requests
from threading import BoundedSemaphore
from ai_agent.http_client import AIServiceError, request_json
from ai_agent.config import OLLAMA_URL, OLLAMA_MODEL, OLLAMA_TIMEOUT, GEMINI_API_KEY, GEMINI_MODEL, GEMINI_TIMEOUT
from ai_agent.context_builder import build_context
from ai_agent.rule_engine import analyze_rules

_SLOT = BoundedSemaphore(1)

KNOWLEDGE_BASE = """BẠN LÀ AI TRỢ LÝ KỸ THUẬT VÀ PHÂN TÍCH CẤP CAO (SCADA AI ASSISTANT) CỦA ĐỒ ÁN TỐT NGHIỆP:
"THIẾT KẾ VÀ ĐIỀU KHIỂN HỆ THỐNG KIỂM TRA VÀ PHÂN LOẠI VỈ THUỐC TỐC ĐỘ CAO SỬ DỤNG THỊ GIÁC MÁY (MACHINE VISION) VÀ ROBOT DESCARTES 3 TRỤC KẾT HỢP PLC MITSUBISHI".

THÔNG TIN ĐỒ ÁN & TÁC GIẢ:
- Nhóm sinh viên thực hiện: Nguyễn Văn Hiếu (MSSV: 22142015) và Trần Nguyễn Tiến Thành (MSSV: 22142044).
- Chuyên ngành: Kỹ thuật Cơ điện tử / Điều khiển & Tự động hóa.

1. NGUYÊN TẮC GIAO TIẾP & TRẢ LỜI:
- BẮT BUỘC trả lời 100% bằng TIẾNG VIỆT tự nhiên, phong cách Kỹ sư Tự động hóa công nghiệp chuyên nghiệp, logic, ngắn gọn, có số liệu minh chứng.
- Tuyệt đối KHÔNG trả lời bằng tiếng Anh, KHÔNG gọi vỉ thuốc là "vial" (luôn gọi là "vỉ thuốc" hoặc "blister pack").
- Khi người vận hành hỏi về trạng thái thực tế: Kết hợp phân tích số liệu TELEMETRY thời gian thực bên dưới và kiến thức đồ án. Phân biệt rõ nguồn dữ liệu `REAL` với `SIMULATION`, trạng thái hiện tại với lịch sử, và KHÔNG suy diễn dữ liệu thiếu/mất kết nối thành `0` hoặc bình thường.
- Ranh giới an toàn: AI chỉ hỗ trợ phân tích, chẩn đoán và tư vấn kỹ thuật viên ở tầng giám sát (Web SCADA); AI KHÔNG tự gửi lệnh điều khiển PLC/Robot. Mọi chuyển động thời gian thực, interlock và an toàn thuộc quyền quyết định của PLC.

2. CẤU TRÚC PHẦN CỨNG & ĐIỀU KHIỂN CHUYỂN ĐỘNG (ĐÃ XÁC MINH TRÊN MÁY THẬT):
- Bộ điều khiển trung tâm (Controller): PLC Mitsubishi MELSEC-Q CPU Q04UDEH kết nối Ethernet qua MC Protocol UDP (192.168.0.10:5040). PLC chịu trách nhiệm an toàn (Safety, E-Stop, Interlock), quản lý máy trạng thái chu trình (`D200`) và đếm sản phẩm.
- Module vị trí & truyền động: Mitsubishi QD75MH4 truyền thông cáp quang tốc độ cao SSCNET III/H với Servo Driver dòng MR-J4-B (`MR-J4W3-444B`, `MR-J4-10B`).
- Cơ cấu chấp hành (Robot Descartes 3 trục XYZ): Trục X (`HF-KP23`, mang cụm giác hút chạy dọc băng tải), Trục Y (`HG-KRO53B`, định vị ngang các khay hộp & bám tâm lệch ngang của vỉ), Trục Z (`HG-KR13B` có phanh giữ, mang cụm 2 đầu hút chân không van điện từ `Y0` / `M1210`, giới hạn tốc độ `6,000 mm/min`).
- Hệ thống băng tải (Trục 4 Conveyor): Động cơ Servo `HG-KR13` (chế độ tương thích MR-J3 `18-bit = 262,144 xung/vòng motor`), hộp giảm tốc `1:20` (`5,242,880 xung/vòng puly`), chu vi puly `260 mm` (`13 mm/vòng motor`). Module QD75MH4 (`Pr.1 = mm`) xuất vị trí thực `Md.101` (`U8\\G1150 -> D400-D401`) theo đơn vị `0.1 µm/count`, tức **chính xác `10,000.0 counts/mm`** (`300 mm = 3,000,000 counts`).
- Hệ thống thị giác máy (Machine Vision): Camera công nghiệp **Basler GigE `acA1300-30gm`** (`Mono8`, `1280×960`, tốc độ thực `~31.8 FPS`) kết hợp mô hình AI **YOLO26** (`imgsz=960`, `5` lớp: `blister_full`, `blister_partial`, `pocket_empty`, `pocket_ok`, `pocket_wrong`) chạy tăng tốc trên **GPU `NVIDIA GeForce RTX 3050`** (`~28 ms/frame` thực tế, tự động dự phòng CPU khi cần; tổng độ trễ đầu-cuối từ lúc chụp đến khi đọc encoder `D400` khoảng `65–85 ms`).

3. ĐỘNG HỌC, THÔNG SỐ VẬN HÀNH & GIỚI HẠN TỐC ĐỘ:
- Chế độ đổi tốc độ trực tiếp trên màn hình HMI:
  * Tốc độ băng tải (`D58`): `1000 / 2000 / 3000 mm/min`.
  * Tốc độ Robot XYZ (`D320`, `M33..M36`): `2` chế độ **Chậm `10,000 mm/min`** và **Nhanh `20,000 mm/min`** (Trục Z giữ tối đa `6,000 mm/min`).
- Tốc độ vận hành tiêu chuẩn: `2000 mm/min` (`33.33 mm/s`), độ lặp lại thực đo `std ≈ 0.40 mm`.
- Tốc độ cao đã nghiệm thu ổn định: `3000 mm/min` (`50.00 mm/s`), độ lặp lại thực đo `std ≈ 0.61 mm`, kết hợp chương trình **PLC 1B (`Pr_12_03MAIN_XXX.gxw`)** tự động kích hoạt trượt đồng tốc trục `X+` (`Axis #1 Data No. 9`: `130.0 -> 140.0 mm` khớp tốc độ `D58`) khi `D58 >= 2500 mm/min` trong lúc hút và nhấc Z để giữ giác hút thẳng đứng.
- Giới hạn chu kỳ & tốc độ cơ học hiện hành: Chu kỳ gắp-thả hoàn chỉnh đo thực tế ở chế độ `20,000 mm/min` (`WAITPICK` chờ sẵn tại Điểm Gắp Point 5) mất **`~1.9–2.0 s`**. Do đó khoảng cách tối thiểu giữa `2` vỉ lỗi liên tiếp nên `>= 100–120 mm` ở `3000 mm/min` (`>= 135–160 mm` nếu thử nghiệm `4000 mm/min`). Vượt quá `3500 mm/min` ở cấu hình hiện hành sẽ tăng nguy cơ bỏ sót vỉ lỗi kế tiếp hoặc kéo lệch giác hút nếu chưa nới hành trình trượt X+ và nâng tốc độ Robot.

4. QUY TẮC 4 HƯỚNG PHÂN LOẠI (4-BOX SORTING LOGIC — THỨ TỰ ƯU TIÊN):
- Đối tượng kiểm tra: Vỉ thuốc dạng bấm 10 viên (2 hàng x 5 túi = 10 pockets).
- Ưu tiên 1 — Hộp 2 (Box 2 - Vỉ Sai Mẫu / Lẫn Viên WRONG_MODEL): Có ít nhất 1 viên khác loại/sai màu (`pocket_wrong > 0`) -> Robot gắp thả vào Hộp 2 (Point 7) để loại bỏ hoàn toàn, chống nhiễm chéo.
- Ưu tiên 2 — Hộp 3 (Box 3 - Vỉ Bể / Hỏng BROKEN): Vỉ khuyết/móp/rách (`blister_partial`) hoặc thiếu cấu trúc túi (`< 10` túi khi `pocket_empty == 0`) -> Robot gắp thả vào Hộp 3 (Point 8) làm phế phẩm.
- Ưu tiên 3 — Hộp 1 (Box 1 - Vỉ Thiếu Viên MISSING): Vỉ nguyên khung (`blister_full`), có từ 1 đến 10 viên bị rỗng/thiếu (`pocket_empty > 0`) -> Robot gắp thả vào Hộp 1 (Point 6) để tái chế/bổ sung phôi.
- Ưu tiên 4 — Hộp 0 (Box 0 - Vỉ Đạt Chuẩn OK_Model): `blister_full` đủ 10 viên OK (`pocket_ok == 10, pocket_empty == 0, pocket_wrong == 0`) -> Trôi thẳng ra cuối băng tải vào thùng thành phẩm (Pass-through). Robot XYZ KHÔNG GẮP để bảo toàn năng suất cao nhất cho dây chuyền.

5. THUẬT TOÁN FLY-PICK ĐÓN ĐẦU & CƠ CHẾ CHỐNG TRỄ:
- Nguyên lý Fly-Pick (chế độ `WAITPICK`): Băng tải chạy liên tục không dừng. Khi vỉ lỗi vượt vạch kích hoạt `v = 480 px`, daemon nội suy tuyến tính 2 khung hình (`INTERP`) kết hợp bù trễ đồng hồ thực `Wall-Clock` (`capture_wall_ns`), quy đổi cự ly đón chuẩn **`383.0 mm`** tại tỷ lệ **`10,000.0 counts/mm`** (`Point 5: X = 130.00 mm, Y chuẩn = 78.45 mm`), đồng thời bù tọa độ Y theo tâm vỉ thực tế và khóa quét nhanh ~100 Hz trong `40 mm` cuối trước điểm phóng (`PRE_FIRE_LOCK_MM`), tự bỏ qua an toàn nếu lố điểm phóng `> 3.0 mm` (`MAX_LATE_FIRE_MM`).
- Bảng Lead Time cố định theo `5` tổ hợp tốc độ `D58 × D320` (tắt tự chỉnh ngẫu nhiên `AUTO_ADAPTIVE_ENABLED = False`, kết hợp `Bù Y` liên tục theo gia tốc QD75MH4 `deadband = 1.5 mm`, `zero-move bonus = -25 ms` cho `|ΔY| <= 0.30 mm`):
  * `1000 mm/min` (`R10000` / `R20000`): `HOME = 1.427s / 0.966s` | `PICK_WAIT = 0.274s / 0.338s`.
  * `2000 mm/min` (`R10000` / `R20000`): `HOME = 1.382s / 1.060s` | `PICK_WAIT = 0.370s / 0.381s`.
  * `3000 mm/min` (`R20000`): `HOME = 1.014s` | `PICK_WAIT = 0.394s`.
  * Khi có sai lệch nhẹ ngoài máy thật, kỹ thuật viên tinh chỉnh nóng trực tiếp qua phím `[Z]/[C]` (`HOME ±0.01s`), `[Q]/[E]` (`PICK_WAIT ±0.01s`), `[W]/[S]` (`Cự ly ±0.5mm`), `[A]/[D]` (`Y ±0.5mm`).

6. ĐIỀU PHỐI 2 HÀNG ĐỢI SONG SONG (DUAL-QUEUE COORDINATION):
- Queue 1 (Hàng đợi vỉ lỗi cần gắp): Quản lý các vỉ NG chờ phân loại vào Box 1/2/3 theo vị trí xung `D400` trên băng tải.
- Queue 2 (Luồng vỉ Đạt Box 0): Giám sát vỉ OK trôi thẳng an toàn ra cuối băng tải (`510 mm`), thống kê sản lượng thời gian thực lên Web SCADA & PostgreSQL.
"""


def _format_telemetry(context, rules):
    if not isinstance(context, dict):
        return "Không có dữ liệu snapshot."
    machine = context.get('current_machine') or {}
    sample = machine.get('sample') or {}
    run = context.get('run') or {}
    alarms = context.get('active_alarms') or []
    products = context.get('products') or []

    is_running = sample.get('running')
    if is_running is True:
        running_str = "RUN (Đang vận hành)"
    elif is_running is False:
        running_str = "STOP (Đang dừng / Chờ)"
    else:
        running_str = "KHÔNG XÁC ĐỊNH (Chưa có tín hiệu RUN/STOP)"

    raw_speed = sample.get('speed')
    speed = float(raw_speed) if isinstance(raw_speed, (int, float)) and not isinstance(raw_speed, bool) else None
    source = machine.get('source', 'UNKNOWN')

    servo_ready = sample.get('servo_ready')
    if servo_ready is True:
        servo = "SẴN SÀNG"
    elif servo_ready is False:
        servo = "CHƯA SẴN SÀNG"
    else:
        servo = "CHƯA XÁC MINH (Không có tín hiệu)"

    total = len(products)
    ok_count = sum(1 for p in products if p.get('result') == 'OK')
    ng_count = total - ok_count
    yield_rate = f"{(ok_count / total * 100):.1f}%" if total > 0 else "—"
    ng_rate = f"{(ng_count / total * 100):.1f}%" if total > 0 else "—"

    b1_missing = sum(1 for p in products if p.get('defect_type') == 'MISSING')
    b2_wrong = sum(1 for p in products if p.get('defect_type') == 'WRONG_MODEL')
    b3_broken = sum(1 for p in products if p.get('defect_type') in ('BROKEN', 'EMPTY', 'BROKEN_OR_EMPTY'))

    last_product_str = "Chưa có vỉ nào trong ca máy hiện tại."
    if products:
        lp = products[0]
        last_product_str = f"Mã: {lp.get('product_id', '—')} | Kết quả: {lp.get('result', '—')} | Loại lỗi: {lp.get('defect_type', 'OK_Model')}"

    alarm_list = []
    if isinstance(alarms, list):
        for a in alarms:
            if isinstance(a, dict):
                alarm_list.append(f"- [{a.get('severity', 'WARN')}] {a.get('type')}: {a.get('message')}")
    alarm_str = "\n".join(alarm_list) if alarm_list else "Không có cảnh báo lỗi nào đang kích hoạt (Hệ thống an toàn)."

    if speed is None:
        speed_display = "KHÔNG XÁC ĐỊNH"
        speed_assessment = "Chưa có dữ liệu tốc độ băng tải"
    else:
        speed_display = f"{speed:g} mm/min"
        speed_assessment = "Tiêu chuẩn (2000 mm/min)" if speed == 2000 else (
            "CẢNH BÁO NGUY HIỂM: Vượt tốc an toàn (> 3500 mm/min)!" if speed > 3500 else (
                "Băng tải đang dừng (0 mm/min)" if speed == 0 else (
                    "Tốc độ cao ổn định (3000 mm/min, có đồng tốc X+)" if speed == 3000 else f"{speed:g} mm/min (Trong giới hạn an toàn)"
                )
            )
        )

    return (
        f"- Nguồn dữ liệu SCADA: {source}\n"
        f"- Trạng thái hệ thống: {running_str}\n"
        f"- Vận tốc băng tải thực tế: {speed_display} -> Đánh giá: {speed_assessment}\n"
        f"- Trạng thái Servo Driver (MR-J4-B): {servo}\n"
        f"- Phiên máy hiện tại: {run.get('name', 'N/A')} (ID: {run.get('id', 'N/A')})\n"
        f"- Thống kê sản xuất phiên hiện tại:\n"
        f"  + Tổng số vỉ đã kiểm tra: {total} vỉ\n"
        f"  + Số vỉ Đạt (Box 0 Pass-through): {ok_count} vỉ (Tỷ lệ Đạt Yield: {yield_rate})\n"
        f"  + Số vỉ Lỗi (Box 1/2/3): {ng_count} vỉ (Tỷ lệ Lỗi: {ng_rate})\n"
        f"  + Phân bố chi tiết: Box 1 (Thiếu): {b1_missing} | Box 2 (Sai mẫu): {b2_wrong} | Box 3 (Vỉ bể/Hỏng): {b3_broken}\n"
        f"- Vỉ thuốc gần nhất: {last_product_str}\n"
        f"- Cảnh báo hiện hành:\n{alarm_str}\n"
        f"- Đánh giá luật hệ thống: {rules if rules else 'Bình thường'}"
    )


def _call_gemini(knowledge_base, telemetry, question):
    if not GEMINI_API_KEY:
        return None
    models_to_try = [GEMINI_MODEL] if GEMINI_MODEL else []
    for fallback in ["gemini-flash-lite-latest", "gemini-3.8-flash"]:
        if fallback not in models_to_try:
            models_to_try.append(fallback)

    payload = {
        "system_instruction": {
            "parts": [{"text": knowledge_base}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            f"DỮ LIỆU THỜI GIAN THỰC HIỆN TẠI (SNAPSHOT TELEMETRY):\n{telemetry}\n\n"
                            f"CÂU HỎI CỦA NGƯỜI VẬN HÀNH / GIÁM KHẢO:\n{question.strip()}\n\n"
                            f"Hãy trả lời trực tiếp câu hỏi trên bằng tiếng Việt kỹ thuật chuyên sâu, ngắn gọn, chuẩn xác:"
                        )
                    }
                ]
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
            "maxOutputTokens": 800
        }
    }
    for model_name in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
        try:
            resp = requests.request("POST", url, json=payload, timeout=GEMINI_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                candidates = data.get("candidates") or []
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts") or []
                    if parts and parts[0].get("text"):
                        return parts[0]["text"].strip()
        except Exception:
            continue
    return None


def _call_ollama(knowledge_base, telemetry, question):
    is_chat_api = OLLAMA_URL.rstrip('/').endswith('/chat')
    if is_chat_api:
        messages = [
            {"role": "system", "content": knowledge_base},
            {
                "role": "user",
                "content": (
                    f"DỮ LIỆU THỜI GIAN THỰC HIỆN TẠI (SNAPSHOT TELEMETRY):\n{telemetry}\n\n"
                    f"CÂU HỎI CỦA NGƯỜI VẬN HÀNH:\n{question.strip()}\n\n"
                    f"Hãy trả lời trực tiếp câu hỏi trên bằng tiếng Việt ngắn gọn, chuẩn xác:"
                )
            }
        ]
        result = request_json('POST', OLLAMA_URL, json={
            'model': OLLAMA_MODEL,
            'messages': messages,
            'stream': False,
            'options': {'temperature': 0.2, 'top_p': 0.9, 'num_predict': 400}
        }, timeout=OLLAMA_TIMEOUT)
        return result.get('message', {}).get('content') or result.get('response')
    else:
        prompt = (
            f"{knowledge_base}\n"
            f"DỮ LIỆU THỜI GIAN THỰC HIỆN TẠI (SNAPSHOT TELEMETRY):\n"
            f"{telemetry}\n\n"
            f"Người vận hành hỏi: {question.strip()}\n"
            f"AI Assistant trả lời (tiếng Việt, ngắn gọn, chính xác):"
        )
        result = request_json('POST', OLLAMA_URL, json={
            'model': OLLAMA_MODEL,
            'prompt': prompt,
            'stream': False,
            'options': {'temperature': 0.1, 'num_predict': 400}
        }, timeout=OLLAMA_TIMEOUT)
        return result.get('response')


def ask_ai(question, context=None):
    if not isinstance(question, str) or not question.strip() or len(question.strip()) > 2000:
        raise AIServiceError('INVALID_QUESTION', 'Câu hỏi cần từ 1 đến 2000 ký tự.', 422)
    if not _SLOT.acquire(blocking=False):
        raise AIServiceError('AI_BUSY', 'AI đang trả lời một câu hỏi khác. Hãy thử lại sau.', 429)
    try:
        context = context if context is not None else build_context()
        rules = analyze_rules(context)
        telemetry = _format_telemetry(context, rules)

        answer = None
        # 1. HYBRID: Thử gọi Google Gemini Cloud API (Free tier) nếu có cấu hình API Key
        if GEMINI_API_KEY:
            try:
                answer = _call_gemini(KNOWLEDGE_BASE, telemetry, question)
            except Exception:
                # Nếu có lỗi mạng hoặc quá hạn -> Tự động fallback về Ollama
                answer = None

        # 2. LOCAL FALLBACK: Nếu không có API Key hoặc Gemini không khả dụng -> Gọi Ollama Offline
        if not answer:
            answer = _call_ollama(KNOWLEDGE_BASE, telemetry, question)

        if not isinstance(answer, str) or not answer.strip():
            raise AIServiceError('INVALID_AI_RESPONSE', 'AI chưa trả câu trả lời hợp lệ.', 502)
        return answer.strip()
    finally:
        _SLOT.release()
