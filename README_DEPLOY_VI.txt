BLISTER AI SYSTEM — BAN DONG GOI CHAY HE THONG (PORTABLE RELEASE)
==================================================================

1. NOI DUNG THU MUC NAY
   - Chi chua dung cac file chay he thong (Launcher, Web SCADA + ESP32 Feeder Auto-Sync,
     Vision AI + Basler, Fly-Pick Auto Daemon, Database migrations, 1 model duy nhat
     models\best.pt va bang hieu chuan .runtime\canonical_runtime\flypick_calibration.json).
   - DA TAT HOAN TOAN ghi log khung hinh debug (0 MB/gio, khong bao gio lam day o cung).
   - Da kem san .gitignore chuan cho GitHub Desktop (khong bao gio vuong loi file >100MB).
   - Khong co duong dan cung o dia: giai nen hoac git clone vao bat ky thu muc nao deu chay duoc.

2. CACH CHAY TREN MAY MOI (1 CU BAM DUP - KHONG CAN GO LENH)
   - Yeu cau may moi cai san Python 3.10/3.11+ (tick "Add Python to PATH").
   - Bam dup thang vao file CHAY_HE_THONG.bat:
     * Lan dau tien: he thong tu dong tao .env, cai venv & yolo_basler_env (tu nhan GPU/CPU)
       va tao shortcut Desktop, sau do tu mo System Launcher len luon!
     * Tu lan thu 2 tro di: bam dup CHAY_HE_THONG.bat la mo thang Launcher trong 1 giay.
   - Neu may moi KHONG co PLC/Basler that: chon che do LOCAL_OFFLINE_SIMULATION tren Launcher.
   - Neu may moi co PostgreSQL that & Chatbot Gemini: mo file .env dien mat khau DB / API key,
     va chay 1 lan: .\venv\Scripts\python.exe -m database.manage init

3. DAY LEN GITHUB BANG GITHUB DESKTOP
   - File .gitignore da duoc tao san trong thu muc nay.
   - Mo GitHub Desktop -> File -> Add Local Repository -> chon thu muc nay -> Commit -> Publish.
   - Moi lan xuat lai Release moi, thu muc .git ben trong se duoc giu nguyen.