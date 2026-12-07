import os
import re
import imaplib
import email
import sqlite3
import logging
import html
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from email.header import decode_header
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

# --- CONFIGURATION (Use Render Environment Variables) ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
EMAIL_USER = os.getenv("EMAIL_USER") 
EMAIL_PASS = os.getenv("EMAIL_PASS") 
ALLOWED_CHAT_ID = os.getenv("CHAT_ID") 

DB_FILE = "bot_data.db"
TXT_FILE = "dot_trick.txt"

# --- HEALTH CHECK SERVER (Keeps Render Awake) ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")
        
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# --- FILE & DB SETUP ---
def init_files():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS verified (email TEXT PRIMARY KEY)''')
    c.execute('''CREATE TABLE IF NOT EXISTS pending_msgs (email TEXT PRIMARY KEY, message_id INTEGER)''')
    conn.commit()
    conn.close()

    if not os.path.exists(TXT_FILE):
        with open(TXT_FILE, "w") as f:
            pass

def get_unverified_gmails(count=1):
    if not os.path.exists(TXT_FILE):
        return []
    with open(TXT_FILE, "r") as f:
        lines = [line.strip() for line in f if line.strip()]
    
    to_send = lines[:count]
    remaining = lines[count:]
    
    with open(TXT_FILE, "w") as f:
        for line in remaining:
            f.write(f"{line}\n")
            
    return to_send

def count_unverified_gmails():
    if not os.path.exists(TXT_FILE):
        return 0
    with open(TXT_FILE, "r") as f:
        return len([line for line in f if line.strip()])

def add_verified_email(email_addr):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO verified (email) VALUES (?)", (email_addr,))
    conn.commit()
    conn.close()

def get_verified_gmail():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT email FROM verified LIMIT 1")
    row = c.fetchone()
    conn.close()
    return row[0] if row else None

def remove_verified_email(email_addr):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM verified WHERE email = ?", (email_addr,))
    conn.commit()
    conn.close()

def count_verified_gmails():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM verified")
    count = c.fetchone()[0]
    conn.close()
    return count

def save_pending_msg(email_addr, msg_id):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO pending_msgs (email, message_id) VALUES (?, ?)", (email_addr, msg_id))
    conn.commit()
    conn.close()

def get_pending_msg(email_addr):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("SELECT message_id FROM pending_msgs WHERE email = ?", (email_addr,))
    row = c.fetchone()
    conn.close()
    return row[0] if row else None

def clear_pending_msg(email_addr):
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute("DELETE FROM pending_msgs WHERE email = ?", (email_addr,))
    conn.commit()
    conn.close()

# --- EMAIL PARSING LOGIC ---
def extract_email_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                return part.get_payload(decode=True).decode(errors="ignore")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return part.get_payload(decode=True).decode(errors="ignore")
    else:
        return msg.get_payload(decode=True).decode(errors="ignore")
    return ""

async def process_email(raw_email, context: ContextTypes.DEFAULT_TYPE):
    msg = email.message_from_bytes(raw_email)
    subject, encoding = decode_header(msg["Subject"])[0]
    if isinstance(subject, bytes):
        subject = subject.decode(encoding if encoding else "utf-8")
    
    subject_lower = subject.lower()
    body = extract_email_body(msg)
    
    # 1. AUTO-DELETE ON SUCCESS
    if "successful" in subject_lower or "welcome" in subject_lower or "verified" in subject_lower:
        msg_id = get_pending_msg(EMAIL_USER)
        if msg_id:
            try:
                await context.bot.delete_message(chat_id=ALLOWED_CHAT_ID, message_id=msg_id)
                add_verified_email(EMAIL_USER)
                clear_pending_msg(EMAIL_USER)
            except Exception as e:
                logging.error(f"Failed to delete message: {e}")
        return

    # 2. VERIFICATION LINK
    link_match = re.search(r'(https://mtacc\.mobilelegends\.com/v2\.1/inemail/activation\?[^\s]+)', body)
    if link_match:
        link = link_match.group(1).replace("&amp;", "&")
        keyboard = [
            [InlineKeyboardButton("Verify✅", url=link)],
            [InlineKeyboardButton("❌ Delete Message", callback_data="delete_msg")]
        ]
        message_text = f"🔔 <b>New Verify Link!</b>\nFor: <code>{EMAIL_USER}</code>"
        
        sent_msg = await context.bot.send_message(
            chat_id=ALLOWED_CHAT_ID, 
            text=message_text, 
            reply_markup=InlineKeyboardMarkup(keyboard), 
            parse_mode="HTML" # Changed to HTML for clean formatting
        )
        save_pending_msg(EMAIL_USER, sent_msg.message_id)
        return

    # 3. OTP CODE
    otp_match = re.search(r'\b(\d{6})\b', body)
    if otp_match:
        otp = otp_match.group(1)
        message_text = f"🔐 <b>New OTP Code</b>\nFor: <code>{EMAIL_USER}</code>\n\nCode: <code>{otp}</code>"
        await context.bot.send_message(chat_id=ALLOWED_CHAT_ID, text=message_text, parse_mode="HTML")

# --- BACKGROUND EMAIL MONITORING ---
async def email_monitor(context: ContextTypes.DEFAULT_TYPE):
    if not EMAIL_USER or not EMAIL_PASS:
        return
        
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(EMAIL_USER, EMAIL_PASS)
        mail.select("inbox")

        status, messages = mail.search(None, '(UNSEEN FROM "account@moonton.com")')
        
        if status == "OK" and messages[0]:
            for email_id in messages[0].split():
                status, msg_data = mail.fetch(email_id, "(RFC822)")
                for response_part in msg_data:
                    if isinstance(response_part, tuple):
                        await process_email(response_part[1], context)
                mail.store(email_id, '+FLAGS', '\\Seen')
        mail.logout()
    except Exception as e:
        logging.error(f"Error checking email: {e}")

# --- TELEGRAM BOT HANDLERS ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    await update.message.reply_text(
        "🚀 <b>Bot is active.</b>\n\nCommands:\n/status\n/gmails\n/use", 
        parse_mode="HTML"
    )

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    unverified = count_unverified_gmails()
    verified = count_verified_gmails()
    
    msg = (
        f"<b>Status</b>\n"
        f"Verified: <code>{verified}</code>\n"
        f"Unverified: <code>{unverified}</code>"
    )
    await update.message.reply_text(msg, parse_mode="HTML")

async def get_gmails(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    
    # Only get 1 email
    emails = get_unverified_gmails(1) 
    
    if not emails:
        await update.message.reply_text("⚠️ <b>No more unverified Gmails left in the file.</b>", parse_mode="HTML")
        return

    email_addr = emails[0]
    keyboard = [[InlineKeyboardButton("🗑️ Copied & Delete", callback_data="delete_msg")]]
    
    await update.message.reply_text(
        f"<b>New Gmail!</b>\n<code>{html.escape(email_addr)}</code>",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML"
    )

async def use_gmail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    
    email_addr = get_verified_gmail()
    if not email_addr:
        await update.message.reply_text("⚠️ <b>No verified Gmails left in the database.</b>", parse_mode="HTML")
        return

    keyboard = [[InlineKeyboardButton("Used ✅", callback_data=f"used_{email_addr}")]]
    
    await update.message.reply_text(
        f"<b>Verified Gmail:</b> <code>{html.escape(email_addr)}</code>",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML"
    )

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer() 
    
    if query.data == "delete_msg":
        await query.message.delete()
        
    elif query.data.startswith("used_"):
        email_addr = query.data.replace("used_", "")
        remove_verified_email(email_addr)
        await query.message.delete()
        await context.bot.send_message(
            chat_id=ALLOWED_CHAT_ID, 
            text=f"🗑️ <b>Marked as used and removed:</b> <code>{html.escape(email_addr)}</code>", 
            parse_mode="HTML"
        )

# --- MAIN STARTUP ---
def main():
    if not BOT_TOKEN or not ALLOWED_CHAT_ID or not EMAIL_USER or not EMAIL_PASS:
        logging.error("🚨 CRITICAL ERROR: Missing Environment Variables on Render!")
        return

    init_files()
    
    application = Application.builder().token(BOT_TOKEN).build()
    
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("gmails", get_gmails))
    application.add_handler(CommandHandler("use", use_gmail))
    application.add_handler(CallbackQueryHandler(button_callback)) 
    
    job_queue = application.job_queue
    job_queue.run_repeating(email_monitor, interval=30, first=10)
    
    logging.info("Bot started. Polling...")
    application.run_polling(drop_pending_updates=True) 

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=run_health_server, daemon=True).start()
    main()plication.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("gmails", get_gmails))
    application.add_handler(CommandHandler("use", use_gmail))
    application.add_handler(CallbackQueryHandler(button_callback)) 
    
    job_queue = application.job_queue
    job_queue.run_repeating(email_monitor, interval=30, first=10)
    
    logging.info("Bot started. Polling...")
    application.run_polling(drop_pending_updates=True) 

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    # Start the health check server in a background thread for UptimeRobot
    threading.Thread(target=run_health_server, daemon=True).start()
    # Start the Telegram bot
    main()(email_monitor, interval=30, first=10)
    
    logging.info("Bot started. Polling...")
    # Added drop_pending_updates to fix the 409 Conflict error on Render restarts
    application.run_polling(drop_pending_updates=True) 

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()
