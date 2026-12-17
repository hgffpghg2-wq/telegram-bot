import asyncio
import base64
import hashlib
import hmac
import logging
import signal
import os
import re
import threading
from flask import Flask, request
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Keyboard, Update, BotCommand, MenuButtonCommands
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.error import InvalidToken
from orders import Store, PACKAGES, STATUS, MAX_QUANTITY, quantity_from, new_id

LOG = logging.getLogger("voucher_bot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# Avoid printing API request URLs or exception text that could include credentials.
for name in ("httpx", "httpcore", "telegram"):
    logging.getLogger(name).setLevel(logging.CRITICAL)
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "5963495496"))
PAYMENT_PHONE = os.getenv("PAYMENT_PHONE", "07852720800")
BOT_NAME = os.getenv("BOT_DISPLAY_NAME", "متجر قسائم الإنترنت - النجف")
EXPECTED_BOT = os.getenv("BOT_USERNAME", "Fastpaai_bot").lstrip("@").lower()
app_web = Flask(__name__)
application = None
store = None
webhook_loop = None
webhook_secret = None
webhook_ready = False
app_web.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024

@app_web.route("/")
@app_web.route("/health")
def health():
    running = bool(application and application.running and (webhook_ready or (application.updater and application.updater.running)))
    return ("Bot running",200) if running else ("Bot not ready",503)

@app_web.post("/telegram/webhook")
def telegram_webhook():
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not webhook_secret or not hmac.compare_digest(supplied.encode(), webhook_secret.encode()):
        return ("Forbidden", 403)
    if not webhook_ready or not webhook_loop or not application or not application.running:
        return ("Not ready", 503)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("update_id"), int):
        return ("Invalid update", 400)
    try:
        update = Update.de_json(payload, application.bot)
        future = asyncio.run_coroutine_threadsafe(application.update_queue.put(update), webhook_loop)
        future.result(timeout=5)
    except Exception:
        LOG.warning("Webhook update could not be queued")
        return ("Retry", 503)
    return ("OK", 200)

async def run_webhook(url, token):
    global webhook_loop, webhook_secret, webhook_ready
    webhook_loop = asyncio.get_running_loop()
    webhook_secret = hmac.new(token.encode(), b"telegram-webhook-v1", hashlib.sha256).hexdigest()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        webhook_loop.add_signal_handler(sig, stop.set)
    async with application:
        await setup(application)
        await application.start()
        try:
            # Leave the webhook installed on shutdown so inbound requests can wake Render.
            webhook_ready = True
            ok = await application.bot.set_webhook(
                url=url.rstrip("/") + "/telegram/webhook",
                secret_token=webhook_secret,
                allowed_updates=Update.ALL_TYPES,
                drop_pending_updates=False,
                max_connections=1,
            )
            if not ok:
                raise RuntimeError("Webhook registration failed")
            LOG.info("Telegram webhook registered; listening for updates")
            await stop.wait()
        finally:
            webhook_ready = False
            await application.stop()

def normalize_phone(value):
    if not value:
        return None
    value = value.strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789"))
    value = re.sub(r"[\s()-]", "", value)
    if re.fullmatch(r"(?:\+964|00964|964)7[0-9]{9}", value):
        value = "0" + value[-10:]
    return value if re.fullmatch(r"07[0-9]{9}", value) else None

def payment_photo():
    try:
        raw = base64.b64decode(os.getenv("PAYMENT_QR_B64", ""), validate=True)
        return raw if raw.startswith(b"\x89PNG\r\n\x1a\n") else None
    except (ValueError, TypeError):
        return None

def money(value):
    return f"{value:,} دينار"

def is_admin(update):
    return bool(update.effective_user and update.effective_user.id == ADMIN_ID and update.effective_chat and update.effective_chat.type == "private")

def private(update):
    return bool(update.effective_chat and update.effective_chat.type == "private")

def kb(*rows):
    return Keyboard([list(r) for r in rows])

def back():
    return Button("🏠 القائمة الرئيسية", callback_data="menu")

def home():
    return kb([Button("🌐 المشروع الوطني",callback_data="catalog:nat")],
              [Button("🌐 شركة صباح",callback_data="catalog:sabah")],
              [Button("📋 طلباتي",callback_data="mine")])

def order_summary(o, admin=False):
    text=f"طلب #{o['id']}\n{PACKAGES[o['package']][0]}\nالعدد: {o['quantity']}\nالمجموع: {money(o['total'])}\nالدفع: {'نقدي' if o['payment']=='cash' else 'تحويل إلكتروني'}\nالحالة: {STATUS[o['status']]}"
    if admin:
        text+=f"\nالزبون: {o['customer'][:200]}"
        if o["payment"]=="cash":
            text+=f"\nرقم الموبايل: {o.get('phone') or 'غير مسجل (طلب سابق)'}\nالعنوان: {o['detail'][:500]}"
            if re.fullmatch(r"-?\d+(?:\.\d+)?, -?\d+(?:\.\d+)?", o["detail"]):
                text+="\nالموقع: https://maps.google.com/?q="+o["detail"].replace(" ","")
    return text

def admin_buttons(o):
    oid=o["id"]
    if o["status"]=="pending":
        return kb([Button("✅ قبول / تحقق من الدفع",callback_data=f"adm:approve:{oid}"),Button("❌ رفض",callback_data=f"adm:reject:{oid}")])
    if o["status"]=="approved":
        label="✅ تأكيد استلام النقد والتسليم" if o["payment"]=="cash" else "📨 إرسال قسائم من المخزون"
        return kb([Button(label,callback_data=f"adm:deliver:{oid}")])
    return None

async def start(update, context):
    if not private(update): return
    context.user_data.clear()
    await update.message.reply_text("أهلاً وسهلاً بمتجر قسائم الإنترنت في النجف 🌐\nاختر القسم المطلوب:",reply_markup=home())

async def mine(update, context):
    if not private(update): return
    rows=store.recent(update.effective_user.id)
    text="آخر طلباتك:\n\n"+"\n\n".join(order_summary(o) for o in rows) if rows else "ما عندك طلبات مسجلة."
    if update.callback_query:
        await update.callback_query.edit_message_text(text,reply_markup=kb([back()]))
    else:
        await update.message.reply_text(text,reply_markup=kb([back()]))

async def buttons(update, context):
    q=update.callback_query
    if not private(update):
        await q.answer("استخدم البوت بالمحادثة الخاصة.",show_alert=True); return
    data=q.data or ""
    if data.startswith("adm:"):
        if not is_admin(update):
            await q.answer("غير مصرح.",show_alert=True); return
        await q.answer()
        await admin_action(q,context,data)
        return
    if data=="menu":
        await q.answer(); context.user_data.clear()
        await q.edit_message_text("اختر القسم المطلوب:",reply_markup=home()); return
    if data=="mine":
        await q.answer(); await mine(update,context); return
    if data.startswith("catalog:") and data.split(":")[1] in ("nat","sabah"):
        await q.answer(); context.user_data.clear()
        prefix=data.split(":")[1]
        rows=[[Button(f"{label} · {money(price)}",callback_data=f"pkg:{key}")] for key,(label,price) in PACKAGES.items() if key.startswith(prefix+"_")]
        await q.edit_message_text("اختر الباقة:",reply_markup=kb(*rows,[back()])); return
    if data.startswith("pkg:") and data.split(":")[1] in PACKAGES:
        await q.answer(); key=data.split(":")[1]
        context.user_data.clear(); context.user_data.update(step="quantity",package=key,oid=new_id())
        await q.edit_message_text(f"{PACKAGES[key][0]}\nسعر القسيمة: {money(PACKAGES[key][1])}\nاكتب العدد من 1 إلى {MAX_QUANTITY}.",reply_markup=kb([back()])); return
    d=context.user_data
    parts=data.split(":")
    if len(parts)==2 and parts[0]=="confirm" and d.get("step")=="confirm" and parts[1]==d.get("oid"):
        await q.answer(); d["step"]="payment"
        await q.edit_message_text("اختر طريقة الدفع:",reply_markup=kb([Button("💵 نقداً عند الاستلام",callback_data=f"paycash:{d['oid']}")],[Button("💳 تحويل إلكتروني",callback_data=f"paytransfer:{d['oid']}")],[back()])); return
    if len(parts)==2 and parts[0] in ("paycash","paytransfer") and d.get("step")=="payment" and parts[1]==d.get("oid"):
        await q.answer(); d["payment"]="cash" if parts[0]=="paycash" else "transfer"
        total=money(d["quantity"]*PACKAGES[d["package"]][1])
        if d["payment"]=="cash":
            d["step"]="phone"
            await q.edit_message_text(f"المجموع {total}. اكتب رقم موبايلك (07xxxxxxxxx) حتى نتصل بيك عند التوصيل.",reply_markup=kb([back()]))
        else:
            d["step"]="detail"
            photo=payment_photo()
            if photo:
                await q.edit_message_text(f"المجموع {total}. امسح رمز الدفع بالصورة التالية من تطبيق سوبر كي، ثم أرسل صورة وصل التحويل. تتم المراجعة يدوياً.",reply_markup=kb([back()]))
                try:
                    await q.message.reply_photo(photo=photo,caption=f"المبلغ المطلوب: {total}\nتأكد من اسم المستلم قبل التحويل، ثم أرسل صورة الوصل هنا.")
                except Exception:
                    LOG.warning("Payment QR could not be sent")
                    d["step"]="payment"
                    await q.message.reply_text("تعذر عرض صورة الدفع، لا تحوّل الآن. أعد اختيار طريقة الدفع.",reply_markup=kb([Button("💵 نقداً عند الاستلام",callback_data=f"paycash:{d['oid']}")],[Button("💳 تحويل إلكتروني",callback_data=f"paytransfer:{d['oid']}")],[back()]))
            else:
                await q.edit_message_text(f"المجموع {total}. حوّل إلى {PAYMENT_PHONE} ثم أرسل صورة وصل التحويل هنا. تتم المراجعة يدوياً.",reply_markup=kb([back()]))
        return
    await q.answer("انتهت صلاحية هذا الزر. ابدأ طلباً جديداً.",show_alert=True)

async def messages(update,context):
    if not private(update) or not update.message: return
    d=context.user_data; m=update.message
    if d.get("step")=="quantity":
        qty=quantity_from(m.text)
        if qty is None:
            await m.reply_text(f"اكتب عدداً صحيحاً من 1 إلى {MAX_QUANTITY}."); return
        d["quantity"]=qty; d["step"]="confirm"
        label,price=PACKAGES[d["package"]]
        await m.reply_text(f"{label}\nالعدد: {qty}\nالمجموع: {money(qty*price)}",reply_markup=kb([Button("✅ تأكيد",callback_data=f"confirm:{d['oid']}")],[back()])); return
    if d.get("step")=="phone":
        phone=normalize_phone(m.text)
        if not phone:
            await m.reply_text("اكتب رقم موبايل عراقي صحيح يبدأ بـ 07 ويتكون من 11 رقماً."); return
        d["phone"]=phone
        d["step"]="detail"
        await m.reply_text("تمام، هسه أرسل موقعك الجغرافي من تيليغرام أو اكتب العنوان بالتفصيل."); return
    if d.get("step")!="detail":
        await m.reply_text("استخدم /start لطلب جديد أو /orders لعرض طلباتك."); return
    if d["payment"]=="transfer":
        if not m.photo:
            await m.reply_text("أرسل صورة وصل التحويل."); return
        detail=m.photo[-1].file_id
    elif not d.get("phone"):
        d["step"]="phone"
        await m.reply_text("أرسل رقم موبايلك أولاً حتى نتصل بيك عند التوصيل."); return
    elif m.location:
        detail=f"{m.location.latitude}, {m.location.longitude}"
    elif m.text and m.text.strip():
        detail=m.text.strip()[:1000]
    else:
        await m.reply_text("أرسل الموقع أو العنوان كتابةً."); return
    u=update.effective_user
    oid=d["oid"]
    created=store.create(oid,u.id,update.effective_chat.id,u.full_name[:200],d["package"],d["quantity"],d["payment"],detail,phone=d.get("phone"))
    d.clear()
    await m.reply_text(f"تم تسجيل طلبك #{oid}. تابع حالته عبر /orders." if created else f"طلبك #{oid} مسجل سابقاً.")
    if created:
        try: await notify_admin(context,store.get(oid))
        except Exception: LOG.warning("Admin notification failed; order saved: %s",oid)

async def notify_admin(context,o):
    text=order_summary(o,True)
    if o["payment"]=="transfer":
        await context.bot.send_photo(ADMIN_ID,o["detail"],caption=text,reply_markup=admin_buttons(o))
    else:
        await context.bot.send_message(ADMIN_ID,text,reply_markup=admin_buttons(o))

async def refresh(q,o):
    try:
        if q.message.photo:
            await q.edit_message_caption(caption=order_summary(o,True),reply_markup=admin_buttons(o))
        else:
            await q.edit_message_text(order_summary(o,True),reply_markup=admin_buttons(o))
    except Exception:
        await q.message.reply_text(order_summary(o,True),reply_markup=admin_buttons(o))

async def alert_customer(context,o,text):
    try:
        await context.bot.send_message(o["chat_id"],text)
    except Exception:
        LOG.warning("Customer notification failed: %s",o["id"])

async def admin_action(q,context,data):
    parts=data.split(":")
    if len(parts)!=3 or not re.fullmatch(r"[A-F0-9]{16}",parts[2]): return
    action,oid=parts[1:]
    o=store.get(oid)
    if not o:
        await q.message.reply_text("الطلب غير موجود."); return
    if action in ("approve","reject"):
        status="approved" if action=="approve" else "rejected"
        if store.decision(oid,status,ADMIN_ID):
            await alert_customer(context,o,f"طلب #{oid}: {'تم قبول الطلب. بانتظار التسليم.' if status=='approved' else 'تم رفض الطلب.'}")
    elif action=="deliver":
        if o["payment"]=="cash":
            if store.finish_delivery(oid,ADMIN_ID,cash=True):
                await alert_customer(context,o,f"تم تسجيل تسليم طلب #{oid} واستلام النقد. شكراً.")
        else:
            result,codes=store.reserve_delivery(oid,ADMIN_ID)
            if result=="stock":
                await q.message.reply_text("المخزون غير كافٍ. أضف القسائم بأمر /stock."); return
            if result=="ok":
                try:
                    # Single message within Telegram limit, or document for large orders.
                    body=f"قسائم طلب #{oid}:\n"+"\n".join(f"{i}. {c}" for i,c in enumerate(codes,1))
                    if len(body)<=3900:
                        sent=await context.bot.send_message(o["chat_id"],body)
                    else:
                        import io
                        buf=io.BytesIO(body.encode("utf-8")); buf.name=f"vouchers-{oid}.txt"
                        sent=await context.bot.send_document(o["chat_id"],buf,caption=f"قسائم الطلب #{oid}")
                    store.finish_delivery(oid,ADMIN_ID,sent.message_id)
                except Exception:
                    LOG.warning("Delivery uncertain; reserved codes kept: %s",oid)
                    await q.message.reply_text(f"⚠️ تحقق يدوياً من وصول طلب #{oid}. لم تُعد القسائم إلى المخزون لمنع تكرارها. /review {oid}")
    await refresh(q,store.get(oid))

async def admin_help(update,context):
    if not is_admin(update): return
    await update.message.reply_text("لوحة الإدارة:\n/orders الطلبات المفتوحة\n/stock nat_35 CODE1 CODE2 إضافة قسائم\n/inventory المخزون\n/sales المبيعات المسلّمة\n/review رقم الطلب المعلّق\n/confirmdelivery رقم الطلب بعد التحقق يدوياً\nمخزون النظام مخصص للتسليم الإلكتروني؛ النقدي يُسجّل بعد التسليم اليدوي.")

async def orders_command(update,context):
    if not private(update): return
    if not is_admin(update):
        await mine(update,context); return
    rows=store.recent(limit=20,active=True)
    await update.message.reply_text("الطلبات المفتوحة:" if rows else "لا توجد طلبات مفتوحة.")
    for o in rows:
        try: await notify_admin(context,o)
        except Exception: await update.message.reply_text(f"تعذر عرض إيصال طلب #{o['id']}.")

async def stock(update,context):
    if not is_admin(update): return
    args=context.args
    if len(args)<2 or args[0] not in PACKAGES:
        await update.message.reply_text("الاستخدام: /stock nat_35 CODE1 CODE2\nالباقات: "+", ".join(PACKAGES)); return
    try:
        added=store.add_stock(args[0],args[1:])
    except ValueError:
        await update.message.reply_text("رموز غير صالحة؛ الحد 100 قسيمة لكل دفعة."); return
    # Remove the input message containing codes where possible.
    try: await update.message.delete()
    except Exception: pass
    await context.bot.send_message(ADMIN_ID,f"أضيفت {added} قسيمة؛ المكررة لم تُضف.")

async def inventory(update,context):
    if not is_admin(update): return
    stock_counts=store.inventory()
    await update.message.reply_text("المخزون المتاح:\n"+"\n".join(f"{k} | {label}: {stock_counts.get(k,0)}" for k,(label,_) in PACKAGES.items()))

async def sales(update,context):
    if not is_admin(update): return
    rows=store.sales()
    await update.message.reply_text("المبيعات المسلّمة فقط:\n"+"\n".join(f"{r['payment']}: {r['n']} طلب | {money(r['total'])}" for r in rows)+f"\nالإجمالي: {money(sum(r['total'] for r in rows))}")

async def review(update,context):
    if not is_admin(update): return
    oid=(context.args[0].upper() if context.args else "")
    o=store.get(oid)
    if not o or o["status"]!="sending":
        await update.message.reply_text("لا يوجد طلب إرسال معلّق بهذا الرقم."); return
    # The administrator must check the customer's delivery before marking complete.
    await update.message.reply_text(f"طلب #{oid}: القسائم محجوزة ولا تُرسل مرة ثانية تلقائياً. بعد التأكد من وصولها، نفّذ /confirmdelivery {oid}.")
    import io
    buf=io.BytesIO((o["delivery_codes"] or "").encode("utf-8")); buf.name=f"reserved-{oid}.txt"
    await context.bot.send_document(ADMIN_ID,buf)

async def confirm_delivery(update,context):
    if not is_admin(update): return
    oid=(context.args[0].upper() if context.args else "")
    ok=store.finish_delivery(oid,ADMIN_ID)
    await update.message.reply_text("تم تسجيل التسليم." if ok else "الطلب ليس في حالة إرسال معلّقة.")

async def cancel(update,context):
    if not private(update): return
    context.user_data.clear()
    await update.message.reply_text("تم إلغاء مسودة الطلب فقط. الطلب المسجل لا يُلغى تلقائياً.",reply_markup=home())

async def on_error(update,context):
    LOG.error("Handler failure: %s",type(context.error).__name__)

async def setup(app):
    me=await app.bot.get_me()
    if not me.username or me.username.lower()!=EXPECTED_BOT:
        raise RuntimeError("Configured token is for a different bot")
    commands=[BotCommand("start","القائمة الرئيسية"),BotCommand("orders","الطلبات"),BotCommand("cancel","إلغاء المسودة")]
    # Recover default public profile and command menu from earlier unwanted changes.
    for method,args in [(app.bot.set_my_name,{"name":BOT_NAME}),(app.bot.set_my_description,{"description":"متجر قسائم المشروع الوطني وشركة صباح في النجف."}),(app.bot.set_my_short_description,{"short_description":"قسائم الإنترنت في النجف"}),(app.bot.set_my_commands,{"commands":commands}),(app.bot.set_chat_menu_button,{"menu_button":MenuButtonCommands()})]:
        try: await method(**args)
        except Exception: LOG.warning("Could not update bot profile setting")
    LOG.info("Telegram authentication confirmed for expected bot")

def main():
    global application,store
    token=os.getenv("BOT_TOKEN","")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+",token):
        raise SystemExit("BOT_TOKEN missing or invalid format; check Render environment.")
    store=Store(); store.init()
    if not store.url: LOG.warning("SQLite storage: data may be lost on ephemeral hosting; set DATABASE_URL for durable storage.")
    application=Application.builder().token(token).post_init(setup).build()
    for command,handler in [("start",start),("orders",orders_command),("cancel",cancel),("admin",admin_help),("stock",stock),("inventory",inventory),("sales",sales),("review",review),("confirmdelivery",confirm_delivery)]:
        application.add_handler(CommandHandler(command,handler))
    application.add_handler(CallbackQueryHandler(buttons))
    application.add_handler(MessageHandler(filters.PHOTO | filters.LOCATION | (filters.TEXT & ~filters.COMMAND),messages))
    application.add_error_handler(on_error)
    threading.Thread(target=lambda: app_web.run(host="0.0.0.0",port=int(os.getenv("PORT","10000")),use_reloader=False),daemon=True).start()
    try:
        public_url = os.getenv("RENDER_EXTERNAL_URL", "").strip()
        if public_url.startswith("https://"):
            asyncio.run(run_webhook(public_url, token))
        else:
            application.run_polling(allowed_updates=Update.ALL_TYPES,bootstrap_retries=0)
    except InvalidToken:
        raise SystemExit("Telegram rejected BOT_TOKEN. Rotate/check the secret in Render.") from None
    except Exception as exc:
        LOG.error("Bot startup failed: %s",type(exc).__name__)
        raise SystemExit(1) from None

if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        LOG.error("Startup failed: %s", type(exc).__name__)
        raise SystemExit(1) from None
