import asyncio
import logging
import os
import random
from datetime import datetime, timezone
import aiohttp
from contextlib import suppress

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, WebAppInfo
from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smart-auto-reply")

BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
MONGO_URI = os.environ["MONGO_URI"]
fernet = Fernet(os.environ["ENCRYPTION_KEY"].encode())
mongo = AsyncIOMotorClient(MONGO_URI)
db = mongo["smart_auto_reply"]
bots_col = db["connected_bots"]
settings_col = db["bot_settings"]
chat_memory_col = db["chat_memory"]
progress_col = db["user_progress"]
group_members_col = db["group_members"]
saved_stickers_col = db["saved_stickers"]
SMART_CHAT_API_URL = os.getenv("SMART_CHAT_API_URL", "https://smart-chat-api-production.up.railway.app").strip().rstrip("/")
SMART_CHAT_API_KEY = os.getenv("SMART_CHAT_API_KEY", "").strip()
tasks: dict[str, asyncio.Task] = {}
running_bots: dict[str, Bot] = {}
GENERATOR_URL = "https://telegram.tools/session-string-generator"
PUBLIC_DOMAIN = os.getenv("RAILWAY_PUBLIC_DOMAIN", "").strip()
MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip() or (f"https://{PUBLIC_DOMAIN}/app" if PUBLIC_DOMAIN else "")

def encrypt(value: str) -> str:
    return fernet.encrypt(value.encode()).decode()

def decrypt(value: str) -> str:
    return fernet.decrypt(value.encode()).decode()

def main_menu_keyboard():
    rows = []
    if MINI_APP_URL:
        rows.append([InlineKeyboardButton(
            text="🎨 OPEN COLOURED DASHBOARD",
            web_app=WebAppInfo(url=MINI_APP_URL)
        )])
    rows.extend([
        [InlineKeyboardButton(text="✦ CONNECT NEW BOT", callback_data="menu_add")],
        [InlineKeyboardButton(text="🤖 MY BOTS", callback_data="menu_bots"),
         InlineKeyboardButton(text="▣ DASHBOARD", callback_data="menu_dashboard")],
        [InlineKeyboardButton(text="◈ STATISTICS", callback_data="menu_stats"),
         InlineKeyboardButton(text="⚙ SETTINGS", callback_data="menu_settings")],
        [InlineKeyboardButton(text="⌘ COMMAND GUIDE", callback_data="menu_help")],
        [InlineKeyboardButton(text="🔐 STRING SESSION GENERATOR", url=GENERATOR_URL)],
        [InlineKeyboardButton(text="✉ OFFICIAL SUPPORT", url="https://t.me/SMART_MUSIC_SUPPORT")]
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def generator_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔐 Generate String Session", url=GENERATOR_URL)
    ]])

async def owner_settings(bot_id: int) -> dict:
    data = await settings_col.find_one({"bot_id": bot_id}) or {}
    return data

async def generate_ai_reply(bot_id: int, message: Message, bot_name: str, bot_username: str) -> str:
    if not SMART_CHAT_API_KEY:
        return "SMART AI API abhi configure nahi hua hai. Railway mein SMART_CHAT_API_KEY set karein."
    if not message.from_user:
        return "Sorry, main abhi iska jawab nahi de pa raha hoon."
    user_id = message.from_user.id
    user_name = message.from_user.first_name or "friend"
    user_settings = await progress_col.find_one({"bot_id": bot_id, "user_id": user_id}, {"language": 1}) or {}
    preferred_language = user_settings.get("language", "auto")
    record = await chat_memory_col.find_one({"bot_id": bot_id, "user_id": user_id}, {"history": 1}) or {}
    history = record.get("history", [])[-24:]
    contents = []
    for item in history:
        if item.get("role") in ("user", "model") and item.get("text"):
            contents.append({"role": item["role"], "parts": [{"text": item["text"]}]})
    contents.append({"role": "user", "parts": [{"text": message.text or ""}]})
    system_prompt = (
        "You are the AI assistant of a Telegram bot. Your exact bot display name is: " + bot_name + ". "
        "Your bot username is @" + bot_username + ". If asked your name, say this exact bot name; "
        "never call yourself Nova or invent another identity. Reply in the language the user uses "
        "(Hindi, Hinglish or English). Keep replies concise, warm and natural. Do not repeat the "
        "user name in every reply; use their first name only occasionally when it feels natural. "
        "If asked where you are from, explain briefly that you are this bot's AI assistant and "
        "do not invent a city, country, home or human life. Remember relevant details from the "
        "conversation history. Never claim to be human or invent personal facts. "
        "If a preferred language is set, reply in that language. Preferred language: " + preferred_language + ". "
        "Do not send unsolicited promotions. Telegram user first name: " + user_name
    )
    api_messages = [{"role": "system", "content": system_prompt}]
    for item in history:
        if item.get("role") == "user":
            api_messages.append({"role": "user", "content": item.get("text", "")})
        elif item.get("role") == "model":
            api_messages.append({"role": "assistant", "content": item.get("text", "")})
    api_messages.append({"role": "user", "content": message.text or ""})
    payload = {"messages": api_messages, "model": "smart", "temperature": 0.8, "max_tokens": 350}
    headers = {"Authorization": "Bearer " + SMART_CHAT_API_KEY, "Content-Type": "application/json"}
    timeout = aiohttp.ClientTimeout(total=35)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(SMART_CHAT_API_URL + "/chat", json=payload, headers=headers) as response:
            data = await response.json(content_type=None)
            if response.status != 200:
                log.warning("SMART chat API request failed: status=%s", response.status)
                raise RuntimeError("SMART chat API request failed")
    choices = data.get("choices") or []
    answer = (((choices[0].get("message") or {}).get("content")) if choices else "") or ""
    answer = answer.strip()
    if not answer:
        raise RuntimeError("SMART chat API returned an empty response")
    new_history = history + [
        {"role": "user", "text": message.text or ""},
        {"role": "model", "text": answer}
    ]
    await chat_memory_col.update_one(
        {"bot_id": bot_id, "user_id": user_id},
        {"$set": {"history": new_history[-24:], "user_name": user_name}},
        upsert=True
    )
    return answer

async def is_bot_owner(bot_id: int, user_id: int | None) -> bool:
    if user_id is None:
        return False
    record = await bots_col.find_one({"bot_id": bot_id, "owner_id": user_id, "active": True}, {"_id": 1})
    return record is not None

async def require_bot_owner(message: Message, bot_id: int) -> bool:
    if not await is_bot_owner(bot_id, message.from_user.id if message.from_user else None):
        await message.reply("Only the owner who connected this bot can change its settings.")
        return False
    return True

def level_for_xp(xp: int) -> tuple[int, int]:
    level = max(1, xp // 50 + 1)
    return level, (level * 50) - xp

async def add_user_xp(bot_id: int, user_id: int, amount: int = 1):
    await progress_col.update_one(
        {"bot_id": bot_id, "user_id": user_id},
        {"$inc": {"xp": amount}, "$setOnInsert": {"coins": 0}},
        upsert=True
    )
    return await progress_col.find_one({"bot_id": bot_id, "user_id": user_id}) or {}

def make_clone_dispatcher(bot: Bot, bot_id: int, bot_name: str, bot_username: str) -> Dispatcher:
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def start_handler(message: Message):
        if not message.from_user:
            return
        await progress_col.update_one(
            {"bot_id": bot_id, "user_id": message.from_user.id},
            {"$set": {"started": True, "display_name": message.from_user.full_name}},
            upsert=True
        )
        welcome_keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🚀 START OFFICIAL BOT", url="https://t.me/SmartAutoReplycloneBot?start=clone")],
            [
                InlineKeyboardButton(text="👥 SUPPORT GROUP", url="https://t.me/SMART_MUSIC_SUPPORT"),
                InlineKeyboardButton(text="📢 OUR CHANNEL", url="https://t.me/GIRLS_BOYS_DP_STYLISH")
            ]
        ])
        await message.answer(
            "🌸 SMART BOY AUTO REPLY 🌸\n\n"
            "ʜᴇʟʟᴏ! ᴡᴇʟᴄᴏᴍᴇ ᴛᴏ ᴍʏ ᴀssɪsᴛᴀɴᴛ 🤖\n\n"
            "✨ ᴀᴜᴛᴏ ʀᴇᴘʟʏ ʀᴇᴀᴅʏ\n"
            "💬 sᴇɴᴅ ᴀ ᴍᴇssᴀɢᴇ ᴛᴏ ɢᴇᴛ sᴛᴀʀᴛᴇᴅ\n\n"
            "♡ POWERED BY @SMART_OPll ♡",
            reply_markup=welcome_keyboard
        )
        return

    @dp.message(Command("daily"))
    async def daily_reward(message: Message):
        if not message.from_user:
            return
        today = datetime.now(timezone.utc).date().isoformat()
        reward_coins = 50
        reward_xp = random.randint(10, 30)
        await progress_col.update_one(
            {"bot_id": bot_id, "user_id": message.from_user.id},
            {"$setOnInsert": {"coins": 0, "xp": 0}},
            upsert=True
        )
        result = await progress_col.update_one(
            {"bot_id": bot_id, "user_id": message.from_user.id,
             "last_daily": {"$ne": today}},
            {"$set": {"last_daily": today, "display_name": message.from_user.full_name},
             "$inc": {"coins": reward_coins, "xp": reward_xp}}
        )
        if result.modified_count == 0 and result.upserted_id is None:
            await message.answer("⏳ You've already claimed today's reward. Come back tomorrow!")
            return
        stats = await progress_col.find_one({"bot_id": bot_id, "user_id": message.from_user.id}) or {}
        level, needed = level_for_xp(int(stats.get("xp", 0)))
        await message.answer(
            f"🎁 **Daily reward claimed!**\n\n"
            f"🪙 +{reward_coins} virtual coins\n⭐ +{reward_xp} XP\n"
            f"💰 Balance: {int(stats.get('coins', 0))} coins\n"
            f"🏅 Level {level} · {needed} XP to level {level + 1}",
            parse_mode="Markdown"
        )


    @dp.message(Command("chatbot"))
    async def chatbot_toggle(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        parts = (message.text or "").split(maxsplit=1)
        choice = parts[1].strip().lower() if len(parts) > 1 else ""
        if choice not in ("on", "off"):
            cfg = await owner_settings(bot_id)
            await message.reply("AI chatbot is " + ("ON" if cfg.get("chatbot_enabled", True) else "OFF") + ". Use /chatbot on or /chatbot off.")
            return
        enabled = choice == "on"
        await settings_col.update_one({"bot_id": bot_id}, {"$set": {"chatbot_enabled": enabled}}, upsert=True)
        await message.reply("AI chatbot " + ("enabled." if enabled else "disabled. Keyword replies and commands still work."))

    @dp.message(Command("lang"))
    async def language_command(message: Message):
        if not message.from_user:
            return
        parts = (message.text or "").split(maxsplit=1)
        choice = parts[1].strip().lower() if len(parts) > 1 else ""
        languages = {"auto", "hi", "en", "ur", "bn", "bho", "es", "ar", "ru"}
        if choice not in languages:
            await message.reply("Choose: /lang auto, /lang hi, /lang en, /lang ur, /lang bn, /lang bho, /lang es, /lang ar, /lang ru")
            return
        await progress_col.update_one({"bot_id": bot_id, "user_id": message.from_user.id}, {"$set": {"language": choice}}, upsert=True)
        await message.reply("Reply language set to " + choice + ".")

    @dp.message(Command("clone"))
    async def clone_help(message: Message):
        await message.reply("To connect another bot you own, open the SMART BOY manager and use /addbot. Only BotFather bot tokens are supported; user-account String Sessions are not accepted.")

    @dp.message(Command("tagall"))
    async def tag_all(message: Message):
        if message.chat.type not in ("group", "supergroup"):
            await message.reply("Use /tagall inside a group.")
            return
        member = await bot.get_chat_member(message.chat.id, message.from_user.id) if message.from_user else None
        if not member or member.status not in ("creator", "administrator"):
            await message.reply("Only group admins can use /tagall.")
            return
        members = await group_members_col.find({"bot_id": bot_id, "chat_id": message.chat.id}, {"user_id": 1, "name": 1}).to_list(length=50)
        if not members:
            await message.reply("Members ke messages aane ke baad /tagall dobara try karein.")
            return
        for start in range(0, len(members), 5):
            chunk = members[start:start + 5]
            mentions = [f'<a href="tg://user?id={int(x["user_id"])}">{(x.get("name") or "Member")[:32]}</a>' for x in chunk]
            await message.answer(" ".join(mentions), parse_mode="HTML")
            await asyncio.sleep(1)

    @dp.message(Command("addsticker"))
    async def add_sticker(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        replied = message.reply_to_message
        if not replied or not replied.sticker:
            await message.reply("Kisi sticker ko reply karke /addsticker bhejein.")
            return
        file_id = replied.sticker.file_id
        exists = await saved_stickers_col.find_one({"bot_id": bot_id, "file_id": file_id}, {"_id": 1})
        if exists:
            await message.reply("Ye sticker pehle se saved hai.")
            return
        await saved_stickers_col.insert_one({"bot_id": bot_id, "file_id": file_id})
        count = await saved_stickers_col.count_documents({"bot_id": bot_id})
        await message.reply(f"✅ Sticker saved! Total stickers: {count}. Ab private chat mein sticker bhejkar test karein.")

    @dp.message(Command("mystickers"))
    async def my_stickers(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        count = await saved_stickers_col.count_documents({"bot_id": bot_id})
        await message.reply(f"🎨 Saved stickers: {count}. Save: sticker par reply karke /addsticker. Delete all: /delstickers.")

    @dp.message(Command("delstickers"))
    async def delete_stickers(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        result = await saved_stickers_col.delete_many({"bot_id": bot_id})
        await message.reply(f"🗑️ Deleted {result.deleted_count} saved stickers.")

    @dp.message(F.sticker)
    async def sticker_auto_reply(message: Message):
        if message.chat.type != "private":
            return
        # Automatically save each sticker received in this bot's private chat.
        # Only Telegram file_id is stored; no media file is downloaded.
        file_id = message.sticker.file_id
        await saved_stickers_col.update_one(
            {"bot_id": bot_id, "file_id": file_id},
            {"$setOnInsert": {"bot_id": bot_id, "file_id": file_id}},
            upsert=True
        )
        cfg = await owner_settings(bot_id)
        if not cfg.get("chatbot_enabled", True):
            return
        stickers = await saved_stickers_col.find(
            {"bot_id": bot_id, "file_id": {"$ne": file_id}}, {"file_id": 1}
        ).to_list(length=100)
        # Reply with a different saved sticker, never echo the incoming one.
        if stickers:
            await message.answer_sticker(random.choice(stickers)["file_id"])

    @dp.message(Command("help"))
    async def help_handler(message: Message):
        await message.answer(
            "SMART BOY AUTO REPLY\n"
            "/setwelcome text - set welcome message\n"
            "/addkeyword keyword | reply - add a keyword reply\n"
            "/delkeyword keyword - remove keyword\n"
            "/setpromo text - set your promo text\n"
            "/promo - manage your DM invite preferences\n"
            "/promo on or /promo off - change invite preferences\n"
            "/uno - start an UNO game in a group\n"
            "/chatbot on|off - toggle AI replies (owner only)\n"
            "/lang code - set your reply language\n"
            "/clone - connect another BotFather bot\n"
            "/tagall - mention up to 50 recently seen members (admins only)\n"
            "/addsticker - manually save a sticker by replying to it (owner only)\n"
            "/mystickers - count auto-saved stickers (owner only)\n"
            "/delstickers - delete saved stickers (owner only)\n"
            "Only configure bots you own. Avoid unsolicited bulk messages."
        )

    @dp.message(Command("promo"))
    async def promo_preferences(message: Message):
        if not message.from_user or message.chat.type != "private":
            await message.reply("Use /promo in our private chat to manage DM invite preferences.")
            return
        parts = (message.text or "").split(maxsplit=1)
        choice = parts[1].strip().lower() if len(parts) > 1 else ""
        if choice not in ("on", "off"):
            current = await progress_col.find_one({"bot_id": bot_id, "user_id": message.from_user.id}, {"dm_invites": 1}) or {}
            enabled = current.get("dm_invites", True)
            await message.answer("💌 DM invite preferences\n\nStatus: " + ("ON" if enabled else "OFF") + "\nUse /promo on or /promo off to manage occasional group invites.")
            return
        enabled = choice == "on"
        await progress_col.update_one({"bot_id": bot_id, "user_id": message.from_user.id}, {"$set": {"dm_invites": enabled}}, upsert=True)
        await message.answer("✅ Occasional group invites enabled." if enabled else "✅ Group invite messages turned off.")
    @dp.message(Command("uno"))
    async def uno_invite(message: Message):
        if message.chat.type == "private":
            await message.reply("🃏 Add me to a group and use /uno there to invite your friends.")
            return
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🃏 JOIN UNO", callback_data="uno_join")
        ]])
        await message.answer(
            "🃏 UNO invitation!\n\n"
            + (message.from_user.full_name if message.from_user else "A player")
            + " invited everyone to join the UNO table. Tap JOIN UNO to join!",
            reply_markup=keyboard
        )

    @dp.callback_query(F.data == "uno_join")
    async def uno_join(callback: CallbackQuery):
        if callback.message:
            await callback.answer("You joined the UNO invitation!")
            await callback.message.answer(
                "🃏 Welcome to the UNO table! This is the invite lobby; full card gameplay is not enabled yet."
            )
        else:
            await callback.answer()
    @dp.message(Command("setwelcome"))
    async def set_welcome(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        if not message.from_user:
            return
        value = message.text.partition(" ")[2].strip()
        if not value:
            await message.reply("Usage: /setwelcome Your welcome message")
            return
        await settings_col.update_one({"bot_id": bot_id}, {"$set": {"welcome": value}}, upsert=True)
        await message.reply("✅ Welcome message saved.")

    @dp.message(Command("addkeyword"))
    async def add_keyword(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        value = message.text.partition(" ")[2]
        if "|" not in value:
            await message.reply("Usage: /addkeyword keyword | reply")
            return
        keyword, reply = [x.strip() for x in value.split("|", 1)]
        if not keyword or not reply:
            await message.reply("Both keyword and reply are required.")
            return
        await settings_col.update_one(
            {"bot_id": bot_id}, {"$set": {f"keywords.{keyword.lower()}": reply}}, upsert=True
        )
        await message.reply(f"✅ Reply saved for: {keyword}")

    @dp.message(Command("delkeyword"))
    async def del_keyword(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        keyword = message.text.partition(" ")[2].strip().lower()
        if not keyword:
            await message.reply("Usage: /delkeyword keyword")
            return
        await settings_col.update_one({"bot_id": bot_id}, {"$unset": {f"keywords.{keyword}": ""}})
        await message.reply("✅ Keyword removed.")

    @dp.message(Command("setpromo"))
    async def set_promo(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        promo = message.text.partition(" ")[2].strip()
        if not promo:
            await message.reply("Usage: /setpromo Your promotional text")
            return
        await settings_col.update_one({"bot_id": bot_id}, {"$set": {"promo": promo}}, upsert=True)
        await message.reply("✅ Promo text saved. Enable it with /promo_on.")

    @dp.message(Command("promo_on"))
    async def promo_on(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        await settings_col.update_one({"bot_id": bot_id}, {"$set": {"promo_enabled": True}}, upsert=True)
        await message.reply("✅ Promo enabled. It is only shown as an optional configured response, not broadcast automatically.")

    @dp.message(Command("promo_off"))
    async def promo_off(message: Message):
        if not await require_bot_owner(message, bot_id):
            return
        await settings_col.update_one({"bot_id": bot_id}, {"$set": {"promo_enabled": False}}, upsert=True)
        await message.reply("✅ Promo disabled.")

    @dp.message(F.text & ~F.text.startswith("/"))
    async def auto_reply(message: Message):
        if message.chat.type in ("group", "supergroup") and message.from_user and not message.from_user.is_bot:
            await group_members_col.update_one(
                {"bot_id": bot_id, "chat_id": message.chat.id, "user_id": message.from_user.id},
                {"$set": {"name": message.from_user.first_name or "Member", "last_seen": datetime.now(timezone.utc)}},
                upsert=True
            )
            return
        if message.chat.type != "private":
            return
        if message.from_user:
            await add_user_xp(bot_id, message.from_user.id, 1)
        cfg = await owner_settings(bot_id)
        incoming = (message.text or "").lower()
        for keyword, reply in cfg.get("keywords", {}).items():
            if keyword in incoming:
                await message.reply(reply)
                return
        if not cfg.get("chatbot_enabled", True):
            return
        try:
            answer = await generate_ai_reply(bot_id, message, bot_name, bot_username)
            await message.answer(answer)
        except Exception:
            log.exception("AI auto-reply failed for bot_id=%s", bot_id)
            await message.answer("Sorry, abhi reply generate nahi ho pa raha. Thodi der baad try karein.")

    return dp

async def run_clone(token: str, bot_id: int):
    bot = Bot(token=token)
    me = await bot.get_me()
    bot_name = me.first_name or me.username or "this bot"
    bot_username = me.username or ""
    dp = make_clone_dispatcher(bot, bot_id, bot_name, bot_username)
    await bot.set_my_commands([
        BotCommand(command="start", description="Open bot menu"),
        BotCommand(command="help", description="Show all commands"),
        BotCommand(command="chatbot", description="Turn AI replies on or off"),
        BotCommand(command="lang", description="Set reply language"),
        BotCommand(command="mystickers", description="View saved stickers"),
        BotCommand(command="addsticker", description="Save a sticker by replying"),
        BotCommand(command="delstickers", description="Delete saved stickers"),
        BotCommand(command="daily", description="Claim daily reward"),
        BotCommand(command="promo", description="Manage invite preferences"),
        BotCommand(command="uno", description="Invite friends to UNO"),
        BotCommand(command="tagall", description="Mention recently seen members"),
    ])
    running_bots[str(bot_id)] = bot
    try:
        await dp.start_polling(bot, handle_signals=False, close_bot_session=False)
    finally:
        running_bots.pop(str(bot_id), None)
        await bot.session.close()

async def start_saved_clones():
    async for item in bots_col.find({"active": True}):
        bot_id = int(item["bot_id"])
        try:
            token = decrypt(item["token_enc"])
            key = str(bot_id)
            if key not in tasks or tasks[key].done():
                tasks[key] = asyncio.create_task(run_clone(token, bot_id))
        except (InvalidToken, KeyError):
            log.error("Could not decrypt saved token for bot_id=%s", bot_id)

main_dp = Dispatcher()

@main_dp.message(CommandStart())
async def manager_start(message: Message):
    user = message.from_user
    # Route Mini App dashboard actions back into real manager commands.
    start_arg = (message.text or "").split(maxsplit=1)[1].strip().lower() if len((message.text or "").split(maxsplit=1)) > 1 else ""
    if start_arg in {"add", "clone"}:
        await add_bot_prompt(message)
        return
    if start_arg == "bots":
        await my_bots(message)
        return
    if start_arg == "dashboard":
        await dashboard(message)
        return
    if start_arg == "stats":
        await stats(message)
        return
    if start_arg == "settings":
        await manager_settings(message)
        return
    if start_arg == "help":
        await manager_help(message)
        return
    first_name = user.first_name if user else "there"
    username = ("@" + user.username) if user and user.username else "Not set"
    user_id = str(user.id) if user else "Unavailable"
    await message.answer(
        "━━━━━━━━━━━━━━━━━━━━\n"
        "       ✦ SMART BOY ✦\n"
        "      PREMIUM MANAGER\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"👋 Welcome, {first_name}!\n"
        f"🆔 USER ID: {user_id}\n"
        f"👤 USERNAME: {username}\n\n"
        "💎 Your personal Telegram bot control center.\n"
        "Connect a new bot, set up another bot you own, and manage everything in one place.\n\n"
        "✨ CHOOSE YOUR ACTION BELOW\n"
        "🟢 Connect New Bot  •  🔵 Clone Your Bot\n"
        "🟣 My Bots  •  🟡 Dashboard\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "  POWERED BY @SMART_OPll\n"
        "━━━━━━━━━━━━━━━━━━━━",
        reply_markup=main_menu_keyboard()
    )

@main_dp.message(Command("clone"))
async def clone_alias(message: Message):
    await add_bot_prompt(message)

@main_dp.message(Command("addbot"))
async def add_bot_prompt(message: Message):
    await message.answer(
        "Send your own BotFather bot token in this private chat as your next message. "
        "I will validate it and encrypt it before storage. Never send a user-account String Session here."
    )

@main_dp.message(Command("mybots"))
async def my_bots(message: Message):
    if not message.from_user:
        return
    cursor = bots_col.find({"owner_id": message.from_user.id, "active": True}, {"bot_id": 1, "username": 1})
    items = await cursor.to_list(length=50)
    if not items:
        await message.answer("No bots connected yet. Use /addbot.")
        return
    lines = [f"• @{x.get('username') or 'unknown'} (ID: {x['bot_id']})" for x in items]
    await message.answer("Your connected bots:\n" + "\n".join(lines))

@main_dp.message(Command("dashboard"))
async def dashboard(message: Message):
    if not message.from_user:
        return
    count = await bots_col.count_documents({"owner_id": message.from_user.id, "active": True})
    await message.answer(
        "━━━━━━━━━━━━━━━━━━━━\n"
        "       ◈ CONTROL CENTER ◈\n"
        "━━━━━━━━━━━━━━━━━━━━\n\n"
        f"🤖  CONNECTED BOTS   :  {count}\n"
        "🛡  TOKEN SECURITY   :  ENCRYPTED\n"
        "⚡  MANAGER STATUS   :  ONLINE\n\n"
        "Select a section to continue.\n\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "  SMART BOY  •  @SMART_OPll\n"
        "━━━━━━━━━━━━━━━━━━━━",
        reply_markup=main_menu_keyboard()
    )

@main_dp.message(Command("stats"))
async def stats(message: Message):
    if not message.from_user:
        return
    count = await bots_col.count_documents({"owner_id": message.from_user.id, "active": True})
    await message.answer(
        "📈 YOUR STATISTICS\n\n"
        f"🤖 Active connected bots: {count}\n"
        "📨 Auto-reply rules are managed inside each connected bot with /addkeyword.\n"
        "Use /mybots to view your connected bots.",
        reply_markup=main_menu_keyboard()
    )

@main_dp.message(Command("settings"))
async def manager_settings(message: Message):
    await message.answer(
        "⚙️ MANAGER SETTINGS\n\n"
        "• Bot tokens are encrypted before storage.\n"
        "• Manage each connected bot with /help in that bot.\n"
        "• Disconnect a bot with /removebot BOT_ID.\n",
        reply_markup=main_menu_keyboard()
    )

@main_dp.message(Command("help"))
async def manager_help(message: Message):
    await message.answer(
        "❔ SMART BOY COMMANDS\n\n"
        "/start — Open main menu\n"
        "/addbot — Connect your bot\n"
        "/mybots — View connected bots\n"
        "/dashboard — Open dashboard\n"
        "/stats — View statistics\n"
        "/settings — Manager settings\n"
        "/removebot BOT_ID — Disconnect a bot\n"
        "/help — Show this help",
        reply_markup=main_menu_keyboard()
    )

@main_dp.callback_query(F.data.startswith("menu_"))
async def menu_callbacks(callback: CallbackQuery):
    if not callback.message:
        await callback.answer()
        return
    action = callback.data.removeprefix("menu_")
    await callback.answer()
    if action == "add":
        await callback.message.answer(
            "➕ ADD YOUR BOT\n\nSend your BotFather bot token here in this private chat. "
            "It will be validated and encrypted before storage. Never send a user-account String Session."
        )
    elif action == "clone":
        await callback.message.answer(
            "🤖 CLONE YOUR BOT\n\nSend the BotFather token of another bot that you own. "
            "SMART BOY will validate it and securely connect it to your account. "
            "Your bot token is encrypted before storage.\n\nUse /addbot to begin."
        )
    elif action == "bots":
        if not callback.from_user:
            return
        items = await bots_col.find(
            {"owner_id": callback.from_user.id, "active": True},
            {"bot_id": 1, "username": 1}
        ).to_list(length=50)
        if not items:
            await callback.message.answer("No bots connected yet. Tap Add New Bot or use /addbot.")
        else:
            lines = [f"• @{x.get('username') or 'unknown'} (ID: {x['bot_id']})" for x in items]
            await callback.message.answer("🤖 YOUR CONNECTED BOTS\n\n" + "\n".join(lines))
    elif action == "dashboard":
        if callback.from_user:
            count = await bots_col.count_documents({"owner_id": callback.from_user.id, "active": True})
            await callback.message.answer(
                f"✦ SMART BOY DASHBOARD ✦\n\n🤖 Connected Bots: {count}\n⚡ Manager: Online",
                reply_markup=main_menu_keyboard()
            )
    elif action == "stats":
        if callback.from_user:
            count = await bots_col.count_documents({"owner_id": callback.from_user.id, "active": True})
            await callback.message.answer(f"📈 STATISTICS\n\nActive connected bots: {count}")
    elif action == "settings":
        await callback.message.answer(
            "⚙️ SETTINGS\n\nTokens are encrypted at rest. Use /removebot BOT_ID to disconnect a bot. "
            "Use /help for the full command list."
        )
    elif action == "help":
        await callback.message.answer(
            "❔ COMMANDS\n/start • /addbot • /mybots • /dashboard • /stats • /settings • /removebot • /help"
        )

@main_dp.message(F.web_app_data)
async def miniapp_action(message: Message):
    if not message.from_user or not message.web_app_data:
        return
    action = message.web_app_data.data
    if action == "add":
        await message.answer("➕ Send your BotFather bot token here in this private chat. It will be encrypted before storage.")
    elif action == "clone":
        await message.answer(
            "🤖 CLONE YOUR BOT\n\nSend the BotFather token of another bot that you own. "
            "It will be validated and encrypted before storage.\n\nUse /addbot to begin."
        )
    elif action == "bots":
        items = await bots_col.find(
            {"owner_id": message.from_user.id, "active": True},
            {"bot_id": 1, "username": 1}
        ).to_list(length=50)
        lines = [f"• @{x.get('username') or 'unknown'} (ID: {x['bot_id']})" for x in items]
        await message.answer("🤖 YOUR BOTS\n\n" + ("\n".join(lines) if lines else "No bots connected yet."))
    elif action == "dashboard":
        count = await bots_col.count_documents({"owner_id": message.from_user.id, "active": True})
        await message.answer(f"✦ SMART BOY DASHBOARD ✦\n\nConnected bots: {count}\nManager: Online")
    elif action == "stats":
        count = await bots_col.count_documents({"owner_id": message.from_user.id, "active": True})
        await message.answer(f"📈 Active connected bots: {count}")
    elif action == "settings":
        await message.answer("⚙️ Tokens are encrypted before storage. Use /removebot BOT_ID to disconnect a bot.")
    elif action == "help":
        await message.answer("/start • /addbot • /mybots • /dashboard • /stats • /settings • /removebot • /help")

@main_dp.message(Command("removebot"))
async def remove_bot(message: Message):
    if not message.from_user:
        return
    bot_id_text = message.text.partition(" ")[2].strip()
    if not bot_id_text.isdigit():
        await message.reply("Usage: /removebot BOT_ID (see /mybots)")
        return
    bot_id = int(bot_id_text)
    result = await bots_col.update_one(
        {"owner_id": message.from_user.id, "bot_id": bot_id},
        {"$set": {"active": False}}
    )
    task = tasks.pop(str(bot_id), None)
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    if result.modified_count:
        await message.reply("✅ Bot disconnected.")
    else:
        await message.reply("Bot not found in your account.")

@main_dp.message(F.text & ~F.text.startswith("/"))
async def receive_token(message: Message):
    if not message.from_user or message.chat.type != "private":
        return
    candidate = (message.text or "").strip()
    if ":" not in candidate or len(candidate) < 30:
        return
    try:
        test_bot = Bot(token=candidate)
        me = await test_bot.get_me()
        await test_bot.session.close()
    except Exception:
        with suppress(Exception):
            await message.delete()
        await message.answer("❌ Token validation failed. Check it in BotFather and try /addbot again.")
        return
    finally:
        with suppress(Exception):
            await message.delete()
    await bots_col.update_one(
        {"bot_id": me.id},
        {"$set": {
            "owner_id": message.from_user.id,
            "bot_id": me.id,
            "username": me.username,
            "token_enc": encrypt(candidate),
            "active": True
        }},
        upsert=True
    )
    key = str(me.id)
    old = tasks.pop(key, None)
    if old:
        old.cancel()
        with suppress(asyncio.CancelledError):
            await old
    tasks[key] = asyncio.create_task(run_clone(candidate, me.id))
    await message.answer(f"✅ @{me.username} connected and running! Send /help in your connected bot.")

MINI_APP_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b1020"><script src="https://telegram.org/js/telegram-web-app.js"></script>
<title>SMART BOY • Premium Manager</title>
<style>
*{box-sizing:border-box}body{margin:0;padding:22px 16px 34px;background:radial-gradient(ellipse at 12% 0%,#233e68 0,#101a30 38%,#080d18 78%);color:#f7f9ff;font-family:Inter,Arial,sans-serif;min-height:100vh}
.wrap{max-width:520px;margin:auto}.hero{padding:23px 20px;border:1px solid #40516d;border-radius:25px;background:linear-gradient(140deg,#1b3152,#111b2d 72%);box-shadow:0 18px 45px #0007}
.eyebrow{font-size:10px;letter-spacing:3px;color:#9eb6d8;font-weight:800}.brand{font-size:27px;font-weight:950;letter-spacing:1px;margin:10px 0 4px}.subtitle{font-size:13px;color:#b8c6da;line-height:1.5}
.profile{display:flex;align-items:center;gap:13px;margin-top:19px;padding:13px;border-radius:17px;background:#ffffff0b;border:1px solid #ffffff16}
.avatar{width:43px;height:43px;border-radius:50%;display:grid;place-items:center;background:linear-gradient(135deg,#24b879,#2872df);font-size:20px;font-weight:900}
.pname{font-weight:800;font-size:14px}.meta{font-size:11px;color:#aab9cf;margin-top:4px;overflow-wrap:anywhere}
.section{font-size:11px;letter-spacing:2px;color:#9fb1cb;font-weight:900;margin:23px 3px 12px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
button{border:0;border-radius:18px;min-height:104px;padding:16px;color:#fff;text-align:left;font-size:14px;font-weight:900;box-shadow:0 10px 24px #0005;cursor:pointer;transition:transform .12s,filter .12s}
button:active{transform:scale(.97);filter:brightness(1.12)}button span{display:block;font-size:11px;font-weight:500;opacity:.9;margin-top:9px;line-height:1.35}
.green{background:linear-gradient(135deg,#20bd78,#087448)}.blue{background:linear-gradient(135deg,#438df7,#244eb8)}.gold{background:linear-gradient(135deg,#efbd4e,#a96b13)}.purple{background:linear-gradient(135deg,#a477f6,#5a36b6)}.slate{background:linear-gradient(135deg,#63758f,#2b3a52)}.pink{background:linear-gradient(135deg,#ed6ca5,#a83270)}
.note{margin-top:17px;padding:13px 15px;border:1px solid #ffffff18;border-radius:15px;background:#ffffff09;color:#b9c7dc;font-size:11px;line-height:1.5}
.footer{text-align:center;color:#91a2bc;font-size:10px;letter-spacing:2px;margin:24px 0 0}.footer b{color:#5ee0a5}
</style></head><body><main class="wrap">
<section class="hero"><div class="eyebrow">✦ PREMIUM CONTROL PANEL ✦</div><div class="brand">SMART BOY</div><div class="subtitle">Connect, clone and manage your Telegram bots — all in one place.</div>
<div class="profile"><div class="avatar" id="avatar">S</div><div><div class="pname" id="name">Welcome, Telegram User</div><div class="meta" id="username">@username</div><div class="meta" id="userid">USER ID: —</div></div></div></section>
<div class="section">CHOOSE YOUR ACTION</div><div class="grid">
<button class="green" onclick="act('add')">＋ CONNECT NEW BOT<span>Add your BotFather bot securely</span></button>
<button class="blue" onclick="act('clone')">🤖 CLONE YOUR BOT<span>Set up another bot you own</span></button>
<button class="purple" onclick="act('bots')">▣ MY CONNECTED BOTS<span>View and manage your bots</span></button>
<button class="gold" onclick="act('dashboard')">◈ DASHBOARD<span>Your personal control center</span></button>
<button class="pink" onclick="act('stats')">↗ STATISTICS<span>Check your bot activity</span></button>
<button class="slate" onclick="act('settings')">⚙ SETTINGS<span>Security and preferences</span></button>
</div><div class="note">🔐 Your bot tokens are encrypted before storage. Connect only bots that you own or are authorized to manage.</div>
<div class="footer">POWERED BY <b>@SMART_OPll</b> · SMART BOY</div></main>
<script>
const tg=window.Telegram?.WebApp;tg?.ready();tg?.expand();const u=tg?.initDataUnsafe?.user;
if(u){document.getElementById('name').textContent='Welcome, '+(u.first_name||'User')+(u.last_name?' '+u.last_name:'');document.getElementById('username').textContent=u.username?'@'+u.username:'Username not set';document.getElementById('userid').textContent='USER ID: '+u.id;document.getElementById('avatar').textContent=(u.first_name||'S').charAt(0).toUpperCase();}
else{document.getElementById('name').textContent='Open from Telegram';document.getElementById('username').textContent='Telegram profile unavailable';}
function act(a){
  const botLink='https://t.me/SmartAutoReplycloneBot?start='+encodeURIComponent(a);
  if(tg?.openTelegramLink){tg.openTelegramLink(botLink);}
  else if(tg?.openLink){tg.openLink(botLink);}
  else{window.location.href=botLink;}
}
</script></body></html>"""

async def miniapp_page(request):
    return web.Response(text=MINI_APP_HTML, content_type="text/html")

async def main():
    main_bot = Bot(token=BOT_TOKEN)
    web_runner = None
    if MINI_APP_URL:
        app = web.Application()
        app.router.add_get("/app", miniapp_page)
        web_runner = web.AppRunner(app)
        await web_runner.setup()
        site = web.TCPSite(web_runner, "0.0.0.0", int(os.getenv("PORT", "8080")))
        await site.start()
        log.info("Mini App web server started")
    else:
        log.warning("Mini App URL unavailable; set RAILWAY_PUBLIC_DOMAIN or MINI_APP_URL to enable coloured dashboard.")
    await main_bot.set_my_commands([
        BotCommand(command="start", description="Open the main menu"),
        BotCommand(command="addbot", description="Connect a Telegram bot"),
        BotCommand(command="mybots", description="View your connected bots"),
        BotCommand(command="dashboard", description="Open your dashboard"),
        BotCommand(command="stats", description="View your statistics"),
        BotCommand(command="settings", description="Manager settings"),
        BotCommand(command="removebot", description="Disconnect a connected bot"),
        BotCommand(command="help", description="Show available commands"),
    ])
    await start_saved_clones()
    try:
        await main_dp.start_polling(main_bot, handle_signals=False)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        await main_bot.session.close()
        if web_runner:
            await web_runner.cleanup()
        mongo.close()

if __name__ == "__main__":
    asyncio.run(main())
