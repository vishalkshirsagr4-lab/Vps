import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

from dotenv import load_dotenv

# Load local .env values before reading application configuration.
load_dotenv()

from flask import Flask, jsonify
from sqlalchemy import String, Text, create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
import telebot
from telebot import types

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {x.strip() for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
GROUP_ID = os.getenv("GROUP_ID", "").strip()
BOT_USERNAME = os.getenv("BOT_USERNAME", "").strip().lstrip("@")
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/PAINELxPROOF").strip()
REFERRALS_REQUIRED = max(0, int(os.getenv("REFERRALS_REQUIRED", "10")))
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)
if not DATABASE_URL:
    DATABASE_URL = "sqlite:///./users.db"


def csv_env(name):
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]


FORCE_JOIN_CHANNEL_IDS = csv_env("FORCE_JOIN_CHANNEL_IDS")
FORCE_JOIN_GROUP_IDS = csv_env("FORCE_JOIN_GROUP_IDS")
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


def _decode(data):
    try:
        value = json.loads(data or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _remove_legacy_passwords(value):
    """Remove credentials left by the old panel-based version."""
    if isinstance(value, dict):
        return {
            key: _remove_legacy_passwords(item)
            for key, item in value.items()
            if key.lower() not in {"password", "passwd", "secret"}
        }
    if isinstance(value, list):
        return [_remove_legacy_passwords(item) for item in value]
    return value


def migrate_legacy_credentials():
    changed = 0
    with db_lock, SessionLocal.begin() as session:
        for row in session.scalars(select(UserRecord)).all():
            data = _decode(row.data)
            cleaned = _remove_legacy_passwords(data)
            state = cleaned.get("state", {})
            if isinstance(state, dict) and state.get("step") == "password":
                cleaned["state"] = {}
            encoded = json.dumps(cleaned, ensure_ascii=False)
            if encoded != (row.data or "{}"):
                row.data = encoded
                changed += 1
    if changed:
        log.warning("Removed legacy credential fields from %s user records", changed)


migrate_legacy_credentials()


def load_users():
    with SessionLocal() as session:
        return {row.user_id: _decode(row.data) for row in session.scalars(select(UserRecord)).all()}


def get_user(user_id):
    with SessionLocal() as session:
        row = session.get(UserRecord, str(user_id))
        return _decode(row.data) if row else {}


def set_user(user_id, data):
    clean = _remove_legacy_passwords(data)
    with db_lock, SessionLocal.begin() as session:
        row = session.get(UserRecord, str(user_id))
        if row is None:
            row = UserRecord(user_id=str(user_id), data="{}")
            session.add(row)
        row.data = json.dumps(clean, ensure_ascii=False)


def update_user(user_id, updater):
    with db_lock, SessionLocal.begin() as session:
        row = session.get(UserRecord, str(user_id))
        current = _decode(row.data) if row else {}
        updated = _remove_legacy_passwords(updater(current))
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
    username = BOT_USERNAME
    if not username and bot:
        try:
            username = bot.get_me().username or ""
        except Exception:
            log.exception("Could not retrieve bot username")
    return f"https://t.me/{username}?start=ref_{user_id}" if username else "Bot username is not configured."


def add_referral(referrer_id, new_user_id):
    referrer_id, new_user_id = str(referrer_id), str(new_user_id)
    if referrer_id == new_user_id:
        return False
    with db_lock, SessionLocal.begin() as session:
        ref_row = session.get(UserRecord, referrer_id)
        new_row = session.get(UserRecord, new_user_id)
        if ref_row is None:
            return False
        ref_data = _decode(ref_row.data)
        new_data = _decode(new_row.data) if new_row else {}
        referred = set(str(x) for x in ref_data.get("referral_list", []))
        if new_data.get("referred_by") or new_user_id in referred:
            return False
        ref_data.setdefault("referrals", 0)
        ref_data.setdefault("referral_list", [])
        ref_data["referrals"] += 1
        ref_data["referral_list"].append(new_user_id)
        new_data["referred_by"] = referrer_id
        new_data["referral_time"] = datetime.now(timezone.utc).isoformat()
        if new_row is None:
            new_row = UserRecord(user_id=new_user_id, data="{}")
            session.add(new_row)
        ref_row.data = json.dumps(ref_data, ensure_ascii=False)
        new_row.data = json.dumps(new_data, ensure_ascii=False)
    return True


# ---------------------------------------------------------------------------
# Bot helpers and safe VPS request workflow
# ---------------------------------------------------------------------------
BOT_LOCKED = False
bot = telebot.TeleBot(BOT_TOKEN, threaded=True) if BOT_TOKEN else None
bot_started = False
bot_start_lock = threading.Lock()


def main_keyboard(user_id):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add("🚀 Request VPS", "🖥 My VPS")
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


def create_request(user_id, preferred_name, created_by=None):
    request_id = uuid.uuid4().hex[:8].upper()
    now = datetime.now(timezone.utc).isoformat()

    def add(data):
        requests = data.setdefault("vps_requests", [])
        requests.append({
            "request_id": request_id,
            "preferred_name": preferred_name,
            "status": "pending",
            "created": now,
            "created_by": str(created_by or user_id),
        })
        data.setdefault("vps_list", [])
        data.setdefault("state", {})
        data["state"] = {}
        return data

    update_user(user_id, add)
    return request_id


def find_request(user_id, request_id):
    data = get_user(user_id)
    for item in data.get("vps_requests", []):
        if item.get("request_id", "").upper() == request_id.upper():
            return item
    return None


def admin_only(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "❌ Admin only.")
        return False
    return True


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
            bot.send_message(message.chat.id, "🚨 Join the required channels/groups, then tap Verify.", reply_markup=join_keyboard())
            return

        user = get_user(uid)
        user.setdefault("user_id", uid)
        user.setdefault("joined", datetime.now(timezone.utc).isoformat())
        user.setdefault("referrals", 0)
        user.setdefault("referral_list", [])
        user.setdefault("vps_list", [])
        user.setdefault("vps_requests", [])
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

        link = get_referral_link(uid)
        bot.send_message(
            message.chat.id,
            f"🤖 Welcome to VPS HOSTING BOT, {message.from_user.first_name or 'there'}!\n\n"
            "Submit a VPS request. An administrator will review it and, if approved, arrange the server manually.\n\n"
            f"🔗 Your referral link:\n{link}",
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

    @bot.message_handler(func=lambda m: m.text == "🚀 Request VPS")
    def request_vps_start(message):
        if not require_access(message):
            return
        uid = message.from_user.id
        data = get_user(uid)
        if not is_admin(uid) and data.get("referrals", 0) < REFERRALS_REQUIRED:
            count = data.get("referrals", 0)
            bot.send_message(
                message.chat.id,
                f"❌ You need {REFERRALS_REQUIRED} referrals before submitting a request.\n"
                f"Your referrals: {count}\n\nYour link:\n{get_referral_link(uid)}",
                reply_markup=main_keyboard(uid),
            )
            return
        update_user(uid, lambda u: {**u, "state": {"step": "request_name"}})
        bot.send_message(
            message.chat.id,
            "👤 Enter a preferred server label/username (3–32 characters).\n"
            "Do NOT send a password, API key, or other secret. This is only a request for admin review.\n"
            "Send /cancel to stop.",
        )

    @bot.message_handler(func=lambda m: m.text == "🖥 My VPS")
    def my_vps(message):
        if not require_access(message):
            return
        data = get_user(message.from_user.id)
        servers = data.get("vps_list", [])
        requests = data.get("vps_requests", [])
        lines = ["🖥 Your VPS records"]
        if servers:
            for i, item in enumerate(servers, 1):
                lines.append(
                    f"\n{i}. Server #{item.get('server_id', 'Pending ID')}\n"
                    f"Label: {item.get('preferred_name', 'N/A')}\n"
                    f"Login: {item.get('login_url', 'Not assigned')}\n"
                    f"Status: {item.get('status', 'recorded')}\n"
                    f"Validity: {item.get('validity', 'Not specified')}"
                )
        else:
            lines.append("\nNo server has been assigned yet.")
        if requests:
            lines.append("\n📨 Recent requests:")
            for item in requests[-5:]:
                lines.append(
                    f"• {item.get('request_id')} — {item.get('status', 'pending').title()} "
                    f"({item.get('preferred_name', 'Unnamed')})"
                )
        bot.send_message(message.chat.id, "\n".join(lines), reply_markup=main_keyboard(message.from_user.id))

    @bot.message_handler(func=lambda m: m.text == "🔗 Refer & Earn")
    def refer_earn(message):
        if not require_access(message):
            return
        uid = message.from_user.id
        data = get_user(uid)
        names = []
        for rid in data.get("referral_list", [])[:10]:
            referred = get_user(rid)
            names.append(f"• {referred.get('name', 'User')} ({rid})")
        bot.send_message(
            message.chat.id,
            f"🔗 Refer & Earn\n\n👥 Referrals: {data.get('referrals', 0)}\n"
            f"🎯 Needed: {max(0, REFERRALS_REQUIRED - data.get('referrals', 0))}\n\n"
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
        bot.send_message(
            message.chat.id,
            f"👤 My Profile\n\n🆔 ID: {uid}\nName: {data.get('name', 'User')}\n"
            f"Username: @{data.get('username') or 'None'}\n"
            f"Joined: {str(data.get('joined', 'N/A'))[:10]}\n"
            f"VPS records: {len(data.get('vps_list', []))}\n"
            f"Pending/review requests: {sum(1 for r in data.get('vps_requests', []) if r.get('status') in ('pending', 'approved'))}\n"
            f"Referrals: {data.get('referrals', 0)}\nRole: {'Admin' if is_admin(uid) else 'User'}",
            reply_markup=main_keyboard(uid),
        )

    @bot.message_handler(func=lambda m: m.text == "🏆 Leaderboard")
    def leaderboard(message):
        if not require_access(message):
            return
        rows = sorted(
            [(d.get("name", "User"), d.get("referrals", 0)) for d in load_users().values() if d.get("referrals", 0) > 0],
            key=lambda x: x[1], reverse=True,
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
        if not admin_only(message):
            return
        bot.send_message(
            message.chat.id,
            "👑 Admin commands:\n"
            "/stats /users /referrals /requests\n"
            "/approve USER_ID REQUEST_ID\n"
            "/reject USER_ID REQUEST_ID [reason]\n"
            "/assign USER_ID REQUEST_ID SERVER_ID HTTPS_LOGIN_URL [validity]\n"
            "/broadcast /ban /unban /create USER_ID /lock /unlock",
        )

    @bot.message_handler(commands=["stats"])
    def stats(message):
        if not admin_only(message):
            return
        users = load_users()
        banned = sum(bool(u.get("banned")) for u in users.values())
        servers = sum(len(u.get("vps_list", [])) for u in users.values())
        requests = [r for u in users.values() for r in u.get("vps_requests", [])]
        pending = sum(r.get("status") == "pending" for r in requests)
        referrals = sum(u.get("referrals", 0) for u in users.values())
        bot.send_message(
            message.chat.id,
            f"📊 Statistics\nUsers: {len(users)}\nActive: {len(users)-banned}\n"
            f"Banned: {banned}\nServer records: {servers}\nPending requests: {pending}\nReferrals: {referrals}",
        )

    @bot.message_handler(commands=["users"])
    def users_cmd(message):
        if not admin_only(message):
            return
        users = load_users()
        lines = ["📋 Registered users"]
        for uid, data in list(users.items())[:50]:
            lines.append(f"{'🚫' if data.get('banned') else '✅'} {uid} — {data.get('name', 'User')} ({data.get('referrals', 0)} refs)")
        bot.send_message(message.chat.id, "\n".join(lines))

    @bot.message_handler(commands=["referrals"])
    def referrals_cmd(message):
        if not admin_only(message):
            return
        users = load_users()
        lines = ["📋 Referral details"]
        for uid, data in users.items():
            if data.get("referrals", 0):
                lines.append(f"{uid} — {data.get('name', 'User')}: {data['referrals']}")
        bot.send_message(message.chat.id, "\n".join(lines))

    @bot.message_handler(commands=["requests"])
    def requests_cmd(message):
        if not admin_only(message):
            return
        lines = ["📨 VPS requests awaiting review"]
        found = 0
        for uid, data in load_users().items():
            for item in data.get("vps_requests", []):
                if item.get("status") == "pending":
                    found += 1
                    lines.append(
                        f"\nUser: {uid} ({data.get('name', 'User')})\n"
                        f"Request: {item.get('request_id')}\n"
                        f"Label: {item.get('preferred_name')}\n"
                        f"Created: {item.get('created', 'N/A')}"
                    )
        if not found:
            lines.append("\nNo pending requests.")
        # Telegram message limit is 4096 characters.
        bot.send_message(message.chat.id, "\n".join(lines)[:3900])

    @bot.message_handler(commands=["approve"])
    def approve_request(message):
        if not admin_only(message):
            return
        parts = message.text.split()
        if len(parts) != 3 or not parts[1].isdigit():
            return bot.send_message(message.chat.id, "Usage: /approve USER_ID REQUEST_ID")
        target, request_id = parts[1], parts[2]
        changed = False

        def approve(data):
            nonlocal changed
            for item in data.get("vps_requests", []):
                if item.get("request_id", "").upper() == request_id.upper() and item.get("status") == "pending":
                    item["status"] = "approved"
                    item["reviewed_at"] = datetime.now(timezone.utc).isoformat()
                    changed = True
            return data

        update_user(target, approve)
        if not changed:
            return bot.send_message(message.chat.id, "Request not found or it is no longer pending.")
        bot.send_message(message.chat.id, f"✅ Request {request_id} marked approved for manual handling. No server was created automatically.")
        try:
            bot.send_message(int(target), f"✅ Your VPS request {request_id} was approved for manual review/arrangement. The admin will contact you with an update.")
        except Exception:
            log.exception("Could not notify requester")

    @bot.message_handler(commands=["reject"])
    def reject_request(message):
        if not admin_only(message):
            return
        parts = message.text.split(maxsplit=3)
        if len(parts) < 3 or not parts[1].isdigit():
            return bot.send_message(message.chat.id, "Usage: /reject USER_ID REQUEST_ID [reason]")
        target, request_id = parts[1], parts[2]
        reason = parts[3] if len(parts) > 3 else "Not specified"
        changed = False

        def reject(data):
            nonlocal changed
            for item in data.get("vps_requests", []):
                if item.get("request_id", "").upper() == request_id.upper() and item.get("status") in ("pending", "approved"):
                    item["status"] = "rejected"
                    item["reason"] = reason[:200]
                    item["reviewed_at"] = datetime.now(timezone.utc).isoformat()
                    changed = True
            return data

        update_user(target, reject)
        if not changed:
            return bot.send_message(message.chat.id, "Request not found or cannot be rejected.")
        bot.send_message(message.chat.id, f"❌ Request {request_id} rejected.")
        try:
            bot.send_message(int(target), f"❌ Your VPS request {request_id} was rejected.\nReason: {reason[:200]}")
        except Exception:
            log.exception("Could not notify requester")

    @bot.message_handler(commands=["assign"])
    def assign_server(message):
        if not admin_only(message):
            return
        parts = message.text.split(maxsplit=5)
        if len(parts) < 5 or not parts[1].isdigit():
            return bot.send_message(
                message.chat.id,
                "Usage: /assign USER_ID REQUEST_ID SERVER_ID HTTPS_LOGIN_URL [validity]",
            )
        target, request_id, server_id, login_url = parts[1:5]
        validity = parts[5] if len(parts) > 5 else "Not specified"
        parsed = urlparse(login_url)
        if parsed.scheme != "https" or not parsed.netloc:
            return bot.send_message(message.chat.id, "Login URL must be a valid HTTPS URL.")
        changed = False

        def assign(data):
            nonlocal changed
            requests_list = data.setdefault("vps_requests", [])
            for item in requests_list:
                if item.get("request_id", "").upper() == request_id.upper() and item.get("status") in ("pending", "approved"):
                    item["status"] = "assigned"
                    item["assigned_at"] = datetime.now(timezone.utc).isoformat()
                    data.setdefault("vps_list", []).append({
                        "server_id": server_id[:100],
                        "preferred_name": item.get("preferred_name", "VPS"),
                        "login_url": login_url,
                        "validity": validity[:100],
                        "status": "manually_assigned",
                        "request_id": request_id.upper(),
                    })
                    changed = True
                    break
            return data

        update_user(target, assign)
        if not changed:
            return bot.send_message(message.chat.id, "Request not found or it is not awaiting assignment.")
        bot.send_message(message.chat.id, f"✅ Server details recorded for user {target}. No password was stored.")
        try:
            bot.send_message(
                int(target),
                f"🖥 Server record updated\nServer ID: {server_id}\nLogin: {login_url}\nValidity: {validity}\n"
                "For account credentials, use the provider's official secure account process. Do not send passwords in this bot.",
            )
        except Exception:
            log.exception("Could not notify requester")

    @bot.message_handler(commands=["broadcast"])
    def broadcast_cmd(message):
        if not admin_only(message):
            return
        update_user(message.from_user.id, lambda u: {**u, "state": {"step": "broadcast"}})
        bot.send_message(message.chat.id, "📢 Send the message to broadcast, or /cancel.")

    @bot.message_handler(commands=["ban", "unban"])
    def ban_cmd(message):
        if not admin_only(message):
            return
        action = message.text.split()[0][1:]
        update_user(message.from_user.id, lambda u: {**u, "state": {"step": action}})
        bot.send_message(message.chat.id, f"Send the user ID to {action}, or /cancel.")

    @bot.message_handler(commands=["create"])
    def admin_create(message):
        if not admin_only(message):
            return
        parts = message.text.split()
        if len(parts) != 2 or not parts[1].isdigit():
            return bot.send_message(message.chat.id, "Usage: /create USER_ID — add a pending VPS request for a user.")
        target = parts[1]
        request_id = create_request(target, "Admin-submitted request", created_by=message.from_user.id)
        bot.send_message(message.chat.id, f"✅ Pending request {request_id} created for user {target}. Review it with /requests.")

    @bot.message_handler(commands=["lock"])
    def lock_cmd(message):
        global BOT_LOCKED
        if not admin_only(message):
            return
        BOT_LOCKED = True
        bot.send_message(message.chat.id, "🔒 Bot locked for users. Admins can still use it.")

    @bot.message_handler(commands=["unlock"])
    def unlock_cmd(message):
        global BOT_LOCKED
        if not admin_only(message):
            return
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

        if step == "request_name":
            if not 3 <= len(text) <= 32:
                return bot.send_message(message.chat.id, "Please enter a label between 3 and 32 characters. Do not send any password.")
            if any(ord(ch) < 32 for ch in text):
                return bot.send_message(message.chat.id, "Please use normal text for the label.")
            request_id = create_request(uid, text)
            bot.send_message(
                message.chat.id,
                f"📨 Request submitted!\nRequest ID: {request_id}\nStatus: Pending admin review\n\n"
                "This does not create a server automatically. An admin will review the request.",
                reply_markup=main_keyboard(uid),
            )
            if GROUP_ID:
                try:
                    bot.send_message(
                        int(GROUP_ID),
                        f"📨 New VPS request\nUser ID: {uid}\nName: {message.from_user.first_name or 'User'}\n"
                        f"Request ID: {request_id}\nLabel: {text}",
                    )
                except Exception:
                    log.exception("Could not send request notification")
            return

        if step in ("ban", "unban"):
            if not is_admin(uid):
                return
            if not text.isdigit():
                return bot.send_message(message.chat.id, "Please send a numeric Telegram user ID.")
            target = text
            update_user(target, lambda u: {**u, "banned": step == "ban"})
            update_user(uid, lambda u: {**u, "state": {}})
            bot.send_message(message.chat.id, f"✅ User {target} {'banned' if step == 'ban' else 'unbanned'}.")
            return

        if step == "broadcast":
            if not is_admin(uid):
                return
            users = load_users()
            sent = failed = 0
            for target in users:
                if target == str(uid):
                    continue
                try:
                    bot.send_message(int(target), text)
                    sent += 1
                    time.sleep(0.05)
                except Exception:
                    failed += 1
            update_user(uid, lambda u: {**u, "state": {}})
            bot.send_message(message.chat.id, f"📢 Broadcast complete. Sent: {sent}, failed: {failed}")
            return

else:
    log.error("BOT_TOKEN is missing. Set it in the hosting environment.")


# ---------------------------------------------------------------------------
# HTTP health service
# ---------------------------------------------------------------------------
app = Flask(__name__)

# Hosting control-plane routes (does not execute customer code).
from hosting_api import register_hosting_routes
register_hosting_routes(app)


@app.get("/")
def home():
    return jsonify({
        "service": "VPS Telegram Bot",
        "status": "running",
        "mode": "admin-reviewed-requests",
        "health": "/health",
    })


@app.get("/health")
def health():
    try:
        with SessionLocal() as session:
            session.execute(select(UserRecord.user_id).limit(1))
        db_status = "connected"
    except Exception:
        log.exception("Health check database query failed")
        db_status = "error"
    configured = bool(BOT_TOKEN and bot and ADMIN_IDS)
    healthy = configured and db_status == "connected"
    return jsonify({
        "status": "ok" if healthy else "degraded",
        "bot_configured": bool(BOT_TOKEN and bot),
        "admin_configured": bool(ADMIN_IDS),
        "database": db_status,
        "mode": "polling",
        "vps_provisioning": "disabled_manual_review_only",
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
