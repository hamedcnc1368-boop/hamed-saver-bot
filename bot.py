"""Telegram bot: send it a post link (Instagram, Facebook, X/Twitter, TikTok, ...)
and it sends back every photo, video and GIF in that post, one by one."""
import asyncio
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("bot")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

TOKEN = os.environ["BOT_TOKEN"]
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL", "")
PORT = int(os.environ.get("PORT", "10000"))
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_USERS", "").replace(" ", "").split(",") if x}
MAX_UPLOAD = 49 * 1024 * 1024          # Telegram Bot API limit is 50 MB
PHOTO_LIMIT = 10 * 1024 * 1024
TIMEOUT = 240

URL_RE = re.compile(r"https?://\S+")
IMG = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
VID = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}
GIF = {".gif"}

# Optional cookies (Netscape format) so private-ish / login-walled posts work
COOKIES = None
if os.environ.get("COOKIES"):
    COOKIES = "/tmp/cookies.txt"
    Path(COOKIES).write_text(os.environ["COOKIES"])


AUTH_RE = re.compile(r"login|log in|logged.in|cookies|rate.?limit|429|401|403|checkpoint|authenticat|sign in", re.I)


async def run(cmd: list[str], errs: list | None = None) -> int:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        return -1
    if proc.returncode:
        text = err.decode(errors="ignore")[-500:]
        log.warning("%s failed: %s", cmd[0], text)
        if errs is not None:
            errs.append(text)
    return proc.returncode


def media_files(folder: Path) -> list[Path]:
    files = [p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() in IMG | VID | GIF]
    return sorted(files, key=lambda p: p.name)


async def download(url: str, folder: Path, errs: list | None = None) -> list[Path]:
    cookie = ["--cookies", COOKIES] if COOKIES else []
    # 1) gallery-dl: best for photo carousels / albums / GIFs
    await run(["gallery-dl", *cookie, "-D", str(folder / "g"), url], errs)
    files = media_files(folder)
    if files:
        return files
    # 2) yt-dlp: best for videos (TikTok, reels, X videos, Facebook ...)
    await run(["yt-dlp", *cookie, "--no-playlist", "--no-warnings",
               "-f", "bv*[ext=mp4][filesize<45M]+ba[ext=m4a]/b[ext=mp4][filesize<48M]/bv*+ba/b",
               "--merge-output-format", "mp4",
               "-o", str(folder / "y" / "%(id)s_%(autonumber)s.%(ext)s"), url], errs)
    files = media_files(folder)
    if files:
        return files
    # 3) yt-dlp again allowing playlists (multi-video posts)
    await run(["yt-dlp", *cookie, "--yes-playlist", "--no-warnings", "-f", "b",
               "-o", str(folder / "p" / "%(playlist_index)s.%(ext)s"), url], errs)
    return media_files(folder)


async def send_file(update: Update, path: Path) -> bool:
    size = path.stat().st_size
    ext = path.suffix.lower()
    msg = update.effective_message
    if size > MAX_UPLOAD:
        await msg.reply_text(f"⚠️ یک فایل ({size // (1024*1024)} مگابایت) از حد ۵۰ مگابایتی تلگرام بزرگ‌تر بود و ارسال نشد.")
        return False
    with path.open("rb") as f:
        if ext in IMG and size <= PHOTO_LIMIT and ext != ".heic":
            await msg.reply_photo(f, read_timeout=120, write_timeout=120)
        elif ext in GIF:
            await msg.reply_animation(f, read_timeout=120, write_timeout=120)
        elif ext in VID:
            await msg.reply_video(f, supports_streaming=True, read_timeout=300, write_timeout=300)
        else:
            await msg.reply_document(f, read_timeout=300, write_timeout=300)
    return True


async def start(update: Update, _: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "سلام! 👋\nلینک پست اینستاگرام، فیسبوک، توییتر (X)، تیک‌تاک و مشابه‌ها رو برام بفرست؛ "
        "همهٔ عکس‌ها، ویدیوها و گیف‌هاش رو جدا جدا برات می‌فرستم تا توی گوشیت ذخیره کنی.")


async def handle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if ALLOWED and update.effective_user.id not in ALLOWED:
        await msg.reply_text("این ربات خصوصیه.")
        return
    urls = URL_RE.findall(msg.text or msg.caption or "")
    if not urls:
        await msg.reply_text("لطفاً لینک پست رو بفرست.")
        return
    for url in urls[:5]:
        status = await msg.reply_text("⏳ در حال دریافت…")
        await context.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
        folder = Path(tempfile.mkdtemp())
        try:
            errs: list = []
            files = await download(url, folder, errs)
            if not files:
                host = re.sub(r"^https?://(www\.)?", "", url).split("/")[0]
                if any(AUTH_RE.search(e) for e in errs):
                    # Marker the admin checks in Render logs to know cookies need refreshing
                    log.error("ALERT_LOGIN_REQUIRED host=%s cookies=%s", host, bool(COOKIES))
                    await status.edit_text("⚠️ این سایت فعلاً اجازهٔ دانلود نمی‌ده. مشکل ثبت شد و به‌زودی درست می‌شه؛ کمی بعد دوباره امتحان کن.")
                else:
                    log.warning("ALERT_NO_MEDIA host=%s", host)
                    await status.edit_text("❌ نتونستم از این لینک چیزی بگیرم. شاید پست خصوصی یا حذف شده باشه.")
                continue
            sent = 0
            for p in files:
                try:
                    sent += await send_file(update, p)
                except Exception as e:  # keep going with the rest
                    log.exception("send failed: %s", e)
            await status.edit_text(f"✅ {sent} فایل ارسال شد." if sent else "❌ ارسال ناموفق بود.")
        finally:
            shutil.rmtree(folder, ignore_errors=True)


def main():
    app = (Application.builder().token(TOKEN).concurrent_updates(3)
           .read_timeout(60).write_timeout(300).build())
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.TEXT | filters.CAPTION, handle))
    if PUBLIC_URL:
        path = TOKEN.split(":")[0]
        app.run_webhook(listen="0.0.0.0", port=PORT, url_path=path,
                        webhook_url=f"{PUBLIC_URL.rstrip('/')}/{path}",
                        drop_pending_updates=False)
    else:
        app.run_polling()


if __name__ == "__main__":
    main()
