# Mailbox V2 RevD — bootstrap ACK, bản sửa tối thiểu

**Đây là ứng viên phía PC; KHÔNG phải bằng chứng LIVE đã PASS.** Giữ nguyên GXW và Ladder RevD trên PLC.

## Ba file Python được cập nhật

- `gateway/plc/mc_udp.py`: mở rộng **chỉ-đọc** các địa chỉ chính xác cần đọc preflight, không mở rộng vùng ghi. Live write vẫn chỉ `D1063` (1 word) hoặc `D1000` (63 word).
- `gateway/plc/result_mailbox.py`: cho phép nhánh `bootstrap_revd=True` khi hai ACK liên tiếp **đều bằng 0**, sau khi đọc hai bộ trạng thái PLC trùng nhau, Epoch/Lease và Accepted Count hợp lệ, D200=10, D270=0, D1063=0, D1400..D1401=0, D1470=0, D3180/D3182/D3184=0. Chỉ một transaction; Commit ghi cuối. Nhánh mặc định vẫn fail-closed khi ACK=0.
- `scripts/phase09f_mailbox_v2_test.py`: thay approval RevC bằng RevD hash-bound, khóa runner đồng thời trên cùng host, báo cáo UNCERTAIN khi phản hồi ghi mất, thêm lệnh `--preflight-revd` chỉ đọc. Không tự khẳng định hardware motion isolation.

## Tại PC ở lab

**Trước khi thay file:** STOP Launcher và các process Gateway dùng các module này; backup ba file gốc. Không thao tác trên PLC hay Servo khi thay file Python.

Giải nén và copy đúng ba file ở trên vào `D:\Blister_AI_System` (giữ đường dẫn tương đối). Không copy `APPROVAL_TEMPLATE_NOT_APPROVED.json` thành hồ sơ phê duyệt thật.

PowerShell, thực hiện lệnh CHỈ ĐỌC:

```powershell
Set-Location 'D:\Blister_AI_System'
py -3.10 -m scripts.phase09f_mailbox_v2_test --preflight-revd
```

Kỳ vọng (chưa phải kết quả thực tế): `transaction_state=COLD_ACK_PREFLIGHT_PASS`, Epoch, Lease đúng với GX Works2; `plc_write_performed=false`, `write_datagrams=0`. Nếu thấy `READ_FAILED`, KHÔNG thử WRITE; giữ nguyên trạng thái để phân tích.

## Cổng LIVE một giao dịch

Một lần ghi TEST vẫn cần hồ sơ **được phê duyệt thực tế** (không tự biến false thành true) với hash file GXW, MAIN và runtime trace khớp, Epoch/Lease đúng với phiên đã phê duyệt; xác nhận Verify 3/3 với CPU vật lý và an toàn cơ khí/servo được đo/quan sát tại lab. Phải xác minh trục Z được giữ an toàn, thiết bị không thể chuyển động ngoài ý muốn, và dừng tất cả Gateway writer khác. `Y81=0`, `source=1`, E-Stop bình thường hoặc queue rỗng KHÔNG tự chứng minh cô lập chuyển động.

`APPROVAL_TEMPLATE_NOT_APPROVED.json` cố ý không cho phép LIVE. Khi có bằng chứng đầy đủ và người có trách nhiệm phê duyệt, script dùng `--live --approval-record <file> --sequence <unique> --confirm 'I APPROVE ONE MAILBOX V2 TEST WRITE'`. **Không chạy lệnh LIVE trước khi có hồ sơ hợp lệ.** Không xóa/reset `.runtime/mailbox_v2_test/one_real_transaction_ledger.jsonl` chỉ để gửi lại.

## Tình trạng đã được kiểm tra offline ở đây

- 6/6 mock regression gốc PASS, không mở socket.
- Cold ACK, state thiếu điều kiện, ACK bất thường, default fail-closed: PASS.
- Python compile PASS, DRY_RUN PASS, LIVE không có approval bị BLOCKED trước socket.

Không có kết nối trực tiếp từ môi trường này đến PLC của bạn; kết quả ACK thật / chuyển động XYZ / Job DONE chưa được xác nhận.
