import os
import re
import imaplib
import email
import logging
import html
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from email.header import decode_header
from email.utils import getaddresses
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes, ConversationHandler, MessageHandler, filters
from pymongo import MongoClient

# --- CONFIGURATION ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
EMAIL_USER = os.getenv("EMAIL_USER") 
EMAIL_PASS = os.getenv("EMAIL_PASS") 
ALLOWED_CHAT_ID = os.getenv("CHAT_ID") 
MONGO_URI = os.getenv("MONGO_URI")

# --- MONGODB SETUP ---
client = MongoClient(MONGO_URI)
db = client['mlbb_bot_database']
verified_col = db['verified']
unverified_col = db['unverified']

# --- KEYBOARD LAYOUT (NEW LINEUP) ---
reply_keyboard = [
    [KeyboardButton("📧 Get Gmail"), KeyboardButton("✅ Use Gmail")],
    [KeyboardButton("📊 Status")],
    [KeyboardButton("🛡️ Verify")],
    [KeyboardButton("📥 Import")]
]
MAIN_MENU = ReplyKeyboardMarkup(reply_keyboard, resize_keyboard=True, is_persistent=True)

# List of menu buttons to check against
MENU_BUTTONS = ["📊 Status", "📧 Get Gmail", "✅ Use Gmail", "🛡️ Verify", "📥 Import"]

# --- HEALTH CHECK SERVER ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK")
    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
    def log_message(self, format, *args):
        pass

def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
    server.serve_forever()

# --- DB FUNCTIONS (MongoDB) ---
def get_unverified_gmails(count=1):
    items = list(unverified_col.find().limit(count))
    emails = [item['email'] for item in items]
    if emails:
        unverified_col.delete_many({"email": {"$in": emails}})
    return emails

def count_unverified_gmails():
    return unverified_col.count_documents({})

def add_verified_email(email_addr):
    verified_col.update_one({"email": email_addr}, {"$set": {"email": email_addr}}, upsert=True)

def get_verified_gmail():
    item = verified_col.find_one()
    return item['email'] if item else None

def remove_verified_email(email_addr):
    verified_col.delete_one({"email": email_addr})

def count_verified_gmails():
    return verified_col.count_documents({})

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

def get_recipient_alias(msg):
    to_headers = msg.get_all('To', [])
    if to_headers:
        addresses = getaddresses(to_headers)
        for name, addr in addresses:
            if addr and '@' in addr:
                return addr.strip()
    delivered_headers = msg.get_all('Delivered-To', [])
    if delivered_headers:
        for header in delivered_headers:
            if '@' in header:
                match = re.search(r'[\w\.-]+@[\w\.-]+', header)
                if match: return match.group(0)
    return EMAIL_USER

async def process_email(raw_email, context: ContextTypes.DEFAULT_TYPE):
    msg = email.message_from_bytes(raw_email)
    subject, encoding = decode_header(msg["Subject"])[0]
    if isinstance(subject, bytes): subject = subject.decode(encoding if encoding else "utf-8")
    
    body = extract_email_body(msg)
    clean_body = body.replace("\n", "").replace("\r", "")
    
    alias_email = get_recipient_alias(msg)
    logging.info(f"🔎 Found email for: {alias_email}")
    
    link_match = re.search(r'(https://mtacc\.mobilelegends\.com/v2\.1/inemail/activation\?[^"\'\s<>]+)', clean_body)
    if link_match:
        link = link_match.group(1).replace("&amp;", "&")
        keyboard = [
            [InlineKeyboardButton("Verify", url=link)],
            [InlineKeyboardButton("Verified ✅", callback_data=f"verified_{alias_email}")]
        ]
        await context.bot.send_message(
            chat_id=ALLOWED_CHAT_ID, text=f"🔔 <b>New Verify Link!</b>\nFor: <code>{alias_email}</code>", 
            reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML" 
        )
        return

    otp_match = re.search(r'\b(\d{6})\b', clean_body)
    if otp_match:
        await context.bot.send_message(
            chat_id=ALLOWED_CHAT_ID, text=f"🔐 <b>New OTP Code</b>\nFor: <code>{alias_email}</code>\n\nCode: <code>{otp_match.group(1)}</code>", 
            parse_mode="HTML"
        )

async def email_monitor(context: ContextTypes.DEFAULT_TYPE):
    if not EMAIL_USER or not EMAIL_PASS: return
    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com")
        mail.login(EMAIL_USER, EMAIL_PASS)
        mail.select("inbox")
        status, messages = mail.search(None, '(UNSEEN FROM "moonton")')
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

# --- /IMPORT CONVERSATION ---
IMPORT_WAIT = 1

async def import_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return ConversationHandler.END
    await update.message.reply_text("📥 <b>Paste your Gmails OR upload a .txt file below to add to UNVERIFIED database.</b>\n\nType /cancel or click any menu button to stop.", parse_mode="HTML")
    try: await update.message.delete()
    except: pass
    return IMPORT_WAIT

async def import_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return ConversationHandler.END
    
    if update.message.text and update.message.text in MENU_BUTTONS:
        await update.message.reply_text("❌ Import cancelled. Please click your button again.")
        return ConversationHandler.END

    text = ""
    if update.message.document:
        doc = update.message.document
        if not doc.file_name.endswith('.txt'):
            await update.message.reply_text("⚠️ Please upload a valid .txt file.")
            return IMPORT_WAIT
        file = await context.bot.get_file(doc.file_id)
        file_bytes = await file.download_as_bytearray()
        text = file_bytes.decode("utf-8")
    elif update.message.text:
        text = update.message.text
    else:
        await update.message.reply_text("⚠️ No text or .txt file found.")
        return IMPORT_WAIT

    emails = re.findall(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', text)
    if not emails:
        await update.message.reply_text("⚠️ No valid emails found.")
        return IMPORT_WAIT

    added = 0
    for e in emails:
        unverified_col.update_one({"email": e}, {"$set": {"email": e}}, upsert=True)
        added += 1

    await update.message.reply_text(f"✅ <b>Successfully imported {added} Gmails to Unverified database!</b>", parse_mode="HTML", reply_markup=MAIN_MENU)
    try: await update.message.delete() 
    except: pass
    return ConversationHandler.END

async def import_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ Import cancelled.", reply_markup=MAIN_MENU)
    try: await update.message.delete()
    except: pass
    return ConversationHandler.END

# --- /VERIFY CONVERSATION ---
VERIFY_WAIT = 2

async def verify_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return ConversationHandler.END
    
    if context.args:
        text = " ".join(context.args)
        emails = re.findall(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', text)
        if emails:
            for e in emails:
                add_verified_email(e)
            await update.message.reply_text(f"✅ <b>Successfully saved {len(emails)} Gmails directly to Verified database!</b>", parse_mode="HTML", reply_markup=MAIN_MENU)
            try: await update.message.delete()
            except: pass
            return ConversationHandler.END

    await update.message.reply_text("📥 <b>Paste your Gmails OR upload a .txt file below to add to VERIFIED database.</b>\n\nType /cancel or click any menu button to stop.", parse_mode="HTML")
    try: await update.message.delete()
    except: pass
    return VERIFY_WAIT

async def verify_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return ConversationHandler.END
    
    if update.message.text and update.message.text in MENU_BUTTONS:
        await update.message.reply_text("❌ Action cancelled. Please click your button again.")
        return ConversationHandler.END

    text = ""
    if update.message.document:
        doc = update.message.document
        if not doc.file_name.endswith('.txt'):
            await update.message.reply_text("⚠️ Please upload a valid .txt file.")
            return VERIFY_WAIT
        file = await context.bot.get_file(doc.file_id)
        file_bytes = await file.download_as_bytearray()
        text = file_bytes.decode("utf-8")
    elif update.message.text:
        text = update.message.text
    else:
        await update.message.reply_text("⚠️ No text or .txt file found.")
        return VERIFY_WAIT

    emails = re.findall(r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', text)
    if not emails:
        await update.message.reply_text("⚠️ No valid emails found.")
        return VERIFY_WAIT

    added = 0
    for e in emails:
        add_verified_email(e)
        added += 1

    await update.message.reply_text(f"✅ <b>Successfully saved {added} Gmails directly to Verified database!</b>", parse_mode="HTML", reply_markup=MAIN_MENU)
    try: await update.message.delete() 
    except: pass
    return ConversationHandler.END

async def verify_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("❌ Verification cancelled.", reply_markup=MAIN_MENU)
    try: await update.message.delete()
    except: pass
    return ConversationHandler.END

# --- TELEGRAM BOT HANDLERS ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    await update.message.reply_text("🚀 <b>Bot is active.</b>\nUse the menu below.", parse_mode="HTML", reply_markup=MAIN_MENU)
    try: await update.message.delete() 
    except: pass

async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    msg = f"<b>Status</b>\nVerified: <code>{count_verified_gmails()}</code>\nUnverified: <code>{count_unverified_gmails()}</code>"
    await update.message.reply_text(msg, parse_mode="HTML")
    try: await update.message.delete()
    except: pass

async def get_gmails(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    emails = get_unverified_gmails(1) 
    if not emails:
        await update.message.reply_text("⚠️ <b>No more unverified Gmails left.</b>", parse_mode="HTML")
        try: await update.message.delete() 
        except: pass
        return
    keyboard = [[InlineKeyboardButton("🗑️ Copied & Delete", callback_data="delete_msg")]]
    await update.message.reply_text(f"<b>New Gmail!</b>\n<code>{html.escape(emails[0])}</code>", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")
    try: await update.message.delete()
    except: pass

async def use_gmail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if str(update.effective_chat.id) != ALLOWED_CHAT_ID: return
    email_addr = get_verified_gmail()
    if not email_addr:
        await update.message.reply_text("⚠️ <b>No verified Gmails left.</b>", parse_mode="HTML")
        try: await update.message.delete()
        except: pass
        return
    keyboard = [[InlineKeyboardButton("Used ✅", callback_data=f"used_{email_addr}")]]
    await update.message.reply_text(f"<b>Verified Gmail:</b> <code>{html.escape(email_addr)}</code>", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode="HTML")
    try: await update.message.delete()
    except: pass

async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer() 
    if query.data == "delete_msg":
        await query.message.delete()
    elif query.data.startswith("verified_"):
        alias_email = query.data.replace("verified_", "")
        add_verified_email(alias_email) 
        await query.message.delete()   
        await context.bot.send_message(chat_id=ALLOWED_CHAT_ID, text=f"✅ <b>Saved to database:</b> <code>{alias_email}</code>", parse_mode="HTML")
    elif query.data.startswith("used_"):
        email_addr = query.data.replace("used_", "")
        remove_verified_email(email_addr)
        await query.message.delete()
        await context.bot.send_message(chat_id=ALLOWED_CHAT_ID, text=f"🗑️ <b>Marked as used and removed:</b> <code>{html.escape(email_addr)}</code>", parse_mode="HTML")

# --- MAIN STARTUP ---
def main():
    if not BOT_TOKEN or not ALLOWED_CHAT_ID or not EMAIL_USER or not EMAIL_PASS or not MONGO_URI:
        logging.error("🚨 CRITICAL ERROR: Missing Environment Variables!")
        return
        
    application = Application.builder().token(BOT_TOKEN).build()
    
    import_conv = ConversationHandler(
        entry_points=[
            CommandHandler("import", import_start),
            MessageHandler(filters.Regex("^📥 Import$"), import_start)
        ],
        states={IMPORT_WAIT: [MessageHandler(filters.Document.TXT | (filters.TEXT & ~filters.COMMAND), import_receive)]},
        fallbacks=[CommandHandler("cancel", import_cancel)]
    )
    
    verify_conv = ConversationHandler(
        entry_points=[
            CommandHandler("verify", verify_start),
            MessageHandler(filters.Regex("^🛡️ Verify$"), verify_start)
        ],
        states={VERIFY_WAIT: [MessageHandler(filters.Document.TXT | (filters.TEXT & ~filters.COMMAND), verify_receive)]},
        fallbacks=[CommandHandler("cancel", verify_cancel)]
    )
    
    application.add_handler(import_conv)
    application.add_handler(verify_conv)
    
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CommandHandler("gmails", get_gmails))
    application.add_handler(CommandHandler("use", use_gmail))
    
    application.add_handler(MessageHandler(filters.Regex("^📊 Status$"), status))
    application.add_handler(MessageHandler(filters.Regex("^📧 Get Gmail$"), get_gmails))
    application.add_handler(MessageHandler(filters.Regex("^✅ Use Gmail$"), use_gmail))
    
    application.add_handler(CallbackQueryHandler(button_callback)) 
    
    application.job_queue.run_repeating(email_monitor, interval=30, first=10)
    logging.info("Bot started. Polling...")
    application.run_polling(drop_pending_updates=True) 

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    threading.Thread(target=run_health_server, daemon=True).start()
    main()
