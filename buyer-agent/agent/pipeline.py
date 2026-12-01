"""Tác tử lấy hóa đơn GTGT từ ảnh chụp bill.

Các bước:
  1. Đọc mã QR trên ảnh bill -> link /hoadon?ma=...
  2. Gen AI (Grok hoặc model tương thích OpenAI) đọc nội dung bill: quán, món, số lượng, tổng tiền.
  3. Mở trang /hoadon bằng trình duyệt tự động (Playwright), điền tên, Gmail, MST, bấm Gửi.
  4. Mở trang chủ web bán, dùng ô "Tra cứu hóa đơn GTGT" tìm theo MST và tải file PDF.
  5. Đối chiếu PDF với bill và thông tin người mua.
"""
import base64, json, os, re, unicodedata
from urllib.parse import urlparse, parse_qs

import cv2
import numpy as np

LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.x.ai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "grok-4")
LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("XAI_API_KEY", "")
SELLER_URL = os.getenv("SELLER_URL", "").rstrip("/")  # dự phòng khi không đọc được QR


class StepError(Exception):
    pass


# ------------------------------------------------------------------ 1. QR
def read_qr(img_bytes):
    img = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise StepError("Không mở được ảnh, hãy chụp lại.")
    det = cv2.QRCodeDetector()
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    tries = [img, gray, cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]]
    h, w = gray.shape
    for scale in (0.5, 0.35, 1.5):  # ảnh iPhone rất lớn, thu nhỏ thường đọc tốt hơn
        tries.append(cv2.resize(gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA))
    for t in tries:
        try:
            data, _, _ = det.detectAndDecode(t)
        except cv2.error:
            continue
        if data:
            return data
    return ""


def link_info(link):
    u = urlparse(link)
    ma = parse_qs(u.query).get("ma", [""])[0]
    if not ma or "/hoadon" not in u.path:
        raise StepError(f"Mã QR không phải link hóa đơn: {link}")
    return f"{u.scheme}://{u.netloc}", ma


# ------------------------------------------------------------------ 2. Gen AI đọc bill
PROMPT = """Đây là ảnh chụp phiếu đơn hàng (bill) của một quán ăn Việt Nam.
Hãy đọc bill và trả về DUY NHẤT một JSON đúng dạng sau, không giải thích thêm:
{"ten_quan": str, "nhan_vien": str, "thoi_gian": str, "ma_don": str,
 "items": [{"stt": int, "ten": str, "so_luong": int, "thanh_tien": int}],
 "tong_tien": int}
Số tiền ghi bằng số nguyên đồng (ví dụ "140.000đ" -> 140000). Trường nào không đọc được thì để null."""


def ai_read_bill(img_bytes):
    if not LLM_API_KEY:
        raise StepError("Chưa cấu hình API key cho Gen AI (XAI_API_KEY).")
    from openai import OpenAI

    small = shrink(img_bytes)
    client = OpenAI(api_key=LLM_API_KEY, base_url=LLM_BASE_URL, timeout=90)
    r = client.chat.completions.create(
        model=LLM_MODEL,
        temperature=0,
        messages=[{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(small).decode(),
                                                "detail": "high"}},
            {"type": "text", "text": PROMPT},
        ]}],
    )
    text = r.choices[0].message.content or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise StepError("Gen AI không trả về dữ liệu bill hợp lệ.")
    return json.loads(m.group(0))


def shrink(img_bytes, max_side=1600):
    img = cv2.imdecode(np.frombuffer(img_bytes, np.uint8), cv2.IMREAD_COLOR)
    h, w = img.shape[:2]
    k = max_side / max(h, w)
    if k < 1:
        img = cv2.resize(img, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()


# ------------------------------------------------------------------ 3 + 4. Trình duyệt tự động
async def fill_and_fetch(base, ma, buyer, log):
    """Điền form trên /hoadon rồi tra cứu PDF bằng MST trên trang chủ. Trả về (thông báo gửi, pdf bytes)."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(locale="vi-VN")
        try:
            await page.goto(f"{base}/hoadon?ma={ma}", wait_until="domcontentloaded", timeout=30000)
            body = await page.inner_text("body")
            if "Không tìm thấy đơn hàng" in body:
                raise StepError("Web bán không tìm thấy đơn hàng trong QR.")
            if await page.locator("#f").count():
                if await page.locator("#send").is_disabled():
                    raise StepError("Đơn đã quá 3 giờ, web bán không cho xuất hóa đơn nữa.")
                log("web", "Đã mở trang hóa đơn, đang điền tên, Gmail, MST và bấm Gửi…")
                await page.fill("#ten", buyer["ten"])
                await page.fill("#email", buyer["email"])
                await page.fill("#mst", buyer["mst"])
                await page.click("#send")
                await page.wait_for_function(
                    "() => ['ok','bad'].includes(document.getElementById('msg').className)", timeout=30000)
                msg = (await page.inner_text("#msg")).strip()
                if await page.get_attribute("#msg", "class") != "ok":
                    raise StepError(f"Web bán từ chối: {msg}")
                sent = msg
            else:
                sent = "Đơn này đã được xuất hóa đơn từ trước, chuyển sang tra cứu."
            log("web", sent, "done")

            log("pdf", "Đang tra cứu hóa đơn bằng MST trên web bán…")
            await page.goto(f"{base}/", wait_until="domcontentloaded", timeout=30000)
            await page.fill("#lookup #mst", buyer["mst"])
            async with page.expect_response(lambda r: r.url.endswith("/api/hoadon"), timeout=30000) as info:
                await page.click("#lookup #btn")
            resp = await info.value
            if resp.status == 429:
                raise StepError("Web bán báo tra cứu quá nhiều lần, thử lại sau 1 phút.")
            if resp.status != 200:
                raise StepError("Tra cứu theo MST không tìm thấy hóa đơn.")
            return sent, await resp.body()
        finally:
            await browser.close()


# ------------------------------------------------------------------ 5. Đối chiếu
def norm(s):
    s = unicodedata.normalize("NFC", str(s or "")).casefold()
    return re.sub(r"\s+", " ", s).strip()


def money(s):
    return int(re.sub(r"[^\d]", "", s) or 0)


def parse_pdf(pdf_bytes):
    import io
    from pypdf import PdfReader

    text = "\n".join(pg.extract_text() or "" for pg in PdfReader(io.BytesIO(pdf_bytes)).pages)
    text = unicodedata.normalize("NFC", text)

    def grab(pattern):
        m = re.search(pattern, text)
        return m.group(1).strip() if m else ""

    items = []
    for m in re.finditer(r"^\s*(\d+)\s+(.+?)\s+Phần\s+(\d+)\s+[\d.,]+\s+([\d.]+)\s*$", text, re.M):
        items.append({"stt": int(m.group(1)), "ten": m.group(2).strip(), "so_luong": int(m.group(3))})
    return {
        "so_hd": grab(r"\(No\.\):\s*(\d+)"),
        "ma_don": grab(r"\(Order no\.\):\s*(\S+)"),
        "ten_quan": grab(r"\(Store name\):\s*(.+)"),
        "nguoi_mua": grab(r"\(Buyer\):\s*(.+)"),
        "mst_all": re.findall(r"\(Tax code\):\s*([\d -]+)", text),
        "email": grab(r"Email \(Email\):\s*(\S+)"),
        "tong_tien": money(grab(r"\(Total of payment\):\s*([\d.]+)")),
        "items": items,
        "text": text,
    }


def compare(bill, pdf, buyer, ma_qr):
    rows = []

    def add(muc, a, b, ok):
        rows.append({"muc": muc, "bill": a, "pdf": b, "khop": bool(ok)})

    mst_pdf = next((m.replace(" ", "") for m in pdf["mst_all"] if m.replace(" ", "") == buyer["mst"]), "")
    add("Mã đơn", bill.get("ma_don") or ma_qr, pdf["ma_don"], pdf["ma_don"] == ma_qr)
    add("Tên quán", bill.get("ten_quan"), pdf["ten_quan"], norm(bill.get("ten_quan")) == norm(pdf["ten_quan"]))
    pdf_items = {norm(i["ten"]): i["so_luong"] for i in pdf["items"]}
    bill_items = bill.get("items") or []
    for it in bill_items:
        q = pdf_items.get(norm(it.get("ten")))
        add(f"Món: {it.get('ten')}", f"SL {it.get('so_luong')}", f"SL {q}" if q is not None else "không có",
            q is not None and q == it.get("so_luong"))
    if len(bill_items) != len(pdf["items"]):
        add("Số dòng món", len(bill_items), len(pdf["items"]), False)
    add("Tổng tiền", f"{bill.get('tong_tien') or 0:,}đ".replace(",", "."),
        f"{pdf['tong_tien']:,}đ".replace(",", "."), bill.get("tong_tien") == pdf["tong_tien"])
    add("Người mua", buyer["ten"], pdf["nguoi_mua"], norm(buyer["ten"]) == norm(pdf["nguoi_mua"]))
    add("Gmail", buyer["email"], pdf["email"], norm(buyer["email"]) == norm(pdf["email"]))
    add("MST", buyer["mst"], mst_pdf or "không khớp", bool(mst_pdf))
    return rows
