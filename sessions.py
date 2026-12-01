"""Импорт готовых сессий Telethon и Pyrogram (файл .session или строка).

Всё приводится к Telethon StringSession, с которым работает бот.
"""
import base64
import os
import sqlite3
import struct
import tempfile

from telethon.crypto import AuthKey
from telethon.sessions import StringSession

# Боевые дата-центры Telegram (те же адреса используют Telethon и Pyrogram)
DC_IPS = {
    1: "149.154.175.53",
    2: "149.154.167.51",
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.130",
}


class SessionImportError(Exception):
    pass


def _to_telethon(dc_id: int, auth_key: bytes, ip: str | None = None, port: int = 443) -> str:
    if not auth_key or len(auth_key) != 256:
        raise SessionImportError("В сессии нет ключа авторизации (аккаунт не вошёл).")
    ip = ip or DC_IPS.get(dc_id)
    if not ip:
        raise SessionImportError(f"Неизвестный дата-центр: {dc_id}")
    s = StringSession()
    s.set_dc(dc_id, ip, port)
    s.auth_key = AuthKey(auth_key)
    return s.save()


def from_file(data: bytes) -> tuple[str, str]:
    """Файл .session (SQLite) → (строка Telethon, 'Telethon'|'Pyrogram')."""
    if not data.startswith(b"SQLite format 3"):
        raise SessionImportError("Это не файл .session (ожидается SQLite от Telethon или Pyrogram).")
    fd, path = tempfile.mkstemp(suffix=".session")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        con = sqlite3.connect(path)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(sessions)")}
            if not cols:
                raise SessionImportError("В файле нет таблицы sessions.")
            if "server_address" in cols:  # Telethon
                row = con.execute(
                    "SELECT dc_id, server_address, port, auth_key FROM sessions "
                    "WHERE auth_key IS NOT NULL").fetchone()
                if not row:
                    raise SessionImportError("Сессия Telethon пустая (аккаунт не вошёл).")
                dc, ip, port, key = row
                # IPv6-адрес заменяем на IPv4 того же DC — так надёжнее
                if ip and ":" in ip:
                    ip = None
                return _to_telethon(dc, key, ip, port or 443), "Telethon"
            # Pyrogram
            select = "dc_id, auth_key" + (", is_bot" if "is_bot" in cols else ", 0") + \
                     (", test_mode" if "test_mode" in cols else ", 0")
            row = con.execute(f"SELECT {select} FROM sessions").fetchone()
            if not row:
                raise SessionImportError("Сессия Pyrogram пустая.")
            dc, key, is_bot, test = row
            if is_bot:
                raise SessionImportError("Это сессия бота, а нужен аккаунт человека.")
            if test:
                raise SessionImportError("Это сессия тестового сервера Telegram.")
            return _to_telethon(dc, key), "Pyrogram"
        except sqlite3.DatabaseError as e:
            raise SessionImportError(f"Файл повреждён: {e}")
        finally:
            con.close()
    finally:
        os.remove(path)


def from_string(text: str) -> tuple[str, str]:
    """Строковая сессия Telethon или Pyrogram → (строка Telethon, тип)."""
    text = text.strip()
    if text.startswith("1"):
        try:
            s = StringSession(text)
            if s.auth_key:
                return text, "Telethon"
        except Exception:
            pass
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception:
        raise SessionImportError("Не похоже на строку сессии.")
    formats = {
        271: (">BI?256sQ?", lambda v: (v[0], v[2], v[3], v[5])),  # Pyrogram 2.x
        263: (">B?256sI?", lambda v: (v[0], v[1], v[2], v[4])),   # старый Pyrogram
        267: (">B?256sQ?", lambda v: (v[0], v[1], v[2], v[4])),   # старый Pyrogram, 64-бит id
    }
    if len(raw) not in formats:
        raise SessionImportError("Не похоже на строку сессии Telethon или Pyrogram.")
    fmt, pick = formats[len(raw)]
    dc, test, key, is_bot = pick(struct.unpack(fmt, raw))
    if is_bot:
        raise SessionImportError("Это сессия бота, а нужен аккаунт человека.")
    if test:
        raise SessionImportError("Это сессия тестового сервера Telegram.")
    return _to_telethon(dc, key), "Pyrogram"
