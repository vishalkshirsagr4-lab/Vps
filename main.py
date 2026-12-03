import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify
from sqlalchemy import String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
import telebot
from telebot import types

# ---------------------------------------------------------------------------
# Configuration: set these as Render environment variables. Never commit tokens.
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
PANEL_URL = os.getenv("PANEL_URL", "https://hosting-server-2-qjza.onrender.com/").strip()
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "8013787720").split(",") if x.strip()}
GROUP_ID = os.getenv("GROUP_ID", "-1004471999174").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/PAINELxPROOF").strip()
REFERRALS_REQUIRED = int(os.getenv("REFERRALS_REQUIRED", "10"))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
# Use a durable external PostgreSQL URL for production. SQLite is only a local fallback.
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
if not DATABASE_URL:
    DATABASE_URL = "sqlite:///./users.db"

def csv_env(name):
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]

# These must be numeric Telegram chat IDs (e.g. -1001234567890), not invite links.
FORCE_JOIN_CHANNEL_IDS = csv_env("FORCE_JOIN_CHANNEL_IDS")
FORCE_JOIN_GROUP_IDS = csv_env("FORCE_JOIN_GROUP_IDS")
# Invite URLs are displayed to users; IDs above are used for membership checks.
FORCE_JOIN_LINKS = csv_env("FORCE_JOIN_LINKS")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("vps-telegram-bot")

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
class Base(DeclarativeBase):
    pass

class UserRecord(Base):
    __tablename__ = "users"
    user_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    data: Mapped[str] = mapped_column(Text, default="{}")

engine_kwargs = {"pool_pre_ping": True}
if DATABASE_URL.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
engine = create_engine(DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
Base.metadata.create_all(engine)
db_lock = threading.RLock()

def load_users():
    with SessionLocal() as session:
        rows = session.scalars(select(UserRecord)).all()
        result = {}
        for row in rows:
            try:
                result[row.user_id] = json.loads(row.data or "{}")
            except json.JSONDecodeError:
                log.warning("Ignoring invalid user JSON for id %s", row.user_id)
        return result

def get_user(user_id):
    with SessionLocal() as session:
        row = session.get(UserRecord, str(user_id))
        if not row:
            return {}
        try:
            return json.loads(row.data or "{}")
        except json.JSONDecodeError:
            return {}

def set_user(user_id, data):
    with db_lock, SessionLocal.begin() as session:
        row = session.get(UserRecord, str(user_id))
        if row is None:
            row = UserRecord(user_id=str(user_id), data="{}")
            session.add(row)
        row.data = json.dumps(data, ensure_ascii=False)

def update_user(user_id, updater):
    with db_lock, SessionLocal.begin() as session:
        row = session.get(UserRecord, str(user_id))
        current = json.loads(row.data or "{}") if row else {}
        updated = updater(current)
        if row is None:
            row = UserRecord(user_id=str(user_id), data="{}")
            session.add(row)
        row.data = json.dumps(updated, ensure_ascii=False)
        return updated

def is_admin(user_id):
    return str(user_id) in ADMIN_IDS

def is_banned(user_id):
    return bool(get_user(user_id).get("banned", False))

def get_referral_link(user_id):
    username = BOT_USERNAME or (bot.get_me().username if bot else "your_bot")
    return f"https://t.me/{username}?start=ref_{user_id}"

def add_referral(referrer_id, new_user_id):
    referrer_id, new_user_id = str(referrer_id), str(new_user_id)
    if referrer_id == new_user_id:
        return False
    with db_lock, SessionLocal.begin() as session:
        ref_row = session.get(UserRecord, referrer_id)
        new_row = session.get(UserRecord, new_user_id)
        if ref_row is None:
            return False
        ref_data = json.loads(ref_row.data or "{}")
        new_data = json.loads(new_row.data or "{}") if new_row else {}
        if new_data.get("referred_by") or new_user_id in ref_data.get("referral_list", []):
            return False
        ref_data.setdefault("referrals", 0)
        ref_data.setdefault("referral_list", [])
        ref_data["referrals"] += 1
        ref_data["referral_list"].append(new_user_id)
        new_data["referred_by"] = referrer_id
        new_data["referral_time"] = datetime.now(timezone.utc).isoformat()
        if ref_row is None:
            ref_row = UserRecord(user_id=referrer_id, data="{}")
            session.add(ref_row)
        if new_row is None:
            new_row = UserRecord(user_id=new_user_id, data="{}")
            session.add(new_row)
        ref_row.data = json.dumps(ref_data, ensure_ascii=False)
        new_row.data = json.dumps(new_data, ensure_ascii=False)
    return True

def main_keyboard(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add("🚀 Create VPS", "🖥 My VPS")
    markup.add("🔗 Refer & Earn", "👤 My Profile")
    markup.add("🏆 Leaderboard", "📞 Support")
    if is_admin(user_id):
        markup.add("👑 Admin Panel")
    return markup

def join_keyboard():
    markup = types.InlineKeyboardMarkup(row_width=1)
    for link in FORCE_JOIN_LINKS:
        markup.add(types.InlineKeyboardButton("📢 Join required channel/group", url=link))
    markup.add(types.InlineKeyboardButton("✅ I Have Joined", callback_data="verify_join"))
    return markup

def check_force_join(user_id):
    if not bot or not (FORCE_JOIN_CHANNEL_IDS or FORCE_JOIN_GROUP_IDS):
        return True
    for chat_id in FORCE_JOIN_CHANNEL_IDS + FORCE_JOIN_GROUP_IDS:
        try:
            member = bot.get_chat_member(chat_id, user_id)
            if member.status in ("left", "kicked", "restricted"):
                return False
        except Exception:
            log.exception("Cannot verify membership for chat %s; check bot admin rights and chat ID", chat_id)
            return False
    return True

def require_access(message):
    uid = message.from_user.id
    if BOT_LOCKED and not is_admin(uid):
        bot.send_message(message.chat.id, "🔒 Bot is under maintenance. Please try again later.")
        return False
    if is_banned(uid) and not is_admin(uid):
        bot.send_message(message.chat.id, "🚫 You are banned from using this bot.")
        return False
    if not check_force_join(uid):
        bot.send_message(
            message.chat.id,
            "🚨 Please join all required channels/groups, then tap Verify.",
            reply_markup=join_keyboard(),
        )
        return False
    return True

def create_vps_api(username, password):
    params = {
        "username": username,
        "password": password,
        "ram": os.getenv("VPS_RAM", "128MB"),
        "disk": os.getenv("VPS_DISK", "512MB"),
        "cpu": os.getenv("VPS_CPU", "30"),
        "days": os.getenv("VPS_DAYS", "5"),
    }
    try:
        response = requests.get(PANEL_URL, params=params, timeout=35)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else {"status": "error", "message": "Unexpected API response"}
    except requests.RequestException as exc:
        log.warning("VPS API request failed: %s", exc)
        return {"status": "error", "message": "VPS panel is temporarily unavailable. Please try again later."}
    except ValueError:
        return {"status": "error", "message": "VPS panel returned an invalid response."}

BOT_LOCKED = False
bot = telebot.TeleBot(BOT_TOKEN, threaded=True) if BOT_TOKEN else None
bot_started = False
bot_start_lock = threading.Lock()

def send_force_join(chat_id):
    bot.send_message(chat_id, "🚨 Join the required channels/groups to use this bot.", reply_markup=join_keyboard())

if bot:
    @bot.message_handler(commands=["start"])
    def start(message):
        uid = message.from_user.id
        if BOT_LOCKED and not is_admin(uid):
            bot.send_message(message.chat.id, "🔒 Bot is under maintenance.")
            return
        if is_banned(uid) and not is_admin(uid):
            bot.send_message(message.chat.id, "🚫 You are banned.")
            return
        if not check_force_join(uid):
            send_force_join(message.chat.id)
            return

        # Create/complete the user record before processing a referral.
        user = get_user(uid)
        if not user:
            user = {
                "user_id": uid,
                "joined": datetime.now(timezone.utc).isoformat(),
                "referrals": 0,
                "referral_list": [],
                "vps_list": [],
                "state": {},
                "banned": False,
            }
        user.setdefault("joined", datetime.now(timezone.utc).isoformat())
        user.setdefault("referrals", 0)
        user.setdefault("referral_list", [])
        user.setdefault("vps_list", [])
        user.setdefault("state", {})
        user.setdefault("banned", False)
        user["name"] = message.from_user.first_name or "User"
        user["username"] = message.from_user.username or ""
        set_user(uid, user)

        args = message.text.split(maxsplit=1)
        if len(args) > 1 and args[1].startswith("ref_"):
            referrer = args[1][4:]
            if referrer.isdigit() and add_referral(referrer, uid):
                try:
                    bot.send_message(int(referrer), f"🎉 New referral joined! Total referrals: {get_user(referrer).get('referrals', 0)}")
                except Exception:
                    log.exception("Could not notify referrer")

        bot.send_message(
            message.chat.id,
            f"🤖 Welcome to ASD HOSTING BOT, {message.from_user.first_name or 'there'}!\\n\\n"
            f"Create your free VPS and invite friends.\\n\\n🔗 Your referral link:\\n{get_referral_link(uid)}",
            reply_markup=main_keyboard(uid),
        )

    @bot.callback_query_handler(func=lambda call: call.data == "verify_join")
    def verify_join(call):
        if check_force_join(call.from_user.id):
            bot.answer_callback_query(call.id, "Verification successful.")
            bot.delete_message(call.message.chat.id, call.message.message_id)
            bot.send_message(call.message.chat.id, "✅ Verification successful. Send /start to open the menu.")
        else:
            bot.answer_callback_query(call.id, "You have not joined all required channels yet.", show_alert=True)

    @bot.message_handler(func=lambda m: m.text == "🚀 Create VPS")
    def create_vps_start(message):
        if not require_access(message):
            return
        uid = message.from_user.id
        if not is_admin(uid) and get_user(uid).get("referrals", 0) < REFERRALS_REQUIRED:
            count = get_user(uid).get("referrals", 0)
            bot.send_message(message.chat.id, f"❌ You need {REFERRALS_REQUIRED} referrals to create a VPS.\nYour referrals: {count}\n\nYour link:\n{get_referral_link(uid)}", reply_markup=main_keyboard(uid))
            return
        update_user(uid, lambda u: {**u, "state": {"step": "username"}})
        bot.send_message(message.chat.id, "👤 Enter VPS username (minimum 3 characters). Send /cancel to stop.")

    @bot.message_handler(func=lambda m: m.text == "🖥 My VPS")
    def my_vps(message):
        if not require_access(message):
            return
        items = get_user(message.from_user.id).get("vps_list", [])
        if not items:
            bot.send_message(message.chat.id, "🖥 You don't have a VPS yet.", reply_markup=main_keyboard(message.from_user.id))
            return
        lines = ["🖥 Your VPS accounts:"]
        for i, item in enumerate(items, 1):
            lines.append(
                f"\n{i}. VPS #{item.get('server_id', 'N/A')}\n"
                f"Username: {item.get('username', 'N/A')}\n"
                f"Password: {item.get('password', 'N/A')}\n"
                f"Login: {item.get('login_url', 'N/A')}\n"
                f"Validity: {item.get('validity', '5 Days')}"
            )
        bot.send_message(message.chat.id, "\n".join(lines), reply_markup=main_keyboard(message.from_user.id))

    @bot.message_handler(func=lambda m: m.text == "🔗 Refer & Earn")
    def refer_earn(message):
        if not require_access(message):
            return
        uid = message.from_user.id
        data = get_user(uid)
        refs = data.get("referrals", 0)
        names = []
        for rid in data.get("referral_list", [])[:10]:
            referred = get_user(rid)
            names.append(f"• {referred.get('name', 'User')} ({rid})")
        bot.send_message(
            message.chat.id,
            f"🔗 Refer & Earn\n\n👥 Referrals: {refs}\n🎯 Needed: {max(0, REFERRALS_REQUIRED - refs)}\n\n"
            f"Recent referrals:\n{chr(10).join(names) if names else 'No referrals yet.'}\n\n"
            f"Your link:\n{get_referral_link(uid)}",
            reply_markup=main_keyboard(uid),
        )

    @bot.message_handler(func=lambda m: m.text == "👤 My Profile")
    def profile(message):
        if not require_access(message):
            return
        uid = message.from_user.id
        data = get_user(uid)
        joined = str(data.get("joined", "N/A"))[:10]
        bot.send_message(
            message.chat.id,
            f"👤 My Profile\n\n🆔 ID: {uid}\nName: {data.get('name', 'User')}\n"
            f"Username: @{data.get('username') or 'None'}\nJoined: {joined}\n"
            f"VPS created: {len(data.get('vps_list', []))}\nReferrals: {data.get('referrals', 0)}\n"
            f"Role: {'Admin' if is_admin(uid) else 'User'}",
            reply_markup=main_keyboard(uid),
        )

    @bot.message_handler(func=lambda m: m.text == "🏆 Leaderboard")
    def leaderboard(message):
        if not require_access(message):
            return
        rows = sorted(
            [(d.get("name", "User"), d.get("referrals", 0)) for d in load_users().values() if d.get("referrals", 0) > 0],
            key=lambda x: x[1], reverse=True
        )[:10]
        medals = ["🥇", "🥈", "🥉"]
        output = ["🏆 Top Referrers"]
        for i, (name, count) in enumerate(rows):
            output.append(f"{medals[i] if i < 3 else f'#{i+1}'} {name}: {count}")
        bot.send_message(message.chat.id, "\n".join(output) if rows else "No referrals yet.", reply_markup=main_keyboard(message.from_user.id))

    @bot.message_handler(func=lambda m: m.text == "📞 Support")
    def support(message):
        if not require_access(message):
            return
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("💬 Contact Support", url=SUPPORT_URL))
        bot.send_message(message.chat.id, "📞 Need help? Contact the support team.", reply_markup=markup)

    @bot.message_handler(func=lambda m: m.text == "👑 Admin Panel")
    def admin_panel(message):
        if not is_admin(message.from_user.id):
            return bot.send_message(message.chat.id, "❌ Admin only.")
        bot.send_message(message.chat.id, "👑 Admin commands:\n/stats /users /referrals\n/broadcast /ban /unban\n/create /lock /unlock")

    def admin_only(message):
        if not is_admin(message.from_user.id):
            bot.send_message(message.chat.id, "❌ Admin only.")
            return False
        return True

    @bot.message_handler(commands=["stats"])
    def stats(message):
        if not admin_only(message): return
        users = load_users()
        banned = sum(bool(u.get("banned")) for u in users.values())
        vps = sum(len(u.get("vps_list", [])) for u in users.values())
        refs = sum(u.get("referrals", 0) for u in users.values())
        bot.send_message(message.chat.id, f"📊 Statistics\nUsers: {len(users)}\nActive: {len(users)-banned}\nBanned: {banned}\nVPS records: {vps}\nReferrals: {refs}")

    @bot.message_handler(commands=["users"])
    def users_cmd(message):
        if not admin_only(message): return
        users = load_users()
        lines = ["📋 Registered users"]
        for uid, data in list(users.items())[:50]:
            lines.append(f"{'🚫' if data.get('banned') else '✅'} {uid} — {data.get('name', 'User')} ({data.get('referrals', 0)} refs)")
        bot.send_message(message.chat.id, "\n".join(lines))

    @bot.message_handler(commands=["referrals"])
    def referrals_cmd(message):
        if not admin_only(message): return
        users = load_users()
        lines = ["📋 Referral details"]
        for uid, data in users.items():
            if data.get("referrals", 0):
                lines.append(f"{uid} — {data.get('name', 'User')}: {data['referrals']}")
        bot.send_message(message.chat.id, "\n".join(lines))

    @bot.message_handler(commands=["broadcast"])
    def broadcast_cmd(message):
        if not admin_only(message): return
        update_user(message.from_user.id, lambda u: {**u, "state": {"step": "broadcast"}})
        bot.send_message(message.chat.id, "📢 Send the message to broadcast, or /cancel.")

    @bot.message_handler(commands=["ban", "unban"])
    def ban_cmd(message):
        if not admin_only(message): return
        action = message.text.split()[0][1:]
        update_user(message.from_user.id, lambda u: {**u, "state": {"step": action}})
        bot.send_message(message.chat.id, f"Send the user ID to {action}, or /cancel.")

    @bot.message_handler(commands=["create"])
    def admin_create(message):
        if not admin_only(message): return
        update_user(message.from_user.id, lambda u: {**u, "state": {"step": "username", "admin_create": True}})
        bot.send_message(message.chat.id, "👤 Enter VPS username, or /cancel.")

    @bot.message_handler(commands=["lock"])
    def lock_cmd(message):
        global BOT_LOCKED
        if not admin_only(message): return
        BOT_LOCKED = True
        bot.send_message(message.chat.id, "🔒 Bot locked for users. Admins can still use it.")

    @bot.message_handler(commands=["unlock"])
    def unlock_cmd(message):
        global BOT_LOCKED
        if not admin_only(message): return
        BOT_LOCKED = False
        bot.send_message(message.chat.id, "🔓 Bot unlocked.")

    @bot.message_handler(commands=["cancel"])
    def cancel_cmd(message):
        update_user(message.from_user.id, lambda u: {**u, "state": {}})
        bot.send_message(message.chat.id, "❌ Cancelled.", reply_markup=main_keyboard(message.from_user.id))

    @bot.message_handler(func=lambda m: True, content_types=["text"])
    def state_handler(message):
        uid = message.from_user.id
        if BOT_LOCKED and not is_admin(uid):
            return
        if is_banned(uid) and not is_admin(uid):
            return
        text = (message.text or "").strip()
        state = get_user(uid).get("state", {})
        step = state.get("step")
        if not step:
            return bot.send_message(message.chat.id, "Choose an option from the menu.", reply_markup=main_keyboard(uid))
        if step == "username":
            if len(text) < 3:
                return bot.send_message(message.chat.id, "Username must be at least 3 characters. Try again.")
            update_user(uid, lambda u: {**u, "state": {**state, "username": text, "step": "password"}})
            return bot.send_message(message.chat.id, "🔑 Enter password (minimum 8 characters recommended).")
        if step == "password":
            if len(text) < 4:
                return bot.send_message(message.chat.id, "Password is too short. Try again.")
            username = state["username"]
            bot.send_message(message.chat.id, "⏳ Creating VPS. Please wait…")
            result = create_vps_api(username, text)
            update_user(uid, lambda u: {**u, "state": {}})
            if result.get("status") == "success":
                item = {
                    "server_id": result.get("server_id", "N/A"),
                    "username": result.get("username", username),
                    "password": result.get("password", text),
                    "login_url": result.get("full_url", result.get("login_url", "N/A")),
                    "created": datetime.now(timezone.utc).isoformat(),
                    "validity": result.get("validity", os.getenv("VPS_DAYS", "5") + " Days"),
                }
                update_user(uid, lambda u: {**u, "vps_list": u.get("vps_list", []) + [item]})
                bot.send_message(message.chat.id, f"✅ VPS created!\n\nUsername: {item['username']}\nPassword: {item['password']}\nServer ID: {item['server_id']}\nLogin: {item['login_url']}\nValidity: {item['validity']}", reply_markup=main_keyboard(uid))
                if GROUP_ID:
                    try:
                        bot.send_message(int(GROUP_ID), f"✅ VPS created\nUser ID: {uid}\nServer ID: {item['server_id']}\nValidity: {item['validity']}")
                    except Exception:
                        log.exception("Could not send group notification")
            else:
                bot.send_message(message.chat.id, f"❌ VPS creation failed: {result.get('message', 'Unknown error')}", reply_markup=main_keyboard(uid))
            return
        if step in ("ban", "unban"):
            if not is_admin(uid): return
            if not text.isdigit(): return bot.send_message(message.chat.id, "Please send a numeric Telegram user ID.")
            target = text
            update_user(target, lambda u: {**u, "banned": step == "ban"})
            update_user(uid, lambda u: {**u, "state": {}})
            bot.send_message(message.chat.id, f"✅ User {target} {step}ned.")
            return
        if step == "broadcast":
            if not is_admin(uid): return
            users = load_users()
            sent = failed = 0
            for target in users:
                if target == str(uid): continue
                try:
                    bot.send_message(int(target), text)
                    sent += 1
                    time.sleep(0.04)
                except Exception:
                    failed += 1
            update_user(uid, lambda u: {**u, "state": {}})
            bot.send_message(message.chat.id, f"📢 Broadcast complete. Sent: {sent}, failed: {failed}")
            return

else:
    log.error("BOT_TOKEN is missing. Set it in Render Environment.")

# ---------------------------------------------------------------------------
# HTTP service for Render health checks and UptimeRobot.
# ---------------------------------------------------------------------------
app = Flask(__name__)

@app.get("/")
def home():
    return jsonify({"service": "VPS Telegram Bot", "status": "running", "health": "/health"})

@app.get("/health")
def health():
    try:
        with SessionLocal() as session:
            session.execute(select(UserRecord.user_id).limit(1))
        db_status = "connected"
    except Exception:
        log.exception("Health check database query failed")
        db_status = "error"
    configured = bool(BOT_TOKEN and bot)
    healthy = configured and db_status == "connected"
    return jsonify({
        "status": "ok" if healthy else "degraded",
        "bot_configured": configured,
        "database": db_status,
        "mode": "polling",
    }), 200 if healthy else 503

def start_bot():
    global bot_started
    if not bot:
        return
    with bot_start_lock:
        if bot_started:
            return
        bot_started = True
    try:
        bot.delete_webhook(drop_pending_updates=False)
        log.info("Starting Telegram long polling")
        bot.infinity_polling(skip_pending=False, timeout=25, long_polling_timeout=25)
    except Exception:
        log.exception("Telegram polling stopped")
        with bot_start_lock:
            bot_started = False

if bot:
    threading.Thread(target=start_bot, name="telegram-polling", daemon=True).start()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
