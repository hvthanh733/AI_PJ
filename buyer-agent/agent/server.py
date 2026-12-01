"""Máy chủ của app phía mua: phục vụ giao diện (PWA cho iPhone) và chạy tác tử lấy hóa đơn."""
import asyncio, os, re, secrets, time
from pathlib import Path

from fastapi import FastAPI, File, Form, Header, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from . import pipeline as P

BASE = Path(__file__).parent
ACCESS_CODE = os.getenv("ACCESS_CODE", "")  # để trống = ai có link cũng dùng được
JOBS = {}
MST_RE = re.compile(r"^\d{10}(-\d{3})?$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

app = FastAPI()
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")


@app.get("/")
def home():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/sw.js")
def sw():  # service worker phải nằm ở gốc để quản lý cả app
    return FileResponse(BASE / "static" / "sw.js", media_type="text/javascript")


@app.get("/api/config")
def config():
    return {"can_ma": bool(ACCESS_CODE), "model": P.LLM_MODEL, "co_key": bool(P.LLM_API_KEY)}


def denied(code):
    return ACCESS_CODE and code != ACCESS_CODE


@app.post("/api/scan")
async def scan(image: UploadFile = File(...), ten: str = Form(...), email: str = Form(...), mst: str = Form(...),
               x_access_code: str = Header(default="")):
    if denied(x_access_code):
        return JSONResponse({"loi": "Sai mã truy cập app."}, status_code=401)
    buyer = {"ten": ten.strip(), "email": email.strip(), "mst": mst.strip()}
    if not buyer["ten"] or not EMAIL_RE.match(buyer["email"]) or not MST_RE.match(buyer["mst"]):
        return JSONResponse({"loi": "Thông tin của bạn chưa hợp lệ, hãy kiểm tra ở tab Cá nhân."}, status_code=400)
    data = await image.read()
    if len(data) > 15 * 1024 * 1024:
        return JSONResponse({"loi": "Ảnh quá lớn."}, status_code=400)
    jid = secrets.token_urlsafe(8)
    JOBS[jid] = {"steps": [], "state": "running", "created": time.time(), "sent": False,
                 "compare": None, "pdf": None, "error": None, "bill": None, "so_hd": ""}
    asyncio.create_task(run_job(jid, data, buyer))
    for k in [k for k, j in JOBS.items() if time.time() - j["created"] > 6 * 3600]:
        JOBS.pop(k, None)
    return {"job": jid}


async def run_job(jid, img, buyer):
    job = JOBS[jid]

    def step(key, text, status="running"):
        for s in job["steps"]:
            if s["key"] == key:
                s.update(text=text, status=status)
                return
        job["steps"].append({"key": key, "text": text, "status": status})

    cur = "qr"
    try:
        step("qr", "Đang tìm mã QR trên ảnh bill…")
        link = await asyncio.to_thread(P.read_qr, img)

        cur = "ai"
        step("ai", f"Gen AI ({P.LLM_MODEL}) đang đọc nội dung bill…")
        bill = await asyncio.to_thread(P.ai_read_bill, img)
        job["bill"] = bill
        if link:
            step("qr", "Đã đọc được mã QR trên bill", "done")
        elif P.SELLER_URL and bill.get("ma_don"):
            link = f"{P.SELLER_URL}/hoadon?ma={bill['ma_don']}"
            step("qr", "Không đọc được QR, dùng mã đơn Gen AI đọc trên bill", "done")
        else:
            cur = "qr"
            raise P.StepError("Không đọc được mã QR. Hãy chụp lại rõ và thẳng hơn.")
        base, ma = P.link_info(link)
        names = ", ".join(f"{i.get('ten')} x{i.get('so_luong')}" for i in bill.get("items") or [])
        tong = f"{bill.get('tong_tien') or 0:,}".replace(",", ".")
        step("ai", f"Gen AI đọc bill: {names} – tổng {tong}đ", "done")

        cur = "web"
        step("web", f"Đang mở {base}/hoadon?ma={ma}…")
        def log(key, text, status="running"):
            nonlocal cur
            cur = key
            step(key, text, status)
            if key == "web" and status == "done":
                job["sent"] = True  # app trên điện thoại sẽ bắn thông báo khi thấy cờ này

        sent, pdf = await P.fill_and_fetch(base, ma, buyer, log)

        cur = "pdf"
        step("pdf", "Đã tìm thấy file PDF theo MST", "done")
        job["pdf"] = pdf

        cur = "check"
        step("check", "Đang đối chiếu PDF với bill…")
        info = P.parse_pdf(pdf)
        job["so_hd"] = info["so_hd"]
        job["ma"] = ma
        job["compare"] = P.compare(bill, info, buyer, ma)
        bad = sum(not r["khop"] for r in job["compare"])
        step("check", "Mọi thông tin đều khớp" if not bad else f"Có {bad} mục chưa khớp, bạn kiểm tra lại",
             "done" if not bad else "warn")
        job["state"] = "review"
    except P.StepError as e:
        step(cur, str(e), "error"); job["error"] = str(e); job["state"] = "error"
    except Exception as e:  # lỗi mạng, lỗi API...
        step(cur, f"Lỗi: {e}", "error"); job["error"] = str(e); job["state"] = "error"


@app.get("/api/jobs/{jid}")
def job_status(jid: str):
    j = JOBS.get(jid)
    if not j:
        return JSONResponse({"loi": "Không tìm thấy phiên xử lý."}, status_code=404)
    return {k: j[k] for k in ("steps", "state", "sent", "compare", "error", "bill", "so_hd")} | {"has_pdf": bool(j["pdf"])}


@app.get("/api/jobs/{jid}/pdf")
def job_pdf(jid: str):
    j = JOBS.get(jid)
    if not j or not j["pdf"]:
        return Response(status_code=404)
    return Response(j["pdf"], media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="hoadon-{j.get("ma", jid)}.pdf"'})
