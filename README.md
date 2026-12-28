# Hệ thống Quản lý Khảo thí Điện tử (HTKhaoThi · VNUK)

Hệ thống quản lý toàn trình nghiệp vụ khảo thí cho một học kỳ — từ quản lý danh mục, cấu hình đánh giá, nhập điểm thành phần, xét điều kiện dự thi, lập kỳ/ca/lịch thi, phân công coi thi, điểm danh & ghi nhận sự cố, giao nhận bài thi, làm phách, chấm thi 2 vòng, đối soát & hồi phách, phúc khảo, phê duyệt đến đóng kỳ thi và hoàn tất học kỳ.

- **Bản chạy thử trực tuyến (Demo Production)**: https://khao-thi-vnuk.vercel.app
- **Tài liệu đặc tả hệ thống**: [specifications/Tailieu.docx](specifications/Tailieu.docx)
- **Công nghệ**: Django 6 · Django REST Framework · Tailwind CSS · Cloud Firestore (Firestore-first) · PostgreSQL (Neon) / SQLite

---

## 1. Các cổng giao dịch & Tài khoản dùng thử

Truy cập trang chủ (hoặc `/login/`) và chọn đúng cổng tương ứng với vai trò. Với dữ liệu mẫu khởi tạo từ `seed_data`, mật khẩu dùng thử mặc định là **`123`** *(lưu ý: chỉ dùng cho môi trường trải nghiệm; hãy đổi mật khẩu trước khi vận hành chính thức)*:

| Cổng giao dịch | Đường dẫn | Tài khoản mẫu | Nghiệp vụ chính |
| --- | --- | --- | --- |
| **Chuyên viên Hệ thống (CVHT)** | `/login/?role=cvht` | `cvht` | Quản lý danh mục (nhập tay / Excel / đối soát MIS), cấu hình mốc thời gian, cột điểm đánh giá học phần, ngày nghỉ lễ, tiêu chí xét dự thi |
| **Tổ Khảo thí (TKT)** | `/login/?role=tkt` | `tkt` | Tổ chức thi (kỳ thi, ca thi, lịch thi, đề thi & in sao), phân công coi thi & tổng hợp giờ coi thi, giao nhận bài thi, đối soát điểm 2 vòng & hồi phách, tiếp nhận & rút bài phúc khảo |
| **Thư ký Coi thi** | `/login/?role=tkcoithi` | `tkt` | Giám sát phòng thi, điểm danh thí sinh, lập hồ sơ vắng thi & bố trí thi thay thế, báo cáo sự cố, đề xuất thay giám thị |
| **Thư ký Chấm thi (TKCT)** | `/login/?role=tkct` | `tkct` | Nhận bài thi gốc, gom túi phách & đánh phách ẩn danh, đối chiếu đầu phách, khóa phách, bàn giao túi phách |
| **Đơn vị Chuyên môn (ĐVCM)** | `/login/?role=dvcm` | `dvcm` | Nhận/trả túi bài thi, phân công 2 giảng viên chấm thi và chấm phúc khảo, duyệt bảng điểm cấp khoa, duyệt đề thi |
| **Giảng viên (GV)** | `/login/?role=gv` | `gv01`, `gv02` *(đến `gv40`)* | Xác nhận lịch coi thi, nhập & chốt điểm thành phần (hỗ trợ Excel), tổng hợp điểm học phần, nhận túi bài & nộp điểm chấm thi |
| **Lãnh đạo Phòng (LĐP)** | `/login/?role=ldp` | `ldp` | Phê duyệt kỳ thi, phê duyệt bảng điểm / điểm học phần / phúc khảo / quyết toán coi thi, duyệt hồ sơ vắng thi & thay thế coi thi, công bố điểm, đóng kỳ thi & học kỳ |

---

## 2. Gợi ý luồng dùng thử nhanh (5 phút)

Nếu lần đầu vào hệ thống, bạn có thể đi theo thứ tự sau để thấy toàn bộ quy trình khép kín:

1. **Cổng CVHT (`cvht`)**:
   - Mở **Quản lý Danh mục** để xem dữ liệu Khoa, Học phần, Lớp học phần, Phòng thi, Sinh viên (có thể tải mẫu Excel hoặc thêm bản ghi).
   - Mở **Quản lý Cấu hình** để xem cấu hình mốc thời gian đợt thi, tiêu chí xét dự thi và cột điểm học phần.
2. **Cổng Tổ Khảo thí (`tkt`)**:
   - Vào **Tổ chức thi ▾ → Quản lý Kỳ thi & Ca thi** để tạo kỳ thi/ca thi mới hoặc xem danh sách ca thi hiện có.
   - Vào **Coi thi ▾ → Coi thi và điểm danh** để xem giám sát phòng thi và điểm danh thí sinh.
   - Vào **Đối soát điểm** và **Phúc khảo** để xem danh sách túi phách và các đơn phúc khảo mẫu (`PK-001` … `PK-030`).
3. **Cổng Thư ký Chấm thi (`tkct`)** và **Đơn vị Chuyên môn (`dvcm`)**:
   - Kiểm tra các phiếu giao nhận đang chờ xác nhận trong **Quản lý Giao nhận ▾**, xem phân công chấm thi và duyệt cấp khoa.
4. **Cổng Giảng viên (`gv01`)**:
   - Xem **Lịch coi thi**, **Nhập điểm chấm thi**, và **Điểm thành phần**.
5. **Cổng Lãnh đạo Phòng (`ldp`)**:
   - Xem tổng quan số lượng bảng điểm chờ phê duyệt, mở **Quản lý Phê duyệt ▾** để duyệt điểm, duyệt phúc khảo, duyệt hồ sơ vắng thi hoặc kiểm tra **Kết thúc kỳ thi và lưu trữ**.

---

## 3. Chạy thử trên máy cá nhân (Local)

Yêu cầu: **Python 3.12+**

```bash
# 1. Clone mã nguồn
git clone https://github.com/Maya122505/HTKhaoThi.git
cd HTKhaoThi

# 2. Tạo môi trường ảo và cài thư viện
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt

# 3. Khởi tạo cơ sở dữ liệu cục bộ & dữ liệu mẫu
python manage.py migrate
python manage.py seed_data

# 4. Chạy server
python manage.py runserver
```

Mở trình duyệt tại `http://127.0.0.1:8000` và đăng nhập bằng các tài khoản mẫu ở mục 1.

---

## 4. Kết nối Firebase Firestore & Triển khai Production (Vercel + Neon)

Hệ thống hỗ trợ kiến trúc **Firestore-first** (ghi nguyên tử lên Cloud Firestore kèm kiểm tra xung đột lạc quan, đồng bộ xuống PostgreSQL/SQLite cục bộ cho xác thực, phiên làm việc và truy vấn quan hệ).

### Biến môi trường chính (xem mẫu đầy đủ trong `.env.example`)
- `KHAOTHI_ENV=production`
- `KHAOTHI_DEBUG=0`
- `KHAOTHI_SECRET_KEY=<chuỗi bí mật ngẫu nhiên >= 50 ký tự>`
- `DATABASE_URL=<chuỗi kết nối PostgreSQL, ví dụ từ Neon>` *(bỏ trống nếu chạy SQLite cục bộ)*
- `FIREBASE_PROJECT_ID=<mã project Firebase>`
- `FIREBASE_CREDENTIALS=<đường dẫn file JSON trên máy>` **hoặc** `FIREBASE_CREDENTIALS_JSON=<chuỗi JSON 1 dòng trên cloud/Vercel>`
- `KHAOTHI_FIREBASE_READS=1` và `KHAOTHI_FIREBASE_DUAL_WRITE=1` *(tự động bật toàn bộ các cờ `FIREBASE_NATIVE_*`)*

### Lệnh tiện ích Firebase
```bash
python manage.py firebase_ping         # Kiểm tra kết nối Firestore
python manage.py firestore_migrate     # Dry-run kiểm tra dữ liệu trước khi đồng bộ (thêm --commit để ghi)
python manage.py firestore_reconcile   # Đối soát dữ liệu giữa SQL và Firestore
```

> **Lưu ý bảo mật**: Không bao giờ commit file `.env` hoặc file service-account JSON lên Git. Luôn cấu hình thông tin xác thực qua biến môi trường.
