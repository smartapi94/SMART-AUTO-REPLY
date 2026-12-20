import asyncio
import logging
import os
from contextlib import suppress

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton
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
tasks: dict[str, asyncio.Task] = {}
running_bots: dict[str, Bot] = {}
GENERATOR_URL = "https://telegram.tools/session-string-generator"

def encrypt(value: str) -> str:
    return fernet.encrypt(value.encode()).decode()

def decrypt(value: str) -> str:
    return fernet.decrypt(value.encode()).decode()

def generator_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔐 Generate String Session", url=GENERATOR_URL)
    ]])

async def owner_settings(bot_id: int) -> dict:
    data = await settings_col.find_one({"bot_id": bot_id}) or {}
    return data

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

def make_clone_dispatcher(bot: Bot, bot_id: int) -> Dispatcher:
    dp = Dispatcher()

    @dp.message(CommandStart())
    async def start_handler(message: Message):
        cfg = await owner_settings(bot_id)
        welcome = cfg.get("welcome", "👋 Welcome! Use /help to configure your auto-reply bot.")
        await message.answer(welcome)

    @dp.message(Command("help"))
    async def help_handler(message: Message):
        await message.answer(
            "SMART BOY AUTO REPLY\n"
            "/setwelcome text - set welcome message\n"
            "/addkeyword keyword | reply - add a keyword reply\n"
            "/delkeyword keyword - remove keyword\n"
            "/setpromo text - set your promo text\n"
            "/promo_on or /promo_off - toggle promo\n"
            "Only configure bots you own. Avoid unsolicited bulk messages."
        )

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
        cfg = await owner_settings(bot_id)
        text = (message.text or "").lower()
        for keyword, reply in cfg.get("keywords", {}).items():
            if keyword in text:
                await message.reply(reply)
                return
        if cfg.get("promo_enabled") and cfg.get("promo") and message.chat.type == "private":
            # Promotional content is opt-in and limited to a private conversation with the bot.
            await message.answer(cfg["promo"])

    return dp

async def run_clone(token: str, bot_id: int):
    bot = Bot(token=token)
    dp = make_clone_dispatcher(bot, bot_id)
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
    await message.answer(
        "✨ SMART BOY AUTO REPLY\n\n"
        "Add your own Telegram bot and manage auto-replies.\n"
        "Use /addbot to connect a BotFather token.\n"
        "Use /mybots to view your bots.\n"
        "Use /dashboard for your dashboard.\n\n"
        "String Session Generator:",
        reply_markup=generator_keyboard()
    )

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
    await message.answer(f"📊 SMART BOY Dashboard\nConnected bots: {count}\nUse /mybots to manage your bots.")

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

async def main():
    main_bot = Bot(token=BOT_TOKEN)
    await start_saved_clones()
    try:
        await main_dp.start_polling(main_bot, handle_signals=False)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        await main_bot.session.close()
        mongo.close()

if __name__ == "__main__":
    asyncio.run(main())
