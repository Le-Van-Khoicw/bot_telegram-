# Telegram Shop Bot

Bot ban hang Telegram dung Google Sheets hoac PostgreSQL de quan ly san pham, ton kho, don hang va SePay webhook de xu ly thanh toan.

## File chinh

- `main.py`: entrypoint tren Render, chay FastAPI webhook va Telegram bot.
- `bot_shop.py`: logic bot Telegram.
- `sepay_webhook.py`: endpoint xu ly webhook SePay va giao hang.
- `mail_reader.py`: doc mail Microsoft Graph khi dung lenh mail.
- `import_pool.py`: tien ich import stock vao Google Sheets.
- `backup_manager.py`: tien ich backup Google Sheets.

## Bien moi truong

Copy `.env.example` thanh `.env` khi chay local. Tren Render, them cac bien nay trong tab Environment:

```env
BOT_TOKEN=
STORAGE_BACKEND=sheets
DATABASE_URL=
GSHEET_ID=
GOOGLE_JSON_CONTENT=
SEPAY_API_KEY=
BANK_CODE=MB
BANK_NAME=MBBANK
BANK_OWNER=LE VAN KHOI
BANK_NUMBER=0329279225
NOTE_TEMPLATE={order_id}
```

`GOOGLE_JSON_CONTENT` la toan bo noi dung file Google service account JSON. Khong commit `.env` hoac `service_account.json`.

## Chuyen tu Google Sheets sang PostgreSQL

Ung dung mac dinh van dung Sheets de viec deploy code moi khong lam gian doan bot. Quy trinh chuyen an toan:

1. Tao PostgreSQL (co the dung Supabase) va them `DATABASE_URL` vao may chay migration.
2. Giu `STORAGE_BACKEND=sheets`, chay `python migrate_sheets_to_postgres.py` de copy tat ca worksheet sang PostgreSQL.
3. Kiem tra so dong ma script bao cao va thu Admin Web.
4. Tren Render dat `DATABASE_URL`, doi `STORAGE_BACKEND=postgres`, sau do redeploy.

Co the chay lai migration ngay truoc buoc 4. Moi bang duoc thay the trong mot transaction: neu copy loi thi du lieu cu trong bang PostgreSQL van con nguyen. Khong xoa Google Sheets ngay; giu lai lam ban doi chieu/backup trong giai doan dau.

Tab `Kho hang` trong Admin Web la giao dien quan ly du lieu `POOL`: them lo hang, doi trang thai va xoa item. Item dang `HELD` khong duoc xoa vi dang gan voi mot don hang.

## Chay local

```bash
pip install -r requirements.txt
python main.py
```

## Tu dong giao lai don da thanh toan

- Don chi chuyen sang `DELIVERED` sau khi Telegram gui thanh cong noi dung day du hoac file hang.
- Khi gui loi, don giu `PAID`. Noi dung hang duoc luu truoc khi gui; lan thu lai dung dung hang da gan cho don do, tu `POOL.sold_order_id`, `FULFILLMENTS` hoac `ORDERS.deliver_text`.
- Lan giao dau that bai se bao admin; nhung lan tu thu lai hoac webhook lap cua cung giao dich chi ghi log loi, khong gui lai canh bao Telegram. Webhook lap vao don da giao khong phat thong bao moi.
- Khi chay `python main.py` (hoac FastAPI trong `sepay_webhook.py`), worker bat dau quet sau 15 giay, ke ca sau restart. Chu ky mac dinh `DELIVERY_RETRY_SECONDS=60`; don loi lien tiep se gian cach lan thu lai, toi da 15 phut.
- Nut kiem tra thanh toan cua khach cung dung luong giao lai nay. Don `PAID` khong duoc huy hoac tra kho boi job het han.
- Webhook chi tra thanh cong sau khi xu ly; loi luu tru tra HTTP 503 de phia gui co the thu lai. Can dat `SEPAY_API_KEY`; de trong se bi tu choi.
- Tien vao don da het han/huy van duoc ghi nhan `PAID` neu hop le. Neu hang da tra kho, he thong bao admin xu ly; khong tu lay hang moi hoac hang cua don khac.

Chay **mot process / mot instance** cho moi cua hang: khoa chong giao dong thoi hien tai dung chung giua webhook va polling trong mot process. Chua ho tro nhieu worker/replica. Neu Telegram da nhan hang nhung server dung truoc khi luu `DELIVERED`, khach co the nhan lai cung noi dung o lan thu tiep theo.

Kiem tra offline, khong gui tin hay sua du lieu that:

```bash
python -m unittest discover -s tests -v
```

## Deploy Render

QR thanh toan duoc tai thanh PNG tu [nguon QR cua SePay](https://docs.sepay.vn/tao-qr-code-vietqr-dong.html) va upload truc tiep len Telegram. Khong dung duoi `.png` de doan dinh dang anh: Quick Link VietQR co the tra SVG. Luong tao don thuong, slot va doi ma khuyen mai dung chung cach gui QR; neu caption qua dai/loi dinh dang thi thu caption ngan truoc khi chuyen sang link du phong.

Truoc khi giu hang, bot kiem tra cac cot bat buoc cua `ORDERS`. Don duoc luu theo che do `RAW` de giu nguyen timestamp va duoc doc lai xac nhan truoc khi hien QR. Neu ghi don that bai, bot khong yeu cau khach chuyen tien va thu tra hang dang giu. Khi khong tim thay don, log `CONFIRM_ORDER_MISSING` co ma don, backend va ten tab de doi chieu dung noi luu tru; khong tu tao lai hoac danh dau da thanh toan tu mot anh chup.

Khi them don tren Sheets, `table_range=A1` neo thao tac vao bang header chinh, tranh Google tu chon bang du lieu rac o cot xa ben phai. Log `ORDER_WRITE_LOCATION` ghi dia chi duoc Google tra ve. Worker quet `PAID` bo qua cot khong co ten, khong dung `get_all_records()` vi ham nay bao loi khi co nhieu header trong. Ban sua khong tu di chuyen hay xoa cac don cu da bi ghi lech cot.

- Service type: Web Service
- Build command: `pip install -r requirements.txt`
- Start command: `python main.py`

Sau deploy, log dung se co:

```text
Nạp GSheet Creds từ Environment Variable
Sheets OK
Bot running
Uvicorn running on http://0.0.0.0:10000
```

## Bao mat

Neu token bot hoac Google service account key da lo, tao token/key moi va cap nhat lai Render Environment.
