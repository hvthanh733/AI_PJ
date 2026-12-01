"""Đóng gói toàn bộ code trong thư mục agent/ vào một notebook Colab tự chứa (run_on_colab.ipynb).
Chạy lại script này mỗi khi sửa code:  python tools/build_notebook.py
"""
import base64, json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
cells = []


def md(text):
    cells.append({"cell_type": "markdown", "metadata": {}, "source": text.strip("\n").splitlines(True)})


def code(text, hidden=False):
    meta = {"cellView": "form"} if hidden else {}
    cells.append({"cell_type": "code", "metadata": meta, "execution_count": None, "outputs": [],
                  "source": text.strip("\n").splitlines(True)})


md("""
# Tác tử lấy hóa đơn GTGT (phía mua)

Notebook này chạy **máy chủ của app trên iPhone**: nhận ảnh bill → đọc QR → Gen AI đọc bill → tự mở web của quán,
điền tên / Gmail / MST, bấm Gửi → tra cứu PDF bằng MST → đối chiếu với bill.

**Trước khi chạy:**
1. Bấm biểu tượng 🔑 (Secrets) ở thanh bên trái, thêm secret `XAI_API_KEY` = API key Grok của bạn, bật *Notebook access*.
2. Web bán (hoa-don-web) phải đang chạy ở một địa chỉ **công khai** (đã deploy, có `BASE_URL`), vì Colab không vào được `localhost` trên máy bạn.

Sau đó chọn **Runtime → Run all**. Cuối cùng sẽ hiện link `https://…` và mã QR: dùng camera iPhone quét để mở app.
""")

code("""
#@title 1. Cấu hình
LLM_MODEL = "grok-4"                    #@param {type:"string"}
LLM_BASE_URL = "https://api.x.ai/v1"    #@param {type:"string"}
SELLER_URL = ""                          #@param {type:"string"}
ACCESS_CODE = ""                         #@param {type:"string"}
NGROK_DOMAIN = ""                        #@param {type:"string"}
# LLM_MODEL: model có hỗ trợ đọc ảnh. Dùng nhà cung cấp khác tương thích OpenAI thì đổi LLM_BASE_URL.
# SELLER_URL: địa chỉ web bán, chỉ dùng dự phòng khi không đọc được QR (vd https://hoadon-demo.onrender.com).
# ACCESS_CODE: đặt nếu muốn chỉ ai biết mã mới dùng được app (tránh người lạ dùng API key của bạn).
# NGROK_DOMAIN: để trống sẽ dùng Cloudflare (link đổi mỗi lần chạy). Muốn link cố định thì tạo tài khoản ngrok,
#   lấy domain tĩnh miễn phí, điền vào đây và thêm secret NGROK_AUTHTOKEN.
from google.colab import userdata
def secret(name):
    try: return userdata.get(name)
    except Exception: return ""
XAI_API_KEY = secret("XAI_API_KEY")
NGROK_AUTHTOKEN = secret("NGROK_AUTHTOKEN")
print("API key:", "đã có" if XAI_API_KEY else "CHƯA CÓ – thêm secret XAI_API_KEY rồi chạy lại ô này")
""", hidden=True)

code("""
#@title 2. Cài thư viện và trình duyệt tự động (mất khoảng 1–2 phút)
!pip -q install fastapi "uvicorn>=0.29" python-multipart "openai>=1.30" "playwright>=1.44" "pypdf>=4.0" opencv-python-headless "qrcode[pil]" pyngrok
!python -m playwright install --with-deps chromium > /tmp/pw.log 2>&1 && echo "Đã cài Chromium cho Playwright"
""", hidden=True)

files = {}
for p in sorted((ROOT / "agent").rglob("*")):
    if p.is_file() and "__pycache__" not in p.parts:
        files[p.relative_to(ROOT).as_posix()] = p
text_files = {k: v for k, v in files.items() if v.suffix in (".py", ".html", ".js", ".webmanifest")}
bin_files = {k: v for k, v in files.items() if k not in text_files}

src = ["#@title 3. Ghi code của tác tử ra đĩa", "import base64, os", "FILES = {"]
for k, v in text_files.items():
    src.append(f"    {k!r}: {v.read_text(encoding='utf-8')!r},")
src.append("}")
src.append("BIN = {")
for k, v in bin_files.items():
    src.append(f"    {k!r}: {base64.b64encode(v.read_bytes()).decode()!r},")
src.append("}")
src.append("""for path, text in FILES.items():
    os.makedirs(os.path.dirname("/content/" + path), exist_ok=True)
    open("/content/" + path, "w", encoding="utf-8").write(text)
for path, data in BIN.items():
    os.makedirs(os.path.dirname("/content/" + path), exist_ok=True)
    open("/content/" + path, "wb").write(base64.b64decode(data))
print("Đã ghi", len(FILES) + len(BIN), "file vào /content/agent")""")
code("\n".join(src), hidden=True)

code("""
#@title 4. Chạy máy chủ app + mở đường hầm HTTPS cho iPhone
import os, re, subprocess, time, urllib.request
os.chdir("/content")
subprocess.run("pkill -f 'uvicorn agent.server' ; pkill -f cloudflared", shell=True)
env = dict(os.environ, LLM_API_KEY=XAI_API_KEY, LLM_MODEL=LLM_MODEL, LLM_BASE_URL=LLM_BASE_URL,
           SELLER_URL=SELLER_URL, ACCESS_CODE=ACCESS_CODE)
server = subprocess.Popen(["python", "-m", "uvicorn", "agent.server:app", "--host", "0.0.0.0", "--port", "8000"],
                          env=env, stdout=open("/content/server.log", "w"), stderr=subprocess.STDOUT)
for _ in range(30):
    try:
        urllib.request.urlopen("http://127.0.0.1:8000/api/config"); break
    except Exception:
        time.sleep(1)
else:
    raise SystemExit("Máy chủ không khởi động được, xem ô 5 (log).")

if NGROK_DOMAIN and NGROK_AUTHTOKEN:
    from pyngrok import ngrok
    ngrok.set_auth_token(NGROK_AUTHTOKEN)
    PUBLIC_URL = ngrok.connect(8000, domain=NGROK_DOMAIN).public_url
else:
    if not os.path.exists("/content/cloudflared"):
        urllib.request.urlretrieve(
            "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64", "/content/cloudflared")
        os.chmod("/content/cloudflared", 0o755)
    tunnel = subprocess.Popen(["/content/cloudflared", "tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:8000"],
                              stdout=open("/content/tunnel.log", "w"), stderr=subprocess.STDOUT)
    PUBLIC_URL = ""
    for _ in range(60):
        m = re.search(r"https://[a-z0-9-]+\\.trycloudflare\\.com", open("/content/tunnel.log").read())
        if m: PUBLIC_URL = m.group(0); break
        time.sleep(1)
    if not PUBLIC_URL:
        raise SystemExit("Không mở được đường hầm Cloudflare, chạy lại ô này.")

import qrcode
from IPython.display import display, HTML
qr = qrcode.make(PUBLIC_URL); qr.save("/content/app_qr.png")
print("Link app:", PUBLIC_URL)
display(HTML(f'<p style="font-size:16px">Mở camera iPhone quét mã dưới đây, hoặc mở <a href="{PUBLIC_URL}" target="_blank">{PUBLIC_URL}</a> bằng Safari.'
             '<br>Sau đó bấm nút Chia sẻ → <b>Thêm vào MH chính</b> để dùng như một app và nhận thông báo.</p>'))
from IPython.display import Image as _Img; display(_Img("/content/app_qr.png", width=220))
print("Giữ tab Colab này mở trong lúc dùng app. Đóng tab hoặc hết phiên thì app ngừng chạy.")
""", hidden=True)

code("""
#@title 5. Xem log máy chủ (chạy khi cần kiểm tra lỗi)
print(open("/content/server.log").read()[-4000:])
""", hidden=True)

nb = {"cells": cells, "metadata": {"colab": {"provenance": []}, "kernelspec": {"name": "python3", "display_name": "Python 3"},
                                   "language_info": {"name": "python"}}, "nbformat": 4, "nbformat_minor": 0}
out = ROOT / "run_on_colab.ipynb"
out.write_text(json.dumps(nb, ensure_ascii=False, indent=1), encoding="utf-8")
print("Đã tạo", out)
