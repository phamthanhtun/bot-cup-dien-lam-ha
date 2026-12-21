import os
import asyncio
import html
import http.client
import json
import time
import urllib.request
import urllib.parse
import urllib.error
import hashlib

# --- CẤU HÌNH ---
TELEGRAM_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN')
CHAT_ID = "7880436708"
LOG_FILE = "sent_logs.txt"
MAX_ATTEMPTS = 3
REQUEST_TIMEOUT = 15
MAX_RETRY_DELAY = 60

# Từ khóa khu vực (không phân biệt hoa thường)
WATCH_KEYWORDS = ("Vinh Quang", "Tân Hà Lâm Hà", "Hoài Đức")


def matching_areas(event):
    event_folded = event.casefold()
    return [keyword for keyword in WATCH_KEYWORDS if keyword.casefold() in event_folded]

def _read_telegram_response(response):
    try:
        result = json.load(response)
        return result if isinstance(result, dict) else {}
    except (ValueError, OSError, http.client.HTTPException):
        return {}


def send_telegram(message):
    """Return True only after Telegram confirms successful delivery."""
    if not TELEGRAM_TOKEN:
        print("❌ Chưa cấu hình TELEGRAM_BOT_TOKEN.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
    }).encode("utf-8")

    for attempt in range(1, MAX_ATTEMPTS + 1):
        status = None
        result = {}
        try:
            request = urllib.request.Request(url, data=payload, method="POST")
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                status = response.getcode()
                result = _read_telegram_response(response)
                if 200 <= status < 300 and result.get("ok") is True:
                    return True
        except urllib.error.HTTPError as error:
            status = error.code
            with error:
                result = _read_telegram_response(error)
        except (OSError, ValueError, http.client.HTTPException):
            # Exception messages may contain the token-bearing request URL.
            pass

        # HTTP errors take precedence; a 2xx response may carry an API error.
        code = status
        if type(status) is int and 200 <= status < 300:
            api_code = result.get("error_code")
            if type(api_code) is int:
                code = api_code
        transient = (
            code is None or code in (408, 429)
            or (type(code) is int and 500 <= code < 600)
            or (type(code) is int and 200 <= code < 300 and not result)
        )
        print(f"❌ Telegram chưa xác nhận (lần {attempt}/{MAX_ATTEMPTS}).")
        if not transient or attempt == MAX_ATTEMPTS:
            return False

        delay = 2 ** (attempt - 1)
        if code == 429:
            parameters = result.get("parameters")
            retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
            if type(retry_after) is int and retry_after >= 0:
                delay = max(delay, retry_after)
        if delay > MAX_RETRY_DELAY:
            print("❌ Telegram yêu cầu chờ quá lâu; giữ thông báo để thử lại sau.")
            return False
        time.sleep(delay)

    return False


def event_hash(content):
    # Preserve compatibility with existing sent_logs.txt.
    return hashlib.md5(content.encode("utf-8")).hexdigest()


def is_new_event(content):
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            return event_hash(content) not in f.read().splitlines()
    except FileNotFoundError:
        return True


def record_event(content):
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(event_hash(content) + "\n")


def process_events(content):
    sent_count = failed_count = 0
    attempted = set()
    for ev in content.split("KHU VỰC:"):
        areas = matching_areas(ev)
        if not areas:
            continue
        clean_ev = "KHU VỰC: " + ev.strip()
        key = event_hash(clean_ev)
        if key in attempted or not is_new_event(clean_ev):
            continue
        attempted.add(key)
        msg = f"🔔 <b>THÔNG BÁO CÚP ĐIỆN: {', '.join(areas)}</b>\n"
        msg += "📝 " + html.escape(clean_ev[:1000])
        if send_telegram(msg):
            record_event(clean_ev)
            print("✅ Đã gửi Telegram lịch mới: " + ", ".join(areas))
            sent_count += 1
        else:
            failed_count += 1

    print(f"🏁 Quét xong: {sent_count} thông báo thành công, {failed_count} thất bại.")
    if failed_count:
        raise RuntimeError("Có thông báo chưa gửi; không ghi lịch sử cho các thông báo đó.")
    return sent_count


async def run():
    if not TELEGRAM_TOKEN:
        raise RuntimeError("Chưa cấu hình TELEGRAM_BOT_TOKEN.")
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
        )
        page = await context.new_page()
        try:
            url = "https://www.cskh.evnspc.vn/TraCuu/LichNgungGiamCungCapDien"
            print("🚀 Bot bắt đầu tuần tra: " + ", ".join(WATCH_KEYWORDS))
            await page.goto(url, wait_until="networkidle", timeout=60000)
            
            await page.wait_for_selector("#tab-tab2")
            await page.click("#tab-tab2")
            await asyncio.sleep(3)

            await page.select_option("#idCongTyDienLuc", "PB03")
            await asyncio.sleep(4)
            await page.select_option("#idDienLuc", "PB0306")
            
            target_id = "#idThongTinLichNgungGiamMaDonVi"
            await page.wait_for_selector(target_id)
            await asyncio.sleep(5) 

            # Hốt sạch dữ liệu bảng để tránh sót lịch
            content = await page.inner_text(target_id)
            process_events(content)
        finally:
            await browser.close()

if __name__ == "__main__":
    asyncio.run(run())
