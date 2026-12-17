import os
import re
import html
import zipfile
import logging
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import aiosqlite
from pathlib import Path
from telegram import Update, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes,
    filters, ConversationHandler
)
import UnityPy

# ================== CẤU HÌNH ==================
BOT_TOKEN = os.getenv("BOT_TOKEN", "8466851320:AAHMSKVb3n_IX2nn57BSaoC-ypkEzsKxqsI")  # Nên đổi token mới
ADMIN_IDS = {8588555065, 8343227510}
CHANNEL_ID = "@QanhModChannel"          # hoặc -100xxxxxxxxxx
CHAT_ID = "@QanhModChat"                # hoặc -100xxxxxxxxxx
POINTS_PER_USE = 10
ORIGINAL_BUNDLE = "shaders.aAAwqINVg4UjewnSTrS0QWMxEE8~3D"
ZIP_ARCHIVE_NAME = "@qanhno1make"
ZIP_INNER_PATH = Path("com.garena.ffvn/files/contentcache/Optional/android/gameassetbundles") / ORIGINAL_BUNDLE
DB_PATH = "bot_data.db"
WEB_HOST = "0.0.0.0"
WEB_PORT = int(os.getenv("PORT", "8000"))
MAX_LOG_LINES = 500

TARGET_PATH_IDS = [-3333330928057165289, 3504935391519681939]

# ================== LOG & WEB SERVER ==================
log_buffer = deque(maxlen=MAX_LOG_LINES)
log_lock = threading.Lock()


class MemoryLogHandler(logging.Handler):
    def emit(self, record: logging.LogRecord):
        msg = self.format(record)
        with log_lock:
            log_buffer.append(msg)


formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)

stream_handler = logging.StreamHandler()
stream_handler.setFormatter(formatter)
root_logger.addHandler(stream_handler)

mem_handler = MemoryLogHandler()
mem_handler.setFormatter(formatter)
root_logger.addHandler(mem_handler)

logger = logging.getLogger(__name__)


def get_logs_text() -> str:
    with log_lock:
        if not log_buffer:
            return "Chưa có log nào."
        return "\n".join(log_buffer)


class LogWebHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")
            return

        if self.path == "/raw-logs":
            raw = get_logs_text().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        escaped_logs = html.escape(get_logs_text())
        page = f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta http-equiv="refresh" content="5" />
  <title>Bot Log Viewer</title>
  <style>
    body {{
      margin: 0;
      padding: 16px;
      background: #0f1117;
      color: #e6edf3;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    }}
    .bar {{
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      margin-bottom: 12px;
    }}
    a, button {{
      background: #21262d;
      color: #e6edf3;
      border: 1px solid #30363d;
      padding: 6px 12px;
      border-radius: 6px;
      text-decoration: none;
      font-size: 13px;
      cursor: pointer;
    }}
    pre {{
      background: #161b22;
      border: 1px solid #30363d;
      border-radius: 8px;
      padding: 14px;
      overflow-x: auto;
      white-space: pre-wrap;
      word-break: break-word;
      font-size: 12.5px;
      line-height: 1.45;
    }}
  </style>
</head>
<body>
  <div class="bar">
    <strong>Bot Live Logs (tự làm mới mỗi 5s)</strong>
    <a href="/logs">Làm mới</a>
    <a href="/raw-logs" target="_blank">Xem dạng text</a>
    <a href="/health" target="_blank">Health</a>
  </div>
  <pre id="logbox">{escaped_logs}</pre>
  <script>
    const box = document.getElementById("logbox");
    box.scrollTop = box.scrollHeight;
    window.scrollTo(0, document.body.scrollHeight);
  </script>
</body>
</html>"""
        encoded = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format, *args):
        # Tránh làm loãng log bot mỗi lần trình duyệt hoặc health check gọi vào
        return


def start_web_server():
    server = ThreadingHTTPServer((WEB_HOST, WEB_PORT), LogWebHandler)
    logger.info(f"Web log server đang chạy tại {WEB_HOST}:{WEB_PORT} (/logs, /health)")
    server.serve_forever()


WAITING_COLOR = 1


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# ================== DATABASE ==================
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                points INTEGER DEFAULT 0,
                referred_by INTEGER,
                joined_channel INTEGER DEFAULT 0,
                joined_chat INTEGER DEFAULT 0,
                total_created INTEGER DEFAULT 0
            )
        """)
        await db.commit()


async def get_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cur:
            row = await cur.fetchone()
            if row:
                return {
                    "user_id": row[0],
                    "points": row[1],
                    "referred_by": row[2],
                    "joined_channel": row[3],
                    "joined_chat": row[4],
                    "total_created": row[5]
                }
    return None


async def ensure_user(user_id: int, referred_by: int = None):
    user = await get_user(user_id)
    if not user:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO users (user_id, referred_by) VALUES (?, ?)",
                (user_id, referred_by)
            )
            await db.commit()
        return await get_user(user_id)
    return user


async def add_points(user_id: int, amount: int):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET points = points + ? WHERE user_id = ?",
            (amount, user_id)
        )
        await db.commit()


async def use_points(user_id: int, amount: int) -> bool:
    if is_admin(user_id):
        return True
    user = await get_user(user_id)
    if user and user["points"] >= amount:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE users SET points = points - ?, total_created = total_created + 1 WHERE user_id = ?",
                (amount, user_id)
            )
            await db.commit()
        return True
    return False


# ================== KIỂM TRA THAM GIA ==================
async def check_membership(context: ContextTypes.DEFAULT_TYPE, user_id: int):
    try:
        ch = await context.bot.get_chat_member(CHANNEL_ID, user_id)
        chat = await context.bot.get_chat_member(CHAT_ID, user_id)
        joined_ch = ch.status in ("member", "administrator", "creator")
        joined_chat = chat.status in ("member", "administrator", "creator")
        return joined_ch, joined_chat
    except Exception as e:
        logger.warning(f"Check membership error: {e}")
        return False, False


async def update_membership_points(context, user_id: int):
    user = await ensure_user(user_id)
    joined_ch, joined_chat = await check_membership(context, user_id)

    delta = 0

    if joined_ch and not user["joined_channel"]:
        delta += 1
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE users SET joined_channel = 1 WHERE user_id = ?", (user_id,))
            await db.commit()
    elif not joined_ch and user["joined_channel"]:
        delta -= 1
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE users SET joined_channel = 0 WHERE user_id = ?", (user_id,))
            await db.commit()

    if joined_chat and not user["joined_chat"]:
        delta += 1
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE users SET joined_chat = 1 WHERE user_id = ?", (user_id,))
            await db.commit()
    elif not joined_chat and user["joined_chat"]:
        delta -= 1
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("UPDATE users SET joined_chat = 0 WHERE user_id = ?", (user_id,))
            await db.commit()

    if delta != 0:
        await add_points(user_id, delta)
    return delta


# ================== SỬA SHADER & NÉN ZIP ==================
def modify_shaders(outline_color: tuple, xray_color: tuple, width: float, output_path: str):
    env = UnityPy.load(ORIGINAL_BUNDLE)
    for obj in env.objects:
        if obj.path_id in TARGET_PATH_IDS:
            data = obj.read()
            for p in data.m_ParsedForm.m_PropInfo.m_Props:
                if p.m_Name == "_OutLineColor":
                    p.m_DefValue_0_ = outline_color[0]
                    p.m_DefValue_1_ = outline_color[1]
                    p.m_DefValue_2_ = outline_color[2]
                    p.m_DefValue_3_ = outline_color[3]
                elif p.m_Name == "_XRayColor":
                    p.m_DefValue_0_ = xray_color[0]
                    p.m_DefValue_1_ = xray_color[1]
                    p.m_DefValue_2_ = xray_color[2]
                    p.m_DefValue_3_ = xray_color[3]
                elif p.m_Name == "_OutLineWidth":
                    p.m_DefValue_0_ = width
            data.save()
    with open(output_path, "wb") as f:
        f.write(env.file.save())


def create_shader_zip(bundle_path: str, zip_path: str):
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(bundle_path, arcname=ZIP_INNER_PATH.as_posix())


def parse_color_input(text: str):
    text = text.lower().replace(",", " ")
    text = re.sub(r"\s+", " ", text)

    outline_match = re.search(
        r"(?:viền|outline|màu viền)\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)", text
    )
    width_match = re.search(
        r"(?:độ dày|width|dày)\s*(?:viền)?\s*([0-9.]+)", text
    )
    inner_match = re.search(
        r"(?:trong|xray|màu trong|inner)\s*([0-9.]+)\s+([0-9.]+)\s+([0-9.]+)", text
    )

    if not (outline_match and width_match and inner_match):
        return None

    try:
        o = tuple(float(x) for x in outline_match.groups()) + (1.0,)
        w = float(width_match.group(1))
        i = tuple(float(x) for x in inner_match.groups()) + (1.0,)
        if not (1 <= w <= 20):
            return None
        return o, i, w
    except Exception:
        return None


# ================== HANDLERS ==================
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    args = context.args
    referred_by = None
    if args and args[0].isdigit() and int(args[0]) != user_id:
        referred_by = int(args[0])

    await ensure_user(user_id, referred_by)
    delta = await update_membership_points(context, user_id)

    keyboard = [
        [KeyboardButton("Mời Bạn Bè"), KeyboardButton("Tạo File Định Vị")],
        [KeyboardButton("Tài Khoản")]
    ]
    reply_markup = ReplyKeyboardMarkup(keyboard, resize_keyboard=True)

    text = (
        "Chào bạn! Bot hỗ trợ tạo file shader định vị (outline + xray).\n\n"
        "• Tham gia đầy đủ kênh + nhóm → +1 điểm\n"
        "• 10 điểm = 1 lần tạo file\n"
        "• Admin không giới hạn\n\n"
    )
    if delta > 0:
        text += f"✅ Bạn vừa nhận +{delta} điểm vì tham gia!\n"
    elif delta < 0:
        text += f"⚠️ Bạn bị trừ {abs(delta)} điểm vì rời nhóm/kênh.\n"

    await update.message.reply_text(text, reply_markup=reply_markup)


async def account(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await ensure_user(user_id)
    await update_membership_points(context, user_id)
    user = await get_user(user_id)

    text = (
        f"👤 *Tài khoản của bạn*\n"
        f"ID: `{user_id}`\n"
        f"Điểm hiện tại: *{user['points']}*\n"
        f"Đã tạo: {user['total_created']} lần\n"
        f"Tham gia kênh: {'✅' if user['joined_channel'] else '❌'}\n"
        f"Tham gia chat: {'✅' if user['joined_chat'] else '❌'}\n\n"
        f"10 điểm = 1 lần tạo file"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    bot_username = (await context.bot.get_me()).username
    link = f"https://t.me/{bot_username}?start={user_id}"
    await update.message.reply_text(
        f"Link mời của bạn:\n`{link}`\n\n"
        "Khi người khác dùng link này và tham gia đầy đủ kênh + nhóm, họ sẽ nhận điểm.",
        parse_mode="Markdown"
    )


async def create_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    await ensure_user(user_id)
    await update_membership_points(context, user_id)
    user = await get_user(user_id)

    if not is_admin(user_id) and user["points"] < POINTS_PER_USE:
        await update.message.reply_text(
            f"Bạn chỉ còn *{user['points']}* điểm.\n"
            f"Cần *{POINTS_PER_USE}* điểm để tạo file.\n"
            "Hãy mời bạn bè hoặc tham gia kênh/nhóm để nhận điểm.",
            parse_mode="Markdown"
        )
        return ConversationHandler.END

    await update.message.reply_text(
        "Gửi thông tin màu theo định dạng:\n\n"
        "`Màu Viền R G B | Độ Dày Viền <1-20> | Màu Trong R G B`\n\n"
        "Ví dụ:\n"
        "`Viền 1 0.84 0 | Độ Dày Viền 12 | Màu Trong 0.11 0.086 0.031`\n\n"
        "Hoặc:\n"
        "`Viền 1 1 0 | Độ Dày Viền 12 | Màu Trong 1 0 1`\n\n"
        "Màu dùng hệ 0→1 (không phải 0-255).\n"
        "Gõ /cancel để hủy.",
        parse_mode="Markdown"
    )
    return WAITING_COLOR


async def receive_color(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    text = update.message.text

    parsed = parse_color_input(text)
    if not parsed:
        await update.message.reply_text(
            "Định dạng không đúng. Thử lại:\n"
            "`Viền 1 0.84 0 | Độ Dày Viền 12 | Màu Trong 0.11 0.086 0.031`\n\n"
            "Hoặc gõ /cancel để hủy.",
            parse_mode="Markdown"
        )
        return WAITING_COLOR

    outline, xray, width = parsed

    if not await use_points(user_id, POINTS_PER_USE):
        await update.message.reply_text("Không đủ điểm.")
        return ConversationHandler.END

    await update.message.reply_text("⏳ Đang tạo file và đóng gói zip, chờ chút...")

    out_bundle = f"shaders_{user_id}_{int(width)}.bundle"
    out_zip = f"{ZIP_ARCHIVE_NAME}_{user_id}_{int(width)}.zip"

    try:
        modify_shaders(outline, xray, width, out_bundle)
        create_shader_zip(out_bundle, out_zip)

        with open(out_zip, "rb") as f:
            await update.message.reply_document(
                document=f,
                filename=f"{ZIP_ARCHIVE_NAME}.zip",
                caption=(
                    f"✅ *Xong!*\n"
                    f"Viền: `{outline[0]:.3f} {outline[1]:.3f} {outline[2]:.3f}`\n"
                    f"Độ dày: `{width}`\n"
                    f"Màu trong: `{xray[0]:.3f} {xray[1]:.3f} {xray[2]:.3f}`\n"
                    f"Đường dẫn trong zip: `{ZIP_INNER_PATH.as_posix()}`\n"
                    f"{'(Admin - không trừ điểm)' if is_admin(user_id) else f'-{POINTS_PER_USE} điểm'}"
                ),
                parse_mode="Markdown"
            )
    except Exception as e:
        logger.exception(e)
        await update.message.reply_text(f"❌ Lỗi khi tạo file:\n`{e}`", parse_mode="Markdown")
        if not is_admin(user_id):
            await add_points(user_id, POINTS_PER_USE)
    finally:
        for temp_path in (out_bundle, out_zip):
            if os.path.exists(temp_path):
                os.remove(temp_path)

    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Đã hủy.")
    return ConversationHandler.END


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text
    if text == "Tài Khoản":
        await account(update, context)
    elif text == "Mời Bạn Bè":
        await invite(update, context)
    elif text == "Tạo File Định Vị":
        return await create_start(update, context)
    else:
        await update.message.reply_text("Dùng các nút bên dưới nhé.")


# ================== MAIN ==================
async def post_init(app: Application):
    await init_db()


def main():
    if not Path(ORIGINAL_BUNDLE).exists():
        msg = f"❌ Thiếu file gốc: {ORIGINAL_BUNDLE} (đặt cùng thư mục với file chạy)"
        print(msg)
        logger.error(msg)
        return

    web_thread = threading.Thread(target=start_web_server, daemon=True)
    web_thread.start()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    conv = ConversationHandler(
        entry_points=[MessageHandler(filters.Regex("^Tạo File Định Vị$"), create_start)],
        states={
            WAITING_COLOR: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_color)]
        },
        fallbacks=[CommandHandler("cancel", cancel)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))

    logger.info("Bot đang chạy...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    import asyncio
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())
    main()
