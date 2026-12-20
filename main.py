import asyncio, logging, os, random, html, re, sys, time
from datetime import datetime, timezone
import aiohttp
from motor.motor_asyncio import AsyncIOMotorClient
from aiogram import Bot, Dispatcher, F
from cryptography.fernet import Fernet, InvalidToken
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, ChatMemberUpdated, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ChatType
from pyrogram import Client as PyroClient, filters as pyro_filters

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smart-boy")
BOT_TOKEN = os.environ["BOT_TOKEN"]
OWNER_ID = int(os.environ["OWNER_ID"])
MONGO_URI = os.environ["MONGO_URI"]
AI_URL = os.getenv("SMART_CHAT_API_URL", "https://smart-chat-api-production.up.railway.app").rstrip("/")
AI_KEY = os.getenv("SMART_CHAT_API_KEY", "")
client = AsyncIOMotorClient(MONGO_URI)
db = client["smart_boy_fun"]
memory, settings, players = db.memory, db.settings, db.players
keywords, stickers = db.keywords, db.stickers
profiles = db.profiles
clones = db.clones  # legacy BotFather-token clones; retained for compatibility
user_sessions = db.user_sessions
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
bot = Bot(BOT_TOKEN)
dp = Dispatcher()
IS_CLONE_WORKER = os.getenv("IS_CLONE_WORKER", "0") == "1"
CLONE_ENCRYPTION_KEY = os.getenv("CLONE_ENCRYPTION_KEY", "")
clone_waiting = {}
clone_processes = {}

def clone_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Create Clone", callback_data="clone:start", style="success")],
        [InlineKeyboardButton(text="My Clones", callback_data="clone:list", style="primary")],
        [InlineKeyboardButton(text="Cancel Setup", callback_data="clone:cancel", style="danger")]
    ])

def encrypt_clone_token(token: str) -> str:
    if not CLONE_ENCRYPTION_KEY:
        raise RuntimeError("CLONE_ENCRYPTION_KEY is not configured")
    return Fernet(CLONE_ENCRYPTION_KEY.encode()).encrypt(token.encode()).decode()

def decrypt_clone_token(value: str) -> str:
    if not CLONE_ENCRYPTION_KEY:
        raise RuntimeError("CLONE_ENCRYPTION_KEY is not configured")
    return Fernet(CLONE_ENCRYPTION_KEY.encode()).decrypt(value.encode()).decode()

async def start_userbot_process(doc):
    user_id = int(doc["_id"])
    existing = clone_processes.get(user_id)
    if existing and existing.returncode is None:
        return
    session_string = decrypt_clone_token(doc["session_enc"])
    env = os.environ.copy()
    env["USER_SESSION_STRING"] = session_string
    env["OWNER_ID"] = str(doc["owner_id"])
    env["IS_USERBOT_WORKER"] = "1"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, os.path.abspath(__file__),
        env=env, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL
    )
    clone_processes[user_id] = proc
    log.info("String-session auto-reply worker started for user_id=%s", user_id)

async def restore_clones():
    async for doc in user_sessions.find({}):
        try:
            await start_userbot_process(doc)
        except Exception:
            log.exception("Could not restore userbot for user_id=%s", doc.get("_id"))

async def run_userbot_worker():
    session_string = os.environ["USER_SESSION_STRING"]
    user_id = int(os.environ["OWNER_ID"])
    if not API_ID or not API_HASH:
        raise RuntimeError("API_ID/API_HASH missing")
    app = PyroClient(
        "smart_boy_userbot", api_id=API_ID, api_hash=API_HASH,
        session_string=session_string, in_memory=True
    )

    @app.on_message(pyro_filters.text & ~pyro_filters.me)
    async def auto_reply_handler(client_app, message):
        sender = message.from_user
        if not sender or sender.is_bot or not message.text:
            return
        text_value = message.text.strip()
        if not text_value or text_value.startswith("/"):
            return
        if sender.id == user_id:
            return
        key = await keywords.find_one({
            "chat_id": message.chat.id,
            "word": {"$in": [w.lower() for w in text_value.split()]}
        })
        if key:
            return await message.reply_text(key["reply"])
        cfg = await get_settings(message.chat.id)
        if not cfg.get("chatbot", True):
            return
        me = await client_app.get_me()
        mentioned = bool(me.username and ("@" + me.username.lower()) in text_value.lower())
        replied = bool(message.reply_to_message and message.reply_to_message.from_user
                       and message.reply_to_message.from_user.id == me.id)
        is_private = message.chat.type == "private"
        if not (is_private or mentioned or replied):
            return
        display_name = sender.first_name or "friend"
        profile = await profiles.find_one({"user_id": sender.id}) or {}
        saved_name = profile.get("preferred_name") or display_name
        record = await memory.find_one({"chat_id": message.chat.id, "user_id": sender.id}) or {"history": []}
        history = record.get("history", [])[-24:]
        system_prompt = (
            f"You are {me.first_name or 'SMART BOY'}, a Telegram auto-reply assistant. "
            f"You are chatting with {saved_name}. Keep replies short, natural and friendly, "
            "usually one sentence (3-18 words). Match Hindi, Hinglish or English. "
            "Do not claim to be human and do not send unsolicited promotions."
        )
        msgs = [{"role": "system", "content": system_prompt}]
        msgs.extend({"role": item["role"], "content": item["text"]} for item in history)
        msgs.append({"role": "user", "content": text_value})
        if not AI_KEY:
            return
        try:
            timeout = aiohttp.ClientTimeout(total=35)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    AI_URL + "/chat",
                    json={"model": "smart", "messages": msgs, "temperature": 0.65, "max_tokens": 120},
                    headers={"Authorization": "Bearer " + AI_KEY, "Content-Type": "application/json"}
                ) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status != 200:
                        log.warning("Userbot AI API returned status %s", resp.status)
                        return
            choices = data.get("choices") or []
            answer = (((choices[0].get("message") or {}).get("content")) if choices else "") or ""
            answer = answer.strip()
            if not answer:
                return
            history.extend([
                {"role": "user", "text": text_value},
                {"role": "assistant", "text": answer}
            ])
            await memory.update_one(
                {"chat_id": message.chat.id, "user_id": sender.id},
                {"$set": {"history": history[-16:]}}, upsert=True
            )
            await message.reply_text(answer)
        except Exception:
            log.exception("Userbot auto-reply failed")

    log.info("String-session auto-reply worker running for user_id=%s", user_id)
    await app.start()
    try:
        await asyncio.Event().wait()
    finally:
        await app.stop()

TRUTH = ["Tumhara sabse funny secret kya hai?", "Kis member ka sense of humour best hai?", "Kabhi kisi ko impress karne ke liye jhooth bola hai?", "Tumhari sabse embarrassing memory kya hai?", "Aaj tak ka sabse bada crush kaun tha?"]
DARE = ["Group mein ek funny voice note bhejo!", "Apne last used emoji se apna mood batao.", "Kisi member ko ek genuine compliment do.", "10 seconds mein apna favourite song type karo.", "Apne naam ka funny nickname banao."]
RPS = ["Rock", "Paper", "Scissors"]

def menu():
    return ("🌸 <b>SMART BOY • FUN BOT</b>\n\n"
      "💬 AI chat — message me privately, mention me ya reply karo\n"
      "🎮 Games — /truth /dare /rps /roll /coinflip\n"
      "🪙 Coins — /balance /daily /slots 100\n"
      "✨ Group fun — welcome, keyword replies, sticker memory\n\n"
      "<b>Commands</b>\n/start • /help • /chatbot on|off\n/setwelcome text • /addkeyword word | reply\n/delkeyword word • /addsticker (reply to sticker)\n\n"
      "♡ POWERED BY @SMART_OPll")

async def get_settings(chat_id):
    return await settings.find_one({"chat_id": chat_id}) or {"chatbot": True, "welcome": "💞 Welcome {name}! Have fun with SMART BOY."}

async def ai_reply(message: Message):
    if not AI_KEY:
        return "AI service abhi configured nahi hai. Owner Railway mein SMART_CHAT_API_KEY check kare."
    uid = message.from_user.id
    chat_id = message.chat.id
    sender = message.from_user
    display_name = sender.full_name or sender.first_name or "friend"
    profile = await profiles.find_one({"user_id": uid}) or {}
    saved_name = profile.get("preferred_name") or display_name
    record = await memory.find_one({"chat_id": chat_id, "user_id": uid}) or {"history": []}
    history = record.get("history", [])[-24:]
    bot_name = (await bot.get_me()).first_name or "Telegram bot"
    system_prompt = (
        f"You are {bot_name}, the Telegram bot. Your exact bot name is {bot_name}. "
        f"You are chatting with {saved_name}; their Telegram display name is {display_name}. "
        "Remember and use the user's name naturally, but do not repeat it in every message. "
        "If the user tells you a preferred name, use it. Never confuse the user's name with your bot name. "
        "Chat naturally and keep replies SHORT. Usually reply in just 1 sentence, around 3-18 words. "
        "For tiny messages like 'hmm', 'htt', 'acha', 'ok', 'hi', or emojis, give a tiny natural response "
        "of 1-8 words; do not explain, lecture, or ask unnecessary questions. "
        "For a direct question, answer it clearly in 1-2 short sentences. Give longer detail only when "
        "the user explicitly asks for an explanation or details. Never add repetitive greetings, "
        "introductions, filler, or a follow-up question to every reply. Match the user's Hindi, Hinglish "
        "or English. Remember the conversation and use names naturally. Never claim to be human; "
        "you are an AI Telegram bot. Avoid unsolicited promotions."
    )
    msgs = [{"role":"system","content":system_prompt}]
    for item in history:
        msgs.append({"role": item["role"], "content": item["text"]})
    msgs.append({"role":"user","content":message.text or ""})
    try:
        timeout = aiohttp.ClientTimeout(total=35)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(AI_URL + "/chat", json={"model":"smart","messages":msgs,"temperature":0.65,"max_tokens":120},
              headers={"Authorization":"Bearer "+AI_KEY,"Content-Type":"application/json"}) as resp:
                data = await resp.json(content_type=None)
                if resp.status != 200:
                    log.warning("AI API returned status %s", resp.status)
                    return "Abhi AI reply nahi aa pa raha, thodi der baad try karo."
        choices = data.get("choices") or []
        answer = (((choices[0].get("message") or {}).get("content")) if choices else "") or ""
        answer = answer.strip()
        if not answer: return "Ek baar phir bolo 😊"
        history += [{"role":"user","text":message.text or ""},{"role":"assistant","text":answer}]
        await memory.update_one({"chat_id":chat_id,"user_id":uid},{"$set":{"history":history[-16:]}},upsert=True)
        return answer
    except Exception:
        log.exception("AI request failed")
        return "Connection mein issue hai. Thodi der baad phir baat karte hain."

async def change_coins(uid, amount):
    await players.update_one({"user_id":uid},{"$setOnInsert":{"coins":100,"last_daily":""}},upsert=True)
    await players.update_one({"user_id":uid},{"$inc":{"coins":amount}},upsert=True)
    row = await players.find_one({"user_id":uid}) or {}
    return int(row.get("coins",100))


@dp.message(Command("clone"))
async def clone_cmd(m: Message):
    if IS_CLONE_WORKER or os.getenv("IS_USERBOT_WORKER") == "1":
        return
    if m.chat.type != ChatType.PRIVATE or not m.from_user:
        return await m.reply("🔐 Setup ke liye mujhe private chat mein message karo.")
    if not CLONE_ENCRYPTION_KEY:
        return await m.answer("⚙️ Owner ko Railway mein CLONE_ENCRYPTION_KEY set karna hoga.")
    if not API_ID or not API_HASH:
        return await m.answer("⚙️ Owner ko Railway mein API_ID aur API_HASH set karna hoga.")
    clone_waiting[m.from_user.id] = time.time() + 600
    await m.answer(
        "🤖 <b>SMART BOY • STRING SESSION AUTO REPLY</b>\n\n"
        "Apni Telegram String Session yahan bhejo.\n"
        "Session tumhare Telegram account ko connect karega; ise kisi ke saath share mat karo.\n"
        "Message verification ke baad delete kar diya jayega.\n\n"
        "⏳ Setup 10 minutes active rahega. /cancelclone se cancel karo.",
        parse_mode="HTML", reply_markup=clone_keyboard()
    )

@dp.message(Command("cancelclone"))
async def cancel_clone(m: Message):
    if m.from_user:
        clone_waiting.pop(m.from_user.id, None)
    await m.answer("Setup cancelled.", reply_markup=clone_keyboard())

@dp.message(Command("myclone"))
async def my_clones(m: Message):
    if IS_CLONE_WORKER or not m.from_user:
        return
    row = await user_sessions.find_one({"_id": m.from_user.id})
    if not row:
        return await m.answer("Abhi tumhara account connected nahi hai. /clone se connect karo.")
    status = "🟢 Connected" if clone_processes.get(m.from_user.id) and clone_processes[m.from_user.id].returncode is None else "🟡 Saved (worker status unknown)"
    await m.answer(
        f"🤖 <b>SMART BOY AUTO REPLY</b>\n\n"
        f"🆔 User ID: <code>{m.from_user.id}</code>\n"
        f"👤 Account: {html.escape(row.get('first_name', 'Telegram user'))}\n"
        f"📡 Status: {status}\n\n"
        "Disconnect: /deleteclone",
        parse_mode="HTML", reply_markup=clone_keyboard()
    )

@dp.message(Command("deleteclone"))
async def delete_clone(m: Message):
    if IS_CLONE_WORKER or not m.from_user:
        return
    row = await user_sessions.find_one({"_id": m.from_user.id})
    if not row:
        return await m.answer("Tumhara koi connected account nahi mila.")
    proc = clone_processes.pop(m.from_user.id, None)
    if proc and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
    await user_sessions.delete_one({"_id": m.from_user.id, "owner_id": m.from_user.id})
    await m.answer("✅ String Session disconnect kar diya. Auto Reply band ho gaya.")

@dp.message(F.text, lambda m: bool(m.from_user and m.chat.type == ChatType.PRIVATE and m.from_user.id in clone_waiting and not (m.text or "").startswith("/")))
async def receive_user_session(m: Message):
    if IS_CLONE_WORKER or not m.from_user or m.chat.type != ChatType.PRIVATE:
        return
    expires = clone_waiting.get(m.from_user.id)
    if not expires:
        return
    if time.time() > expires:
        clone_waiting.pop(m.from_user.id, None)
        return await m.answer("Setup expire ho gaya. Dobara /clone bhejo.")
    session_string = (m.text or "").strip()
    try:
        await m.delete()
    except Exception:
        pass
    test_client = None
    try:
        test_client = PyroClient(
            "smart_boy_session_verify", api_id=API_ID, api_hash=API_HASH,
            session_string=session_string, in_memory=True
        )
        await test_client.start()
        account = await test_client.get_me()
        if account.id != m.from_user.id:
            await test_client.stop()
            clone_waiting.pop(m.from_user.id, None)
            return await m.answer(
                f"❌ Session ka User ID match nahi hua.\n"
                f"Session ID: <code>{account.id}</code>\n"
                f"Tumhari ID: <code>{m.from_user.id}</code>\n\n"
                "Apne hi Telegram account ki String Session bhejo.",
                parse_mode="HTML"
            )
        await test_client.stop()
        encrypted = encrypt_clone_token(session_string)
        doc = {
            "_id": account.id, "owner_id": m.from_user.id,
            "first_name": account.first_name or "Telegram user",
            "session_enc": encrypted,
            "created_at": datetime.now(timezone.utc).isoformat()
        }
        await user_sessions.replace_one({"_id": account.id}, doc, upsert=True)
        await start_userbot_process(doc)
        clone_waiting.pop(m.from_user.id, None)
        await m.answer(
            "🎉 <b>STRING SESSION CONNECTED!</b>\n\n"
            f"👤 Account: {html.escape(account.first_name or 'Telegram user')}\n"
            f"🆔 User ID: <code>{account.id}</code>\n"
            "🟢 Auto Reply worker start ho gaya. Private chats mein reply karega; groups mein sirf mention/reply par.\n\n"
            "/myclone — status | /deleteclone — disconnect",
            parse_mode="HTML", reply_markup=clone_keyboard()
        )
    except Exception as exc:
        log.warning("String session verification failed: %s", type(exc).__name__)
        clone_waiting.pop(m.from_user.id, None)
        await m.answer("❌ Session verify nahi hua. Apni fresh String Session generate karke /clone dobara try karo.")
    finally:
        if test_client:
            try:
                await test_client.stop()
            except Exception:
                pass

@dp.callback_query(F.data.startswith("clone:"))
async def clone_menu_callback(q: CallbackQuery):
    if not q.from_user:
        return await q.answer()
    action = q.data.split(":", 1)[1]
    if action == "start":
        if q.message.chat.type != ChatType.PRIVATE:
            return await q.answer("Private chat mein setup karo.", show_alert=True)
        if not CLONE_ENCRYPTION_KEY or not API_ID or not API_HASH:
            return await q.answer("Owner ko Railway API_ID, API_HASH aur CLONE_ENCRYPTION_KEY set karna hoga.", show_alert=True)
        clone_waiting[q.from_user.id] = time.time() + 600
        await q.message.answer(
            "🤖 <b>STRING SESSION SETUP</b>\n\nApni String Session bhejo. Session private rakho; verification ke baad message delete hoga.\n\n⏳ 10 minutes active.",
            parse_mode="HTML", reply_markup=clone_keyboard()
        )
        await q.answer("Setup started")
    elif action == "list":
        row = await user_sessions.find_one({"_id": q.from_user.id})
        if not row:
            await q.answer("Abhi koi account connected nahi hai.", show_alert=True)
        else:
            await q.message.answer(
                f"🆔 User ID: <code>{q.from_user.id}</code>\n"
                f"👤 {html.escape(row.get('first_name', 'Telegram user'))}\n"
                "Manage: /myclone | Disconnect: /deleteclone",
                parse_mode="HTML", reply_markup=clone_keyboard()
            )
            await q.answer()
    elif action == "cancel":
        clone_waiting.pop(q.from_user.id, None)
        await q.answer("Setup cancelled")
        await q.message.answer("Setup cancelled.", reply_markup=clone_keyboard())

@dp.message(CommandStart())
async def start(m: Message):
    await m.answer("🌸 <b>Hey! SMART BOY FUN BOT is ready.</b>\n\nMujhse chat karo, games khelo aur group mein masti karo!\n\n"+menu(), parse_mode="HTML", reply_markup=clone_keyboard())

@dp.message(Command("help"))
async def help_cmd(m: Message): await m.answer(menu(), parse_mode="HTML", reply_markup=clone_keyboard())

@dp.message(Command("chatbot"))
async def chatbot(m: Message):
    if not m.from_user or m.from_user.id != OWNER_ID:
        return await m.reply("Ye setting sirf bot owner change kar sakta hai.")
    p=(m.text or "").split(maxsplit=1); choice=p[1].lower().strip() if len(p)>1 else ""
    if choice not in ("on","off"): return await m.reply("Use /chatbot on ya /chatbot off")
    await settings.update_one({"chat_id":m.chat.id},{"$set":{"chatbot":choice=="on"}},upsert=True)
    await m.reply("AI chatting "+("ON ✅" if choice=="on" else "OFF ⛔"))

@dp.message(Command("setwelcome"))
async def setwelcome(m: Message):
    if not m.from_user or m.from_user.id != OWNER_ID: return await m.reply("Owner only.")
    value=(m.text or "").partition(" ")[2].strip()
    if not value: return await m.reply("Example: /setwelcome Welcome {name} 💞")
    await settings.update_one({"chat_id":m.chat.id},{"$set":{"welcome":value}},upsert=True)
    await m.reply("Welcome message saved ✅")

@dp.message(Command("addkeyword"))
async def addkeyword(m: Message):
    if not m.from_user or m.from_user.id != OWNER_ID: return await m.reply("Owner only.")
    raw=(m.text or "").partition(" ")[2]
    if "|" not in raw: return await m.reply("Format: /addkeyword hello | Hi there!")
    word, reply= [x.strip() for x in raw.split("|",1)]
    if not word or not reply: return await m.reply("Keyword aur reply dono likho.")
    await keywords.update_one({"chat_id":m.chat.id,"word":word.lower()},{"$set":{"reply":reply}},upsert=True)
    await m.reply("Keyword reply added ✅")

@dp.message(Command("delkeyword"))
async def delkeyword(m: Message):
    if not m.from_user or m.from_user.id != OWNER_ID: return await m.reply("Owner only.")
    word=(m.text or "").partition(" ")[2].strip().lower()
    if not word: return await m.reply("Use /delkeyword word")
    result=await keywords.delete_one({"chat_id":m.chat.id,"word":word})
    await m.reply("Deleted ✅" if result.deleted_count else "Keyword nahi mila.")

@dp.message(Command("addsticker"))
async def addsticker(m: Message):
    if not m.from_user or m.from_user.id != OWNER_ID: return await m.reply("Owner only.")
    if not m.reply_to_message or not m.reply_to_message.sticker: return await m.reply("Kisi sticker ko reply karke /addsticker bhejo.")
    fid=m.reply_to_message.sticker.file_id
    await stickers.update_one({"chat_id":m.chat.id,"file_id":fid},{"$set":{"file_id":fid,"emoji":m.reply_to_message.sticker.emoji or ""}},upsert=True)
    await m.reply("Sticker memory mein save ho gaya 💞")

@dp.message(Command("truth"))
async def truth(m: Message): await m.reply("💗 <b>TRUTH</b>\n"+random.choice(TRUTH),parse_mode="HTML")
@dp.message(Command("dare"))
async def dare(m: Message): await m.reply("🔥 <b>DARE</b>\n"+random.choice(DARE),parse_mode="HTML")
@dp.message(Command("roll"))
async def roll(m: Message): await m.reply(f"🎲 You rolled: <b>{random.randint(1,6)}</b>",parse_mode="HTML")
@dp.message(Command("coinflip"))
async def coinflip(m: Message): await m.reply("🪙 "+random.choice(["Heads","Tails"]))
@dp.message(Command("rps"))
async def rps(m: Message):
    p=(m.text or "").lower()
    user=next((x for x in ["rock","paper","scissors","पत्थर","कागज","कैंची"] if x in p.split()),None)
    if not user: return await m.reply("Use /rps rock, /rps paper ya /rps scissors")
    trans={"पत्थर":"rock","कागज":"paper","कैंची":"scissors"}; user=trans.get(user,user)
    cpu=random.choice(["rock","paper","scissors"])
    result="Draw 🤝" if user==cpu else ("You win 🎉" if (user,cpu) in [("rock","scissors"),("paper","rock"),("scissors","paper")] else "Bot wins 😄")
    await m.reply(f"✊ You: {user}\n🤖 SMART BOY: {cpu}\n<b>{result}</b>",parse_mode="HTML")

@dp.message(Command("balance"))
async def balance(m: Message):
    row=await players.find_one({"user_id":m.from_user.id}) or {}
    await m.reply(f"🪙 Balance: <b>{int(row.get('coins',100))}</b>",parse_mode="HTML")

@dp.message(Command("daily"))
async def daily(m: Message):
    uid=m.from_user.id; today=datetime.now(timezone.utc).date().isoformat()
    row=await players.find_one({"user_id":uid}) or {}
    if row.get("last_daily")==today: return await m.reply("Aaj ka daily reward mil chuka hai. Kal aana 😊")
    total=await change_coins(uid,100)
    await players.update_one({"user_id":uid},{"$set":{"last_daily":today}},upsert=True)
    await m.reply(f"🎁 Daily reward: +100 coins\n💰 Balance: {total}")

@dp.message(Command("slots"))
async def slots(m: Message):
    p=(m.text or "").split(); 
    try: bet=int(p[1]) if len(p)>1 else 10
    except ValueError: return await m.reply("Example: /slots 50")
    if bet<1 or bet>10000: return await m.reply("Bet 1 se 10000 coins ke beech rakho.")
    row=await players.find_one({"user_id":m.from_user.id}) or {"coins":100}
    bal=int(row.get("coins",100))
    if bal<bet: return await m.reply("Coins kam hain. /daily try karo.")
    symbols=[random.choice(["🍒","🍋","🍇","🍀","💎"]) for _ in range(3)]
    win=bet*5 if len(set(symbols))==1 else (bet*2 if len(set(symbols))==2 else 0)
    await change_coins(m.from_user.id,win-bet)
    await m.reply("🎰 "+" | ".join(symbols)+f"\n"+(f"🎉 You won {win} coins!" if win else f"😢 You lost {bet} coins."))

@dp.chat_member()
async def welcome(event: ChatMemberUpdated):
    old=event.old_chat_member.status; new=event.new_chat_member.status
    if old in ("left","kicked") and new in ("member","restricted"):
        user=event.new_chat_member.user
        cfg=await get_settings(event.chat.id)
        text=cfg.get("welcome","Welcome {name}!").replace("{name}",html.escape(user.full_name))
        try: await bot.send_message(event.chat.id,text,parse_mode="HTML")
        except Exception: log.exception("Welcome send failed")

@dp.message(F.sticker)
async def remember_sticker(m: Message):
    if m.sticker:
        await stickers.update_one({"chat_id":m.chat.id,"file_id":m.sticker.file_id},{"$set":{"file_id":m.sticker.file_id,"emoji":m.sticker.emoji or ""}},upsert=True)
        if random.random()<0.12:
            pool=await stickers.find({"chat_id":m.chat.id}).to_list(length=100)
            if pool: await m.reply_sticker(random.choice(pool)["file_id"])

async def send_mood_sticker(m: Message, user_text: str, answer: str):
    """Send a saved sticker when its Telegram emoji matches the chat mood."""
    pool = await stickers.find({"chat_id": m.chat.id}).to_list(length=100)
    if not pool:
        return
    mood_text = (user_text + " " + answer).lower()
    mood_words = {
        "😂": ["haha", "lol", "funny", "joke", "😂", "🤣", "मजाक", "हंसी"],
        "❤️": ["love", "प्यार", "miss", "cute", "❤️", "💕", "🥰"],
        "😢": ["sad", "sorry", "दुख", "उदास", "😢", "😭"],
        "😡": ["angry", "गुस्सा", "😡", "😠"],
        "🎉": ["congrats", "congratulations", " जीत", " जीत", "🎉", "🥳"],
        "👋": ["hello", "hi", "hey", "bye", "good morning", "👋"]
    }
    wanted = [emoji for emoji, words in mood_words.items() if any(word in mood_text for word in words)]
    matched = [item for item in pool if item.get("emoji") in wanted]
    # Mood match: 45% chance; otherwise a small occasional fun sticker.
    if matched and random.random() < 0.45:
        await m.reply_sticker(random.choice(matched)["file_id"])
    elif not matched and random.random() < 0.04:
        await m.reply_sticker(random.choice(pool)["file_id"])


@dp.message(F.text)
async def text_handler(m: Message):
    text=(m.text or "").strip()
    if not text or text.startswith("/"): return
    key=await keywords.find_one({"chat_id":m.chat.id,"word":{"$in":[w.lower() for w in text.split()]}})
    if key: return await m.reply(key["reply"])
    cfg=await get_settings(m.chat.id)
    if not cfg.get("chatbot",True): return
    me=await bot.get_me()
    mentioned=("@" + (me.username or "").lower()) in text.lower()
    replied=bool(m.reply_to_message and m.reply_to_message.from_user and m.reply_to_message.from_user.id==me.id)
    should_chat=(m.chat.type==ChatType.PRIVATE or mentioned or replied or random.random()<0.025)
    if should_chat:
        # Save the Telegram profile name, and replace it when the user shares a preferred name.
        match = re.search(r"(?i)(?:my name is|mera naam|मेरा नाम|i am|i'm|call me)\s+([A-Za-z][A-Za-z0-9_ -]{0,30})", text)
        if match:
            preferred = match.group(1).strip(" .,!?:;")
            if preferred:
                await profiles.update_one(
                    {"user_id": m.from_user.id},
                    {"$set": {"preferred_name": preferred, "telegram_name": m.from_user.full_name}},
                    upsert=True
                )
        else:
            await profiles.update_one(
                {"user_id": m.from_user.id},
                {"$setOnInsert": {"preferred_name": m.from_user.first_name or m.from_user.full_name,
                                  "telegram_name": m.from_user.full_name}},
                upsert=True
            )
        await bot.send_chat_action(m.chat.id, "typing")
        answer=await ai_reply(m)
        await m.reply(answer)
        await send_mood_sticker(m, text, answer)

async def main():
    if os.getenv("IS_USERBOT_WORKER") == "1":
        await run_userbot_worker()
        return
    await bot.set_my_commands([
      __import__("aiogram").types.BotCommand(command="start",description="Start bot"),
      __import__("aiogram").types.BotCommand(command="help",description="Show commands"),
      __import__("aiogram").types.BotCommand(command="truth",description="Truth game"),
      __import__("aiogram").types.BotCommand(command="dare",description="Dare game"),
      __import__("aiogram").types.BotCommand(command="rps",description="Rock paper scissors"),
      __import__("aiogram").types.BotCommand(command="roll",description="Roll dice"),
      __import__("aiogram").types.BotCommand(command="daily",description="Daily coins"),
      __import__("aiogram").types.BotCommand(command="balance",description="Check coins"),
      __import__("aiogram").types.BotCommand(command="slots",description="Play slots"),
      __import__("aiogram").types.BotCommand(command="clone",description="Create your own bot clone"),
      __import__("aiogram").types.BotCommand(command="myclone",description="List your clone bots"),
      __import__("aiogram").types.BotCommand(command="deleteclone",description="Delete your clone bot"),
      __import__("aiogram").types.BotCommand(command="cancelclone",description="Cancel clone setup")
    ])
    log.info("SMART BOY fun bot starting")
    await restore_clones()
    await dp.start_polling(bot)

if __name__=="__main__":
    asyncio.run(main())
