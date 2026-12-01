"""Telegram-бот: вход в аккаунт админа по QR, выбор канала, чистка постов."""
import asyncio
import io
import logging
import os
from zoneinfo import ZoneInfo

import qrcode
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, Message)
from dotenv import load_dotenv
from telethon import TelegramClient
from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError
from telethon.sessions import StringSession

from cleaner import Plan, admin_channels, execute_plan, make_plan

load_dotenv()
BOT_TOKEN = os.environ["BOT_TOKEN"]
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))
# Кто может пользоваться ботом (через запятую). Пусто — все.
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x}

logging.basicConfig(level=logging.INFO)
bot = Bot(BOT_TOKEN)
dp = Dispatcher()

clients: dict[int, TelegramClient] = {}   # вошедшие аккаунты (только в памяти)
pending: dict[int, TelegramClient] = {}   # ждут облачный пароль
plans: dict[int, Plan] = {}
login_tasks: dict[int, asyncio.Task] = {}


class Login(StatesGroup):
    password = State()


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


MAIN_GUEST = kb([[("🔑 Добавить аккаунт", "login")]])
MAIN_USER = kb([[("📢 Выбрать канал", "channels")], [("🚪 Выйти из аккаунта", "logout")]])


@dp.message.outer_middleware()
@dp.callback_query.outer_middleware()
async def access(handler, event, data):
    if ALLOWED and event.from_user.id not in ALLOWED:
        return
    return await handler(event, data)


@dp.message(CommandStart())
async def start(msg: Message, state: FSMContext):
    await state.clear()
    if msg.from_user.id in clients:
        await msg.answer("Аккаунт подключён. Что делаем?", reply_markup=MAIN_USER)
    else:
        await msg.answer(
            "Привет! Бот чистит канал: в каждом дне оставляет выбранное число случайных "
            "постов, остальное удаляет.\n\nСначала подключи аккаунт админа канала.",
            reply_markup=MAIN_GUEST)


# ---------- вход по QR ----------

def qr_png(url: str) -> bytes:
    buf = io.BytesIO()
    qrcode.make(url).save(buf, format="PNG")
    return buf.getvalue()


async def qr_flow(uid: int, chat_id: int, state: FSMContext):
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()
    qr = await client.qr_login()
    photo_msg = None
    try:
        for _ in range(6):  # QR живёт ~30 сек, обновляем до 6 раз
            caption = ("Отсканируй QR в Telegram:\nНастройки → Устройства → "
                       "Подключить устройство.\nКод обновляется автоматически.")
            if photo_msg:
                await photo_msg.delete()
            photo_msg = await bot.send_photo(
                chat_id, BufferedInputFile(qr_png(qr.url), "qr.png"), caption=caption)
            try:
                await qr.wait(timeout=30)
                break
            except asyncio.TimeoutError:
                await qr.recreate()
        else:
            await photo_msg.delete()
            await client.disconnect()
            await bot.send_message(chat_id, "Время вышло. Попробуй ещё раз.",
                                   reply_markup=MAIN_GUEST)
            return
    except SessionPasswordNeededError:
        await photo_msg.delete()
        pending[uid] = client
        await state.set_state(Login.password)
        await bot.send_message(chat_id, "На аккаунте облачный пароль. Отправь его сюда "
                                        "(сообщение сразу удалю).")
        return
    await photo_msg.delete()
    await finish_login(uid, chat_id, client)


async def finish_login(uid: int, chat_id: int, client: TelegramClient):
    clients[uid] = client
    me = await client.get_me()
    await bot.send_message(chat_id, f"✅ Вошёл как {me.first_name} (@{me.username or '—'})",
                           reply_markup=MAIN_USER)


@dp.callback_query(F.data == "login")
async def cb_login(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    uid = cq.from_user.id
    if uid in clients:
        return await cq.message.answer("Аккаунт уже подключён.", reply_markup=MAIN_USER)
    if (t := login_tasks.get(uid)) and not t.done():
        return
    login_tasks[uid] = asyncio.create_task(qr_flow(uid, cq.message.chat.id, state))


@dp.message(Login.password)
async def got_password(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    pwd = msg.text or ""
    await msg.delete()
    client = pending.get(uid)
    if not client:
        await state.clear()
        return await msg.answer("Сессия входа устарела, начни заново.", reply_markup=MAIN_GUEST)
    try:
        await client.sign_in(password=pwd)
    except PasswordHashInvalidError:
        return await msg.answer("Неверный пароль, попробуй ещё раз.")
    pending.pop(uid, None)
    await state.clear()
    await finish_login(uid, msg.chat.id, client)


@dp.callback_query(F.data == "logout")
async def cb_logout(cq: CallbackQuery):
    await cq.answer()
    client = clients.pop(cq.from_user.id, None)
    plans.pop(cq.from_user.id, None)
    if client:
        await client.log_out()  # сессия удаляется и из «Устройств» в Telegram
    await cq.message.answer("Вышел из аккаунта, сессия удалена.", reply_markup=MAIN_GUEST)


# ---------- канал и чистка ----------

async def need_client(cq: CallbackQuery) -> TelegramClient | None:
    client = clients.get(cq.from_user.id)
    if not client:
        await cq.message.answer("Сначала подключи аккаунт.", reply_markup=MAIN_GUEST)
    return client


@dp.callback_query(F.data == "channels")
async def cb_channels(cq: CallbackQuery):
    await cq.answer()
    if not (client := await need_client(cq)):
        return
    chans = await admin_channels(client)
    if not chans:
        return await cq.message.answer("Не нашёл каналов, где этот аккаунт может удалять посты.",
                                       reply_markup=MAIN_USER)
    rows = [[(c.title[:40], f"ch:{c.id}")] for c in chans[:40]]
    await cq.message.answer("Выбери канал:", reply_markup=kb(rows))


@dp.callback_query(F.data.startswith("ch:"))
async def cb_channel(cq: CallbackQuery):
    await cq.answer()
    ch = cq.data.split(":")[1]
    nums = [(str(n), f"keep:{ch}:{n}") for n in range(1, 11)]
    await cq.message.edit_text("Сколько постов оставлять в каждом дне?",
                               reply_markup=kb([nums[:5], nums[5:]]))


@dp.callback_query(F.data.startswith("keep:"))
async def cb_keep(cq: CallbackQuery):
    await cq.answer()
    if not (client := await need_client(cq)):
        return
    _, ch, n = cq.data.split(":")
    await cq.message.edit_text("⏳ Собираю посты канала, это может занять минуту…")
    plan = await make_plan(client, int(ch), int(n), TZ)
    plans[cq.from_user.id] = plan
    text = (f"📊 Пробный прогон (оставлять по {plan.keep_per_day} в день):\n\n"
            f"Всего постов: {plan.total_posts} за {plan.days} дн.\n"
            f"Останется: {plan.keep_posts}\n"
            f"Удалится: {plan.delete_posts}\n\n"
            "Альбом считается одним постом. Дни, где постов и так мало, не трогаются.\n"
            "⚠️ Удаление необратимо.")
    if plan.delete_posts == 0:
        return await cq.message.edit_text(text + "\n\nУдалять нечего.", reply_markup=MAIN_USER)
    await cq.message.edit_text(text, reply_markup=kb([
        [("🗑 Удалить", "confirm")], [("🔄 Другое число", f"ch:{ch}"), ("Отмена", "cancel")]]))


@dp.callback_query(F.data == "cancel")
async def cb_cancel(cq: CallbackQuery):
    await cq.answer()
    plans.pop(cq.from_user.id, None)
    await cq.message.edit_text("Отменено.", reply_markup=MAIN_USER)


@dp.callback_query(F.data == "confirm")
async def cb_confirm(cq: CallbackQuery):
    await cq.answer()
    if not (client := await need_client(cq)):
        return
    plan = plans.pop(cq.from_user.id, None)
    if not plan:
        return await cq.message.edit_text("План устарел, выбери канал заново.",
                                          reply_markup=MAIN_USER)
    msg = cq.message
    await msg.edit_text("🗑 Удаляю…")
    last = [0]

    async def progress(done, total):
        pct = done * 100 // total
        if pct - last[0] >= 10 or done == total:
            last[0] = pct
            await msg.edit_text(f"🗑 Удаляю… {done}/{total} ({pct}%)")

    await execute_plan(client, plan, progress)
    await msg.answer(f"✅ Готово! Удалено постов: {plan.delete_posts}, осталось: "
                     f"{plan.keep_posts}.\n\nНе забудь выйти из аккаунта, если больше не нужно.",
                     reply_markup=MAIN_USER)


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
