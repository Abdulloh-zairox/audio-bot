import asyncio
import hashlib
import logging
import os
import re
import socket
import tempfile
import threading
import time

import aiosqlite
import edge_tts
import pymupdf as fitz  # PyMuPDF
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from deep_translator import GoogleTranslator, MyMemoryTranslator
from deep_translator.exceptions import TooManyRequests
from langdetect import detect
from mutagen.mp3 import MP3

# ===================== SOZLAMALAR =====================
BOT_TOKEN = "8660187606:AAE_8AxHQV69MdUwzhPmlLk_YhOMpN9Ykyg"
PAYMENT_PROVIDER_TOKEN = "BU_YERGA_CLICK_TOKENINI_YOZING"
ADMIN_IDS = set()          # masalan: {123456789}

FREE_SECONDS = 120         # bepul audio uzunligi (soniya)
CHARS_PER_SEC = 14         # 1 soniya audio uchun taxminiy belgilar
MAX_CHARS = 60000          # bitta so'rovdagi maksimal belgilar
MAX_PDF_MB = 10            # maksimal PDF hajmi

WORKERS = 3                # bir vaqtda ishlaydigan ishchilar soni
QUEUE_MAX = 40             # navbatdagi so'rovlarning maksimal soni
USER_COOLDOWN = 2          # bir foydalanuvchi so'rovlari orasidagi minimal vaqt (soniya)
TRANSLATE_GAP = 0.7        # Google so'rovlari orasidagi pauza (soniya)
TRANSLATE_TIMEOUT = 240    # butun tarjima uchun maksimal vaqt (soniya)

VOICES = {
    "madina": ("Madina (ayol)", "uz-UZ-MadinaNeural"),
    "sardor": ("Sardor (erkak)", "uz-UZ-SardorNeural"),
}
DEFAULT_VOICE = "madina"

PLANS = {
    "daily":   {"title": "Kunlik premium",   "price": 5000,  "limit": 2,  "days": 1},
    "weekly":  {"title": "Haftalik premium", "price": 25000, "limit": 7,  "days": 7},
    "monthly": {"title": "Oylik premium",    "price": 80000, "limit": 20, "days": 30},
}
# ======================================================

logging.basicConfig(level=logging.INFO)
router = Router()
DB_PATH = "bot.db"

QUEUE: asyncio.Queue = None  # main() da yaratiladi
TTS_SEM = asyncio.Semaphore(3)
TRANSLATE_LOCK = threading.Lock()
PENDING: dict[int, str] = {}       # to'lovni kutayotgan matnlar
BUSY: set[int] = set()             # hozir ishlanayotgan foydalanuvchilar
LAST_SUBMIT: dict[int, float] = {}
GOOGLE_BLOCKED_UNTIL = 0.0         # Google cheklagan bo'lsa, shu vaqtgacha unga murojaat qilinmaydi

MYMEMORY_SRC = {
    "en": "english us", "ru": "russian", "tr": "turkish", "de": "german",
    "fr": "french", "es": "spanish", "ar": "arabic", "zh-cn": "chinese simplified",
    "ko": "korean", "ja": "japanese", "pt": "portuguese", "hi": "hindi",
}

UZ_WORDS = {
    "va", "bu", "uchun", "bilan", "ham", "emas", "yoki", "bir", "lekin", "kerak",
    "men", "siz", "biz", "ular", "nima", "qanday", "juda", "endi", "uning",
    "mening", "sizning", "bor", "edi", "degan", "kabi", "haqida", "ichida",
    "keyin", "oldin", "hamda", "ya'ni", "agar", "chunki", "bo'lsa", "bo'lib",
    "bo'ladi", "qiladi", "yo'q", "bo'yicha", "o'z", "har", "barcha",
}


# ---------------- MATN ----------------
def pdf_to_text(path: str) -> str:
    with fitz.open(path) as doc:
        return "\n".join(page.get_text() for page in doc)


def clean(text: str) -> str:
    text = text.replace("\r", "")
    text = re.sub(r"-\n(?=\w)", "", text)
    text = re.sub(r"(?<!\n)\n(?!\n)", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_text(text: str, limit: int) -> list[str]:
    sentences = re.split(r"(?<=[.!?…؟।])\s+|(?<=[。！？])|\n+", text)
    chunks, cur = [], ""
    for s in sentences:
        s = s.strip()
        if not s:
            continue
        while len(s) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(s[:limit])
            s = s[limit:]
        if len(cur) + len(s) + 1 > limit:
            chunks.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        chunks.append(cur)
    return chunks


def looks_uzbek(text: str) -> bool:
    t = text[:3000].lower()
    for ch in "’ʻʼ`‘":
        t = t.replace(ch, "'")
    words = re.findall(r"[a-z']+", t)
    if len(words) < 5:
        return False
    hits = sum(1 for w in words if w in UZ_WORDS)
    return hits / len(words) > 0.12


def _translate_chunk(chunk: str, lang: str) -> str:
    """Avval Google, u ishlamasa MyMemory (zaxira). Muvaffaqiyatsiz bo'lsa xato ko'taradi."""
    global GOOGLE_BLOCKED_UNTIL
    last: Exception = RuntimeError("tarjima qilib bo'lmadi")

    if time.time() >= GOOGLE_BLOCKED_UNTIL:
        for attempt in range(3):
            try:
                return GoogleTranslator(source="auto", target="uz").translate(chunk) or ""
            except TooManyRequests as e:
                last = e
                time.sleep(2 * (attempt + 1))
            except Exception as e:
                last = e
                time.sleep(1)
        if isinstance(last, TooManyRequests):
            GOOGLE_BLOCKED_UNTIL = time.time() + 120  # 2 daqiqa Google'ga murojaat qilmaymiz
            logging.warning("Google cheklagan: 2 daqiqa zaxira xizmatdan foydalaniladi")

    src = MYMEMORY_SRC.get(lang)
    if src:
        try:
            tr = MyMemoryTranslator(source=src, target="uzbek")
            parts = [tr.translate(p) or "" for p in split_text(chunk, 450)]
            return " ".join(parts)
        except Exception as e:
            last = e
    raise last


def _translate_sync(text: str) -> str:
    if looks_uzbek(text):
        return text
    try:
        lang = detect(text[:2000])
    except Exception:
        lang = "unknown"
    out = []
    with TRANSLATE_LOCK:  # bir vaqtda faqat bitta tarjima
        for chunk in split_text(text, 4000):
            out.append(_translate_chunk(chunk, lang))
            time.sleep(TRANSLATE_GAP)
    return "\n".join(out)


async def to_uzbek(text: str) -> str:
    return await asyncio.wait_for(asyncio.to_thread(_translate_sync, text), timeout=TRANSLATE_TIMEOUT)


def estimate_seconds(text: str) -> float:
    return len(text) / CHARS_PER_SEC


async def _tts_chunk(chunk: str, voice: str) -> bytes:
    buf = bytearray()
    async for msg in edge_tts.Communicate(chunk, voice).stream():
        if msg["type"] == "audio":
            buf += msg["data"]
    if not buf:
        raise RuntimeError("bo'sh audio")
    return bytes(buf)


async def synthesize(text: str, voice: str, out_path: str, retries: int = 3) -> float:
    with open(out_path, "wb") as f:
        for chunk in split_text(text, 3000):
            for attempt in range(retries):
                try:
                    f.write(await asyncio.wait_for(_tts_chunk(chunk, voice), timeout=90))
                    break
                except Exception:
                    if attempt == retries - 1:
                        raise
                    await asyncio.sleep(1.5 * (attempt + 1))
    return MP3(out_path).info.length


# ---------------- BAZA ----------------
async def db_init() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(
                telegram_id INTEGER PRIMARY KEY, voice TEXT NOT NULL, created_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS subs(
                telegram_id INTEGER PRIMARY KEY, plan TEXT NOT NULL,
                remaining INTEGER NOT NULL, expires_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS payments(
                id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL, plan TEXT NOT NULL,
                amount INTEGER NOT NULL, charge_id TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS usage(
                id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER NOT NULL, chars INTEGER NOT NULL,
                seconds REAL NOT NULL, paid INTEGER NOT NULL, created_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS translations(
                h TEXT PRIMARY KEY, uz TEXT NOT NULL, created_at INTEGER NOT NULL);
            """
        )
        await db.commit()


async def cache_get(h: str):
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute("SELECT uz FROM translations WHERE h=?", (h,))).fetchone()
    return row[0] if row else None


async def cache_put(h: str, uz: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO translations(h, uz, created_at) VALUES(?,?,?)", (h, uz, int(time.time()))
        )
        await db.commit()


async def ensure_user(uid: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO users(telegram_id, voice, created_at) VALUES(?,?,?)",
            (uid, DEFAULT_VOICE, int(time.time())),
        )
        await db.commit()


async def get_voice(uid: int) -> str:
    await ensure_user(uid)
    async with aiosqlite.connect(DB_PATH) as db:
        row = await (await db.execute("SELECT voice FROM users WHERE telegram_id=?", (uid,))).fetchone()
    return row[0] if row and row[0] in VOICES else DEFAULT_VOICE


async def set_voice(uid: int, voice: str) -> None:
    await ensure_user(uid)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE users SET voice=? WHERE telegram_id=?", (voice, uid))
        await db.commit()


async def get_sub(uid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        return await (await db.execute(
            "SELECT plan, remaining, expires_at FROM subs WHERE telegram_id=?", (uid,))).fetchone()


async def activate_plan(uid: int, plan_key: str, amount: int, charge_id: str) -> bool:
    plan = PLANS[plan_key]
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT OR IGNORE INTO payments(telegram_id, plan, amount, charge_id, created_at) VALUES(?,?,?,?,?)",
            (uid, plan_key, amount, charge_id, now),
        )
        if cur.rowcount == 0:
            await db.commit()
            return False
        row = await (await db.execute(
            "SELECT remaining, expires_at FROM subs WHERE telegram_id=?", (uid,))).fetchone()
        if row and row[1] > now:
            remaining, expires = row[0] + plan["limit"], row[1] + plan["days"] * 86400
        else:
            remaining, expires = plan["limit"], now + plan["days"] * 86400
        await db.execute(
            "INSERT INTO subs(telegram_id, plan, remaining, expires_at) VALUES(?,?,?,?)"
            " ON CONFLICT(telegram_id) DO UPDATE SET plan=excluded.plan,"
            " remaining=excluded.remaining, expires_at=excluded.expires_at",
            (uid, plan_key, remaining, expires),
        )
        await db.commit()
    return True


async def consume_credit(uid: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE subs SET remaining=remaining-1 WHERE telegram_id=? AND remaining>0 AND expires_at>?",
            (uid, int(time.time())),
        )
        await db.commit()
        return cur.rowcount == 1


async def refund_credit(uid: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE subs SET remaining=remaining+1 WHERE telegram_id=?", (uid,))
        await db.commit()


async def log_usage(uid: int, chars: int, seconds: float, paid: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO usage(telegram_id, chars, seconds, paid, created_at) VALUES(?,?,?,?,?)",
            (uid, chars, seconds, int(paid), int(time.time())),
        )
        await db.commit()


async def get_stats() -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        users = (await (await db.execute("SELECT COUNT(*) FROM users")).fetchone())[0]
        pays = (await (await db.execute("SELECT COUNT(*) FROM payments")).fetchone())[0]
        income = (await (await db.execute("SELECT COALESCE(SUM(amount),0) FROM payments")).fetchone())[0]
        uses = (await (await db.execute("SELECT COUNT(*) FROM usage")).fetchone())[0]
    return {"users": users, "payments": pays, "income": income, "usage": uses}


# ---------------- YORDAMCHILAR ----------------
def fmt_sum(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def plans_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"{p['title']} — {fmt_sum(p['price'])} so'm ({p['limit']} ta)",
            callback_data=f"buy:{key}")]
        for key, p in PLANS.items()
    ])


def plans_text() -> str:
    lines = ["💎 <b>Premium tariflar</b>\n"]
    for p in PLANS.values():
        lines.append(f"• <b>{p['title']}</b>: {fmt_sum(p['price'])} so'm — "
                     f"{p['limit']} ta uzun audio, {p['days']} kun")
    return "\n".join(lines)


async def send_audio_retry(bot: Bot, chat_id: int, path: str, duration: float) -> None:
    for attempt in range(3):
        try:
            await bot.send_audio(
                chat_id, FSInputFile(path, filename="audio.mp3"), title="Audio", performer="Audio Bot",
                duration=int(duration),
                caption=f"🎧 Davomiyligi: {int(duration // 60)}:{int(duration % 60):02d}",
            )
            return
        except TelegramRetryAfter as e:
            if attempt == 2:
                raise
            await asyncio.sleep(e.retry_after + 1)
        except TelegramNetworkError:
            if attempt == 2:
                raise
            await asyncio.sleep(2 * (attempt + 1))


# ---------------- ASOSIY ISH ----------------
async def deliver(bot: Bot, chat_id: int, user_id: int, uz_text: str) -> None:
    secs_est = estimate_seconds(uz_text)
    paid = False
    if secs_est > FREE_SECONDS:
        if not await consume_credit(user_id):
            PENDING[user_id] = uz_text
            await bot.send_message(
                chat_id,
                f"⏱ Audio taxminan <b>{secs_est / 60:.1f} daqiqa</b> bo'ladi, bu bepul limitdan "
                f"({FREE_SECONDS // 60} daqiqa) uzun.\n\n"
                "Tariflardan birini tanlang. To'lovdan so'ng audio <b>avtomatik</b> yaratiladi.\n\n" + plans_text(),
                reply_markup=plans_kb(),
            )
            return
        paid = True

    status = await bot.send_message(chat_id, "🎙 Audio yaratilmoqda...")
    path = os.path.join(tempfile.gettempdir(), f"tts_{user_id}_{int(time.time() * 1000)}.mp3")
    try:
        voice_key = await get_voice(user_id)
        async with TTS_SEM:
            duration = await synthesize(uz_text, VOICES[voice_key][1], path)
        await send_audio_retry(bot, chat_id, path, duration)
        await log_usage(user_id, len(uz_text), duration, paid)
        await status.delete()
    except Exception:
        logging.exception("TTS xatosi")
        if paid:
            await refund_credit(user_id)
        try:
            await status.edit_text("❌ Xatolik yuz berdi. Limitingiz sarflanmadi, birozdan so'ng qayta urinib ko'ring.")
        except Exception:
            pass
    finally:
        if os.path.exists(path):
            os.remove(path)


async def process_raw(bot: Bot, chat_id: int, user_id: int, raw: str) -> None:
    raw = clean(raw)
    if not raw:
        await bot.send_message(chat_id, "Matn topilmadi. Skaner qilingan (rasmli) PDF hozircha qo'llab-quvvatlanmaydi.")
        return
    if len(raw) > MAX_CHARS:
        await bot.send_message(chat_id, f"Matn juda uzun (maksimum {fmt_sum(MAX_CHARS)} belgi).")
        return

    status = await bot.send_message(chat_id, "⏳ Matn tayyorlanmoqda (kerak bo'lsa o'zbekchaga tarjima qilinmoqda)...")
    key = hashlib.sha256(raw.encode()).hexdigest()
    uz = await cache_get(key)
    if uz is None:
        try:
            uz = await to_uzbek(raw)
        except Exception as e:
            logging.exception("Tarjima xatosi")
            if isinstance(e, TooManyRequests):
                msg = "⚠️ Tarjima xizmati hozir band. 5-10 daqiqadan so'ng qayta urinib ko'ring."
            elif isinstance(e, asyncio.TimeoutError):
                msg = "⚠️ Tarjima juda uzoq cho'zildi. Qisqaroq matn bilan qayta urinib ko'ring."
            else:
                msg = "❌ Tarjima qilib bo'lmadi. Birozdan so'ng qayta urinib ko'ring."
            await status.edit_text(msg)
            return
        if uz.strip():
            await cache_put(key, uz)
    if not uz.strip():
        await status.edit_text("❌ Tarjimadan bo'sh natija chiqdi. Boshqa matn bilan urinib ko'ring.")
        return
    await status.delete()
    await deliver(bot, chat_id, user_id, uz)


async def run_job(bot: Bot, job: tuple) -> None:
    kind, chat_id, user_id, payload = job
    if kind == "uz":
        await deliver(bot, chat_id, user_id, payload)
        return
    if kind == "pdf":
        path = os.path.join(tempfile.gettempdir(), f"in_{user_id}_{int(time.time() * 1000)}.pdf")
        try:
            await bot.download(payload, destination=path)
            raw = await asyncio.to_thread(pdf_to_text, path)
        except Exception:
            logging.exception("PDF xatosi")
            await bot.send_message(chat_id, "❌ PDF ni o'qib bo'lmadi.")
            return
        finally:
            if os.path.exists(path):
                os.remove(path)
    else:
        raw = payload
    await process_raw(bot, chat_id, user_id, raw)


async def worker(bot: Bot) -> None:
    """Navbatdan ishlarni oladi. Hech qachon to'xtamaydi."""
    while True:
        job = await QUEUE.get()
        user_id = job[2]
        try:
            await run_job(bot, job)
        except Exception:
            logging.exception("Ish bajarilmadi")
            try:
                await bot.send_message(job[1], "❌ Kutilmagan xatolik. Birozdan so'ng qayta urinib ko'ring.")
            except Exception:
                pass
        finally:
            BUSY.discard(user_id)
            QUEUE.task_done()


async def enqueue(bot: Bot, chat_id: int, user_id: int, kind: str, payload) -> bool:
    now = time.time()
    if user_id in BUSY:
        await bot.send_message(chat_id, "⏳ Oldingi so'rovingiz hali tayyor bo'lmadi. Iltimos, kuting.")
        return False
    if now - LAST_SUBMIT.get(user_id, 0) < USER_COOLDOWN:
        return False
    if QUEUE.full():
        await bot.send_message(chat_id, "🚦 Bot hozir juda band. Bir necha daqiqadan so'ng qayta yuboring.")
        return False
    LAST_SUBMIT[user_id] = now
    BUSY.add(user_id)
    QUEUE.put_nowait((kind, chat_id, user_id, payload))
    ahead = QUEUE.qsize() - WORKERS
    if ahead > 0:
        await bot.send_message(chat_id, f"📥 So'rovingiz navbatga qo'yildi. Oldingizda taxminan {ahead} ta so'rov bor.")
    return True


# ---------------- BUYRUQLAR ----------------
@router.message(Command("start"))
async def cmd_start(m: Message):
    await ensure_user(m.from_user.id)
    await m.answer(
        "Assalomu alaykum! 👋\n\n"
        "Menga <b>matn</b> yoki <b>PDF</b> yuboring — men uni o'zbekcha audioga aylantiraman.\n"
        "🌍 Qo'llab-quvvatlanadigan tillar: o'zbek, ingliz, rus, turk, nemis, fransuz, ispan, arab, "
        "xitoy, koreys, yapon, portugal, hind. Matn avtomatik o'zbekchaga tarjima qilinib ovozlashtiriladi.\n\n"
        f"🆓 {FREE_SECONDS // 60} daqiqagacha audio — bepul.\n"
        "💎 Undan uzun audio uchun premium kerak.\n\n"
        "/plans — tariflar\n/status — mening holatim\n/voice — ovozni tanlash"
    )


@router.message(Command("plans"))
async def cmd_plans(m: Message):
    await m.answer(plans_text(), reply_markup=plans_kb())


@router.message(Command("status"))
async def cmd_status(m: Message):
    sub = await get_sub(m.from_user.id)
    if sub and sub[2] > time.time() and sub[1] > 0:
        plan, remaining, exp = sub
        until = time.strftime("%d.%m.%Y %H:%M", time.localtime(exp))
        await m.answer(f"✅ <b>{PLANS[plan]['title']}</b>\nQolgan limit: <b>{remaining}</b> ta\nAmal qiladi: {until} gacha")
    else:
        await m.answer("Sizda faol premium yo'q.", reply_markup=plans_kb())


@router.message(Command("voice"))
async def cmd_voice(m: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=name, callback_data=f"voice:{key}")] for key, (name, _) in VOICES.items()
    ])
    await m.answer("Ovozni tanlang:", reply_markup=kb)


@router.callback_query(F.data.startswith("voice:"))
async def cb_voice(c: CallbackQuery):
    key = c.data.split(":", 1)[1]
    if key in VOICES:
        await set_voice(c.from_user.id, key)
        await c.message.edit_text(f"✅ Ovoz tanlandi: {VOICES[key][0]}")
    await c.answer()


@router.message(Command("stats"))
async def cmd_stats(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    s = await get_stats()
    await m.answer(f"👥 Foydalanuvchilar: {s['users']}\n🎧 Audiolar: {s['usage']}\n"
                   f"💳 To'lovlar: {s['payments']}\n💰 Daromad: {fmt_sum(s['income'])} so'm\n"
                   f"📥 Navbatda: {QUEUE.qsize()}")


@router.message(F.document)
async def on_document(m: Message, bot: Bot):
    doc = m.document
    if doc.mime_type != "application/pdf" and not (doc.file_name or "").lower().endswith(".pdf"):
        await m.answer("Faqat PDF fayl yoki oddiy matn yuboring.")
        return
    if doc.file_size and doc.file_size > MAX_PDF_MB * 1024 * 1024:
        await m.answer(f"PDF hajmi {MAX_PDF_MB} MB dan oshmasligi kerak.")
        return
    await ensure_user(m.from_user.id)
    await enqueue(bot, m.chat.id, m.from_user.id, "pdf", doc)


@router.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message, bot: Bot):
    await ensure_user(m.from_user.id)
    await enqueue(bot, m.chat.id, m.from_user.id, "raw", m.text)


# ---------------- TO'LOV (CLICK) ----------------
@router.callback_query(F.data.startswith("buy:"))
async def cb_buy(c: CallbackQuery, bot: Bot):
    key = c.data.split(":", 1)[1]
    plan = PLANS.get(key)
    if not plan:
        await c.answer("Tarif topilmadi", show_alert=True)
        return
    try:
        await bot.send_invoice(
            chat_id=c.message.chat.id,
            title=plan["title"],
            description=f"{plan['limit']} ta uzun audio, {plan['days']} kun amal qiladi",
            payload=f"plan:{key}",
            provider_token=PAYMENT_PROVIDER_TOKEN,
            currency="UZS",
            prices=[LabeledPrice(label=plan["title"], amount=plan["price"] * 100)],
        )
    except Exception:
        logging.exception("Invoice xatosi")
        await bot.send_message(c.message.chat.id, "❌ To'lov hozircha ulanmagan. Keyinroq urinib ko'ring.")
    await c.answer()


@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    plan = PLANS.get(q.invoice_payload.split(":", 1)[-1])
    if not plan or q.total_amount != plan["price"] * 100 or q.currency != "UZS":
        await q.answer(ok=False, error_message="Tarif yoki narx noto'g'ri. Qaytadan urinib ko'ring.")
        return
    await q.answer(ok=True)


@router.message(F.successful_payment)
async def on_paid(m: Message, bot: Bot):
    sp = m.successful_payment
    key = sp.invoice_payload.split(":", 1)[-1]
    plan = PLANS.get(key)
    if not plan:
        logging.error("Noma'lum tarif: %s", sp.invoice_payload)
        return
    charge_id = sp.provider_payment_charge_id or sp.telegram_payment_charge_id
    if not await activate_plan(m.from_user.id, key, sp.total_amount // 100, charge_id):
        return
    await m.answer(f"✅ To'lov qabul qilindi!\n<b>{plan['title']}</b> faollashtirildi: {plan['limit']} ta audio.")
    text = PENDING.pop(m.from_user.id, None)
    if text:
        LAST_SUBMIT.pop(m.from_user.id, None)
        if not await enqueue(bot, m.chat.id, m.from_user.id, "uz", text):
            await m.answer("Premium faol. Iltimos, matnni qayta yuboring.")


@router.error()
async def on_error(event: ErrorEvent):
    logging.error("Handler xatosi", exc_info=event.exception)


# ---------------- ISHGA TUSHIRISH ----------------
async def main():
    global QUEUE
    socket.setdefaulttimeout(25)  # tarmoq so'rovlari cheksiz osilib qolmasligi uchun
    await db_init()
    QUEUE = asyncio.Queue(maxsize=QUEUE_MAX)
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    tasks = [asyncio.create_task(worker(bot)) for _ in range(WORKERS)]
    try:
        while True:  # polling uzilib qolsa, qayta ulanadi
            try:
                await dp.start_polling(bot)
                break
            except Exception:
                logging.exception("Polling to'xtadi, 5 soniyadan so'ng qayta ulanadi")
                await asyncio.sleep(5)
    finally:
        for t in tasks:
            t.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass