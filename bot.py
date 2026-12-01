"""Telegram-бот: вход в аккаунт админа по QR, выбор канала, чистка постов."""
import asyncio
import io
import logging
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

import qrcode
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, ErrorEvent,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)
from dotenv import load_dotenv
from telethon import TelegramClient, utils
from telethon.errors import (PasswordHashInvalidError, RPCError,
                             SessionPasswordNeededError)
from telethon.sessions import StringSession

from cleaner import Plan, admin_channels, execute_plan, make_plan
from sessions import SessionImportError, from_file, from_string

# Папка рядом с .exe (или с bot.py) — там лежит файл настроек .env
BASE_DIR = os.path.dirname(sys.executable if getattr(sys, "frozen", False)
                           else os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
ENV_TEMPLATE = """# Токен бота от @BotFather
BOT_TOKEN=
# API_ID и API_HASH с https://my.telegram.org -> API development tools
API_ID=
API_HASH=
# По какому часовому поясу считать дни
TIMEZONE=Europe/Moscow
# Telegram ID тех, кому можно пользоваться ботом, через запятую (пусто - всем)
ALLOWED_USERS=
"""


def wait_enter():
    try:
        input("Нажми Enter, чтобы закрыть...")
    except EOFError:
        pass


def setup_exit(text: str):
    print("\n" + text + "\n")
    if os.name == "nt":
        try:  # у .env нет программы по умолчанию — открываем прямо Блокнотом
            subprocess.Popen(["notepad.exe", ENV_PATH])
        except OSError:
            pass
    wait_enter()
    sys.exit(1)


if not os.path.exists(ENV_PATH):
    with open(ENV_PATH, "w", encoding="utf-8") as f:
        f.write(ENV_TEMPLATE)
    setup_exit(f"Создан файл настроек: {ENV_PATH}\n"
               "Заполни BOT_TOKEN, API_ID, API_HASH, сохрани и запусти бота ещё раз.")
load_dotenv(ENV_PATH, encoding="utf-8")
missing = [k for k in ("BOT_TOKEN", "API_ID", "API_HASH") if not os.getenv(k, "").strip()]
if missing:
    setup_exit(f"В файле настроек не заполнено: {', '.join(missing)}\n{ENV_PATH}")
if not os.environ["API_ID"].strip().isdigit():
    setup_exit("API_ID должен быть числом (смотри my.telegram.org).")
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"].strip()
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))
# Кто может пользоваться ботом (через запятую). Пусто — все.
ALLOWED = {int(x) for x in os.getenv("ALLOWED_USERS", "").replace(" ", "").split(",") if x}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("cleaner-bot")
bot = Bot(BOT_TOKEN)
dp = Dispatcher()

clients: dict[int, TelegramClient] = {}   # вошедшие аккаунты (только в памяти)
pending: dict[int, TelegramClient] = {}   # ждут облачный пароль
plans: dict[int, Plan] = {}
login_tasks: dict[int, asyncio.Task] = {}
busy: set[int] = set()                    # у кого сейчас идёт сбор/удаление
imported: set[int] = set()                # вошли загруженной сессией (её не завершаем)


class Login(StatesGroup):
    password = State()
    session = State()


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


MAIN_GUEST = kb([[("🔑 Войти по QR-коду", "login")],
                  [("📁 Загрузить сессию (Telethon / Pyrogram)", "upload")]])
MAIN_USER = kb([[("📢 Выбрать канал", "channels")], [("🚪 Выйти из аккаунта", "logout")]])


def new_client(session: str | None = None) -> TelegramClient:
    # device_model — так сессия будет подписана в «Устройствах» Telegram
    return TelegramClient(StringSession(session), API_ID, API_HASH,
                          device_model="Channel Cleaner Bot", app_version="1.0")


async def safe_edit(msg: Message, text: str, **kw):
    try:
        await msg.edit_text(text, **kw)
    except TelegramBadRequest as e:  # «message is not modified» и т.п.
        if "not modified" not in str(e):
            await msg.answer(text, **kw)


async def safe_delete(msg: Message | None):
    if msg:
        try:
            await msg.delete()
        except TelegramBadRequest:
            pass


@dp.message.outer_middleware()
@dp.callback_query.outer_middleware()
async def access(handler, event, data):
    if ALLOWED and (not event.from_user or event.from_user.id not in ALLOWED):
        return
    return await handler(event, data)


@dp.errors()
async def on_error(event: ErrorEvent):
    log.exception("Ошибка в обработчике", exc_info=event.exception)
    upd = event.update
    chat_id = (upd.message and upd.message.chat.id) or \
              (upd.callback_query and upd.callback_query.message and
               upd.callback_query.message.chat.id)
    if chat_id:
        await bot.send_message(chat_id, f"⚠️ Ошибка: {event.exception}\nПопробуй ещё раз: /start")


@dp.message(CommandStart())
async def start(msg: Message, state: FSMContext):
    await state.clear()
    if msg.from_user.id in clients:
        await msg.answer("Аккаунт подключён. Что делаем?", reply_markup=MAIN_USER)
    else:
        await msg.answer(
            "Привет! Бот чистит канал: в каждом дне оставляет выбранное число случайных "
            "постов (от 1 до 10), остальное удаляет.\n\n"
            "Подключи аккаунт админа канала: войди по QR или загрузи готовую сессию.",
            reply_markup=MAIN_GUEST)


@dp.message(Command("logout"))
async def cmd_logout(msg: Message, state: FSMContext):
    if msg.from_user.id in busy:
        return await msg.answer("Сейчас идёт операция с каналом, дождись окончания.")
    await state.clear()
    await msg.answer(await logout_text(msg.from_user.id), reply_markup=MAIN_GUEST)


# ---------- вход по QR ----------

def qr_png(url: str) -> bytes:
    buf = io.BytesIO()
    qrcode.make(url, box_size=8, border=2).save(buf, format="PNG")
    return buf.getvalue()


async def qr_flow(uid: int, chat_id: int, state: FSMContext):
    client = new_client()
    photo_msg = None
    try:
        await client.connect()
        qr = await client.qr_login()
        caption = ("Отсканируй QR в Telegram на телефоне:\n"
                   "Настройки → Устройства → Подключить устройство.\n\n"
                   "Код обновляется сам, на вход ~3 минуты.")
        for _ in range(6):  # QR живёт ~30 сек, обновляем до 6 раз
            await safe_delete(photo_msg)
            photo_msg = await bot.send_photo(
                chat_id, BufferedInputFile(qr_png(qr.url), "qr.png"), caption=caption)
            try:
                await qr.wait(timeout=30)
                break
            except asyncio.TimeoutError:
                await qr.recreate()
        else:
            await safe_delete(photo_msg)
            await client.disconnect()
            await bot.send_message(chat_id, "Время вышло. Попробуй ещё раз.",
                                   reply_markup=MAIN_GUEST)
            return
    except SessionPasswordNeededError:
        await safe_delete(photo_msg)
        pending[uid] = client
        await state.set_state(Login.password)
        await bot.send_message(chat_id, "🔒 На аккаунте облачный пароль. Отправь его сюда "
                                        "(сообщение с паролем сразу удалю).")
        return
    except Exception as e:
        log.exception("QR-вход не удался")
        await safe_delete(photo_msg)
        await client.disconnect()
        await bot.send_message(chat_id, f"Не получилось войти: {e}", reply_markup=MAIN_GUEST)
        return
    await safe_delete(photo_msg)
    try:
        await finish_login(uid, chat_id, client)
    except Exception as e:
        log.exception("Ошибка после входа")
        await bot.send_message(chat_id, f"Не получилось завершить вход: {e}",
                               reply_markup=MAIN_GUEST)


async def finish_login(uid: int, chat_id: int, client: TelegramClient, from_upload=False):
    if old := clients.pop(uid, None):
        await old.disconnect()
    clients[uid] = client
    imported.discard(uid)
    if from_upload:
        imported.add(uid)
    me = await client.get_me()
    name = f"{me.first_name or ''} (@{me.username})" if me.username else (me.first_name or "")
    await bot.send_message(chat_id, f"✅ Вошёл как {name}", reply_markup=MAIN_USER)


@dp.callback_query(F.data == "login")
async def cb_login(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    uid = cq.from_user.id
    if uid in clients:
        return await cq.message.answer("Аккаунт уже подключён.", reply_markup=MAIN_USER)
    if (t := login_tasks.get(uid)) and not t.done():
        return await cq.message.answer("QR уже отправлен выше, отсканируй его.")
    await drop_pending(uid)
    await state.clear()
    login_tasks[uid] = asyncio.create_task(qr_flow(uid, cq.message.chat.id, state))


async def drop_pending(uid: int):
    if old := pending.pop(uid, None):
        await old.disconnect()


@dp.message(Login.password)
async def got_password(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    pwd = msg.text or ""
    await safe_delete(msg)
    client = pending.get(uid)
    if not client:
        await state.clear()
        return await msg.answer("Сессия входа устарела, начни заново.", reply_markup=MAIN_GUEST)
    try:
        await client.sign_in(password=pwd)
    except PasswordHashInvalidError:
        return await msg.answer("❌ Неверный пароль, попробуй ещё раз.")
    pending.pop(uid, None)
    await state.clear()
    await finish_login(uid, msg.chat.id, client)


@dp.callback_query(F.data == "upload")
async def cb_upload(cq: CallbackQuery, state: FSMContext):
    await cq.answer()
    if cq.from_user.id in clients:
        return await cq.message.answer("Аккаунт уже подключён. Сначала выйди из него.",
                                       reply_markup=MAIN_USER)
    await drop_pending(cq.from_user.id)
    await state.set_state(Login.session)
    await cq.message.answer(
        "Отправь файл .session (Telethon или Pyrogram) или строку сессии текстом.\n"
        "Сообщение с сессией я сразу удалю.\n\n"
        "⚠️ Пока бот работает, не запускай эту же сессию в другой программе: "
        "Telegram может посчитать это дублированием и аннулировать её.\n\nОтмена: /start")


@dp.message(Login.session)
async def got_session(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    try:
        if msg.document:
            if msg.document.file_size and msg.document.file_size > 5 * 1024 * 1024:
                raise SessionImportError("Файл слишком большой для сессии.")
            buf = io.BytesIO()
            await bot.download(msg.document, destination=buf)
            session_str, kind = from_file(buf.getvalue())
        elif msg.text and not msg.text.startswith("/"):
            session_str, kind = from_string(msg.text)
        else:
            return await msg.answer("Пришли файл .session или строку сессии.")
    except SessionImportError as e:
        await safe_delete(msg)
        return await msg.answer(f"❌ {e}\nПопробуй другой файл или /start.")
    await safe_delete(msg)

    client = new_client(session_str)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise SessionImportError("Сессия недействительна: её завершили или она устарела.")
        me = await client.get_me()
        if me.bot:
            raise SessionImportError("Это сессия бота, а нужен аккаунт человека.")
    except (SessionImportError, RPCError, OSError) as e:
        await client.disconnect()
        return await msg.answer(f"❌ {e}\nПопробуй другую сессию или войди по QR.",
                                reply_markup=MAIN_GUEST)
    await state.clear()
    await msg.answer(f"Сессия {kind} принята.")
    imported.add(uid)  # до finish_login: если упадёт, выход не завершит чужую сессию
    await finish_login(uid, msg.chat.id, client, from_upload=True)


async def do_logout(uid: int):
    plans.pop(uid, None)
    keep_alive = uid in imported
    imported.discard(uid)
    for store in (clients, pending):
        client = store.pop(uid, None)
        if client and keep_alive:
            # загруженная сессия — чужая, не убиваем её, просто отключаемся
            await client.disconnect()
        elif client:
            try:
                await client.log_out()  # сессия пропадает и из «Устройств» в Telegram
            except Exception:
                await client.disconnect()


@dp.callback_query(F.data == "logout")
async def cb_logout(cq: CallbackQuery):
    await cq.answer()
    if cq.from_user.id in busy:
        return await cq.message.answer("Сейчас идёт удаление, дождись окончания.")
    await cq.message.answer(await logout_text(cq.from_user.id), reply_markup=MAIN_GUEST)


async def logout_text(uid: int) -> str:
    was_imported = uid in imported
    await do_logout(uid)
    if was_imported:
        return ("Отключился от аккаунта. Загруженная сессия осталась рабочей, "
                "бот её больше не хранит. Завершить её можно в Telegram → Устройства.")
    return "Вышел из аккаунта, сессия удалена."


# ---------- канал и чистка ----------

async def need_client(cq: CallbackQuery) -> TelegramClient | None:
    client = clients.get(cq.from_user.id)
    if not client:
        await cq.message.answer("Сначала подключи аккаунт.", reply_markup=MAIN_GUEST)
    elif cq.from_user.id in busy:
        await cq.message.answer("Подожди, предыдущая операция ещё идёт.")
        return None
    return client


@dp.callback_query(F.data == "channels")
async def cb_channels(cq: CallbackQuery):
    await cq.answer()
    if not (client := await need_client(cq)):
        return
    chans = await admin_channels(client)
    if not chans:
        return await cq.message.answer(
            "Не нашёл каналов, где этот аккаунт может удалять посты.", reply_markup=MAIN_USER)
    # get_peer_id даёт «помеченный» id вида -100…, по нему Telethon точно найдёт канал
    rows = [[(c.title[:40], f"ch:{utils.get_peer_id(c)}")] for c in chans[:50]]
    await cq.message.answer("Выбери канал:", reply_markup=kb(rows))


@dp.callback_query(F.data.startswith("ch:"))
async def cb_channel(cq: CallbackQuery):
    await cq.answer()
    ch = cq.data.split(":")[1]
    nums = [(str(n), f"keep:{ch}:{n}") for n in range(1, 11)]
    await safe_edit(cq.message, "Сколько постов оставлять в каждом дне?",
                    reply_markup=kb([nums[:5], nums[5:], [("⬅️ Назад", "channels")]]))


@dp.callback_query(F.data.startswith("keep:"))
async def cb_keep(cq: CallbackQuery):
    await cq.answer()
    uid = cq.from_user.id
    if not (client := await need_client(cq)):
        return
    _, ch, n = cq.data.split(":")
    busy.add(uid)
    try:
        await safe_edit(cq.message, "⏳ Собираю посты канала, это может занять минуту…")
        plan = await make_plan(client, int(ch), int(n), TZ)
    except Exception as e:
        log.exception("Не удалось собрать посты")
        return await safe_edit(cq.message, f"Не удалось прочитать канал: {e}",
                               reply_markup=MAIN_USER)
    finally:
        busy.discard(uid)
    plan.token = os.urandom(3).hex()
    plans[uid] = plan
    text = (f"📊 Пробный прогон «{plan.title}»\n"
            f"Оставлять по {plan.keep_per_day} в день\n\n"
            f"Всего постов: {plan.total_posts} за {plan.days} дн.\n"
            f"Останется: {plan.keep_posts}\n"
            f"Удалится: {plan.delete_posts}\n\n"
            "Альбом считается одним постом. Дни, где постов и так мало, не трогаются.\n"
            "⚠️ Удаление необратимо.")
    if plan.delete_posts == 0:
        return await safe_edit(cq.message, text + "\n\nУдалять нечего.", reply_markup=MAIN_USER)
    await safe_edit(cq.message, text, reply_markup=kb([
        [("🗑 Удалить", f"confirm:{plan.token}")],
        [("🎲 Перемешать", f"keep:{ch}:{n}"), ("🔢 Другое число", f"ch:{ch}")],
        [("Отмена", "cancel")]]))


@dp.callback_query(F.data == "cancel")
async def cb_cancel(cq: CallbackQuery):
    await cq.answer()
    plans.pop(cq.from_user.id, None)
    await safe_edit(cq.message, "Отменено.", reply_markup=MAIN_USER)


@dp.callback_query(F.data.startswith("confirm:"))
async def cb_confirm(cq: CallbackQuery):
    await cq.answer()
    uid = cq.from_user.id
    if not (client := await need_client(cq)):
        return
    token = cq.data.split(":")[1]
    plan = plans.get(uid)
    # кнопка из старого сообщения не должна запустить план другого канала
    if not plan or plan.token != token:
        return await safe_edit(cq.message, "Этот прогон устарел, выбери канал заново.",
                               reply_markup=MAIN_USER)
    plans.pop(uid, None)
    busy.add(uid)  # сразу, чтобы двойное нажатие не запустило второе удаление
    msg = cq.message
    await safe_edit(msg, "🗑 Удаляю… 0%")
    last = [0]

    async def progress(done, total):
        pct = done * 100 // total
        if pct - last[0] >= 10 and done < total:
            last[0] = pct
            try:  # сбой обновления прогресса не должен остановить удаление
                await safe_edit(msg, f"🗑 Удаляю… {done}/{total} сообщений ({pct}%)")
            except Exception:
                pass

    try:
        await execute_plan(client, plan, progress)
    except Exception as e:
        log.exception("Удаление прервано")
        return await msg.answer(f"⚠️ Удаление прервалось: {e}\nЧасть постов уже удалена. "
                                "Можно выбрать канал заново и продолжить.",
                                reply_markup=MAIN_USER)
    finally:
        busy.discard(uid)
    await safe_edit(msg, "🗑 Удаление завершено.")
    await msg.answer(f"✅ Готово! Удалено постов: {plan.delete_posts}, осталось: "
                     f"{plan.keep_posts}.\n\nЕсли бот больше не нужен — выйди из аккаунта.",
                     reply_markup=MAIN_USER)


async def main():
    try:
        await run()
    finally:
        await bot.session.close()


async def run():
    me = await bot.get_me()
    print(f"\nБот @{me.username} запущен. Не закрывай это окно, пока пользуешься ботом.\n")
    await bot.set_my_commands([BotCommand(command="start", description="Меню"),
                               BotCommand(command="logout", description="Выйти из аккаунта")])
    try:
        await dp.start_polling(bot)
    finally:
        for c in list(clients.values()) + list(pending.values()):
            await c.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:  # например, неверный токен — окно не должно просто закрыться
        log.exception("Бот остановился")
        print(f"\nОшибка: {e}\nПроверь настройки в {ENV_PATH}")
        wait_enter()
