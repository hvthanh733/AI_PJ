import base64, io, os, re, secrets, sqlite3, time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import qrcode
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from reportlab.lib.colors import HexColor, black
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

BASE = Path(__file__).parent
DB_PATH = os.getenv("DB_PATH", str(BASE.parent / "data" / "app.db"))
STAFF = "Nguyễn Văn A"
SHOP = os.getenv("SHOP_NAME", "Quán Ăn Nhậu Demo")
# Thông tin bên bán in trên hóa đơn (dữ liệu giả lập cho bản demo)
SELLER = {
    "ten": os.getenv("SELLER_NAME", "CÔNG TY TNHH QUÁN ĂN NHẬU DEMO"),
    "dia_chi": os.getenv("SELLER_ADDRESS", "Số 1 Đại Cồ Việt, Phường Bách Khoa, Thành phố Hà Nội, Việt Nam"),
    "mst": os.getenv("SELLER_MST", "0100000000"),
}
SERIAL = "1C26DEMO"
VAT_RATE = 8  # giá menu đã gồm 8% VAT
HAN_GIO = 3   # thời hạn lấy hóa đơn sau khi lên đơn
MENU = [
    {"id": "pho_bo", "ten": "Phở bò", "gia": 70000},
    {"id": "com_rang", "ten": "Cơm rang", "gia": 80000},
    {"id": "bia_hn", "ten": "Bia Hà Nội", "gia": 30000},
]
MENU_MAP = {m["id"]: m for m in MENU}
VN = timezone(timedelta(hours=7))
pdfmetrics.registerFont(TTFont("F", str(BASE / "fonts" / "DejaVuSans.ttf")))
pdfmetrics.registerFont(TTFont("FB", str(BASE / "fonts" / "DejaVuSans-Bold.ttf")))

app = FastAPI()
templates = Jinja2Templates(directory=str(BASE / "templates"))
HITS = defaultdict(list)
MST_RE = re.compile(r"^\d{10}(-\d{3})?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------- database
# Có DATABASE_URL (Postgres, vd Neon trên Vercel) thì dùng Postgres, không thì dùng file SQLite như cũ.
def _find_pg_url():
    # Vercel đặt tên biến theo tiền tố bạn chọn khi kết nối Neon (DATABASE_URL, POSTGRES_URL, STORAGE_URL...),
    # nên ưu tiên các tên quen thuộc rồi dò mọi biến *_URL có giá trị postgres://
    names = ["DATABASE_URL", "POSTGRES_URL"] + sorted(k for k in os.environ if k.endswith("_URL"))
    for k in names:
        v = os.getenv(k, "")
        if v.startswith(("postgres://", "postgresql://")) and "UNPOOLED" not in k and "NON_POOLING" not in k:
            return v
    return ""


DATABASE_URL = _find_pg_url()
PG = bool(DATABASE_URL)
ON_VERCEL = bool(os.getenv("VERCEL"))
if not PG and ON_VERCEL and "DB_PATH" not in os.environ:
    DB_PATH = "/tmp/app.db"  # Vercel chỉ cho ghi vào /tmp; dữ liệu sẽ mất, chỉ để web không bị sập
_ready = False


class DB:
    """Bọc kết nối để code dùng chung cú pháp '?' cho cả SQLite và Postgres."""

    def __init__(self):
        if PG:
            import psycopg
            from psycopg.rows import dict_row
            self.con = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
        else:
            Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
            self.con = sqlite3.connect(DB_PATH)
            self.con.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        return self.con.execute(sql.replace("?", "%s") if PG else sql, params)

    def executemany(self, sql, rows):
        self.con.cursor().executemany(sql.replace("?", "%s") if PG else sql, rows)

    def commit(self):
        self.con.commit()

    def rollback(self):
        self.con.rollback()

    def close(self):
        self.con.close()


def db():
    global _ready
    con = DB()
    if not _ready:
        init(con)
        _ready = True
    return con


def init(con):
    auto = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    try:
        for sql in (
            "CREATE TABLE IF NOT EXISTS customers(mst TEXT PRIMARY KEY, ten TEXT, email TEXT)",
            "CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, created_at TEXT, staff TEXT, total INTEGER,"
            " created_ts BIGINT)",
            "CREATE TABLE IF NOT EXISTS order_items(order_id TEXT, stt INTEGER, mon TEXT, don_gia INTEGER,"
            " so_luong INTEGER, thanh_tien INTEGER)",
            f"CREATE TABLE IF NOT EXISTS invoices(so {auto}, order_id TEXT UNIQUE,"
            " ten TEXT, email TEXT, mst TEXT, created_at TEXT, ma_nhan TEXT)",
        ):
            con.execute(sql)
        if not PG:  # file SQLite cũ chưa có cột created_ts
            cols = [r["name"] for r in con.execute("PRAGMA table_info(orders)")]
            if "created_ts" not in cols:
                con.execute("ALTER TABLE orders ADD COLUMN created_ts INTEGER")
        raw = os.getenv("MST_LIST", "0123456789|Công ty TNHH Demo|demo@example.com")
        for part in raw.split(","):
            f = [x.strip() for x in part.split("|")]
            if f[0]:
                con.execute("INSERT INTO customers VALUES(?,?,?) ON CONFLICT(mst) DO UPDATE"
                            " SET ten=excluded.ten, email=excluded.email",
                            (f[0], f[1] if len(f) > 1 else "", f[2] if len(f) > 2 else ""))
        con.commit()
    except Exception:
        # hai máy chủ Vercel khởi động cùng lúc có thể cùng tạo bảng; bảng đã có thì bỏ qua
        con.rollback()


def vnd(n):
    return f"{n:,}".replace(",", ".") + "đ"


def so(n, dec=0):
    """Định dạng số kiểu Việt Nam: 103.703,70"""
    s = f"{n:,.{dec}f}"
    return s.replace(",", "_").replace(".", ",").replace("_", ".")


CS = ["không", "một", "hai", "ba", "bốn", "năm", "sáu", "bảy", "tám", "chín"]


def _ba_so(n, day_du):
    tram, chuc, dv = n // 100, n // 10 % 10, n % 10
    out = []
    if day_du or tram:
        out += [CS[tram], "trăm"]
    if chuc == 0:
        if dv and (day_du or tram):
            out.append("linh")
    elif chuc == 1:
        out.append("mười")
    else:
        out += [CS[chuc], "mươi"]
    if dv:
        if dv == 1 and chuc > 1:
            out.append("mốt")
        elif dv == 5 and chuc > 0:
            out.append("lăm")
        else:
            out.append(CS[dv])
    return out


def doc_so(n):
    if n == 0:
        return "Không đồng"
    nhom, units = [], ["", "nghìn", "triệu", "tỷ"]
    while n:
        nhom.append(n % 1000); n //= 1000
    words = []
    for i in range(len(nhom) - 1, -1, -1):
        if nhom[i] == 0:
            continue
        words += _ba_so(nhom[i], i != len(nhom) - 1)
        if units[i % 4]:
            words.append(units[i % 4])
        elif i and i % 3 == 0:
            words.append("tỷ")
    s = " ".join(words) + " đồng"
    return s[0].upper() + s[1:]


class Item(BaseModel):
    mon: str
    sl: int = Field(ge=1, le=10)


class OrderIn(BaseModel):
    items: list[Item] = Field(min_length=1, max_length=3)


class SubmitIn(BaseModel):
    ma: str = Field(max_length=32)
    ten: str = Field(min_length=1, max_length=100)
    email: str = Field(max_length=120)
    mst: str = Field(max_length=20)


class LookupIn(BaseModel):
    ma: str = Field(default="", max_length=32)
    mst: str = Field(max_length=20)


def limited(request, kind, max_per_min):
    """Chống dò MST: mỗi IP chỉ được gọi max_per_min lần/phút cho từng loại thao tác."""
    key = (request.client.host if request.client else "?", kind)
    now = time.time()
    HITS[key] = [t for t in HITS[key] if now - t < 60] + [now]
    return len(HITS[key]) > max_per_min


def order_ts(o):
    if o["created_ts"]:
        return o["created_ts"]
    return int(datetime.strptime(o["created_at"], "%d/%m/%Y %H:%M:%S").replace(tzinfo=VN).timestamp())


def base_url(request):
    return (os.getenv("BASE_URL") or str(request.base_url)).rstrip("/")


# ---------------------------------------------------------------- PDF GTGT
def make_pdf(o, items, inv, company, base):
    buf = io.BytesIO()
    p = canvas.Canvas(buf, pagesize=A4)
    p.setTitle(f"Hóa đơn GTGT {inv['so']:07d}")
    w, h = A4
    L, R = 40, w - 40
    grey, red = HexColor("#555555"), HexColor("#c0141c")

    def lab(x, y, vi, en, val="", bold=False, size=9.5):
        p.setFont("F", size); p.setFillColor(black); p.drawString(x, y, vi)
        x += pdfmetrics.stringWidth(vi, "F", size) + 3
        p.setFont("F", size - 1.5); p.setFillColor(grey); p.drawString(x, y, f"({en}):")
        x += pdfmetrics.stringWidth(f"({en}):", "F", size - 1.5) + 4
        p.setFillColor(black); p.setFont("FB" if bold else "F", size); p.drawString(x, y, val)

    # chữ DEMO chìm
    p.saveState(); p.setFillColor(HexColor("#eef3ef")); p.setFont("FB", 110)
    p.translate(w / 2, h / 2 - 60); p.rotate(30); p.drawCentredString(0, 0, "DEMO"); p.restoreState()

    p.setLineWidth(1); p.rect(28, 40, w - 56, h - 68)

    # bên bán
    y = h - 60
    p.setFont("FB", 11); p.drawString(L + 10, y, SELLER["ten"])
    lab(L + 10, y - 15, "Địa chỉ", "Address", SELLER["dia_chi"])
    lab(L + 10, y - 30, "Mã số thuế", "Tax code", " ".join(SELLER["mst"]), bold=True)
    p.line(L, y - 42, R, y - 42)

    # tiêu đề
    y = h - 135
    p.setFont("FB", 17); p.drawCentredString(w / 2 - 40, y, "HÓA ĐƠN GIÁ TRỊ GIA TĂNG")
    p.setFont("FB", 11); p.drawCentredString(w / 2 - 40, y - 16, "(VAT INVOICE)")
    d = datetime.fromtimestamp(inv["ts"], VN)
    p.setFont("F", 9.5)
    p.drawCentredString(w / 2 - 40, y - 34,
                        f"Ngày (Date) {d.day:02d} tháng (month) {d.month:02d} năm (year) {d.year}")
    p.setFont("F", 7.5); p.setFillColor(grey)
    p.drawCentredString(w / 2 - 40, y - 48, "(BẢN THỂ HIỆN DEMO – KHÔNG CÓ GIÁ TRỊ PHÁP LÝ)")
    p.setFillColor(black)
    lab(R - 135, y - 10, "Ký hiệu", "Serial", SERIAL, bold=True)
    p.setFont("FB", 10); p.drawString(R - 135, y - 32, "Số")
    p.setFont("F", 8); p.setFillColor(grey); p.drawString(R - 118, y - 32, "(No.):")
    p.setFillColor(red); p.setFont("FB", 16); p.drawString(R - 88, y - 33, f"{inv['so']:07d}")
    p.setFillColor(black)

    # cửa hàng
    y = h - 215
    lab(L + 10, y, "Tên cửa hàng", "Store name", SHOP)
    lab(L + 10, y - 15, "Nhân viên", "Cashier", o["staff"])
    lab(w / 2 + 20, y - 15, "Số đơn hàng", "Order no.", o["id"])

    # người mua
    top = y - 27
    p.roundRect(L, top - 84, R - L, 84, 8)
    yy = top - 15
    lab(L + 10, yy, "Tên người mua hàng", "Buyer", inv["ten"], bold=True)
    lab(L + 10, yy - 15, "Tên đơn vị", "Company", company)
    lab(L + 10, yy - 30, "Mã số thuế", "Tax code", inv["mst"], bold=True)
    lab(L + 10, yy - 45, "Email", "Email", inv["email"])
    lab(L + 10, yy - 60, "Hình thức thanh toán", "Payment method", "TM/CK")

    # bảng hàng hóa
    cols = [L, L + 32, L + 250, L + 310, L + 360, L + 440, R]
    heads = [("STT", "No."), ("Tên hàng hóa, dịch vụ", "Description"), ("Đơn vị tính", "Unit"),
             ("Số lượng", "Quantity"), ("Đơn giá", "Unit price"), ("Thành tiền", "Amount")]
    y = top - 96
    th = 34
    p.rect(L, y - th, R - L, th)
    for i, (vi, en) in enumerate(heads):
        cx = (cols[i] + cols[i + 1]) / 2
        p.setFont("FB", 8.5); p.drawCentredString(cx, y - 14, vi)
        p.setFont("F", 7.5); p.setFillColor(grey); p.drawCentredString(cx, y - 26, f"({en})")
        p.setFillColor(black)
    y -= th
    p.setFont("FB", 8.5)
    for i, t in enumerate(["1", "2", "3", "4", "5", "6 = 4 x 5"]):
        p.drawCentredString((cols[i] + cols[i + 1]) / 2, y - 12, t)
    p.line(L, y - 17, R, y - 17)
    y -= 17
    row_h = 20
    n_rows = max(len(items), 5)
    p.setFont("F", 9)
    for k in range(n_rows):
        ry = y - row_h * (k + 1) + 6
        if k < len(items):
            it = items[k]
            don_gia = it["don_gia"] / (1 + VAT_RATE / 100)
            p.drawCentredString((cols[0] + cols[1]) / 2, ry, str(it["stt"]))
            p.drawString(cols[1] + 4, ry, it["mon"])
            p.drawCentredString((cols[2] + cols[3]) / 2, ry, "Phần")
            p.drawRightString(cols[4] - 4, ry, str(it["so_luong"]))
            p.drawRightString(cols[5] - 4, ry, so(don_gia, 2))
            p.drawRightString(cols[6] - 4, ry, so(round(don_gia * it["so_luong"])))
        if k < n_rows - 1:
            p.setDash(1, 2); p.line(L, y - row_h * (k + 1), R, y - row_h * (k + 1)); p.setDash()
    body_bottom = y - row_h * n_rows
    for x in cols[1:-1]:
        p.line(x, top - 96, x, body_bottom)
    p.rect(L, body_bottom, R - L, top - 96 - body_bottom)

    # tổng
    total = o["total"]
    sub = round(total / (1 + VAT_RATE / 100))
    vat = total - sub
    y = body_bottom
    for label_vi, label_en, val, extra in (
        ("Cộng tiền hàng", "Sub total", so(sub), None),
        ("Tiền thuế GTGT", "VAT amount", so(vat), f"{VAT_RATE}%"),
        ("Tổng tiền thanh toán", "Total of payment", so(total), None),
    ):
        p.rect(L, y - 18, R - L, 18)
        if extra:
            lab(L + 6, y - 13, "Thuế suất GTGT", "VAT rate", extra, bold=True, size=9)
        txt_w = pdfmetrics.stringWidth(label_vi, "F", 9) + pdfmetrics.stringWidth(f"({label_en}):", "F", 7.5) + 7
        lab(cols[5] - 8 - txt_w, y - 13, label_vi, label_en, size=9)
        p.setFont("FB", 9.5); p.drawRightString(R - 4, y - 13, val)
        y -= 18
    p.rect(L, y - 26, R - L, 26)
    lab(L + 6, y - 16, "Số tiền viết bằng chữ", "Amount in words", doc_so(total), bold=True)
    y -= 26

    # chữ ký
    y -= 30
    for cx, vi, en, s1, s2 in (
        (L + 110, "Người mua hàng", "Buyer", "(Chữ ký số (nếu có))", "(Digital signature (if any))"),
        (R - 110, "Người bán hàng", "Seller", "(Chữ ký điện tử, Chữ ký số)", "(E-Signature, Digital signature)"),
    ):
        p.setFont("FB", 10); p.drawCentredString(cx, y, f"{vi} ({en})")
        p.setFont("F", 8.5); p.drawCentredString(cx, y - 14, s1)
        p.setFillColor(grey); p.setFont("F", 7.5); p.drawCentredString(cx, y - 26, s2); p.setFillColor(black)
    bx, by, bw, bh = R - 215, y - 100, 210, 54
    p.setFillColor(HexColor("#e3f1e3")); p.setStrokeColor(HexColor("#9cc79c"))
    p.rect(bx, by, bw, bh, fill=1); p.setStrokeColor(black); p.setFillColor(HexColor("#1b5e20"))
    p.setFont("FB", 8); p.drawCentredString(bx + bw / 2, by + bh - 13, "Được ký điện tử bởi (bản demo)")
    p.drawCentredString(bx + bw / 2, by + bh - 26, SELLER["ten"])
    p.drawCentredString(bx + bw / 2, by + bh - 39, f"Ngày ký: {d:%d/%m/%Y}")
    p.setFillColor(black)

    # chân trang
    p.setFont("F", 8.5)
    p.drawCentredString(w / 2, 62, f"Mã nhận hóa đơn (Code for checking): {inv['ma_nhan']}   "
                                   f"tra cứu tại (Tracking): {base}/#tra-cuu")
    p.setFont("F", 7.5); p.setFillColor(grey)
    p.drawCentredString(w / 2, 50, "(Cần kiểm tra, đối chiếu khi lập, giao, nhận hóa đơn / "
                                   "Need to check, compare when making, delivering, receiving invoices)")
    p.drawRightString(w - 30, 28, "Trang 1/1")
    p.showPage(); p.save()
    return buf.getvalue()


def render_invoice(con, order_id, request):
    o = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    inv = con.execute("SELECT * FROM invoices WHERE order_id=?", (order_id,)).fetchone()
    items = con.execute("SELECT * FROM order_items WHERE order_id=? ORDER BY stt", (order_id,)).fetchall()
    cust = con.execute("SELECT ten FROM customers WHERE mst=?", (inv["mst"],)).fetchone()
    inv = dict(inv)
    inv["ts"] = int(datetime.strptime(inv["created_at"], "%d/%m/%Y %H:%M:%S").replace(tzinfo=VN).timestamp())
    pdf = make_pdf(o, items, inv, cust["ten"] if cust else "", base_url(request))
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="hoadon-{order_id}.pdf"'})


# ---------------------------------------------------------------- routes
@app.get("/")
def page_ban(request: Request):
    warn = ("Chưa kết nối database Postgres: đơn và hóa đơn đang lưu tạm, sẽ mất và tra cứu có thể không thấy. "
            "Vào Vercel → Storage → kết nối Neon cho project này rồi Redeploy.") if ON_VERCEL and not PG else ""
    return templates.TemplateResponse(request, "index.html",
                                      {"menu": MENU, "staff": STAFF, "shop": SHOP, "db_warn": warn})


@app.get("/api/health")
def health():
    """Kiểm tra nhanh web đang dùng database nào và database phản hồi nhanh hay chậm."""
    info = {"database": "postgres" if PG else ("sqlite (/tmp, dữ liệu sẽ mất)" if ON_VERCEL else "sqlite"),
            "vercel_region": os.getenv("VERCEL_REGION", "")}
    t = time.time()
    try:
        con = db()
        info["so_don"] = con.execute("SELECT COUNT(*) AS n FROM orders").fetchone()["n"]
        info["so_hoa_don"] = con.execute("SELECT COUNT(*) AS n FROM invoices").fetchone()["n"]
        con.close()
        info["ok"] = True
    except Exception as e:
        info.update(ok=False, loi=type(e).__name__)
    info["db_ms"] = round((time.time() - t) * 1000)
    return info


@app.get("/hoadon")
def page_hoa_don(request: Request, ma: str = ""):
    con = db()
    o = con.execute("SELECT * FROM orders WHERE id=?", (ma[:32],)).fetchone()
    done = o is not None and con.execute("SELECT 1 FROM invoices WHERE order_id=?", (o["id"],)).fetchone()
    items = con.execute("SELECT * FROM order_items WHERE order_id=? ORDER BY stt", (ma[:32],)).fetchall() if o else []
    con.close()
    ctx = {"shop": SHOP, "ma": ma[:32], "found": o is not None, "done": bool(done), "items": [dict(i) for i in items]}
    if o:
        ctx.update(order=dict(o), deadline=order_ts(o) + HAN_GIO * 3600, now=int(time.time()))
    return templates.TemplateResponse(request, "hoadon.html", ctx)


@app.get("/tra-cuu")
def page_tra_cuu(ma: str = ""):
    return RedirectResponse(f"/hoadon?ma={ma[:32]}")


@app.post("/api/orders")
def tao_don(body: OrderIn, request: Request):
    if any(i.mon not in MENU_MAP for i in body.items):
        return Response(status_code=400)
    rows = [(MENU_MAP[i.mon]["ten"], MENU_MAP[i.mon]["gia"], i.sl) for i in body.items]
    tong = sum(g * s for _, g, s in rows)
    oid = secrets.token_urlsafe(6)
    now = datetime.now(VN)
    thoi_gian = now.strftime("%d/%m/%Y %H:%M:%S")
    con = db()
    con.execute("INSERT INTO orders(id, created_at, staff, total, created_ts) VALUES(?,?,?,?,?)",
                (oid, thoi_gian, STAFF, tong, int(now.timestamp())))
    con.executemany("INSERT INTO order_items VALUES(?,?,?,?,?,?)",
                    [(oid, n + 1, t, g, s, g * s) for n, (t, g, s) in enumerate(rows)])
    con.commit(); con.close()
    link = f"{base_url(request)}/hoadon?ma={oid}"
    img = qrcode.make(link, box_size=8, border=2)
    b = io.BytesIO(); img.save(b, format="PNG")
    return {"id": oid, "quan": SHOP, "thoi_gian": thoi_gian, "nhan_vien": STAFF, "tong": tong, "link": link,
            "han_gio": HAN_GIO,
            "items": [{"stt": n + 1, "ten": t, "sl": s, "don_gia": g, "thanh_tien": g * s}
                      for n, (t, g, s) in enumerate(rows)],
            "qr": base64.b64encode(b.getvalue()).decode()}


@app.post("/api/xuat-hoa-don")
def xuat_hoa_don(body: SubmitIn, request: Request):
    if limited(request, "gui", 10):
        return Response("Thao tác quá nhanh, thử lại sau 1 phút.", status_code=429)
    mst, email, ten = body.mst.strip(), body.email.strip(), body.ten.strip()
    if not MST_RE.match(mst):
        return Response("Mã số thuế phải gồm 10 chữ số (hoặc 10 số + '-' + 3 số).", status_code=400)
    if not EMAIL_RE.match(email):
        return Response("Email không hợp lệ.", status_code=400)
    con = db()
    try:
        o = con.execute("SELECT * FROM orders WHERE id=?", (body.ma,)).fetchone()
        if not o:
            return Response("Không tìm thấy đơn hàng.", status_code=404)
        if con.execute("SELECT 1 FROM invoices WHERE order_id=?", (body.ma,)).fetchone():
            return Response("Đơn này đã được xuất hóa đơn.", status_code=409)
        if time.time() > order_ts(o) + HAN_GIO * 3600:
            return Response(f"Đã quá {HAN_GIO} giờ kể từ lúc lên đơn, không thể xuất hóa đơn.", status_code=410)
        try:
            con.execute("INSERT INTO invoices(order_id, ten, email, mst, created_at, ma_nhan) VALUES(?,?,?,?,?,?)",
                        (body.ma, ten, email, mst, datetime.now(VN).strftime("%d/%m/%Y %H:%M:%S"),
                         secrets.token_hex(5).upper()))
            con.commit()
        except Exception:  # hai người bấm Gửi cùng lúc cho một đơn
            con.rollback()
            return Response("Đơn này đã được xuất hóa đơn.", status_code=409)
        return render_invoice(con, body.ma, request)
    finally:
        con.close()


@app.post("/api/hoadon")
def lay_hoa_don(body: LookupIn, request: Request):
    if limited(request, "tra_cuu", 20):
        return Response("Bạn tra cứu quá nhiều lần, vui lòng chờ 1 phút rồi thử lại.", status_code=429)
    con = db()
    try:
        mst = body.mst.strip()
        if body.ma:
            row = con.execute("SELECT order_id FROM invoices WHERE order_id=? AND mst=?", (body.ma, mst)).fetchone()
        else:
            row = con.execute("SELECT order_id FROM invoices WHERE mst=? ORDER BY so DESC LIMIT 1", (mst,)).fetchone()
        if not row:
            return Response(status_code=404)
        return render_invoice(con, row["order_id"], request)
    finally:
        con.close()
