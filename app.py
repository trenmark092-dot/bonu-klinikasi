from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import html
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import date as Date, datetime, time as clock_time, timedelta
from io import BytesIO, StringIO
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    KeyboardButton,
    MenuButtonWebApp,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# -----------------------------------------------------------------------------
# BONU KLINIKA — Telegram bot + Telegram Mini App in one Render Web Service.
# The Mini App HTML/CSS/JS is embedded below to keep the project file count low.
# -----------------------------------------------------------------------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("bonu-clinic")

TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Tashkent")
TZ = ZoneInfo(TIMEZONE_NAME)
DB_PATH = os.getenv("DB_PATH", "data/bonu.sqlite3")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
WEBAPP_URL = (os.getenv("WEBAPP_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
CLINIC_ADDRESS = os.getenv("CLINIC_ADDRESS", "Manzil ma'lumoti klinika administratori tomonidan kiritiladi.").strip()
CLINIC_PHONE = os.getenv("CLINIC_PHONE", "Telefon raqami klinika administratori tomonidan kiritiladi.").strip()
CLINIC_HOURS = os.getenv("CLINIC_HOURS", "Dushanba–Shanba, 09:00–18:00 (13:00–14:00 tanaffus)").strip()


def parse_admin_ids() -> set[int]:
    raw = os.getenv("ADMIN_IDS") or os.getenv("ADMIN_ID") or ""
    result: set[int] = set()
    for item in re.split(r"[,;\s]+", raw.strip()):
        if item:
            try:
                result.add(int(item))
            except ValueError:
                raise RuntimeError("ADMIN_ID yoki ADMIN_IDS faqat Telegram raqamli ID bo'lishi kerak.")
    return result


ADMIN_IDS = parse_admin_ids()
telegram_app: Application | None = None


def now_local() -> datetime:
    return datetime.now(TZ)


def db_connect() -> sqlite3.Connection:
    Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 20000")
    return connection


def init_db() -> None:
    with db_connect() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS staff (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('doctor', 'nurse')),
                specialty TEXT NOT NULL DEFAULT '',
                bio TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                price_text TEXT NOT NULL DEFAULT 'Narx klinikada aniqlashtiriladi',
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS appointments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                full_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                doctor_id INTEGER NOT NULL,
                appt_date TEXT NOT NULL,
                appt_time TEXT NOT NULL,
                complaint TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                source TEXT NOT NULL DEFAULT 'telegram',
                created_at TEXT NOT NULL,
                FOREIGN KEY(doctor_id) REFERENCES staff(id)
            );
            CREATE INDEX IF NOT EXISTS idx_appointments_user ON appointments(telegram_id, appt_date DESC);
            CREATE INDEX IF NOT EXISTS idx_appointments_date ON appointments(appt_date, appt_time);
            CREATE UNIQUE INDEX IF NOT EXISTS uq_active_doctor_slot
                ON appointments(doctor_id, appt_date, appt_time)
                WHERE status IN ('pending', 'confirmed');
            """
        )
        staff_count = conn.execute("SELECT COUNT(*) AS n FROM staff").fetchone()["n"]
        if staff_count == 0:
            # These are clearly marked examples, not verified BONU clinic employees.
            samples = [
                ("Dilnoza Karimova (namuna)", "doctor", "Terapevt", "Umumiy ko'rik va birlamchi maslahat."),
                ("Azizbek Xolmatov (namuna)", "doctor", "Kardiolog", "Yurak-qon tomir tizimi bo'yicha maslahat."),
                ("Malika Ergasheva (namuna)", "doctor", "Pediatr", "Bolalar salomatligi bo'yicha ko'rik."),
                ("Shavkat Aliyev (namuna)", "doctor", "Nevropatolog", "Asab tizimi bo'yicha ko'rik."),
                ("Nargiza Islomova (namuna)", "nurse", "Hamshira", "Qabulga tayyorlash va muolajalarda yordam."),
                ("Mohira Qodirova (namuna)", "nurse", "Hamshira", "Bemorlarni parvarishlash va ko'mak."),
            ]
            conn.executemany(
                "INSERT INTO staff(name, role, specialty, bio, created_at) VALUES(?,?,?,?,?)",
                [(a, b, c, d, now_local().isoformat()) for a, b, c, d in samples],
            )
        service_count = conn.execute("SELECT COUNT(*) AS n FROM services").fetchone()["n"]
        if service_count == 0:
            services = [
                ("Terapevt qabuli", "Umumiy sog'liq holatini baholash va yo'naltirish."),
                ("Kardiolog qabuli", "Yurak-qon tomir tizimi bo'yicha shifokor ko'rigi."),
                ("Pediatr qabuli", "Bolalar salomatligi bo'yicha shifokor ko'rigi."),
                ("Nevropatolog qabuli", "Asab tizimi bo'yicha shifokor ko'rigi."),
                ("Hamshiralik xizmati", "Hamshira ko'magi va muolajaga tayyorlash."),
            ]
            conn.executemany(
                "INSERT INTO services(name, description, price_text) VALUES(?,?,?)",
                [(a, b, "Narx klinikada aniqlashtiriladi") for a, b in services],
            )


def rows_to_dicts(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def get_staff(role: str | None = None, active_only: bool = True) -> list[dict[str, Any]]:
    sql = "SELECT * FROM staff"
    clauses: list[str] = []
    args: list[Any] = []
    if active_only:
        clauses.append("active = 1")
    if role:
        clauses.append("role = ?")
        args.append(role)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY CASE role WHEN 'doctor' THEN 0 ELSE 1 END, name"
    with db_connect() as conn:
        return rows_to_dicts(conn.execute(sql, args).fetchall())


def get_services() -> list[dict[str, Any]]:
    with db_connect() as conn:
        return rows_to_dicts(conn.execute("SELECT * FROM services WHERE active=1 ORDER BY name").fetchall())


def get_staff_by_id(staff_id: int) -> dict[str, Any] | None:
    with db_connect() as conn:
        row = conn.execute("SELECT * FROM staff WHERE id=? AND active=1", (staff_id,)).fetchone()
        return dict(row) if row else None


def is_open_day(day: Date) -> bool:
    return day.weekday() != 6  # Sunday is closed by default.


def get_available_slots(doctor_id: int, day_text: str) -> list[str]:
    try:
        selected_day = Date.fromisoformat(day_text)
    except ValueError:
        return []
    if selected_day < now_local().date() or selected_day > now_local().date() + timedelta(days=30):
        return []
    if not is_open_day(selected_day) or not get_staff_by_id(doctor_id):
        return []

    booked: set[str] = set()
    with db_connect() as conn:
        rows = conn.execute(
            "SELECT appt_time FROM appointments WHERE doctor_id=? AND appt_date=? AND status IN ('pending','confirmed')",
            (doctor_id, day_text),
        ).fetchall()
        booked = {row["appt_time"] for row in rows}

    slots: list[str] = []
    current = datetime.combine(selected_day, clock_time(9, 0), TZ)
    closing = datetime.combine(selected_day, clock_time(18, 0), TZ)
    now = now_local()
    while current < closing:
        current_text = current.strftime("%H:%M")
        is_lunch = clock_time(13, 0) <= current.time() < clock_time(14, 0)
        if not is_lunch and current_text not in booked and (selected_day > now.date() or current > now):
            slots.append(current_text)
        current += timedelta(minutes=30)
    return slots


def create_appointment(
    telegram_id: int,
    username: str,
    full_name: str,
    phone: str,
    doctor_id: int,
    appt_date: str,
    appt_time: str,
    complaint: str = "",
    source: str = "telegram",
) -> int | None:
    if not get_staff_by_id(doctor_id):
        raise ValueError("Tanlangan shifokor faol emas.")
    if appt_time not in get_available_slots(doctor_id, appt_date):
        return None
    with db_connect() as conn:
        try:
            cursor = conn.execute(
                """INSERT INTO appointments
                (telegram_id, username, full_name, phone, doctor_id, appt_date, appt_time, complaint, status, source, created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    telegram_id,
                    username,
                    full_name.strip(),
                    phone.strip(),
                    doctor_id,
                    appt_date,
                    appt_time,
                    complaint.strip()[:500],
                    "pending",
                    source,
                    now_local().isoformat(),
                ),
            )
            return int(cursor.lastrowid)
        except sqlite3.IntegrityError:
            return None


def get_appointment(appointment_id: int) -> dict[str, Any] | None:
    with db_connect() as conn:
        row = conn.execute(
            """SELECT a.*, s.name AS doctor_name, s.specialty AS doctor_specialty
               FROM appointments a LEFT JOIN staff s ON s.id=a.doctor_id WHERE a.id=?""",
            (appointment_id,),
        ).fetchone()
        return dict(row) if row else None


def user_appointments(telegram_id: int, limit: int = 10) -> list[dict[str, Any]]:
    with db_connect() as conn:
        return rows_to_dicts(
            conn.execute(
                """SELECT a.*, s.name AS doctor_name, s.specialty AS doctor_specialty
                   FROM appointments a LEFT JOIN staff s ON s.id=a.doctor_id
                   WHERE a.telegram_id=? ORDER BY a.appt_date DESC, a.appt_time DESC LIMIT ?""",
                (telegram_id, limit),
            ).fetchall()
        )


def cancel_user_appointment(appointment_id: int, telegram_id: int) -> bool:
    with db_connect() as conn:
        cursor = conn.execute(
            "UPDATE appointments SET status='cancelled' WHERE id=? AND telegram_id=? AND status IN ('pending','confirmed')",
            (appointment_id, telegram_id),
        )
        return cursor.rowcount > 0


def admin_appointments(day_text: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    sql = """SELECT a.*, s.name AS doctor_name, s.specialty AS doctor_specialty
             FROM appointments a LEFT JOIN staff s ON s.id=a.doctor_id"""
    args: list[Any] = []
    if day_text:
        sql += " WHERE a.appt_date=?"
        args.append(day_text)
    else:
        sql += " WHERE a.status IN ('pending','confirmed') AND a.appt_date >= ?"
        args.append(now_local().date().isoformat())
    sql += " ORDER BY a.appt_date, a.appt_time LIMIT ?"
    args.append(limit)
    with db_connect() as conn:
        return rows_to_dicts(conn.execute(sql, args).fetchall())


def change_appointment_status(appointment_id: int, status: str) -> dict[str, Any] | None:
    if status not in {"confirmed", "completed", "cancelled", "no_show", "pending"}:
        raise ValueError("Noto'g'ri holat.")
    with db_connect() as conn:
        conn.execute("UPDATE appointments SET status=? WHERE id=?", (status, appointment_id))
    return get_appointment(appointment_id)


def status_label(status: str) -> str:
    return {
        "pending": "⏳ Kutilmoqda",
        "confirmed": "✅ Tasdiqlangan",
        "completed": "🏁 Yakunlangan",
        "cancelled": "❌ Bekor qilingan",
        "no_show": "⚠️ Kelmagan",
    }.get(status, status)


def fmt_appointment(item: dict[str, Any]) -> str:
    doctor = item.get("doctor_name") or "Shifokor"
    specialty = item.get("doctor_specialty") or ""
    return (
        f"🗓 <b>{html.escape(item['appt_date'])} | {html.escape(item['appt_time'])}</b>\n"
        f"👨‍⚕️ {html.escape(doctor)} {('— ' + html.escape(specialty)) if specialty else ''}\n"
        f"👤 {html.escape(item['full_name'])}\n"
        f"📞 {html.escape(item['phone'])}\n"
        f"Holati: {status_label(item['status'])}"
    )


# ---------------------------- Telegram Mini App auth -------------------------

def verify_init_data(init_data: str) -> dict[str, Any] | None:
    if not BOT_TOKEN or not init_data:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True)
        data = dict(pairs)
        received_hash = data.pop("hash", None)
        if not received_hash:
            return None
        data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
        secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated_hash, received_hash):
            return None
        auth_date = int(data.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > 60 * 60 * 24:
            return None
        user_json = data.get("user")
        if not user_json:
            return None
        user = json.loads(user_json)
        if not isinstance(user, dict) or not user.get("id"):
            return None
        return user
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def get_webapp_user(request: Request) -> dict[str, Any]:
    init_data = request.headers.get("X-Telegram-Init-Data", "")
    user = verify_init_data(init_data)
    if not user:
        raise HTTPException(status_code=401, detail="Telegram sessiyasi tasdiqlanmadi. Mini App'ni bot ichidan qayta oching.")
    return user


def require_admin(user: dict[str, Any]) -> None:
    try:
        uid = int(user.get("id", 0))
    except (ValueError, TypeError):
        uid = 0
    if uid not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Bu bo'lim faqat administrator uchun.")


# ----------------------------- Telegram keyboard ----------------------------

def main_keyboard() -> ReplyKeyboardMarkup:
    # A regular reply-keyboard button is used here on purpose. The text handler
    # responds with an inline Web App button, which carries Telegram initData.
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton("🗓 Navbat olish"), KeyboardButton("📱 Mini App")],
            [KeyboardButton("📋 Mening navbatlarim"), KeyboardButton("👨‍⚕️ Shifokorlar")],
            [KeyboardButton("👩‍⚕️ Hamshiralar"), KeyboardButton("🩺 Xizmatlar")],
            [KeyboardButton("📍 Manzil va aloqa"), KeyboardButton("ℹ️ Yordam")],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def booking_date_keyboard(doctor_id: int) -> InlineKeyboardMarkup:
    buttons: list[list[InlineKeyboardButton]] = []
    cursor = now_local().date()
    for offset in range(14):
        day = cursor + timedelta(days=offset)
        if not is_open_day(day):
            continue
        if get_available_slots(doctor_id, day.isoformat()):
            label = day.strftime("%d.%m")
            if day == now_local().date():
                label += " · Bugun"
            buttons.append([InlineKeyboardButton(label, callback_data=f"bookdate:{day.isoformat()}")])
    buttons.append([InlineKeyboardButton("✖️ Bekor qilish", callback_data="bookcancel")])
    return InlineKeyboardMarkup(buttons)


def booking_time_keyboard(doctor_id: int, day_text: str) -> InlineKeyboardMarkup:
    slots = get_available_slots(doctor_id, day_text)
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(slots), 3):
        rows.append([InlineKeyboardButton(t, callback_data=f"booktime:{t}") for t in slots[i:i + 3]])
    rows.append([InlineKeyboardButton("⬅️ Sanani qayta tanlash", callback_data="bookbackdate")])
    rows.append([InlineKeyboardButton("✖️ Bekor qilish", callback_data="bookcancel")])
    return InlineKeyboardMarkup(rows)


def get_status_keyboard(item: dict[str, Any]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[
            InlineKeyboardButton("✅ Tasdiqlash", callback_data=f"admin:confirmed:{item['id']}"),
            InlineKeyboardButton("❌ Bekor", callback_data=f"admin:cancelled:{item['id']}"),
        ]]
    )


# -------------------------------- Bot handlers -------------------------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("booking", None)
    user = update.effective_user
    greeting = html.escape(user.first_name if user else "do'stimiz")
    app_note = "Pastdagi <b>Mini App</b> tugmasi orqali ham navbat olishingiz mumkin." if WEBAPP_URL else "Mini App manzili ishga tushgach avtomatik tugma paydo bo'ladi."
    await update.effective_message.reply_text(
        f"🌸 <b>BONU KLINIKA — rasmiy botiga xush kelibsiz, {greeting}!</b>\n\n"
        "Bu yerda shifokor tanlash, bo'sh vaqtlarni ko'rish va qabulga yozilish mumkin.\n\n"
        f"{app_note}\n\n"
        "🔐 Ma'lumotlaringiz faqat navbatni tashkil qilish uchun ishlatiladi. Iltimos, botga karta/parol ma'lumotlari yoki ortiqcha tibbiy hujjat yubormang.",
        reply_markup=main_keyboard(),
        parse_mode="HTML",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "ℹ️ <b>BONU klinika botidan foydalanish</b>\n\n"
        "• 🗓 Navbat olish — shifokor, sana va vaqtni tanlang.\n"
        "• 📋 Mening navbatlarim — yozilgan qabullaringizni ko'ring yoki bekor qiling.\n"
        "• 👨‍⚕️ Shifokorlar / 👩‍⚕️ Hamshiralar — jamoa haqida ma'lumot.\n"
        "• 🩺 Xizmatlar — klinika xizmatlari va narxni aniqlash tartibi.\n"
        "• 📱 Mini App — qulay mobil interfeys.\n\n"
        "Navbat avval <b>kutilmoqda</b> holatida yaratiladi. Klinikadan tasdiq kelgach, holati yangilanadi.",
        parse_mode="HTML",
        reply_markup=main_keyboard(),
    )


async def start_booking(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    doctors = get_staff("doctor")
    if not doctors:
        await update.effective_message.reply_text("Hozircha faol shifokorlar ro'yxati mavjud emas. Administrator bilan bog'laning.")
        return
    context.user_data["booking"] = {"stage": "doctor"}
    rows = [[InlineKeyboardButton(f"{d['name']} · {d['specialty']}", callback_data=f"bookdoc:{d['id']}")] for d in doctors]
    rows.append([InlineKeyboardButton("✖️ Bekor qilish", callback_data="bookcancel")])
    await update.effective_message.reply_text("👨‍⚕️ Qaysi shifokor qabuliga yozilmoqchisiz?", reply_markup=InlineKeyboardMarkup(rows))


async def show_staff(update: Update, role: str) -> None:
    people = get_staff(role)
    if role == "doctor":
        title = "👨‍⚕️ <b>Shifokorlar</b>"
    else:
        title = "👩‍⚕️ <b>Hamshiralar</b>"
    if not people:
        body = "Hozircha ro'yxat bo'sh."
    else:
        body = "\n\n".join(
            f"<b>{html.escape(p['name'])}</b>\n{html.escape(p['specialty'])}\n{html.escape(p['bio'])}"
            for p in people
        )
    note = "\n\n<i>Eslatma: namunaviy yozuvlar admin tomonidan haqiqiy xodimlar bilan almashtirilishi kerak.</i>" if any("namuna" in p["name"].lower() for p in people) else ""
    await update.effective_message.reply_text(f"{title}\n\n{body}{note}", parse_mode="HTML", reply_markup=main_keyboard())


async def show_services(update: Update) -> None:
    services = get_services()
    body = "\n\n".join(
        f"<b>{html.escape(s['name'])}</b>\n{html.escape(s['description'])}\n💳 {html.escape(s['price_text'])}"
        for s in services
    ) or "Hozircha xizmatlar ro'yxati mavjud emas."
    await update.effective_message.reply_text(f"🩺 <b>BONU klinika xizmatlari</b>\n\n{body}", parse_mode="HTML", reply_markup=main_keyboard())


async def cmd_doctors(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_staff(update, "doctor")


async def cmd_nurses(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_staff(update, "nurse")


async def cmd_services(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_services(update)


async def cmd_contacts(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_contacts(update)


async def show_contacts(update: Update) -> None:
    await update.effective_message.reply_text(
        "📍 <b>BONU klinika — aloqa</b>\n\n"
        f"Manzil: {html.escape(CLINIC_ADDRESS)}\n"
        f"Telefon: {html.escape(CLINIC_PHONE)}\n"
        f"Ish vaqti: {html.escape(CLINIC_HOURS)}\n\n"
        "Aniq manzil yoki telefon raqami ko'rsatilmagan bo'lsa, klinika administratori bilan bot orqali bog'laning.",
        parse_mode="HTML",
        reply_markup=main_keyboard(),
    )


async def show_my_appointments(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    items = user_appointments(user.id if user else 0)
    if not items:
        await update.effective_message.reply_text("Sizda hozircha navbatlar yo'q. 🗓 Navbat olish tugmasini bosing.", reply_markup=main_keyboard())
        return
    for item in items:
        markup = None
        if item["status"] in ("pending", "confirmed"):
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("Navbatni bekor qilish", callback_data=f"mycancel:{item['id']}")]])
        await update.effective_message.reply_text(fmt_appointment(item), parse_mode="HTML", reply_markup=markup)


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        await update.effective_message.reply_text("⛔ Bu buyruq faqat administrator uchun.")
        return
    buttons = [[InlineKeyboardButton("📅 Bugungi navbatlar", callback_data="admin:today")],
               [InlineKeyboardButton("🕒 Kutilayotgan navbatlar", callback_data="admin:pending")],
               [InlineKeyboardButton("📤 CSV hisobot", callback_data="admin:export")]]
    if WEBAPP_URL.startswith("https://"):
        buttons.insert(0, [InlineKeyboardButton("📊 Admin Mini App", web_app=WebAppInfo(url=WEBAPP_URL))])
    await update.effective_message.reply_text("🔐 <b>BONU klinika — administrator paneli</b>", parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons))


async def send_admin_appointment_list(message: Any, items: list[dict[str, Any]], title: str) -> None:
    await message.reply_text(title, parse_mode="HTML")
    if not items:
        await message.reply_text("Navbat topilmadi.")
        return
    for item in items[:50]:
        await message.reply_text(fmt_appointment(item), parse_mode="HTML", reply_markup=get_status_keyboard(item) if item["status"] in ("pending", "confirmed") else None)


async def export_csv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if not user or user.id not in ADMIN_IDS:
        return
    items = admin_appointments(None, 500)
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Telegram ID", "Ism", "Telefon", "Shifokor", "Mutaxassislik", "Sana", "Vaqt", "Holat", "Izoh"])
    for item in items:
        writer.writerow([item["id"], item["telegram_id"], item["full_name"], item["phone"], item.get("doctor_name"), item.get("doctor_specialty"), item["appt_date"], item["appt_time"], item["status"], item["complaint"]])
    file = BytesIO(output.getvalue().encode("utf-8-sig"))
    file.name = f"bonu_navbatlar_{now_local().date().isoformat()}.csv"
    await update.effective_message.reply_document(document=InputFile(file), caption="📤 BONU klinika navbatlari hisoboti")


async def send_admin_new_appointment(item: dict[str, Any]) -> None:
    if not telegram_app:
        return
    text = "🆕 <b>Yangi navbat so'rovi</b>\n\n" + fmt_appointment(item)
    for admin_id in ADMIN_IDS:
        try:
            await telegram_app.bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML", reply_markup=get_status_keyboard(item))
        except Exception:
            log.exception("Admin %s ga yangi navbat xabari yuborilmadi", admin_id)


async def notify_admin_cancellation(item: dict[str, Any]) -> None:
    if not telegram_app or not item:
        return
    text = "🚫 <b>Bemor navbatni bekor qildi</b>\n\n" + fmt_appointment(item)
    for admin_id in ADMIN_IDS:
        try:
            await telegram_app.bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
        except Exception:
            log.exception("Admin %s ga bekor qilingan navbat xabari yuborilmadi", admin_id)


async def notify_user_status(item: dict[str, Any]) -> None:
    if not telegram_app or not item:
        return
    try:
        await telegram_app.bot.send_message(
            chat_id=item["telegram_id"],
            text=f"📢 Navbatingiz holati yangilandi:\n\n{fmt_appointment(item)}",
            parse_mode="HTML",
        )
    except Exception:
        log.exception("Foydalanuvchiga status xabari yuborilmadi")


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()
    data = query.data or ""
    user = update.effective_user
    booking = context.user_data.get("booking", {})

    if data == "bookcancel":
        context.user_data.pop("booking", None)
        await query.edit_message_text("Navbat olish bekor qilindi. Kerak bo'lsa, boshidan boshlashingiz mumkin.")
        return
    if data.startswith("bookdoc:"):
        try:
            doctor_id = int(data.split(":", 1)[1])
        except ValueError:
            await query.edit_message_text("Shifokor tanlovida xatolik. Qayta urinib ko'ring.")
            return
        doctor = get_staff_by_id(doctor_id)
        if not doctor or doctor["role"] != "doctor":
            await query.edit_message_text("Bu shifokor hozir faol emas. /book orqali qayta tanlang.")
            return
        context.user_data["booking"] = {"stage": "date", "doctor_id": doctor_id}
        await query.edit_message_text(
            f"👨‍⚕️ {html.escape(doctor['name'])}\n📅 Qabul sanasini tanlang:",
            parse_mode="HTML",
            reply_markup=booking_date_keyboard(doctor_id),
        )
        return
    if data.startswith("bookdate:"):
        if not booking or "doctor_id" not in booking:
            await query.edit_message_text("Avval shifokorni tanlang: /book")
            return
        day_text = data.split(":", 1)[1]
        slots = get_available_slots(int(booking["doctor_id"]), day_text)
        if not slots:
            await query.edit_message_text("Bu sana uchun bo'sh vaqt qolmagan. Boshqa sanani tanlang.", reply_markup=booking_date_keyboard(int(booking["doctor_id"])))
            return
        booking.update({"stage": "time", "appt_date": day_text})
        context.user_data["booking"] = booking
        await query.edit_message_text(f"⏰ {day_text} sanasi uchun bo'sh vaqtni tanlang:", reply_markup=booking_time_keyboard(int(booking["doctor_id"]), day_text))
        return
    if data == "bookbackdate":
        if not booking or "doctor_id" not in booking:
            await query.edit_message_text("Navbatni /book orqali qayta boshlang.")
            return
        booking["stage"] = "date"
        context.user_data["booking"] = booking
        await query.edit_message_text("📅 Qabul sanasini tanlang:", reply_markup=booking_date_keyboard(int(booking["doctor_id"])))
        return
    if data.startswith("booktime:"):
        if not booking or booking.get("stage") != "time":
            await query.edit_message_text("Navbat jarayoni eskirgan. /book orqali qayta boshlang.")
            return
        booking["appt_time"] = data.split(":", 1)[1]
        booking["stage"] = "name"
        context.user_data["booking"] = booking
        await query.edit_message_text("👤 Ism-familiyangizni kiriting:")
        return
    if data == "skipcomplaint":
        if not booking or booking.get("stage") != "complaint":
            return
        booking["complaint"] = ""
        booking["stage"] = "confirm"
        context.user_data["booking"] = booking
        await send_booking_confirmation(query, booking)
        return
    if data == "bookconfirm":
        if not booking or booking.get("stage") != "confirm" or not user:
            await query.edit_message_text("Navbat ma'lumotlari topilmadi. /book orqali qayta boshlang.")
            return
        try:
            appointment_id = create_appointment(
                telegram_id=user.id,
                username=user.username or "",
                full_name=booking["full_name"],
                phone=booking["phone"],
                doctor_id=int(booking["doctor_id"]),
                appt_date=booking["appt_date"],
                appt_time=booking["appt_time"],
                complaint=booking.get("complaint", ""),
                source="telegram",
            )
        except ValueError as exc:
            appointment_id = None
            reason = str(exc)
        else:
            reason = "Bu vaqt boshqa bemor tomonidan band qilindi. Boshqa vaqt tanlang."
        context.user_data.pop("booking", None)
        if appointment_id:
            item = get_appointment(appointment_id)
            await query.edit_message_text("✅ So'rovingiz qabul qilindi! Navbatingiz klinika tasdig'ini kutmoqda.")
            await query.message.reply_text(fmt_appointment(item), parse_mode="HTML", reply_markup=main_keyboard())
            await send_admin_new_appointment(item)
        else:
            await query.edit_message_text(f"⚠️ {html.escape(reason)}\nNavbatni /book orqali qayta boshlang.", parse_mode="HTML")
        return
    if data.startswith("mycancel:"):
        if not user:
            return
        try:
            appointment_id = int(data.split(":", 1)[1])
        except ValueError:
            return
        ok = cancel_user_appointment(appointment_id, user.id)
        await query.edit_message_text("✅ Navbat bekor qilindi." if ok else "Bu navbatni bekor qilib bo'lmadi. U allaqachon o'zgargan bo'lishi mumkin.")
        if ok:
            await notify_admin_cancellation(get_appointment(appointment_id))
        return
    if data.startswith("admin:"):
        if not user or user.id not in ADMIN_IDS:
            await query.message.reply_text("⛔ Bu bo'lim faqat administrator uchun.")
            return
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        if action == "today":
            await send_admin_appointment_list(query.message, admin_appointments(now_local().date().isoformat()), "📅 <b>Bugungi navbatlar</b>")
        elif action == "pending":
            with db_connect() as conn:
                items = rows_to_dicts(conn.execute(
                    """SELECT a.*, s.name AS doctor_name, s.specialty AS doctor_specialty FROM appointments a
                       LEFT JOIN staff s ON s.id=a.doctor_id WHERE a.status='pending' ORDER BY a.appt_date, a.appt_time LIMIT 50"""
                ).fetchall())
            await send_admin_appointment_list(query.message, items, "🕒 <b>Kutilayotgan navbatlar</b>")
        elif action == "export":
            await export_csv(update, context)
        elif action in {"confirmed", "completed", "cancelled", "no_show", "pending"} and len(parts) == 3:
            try:
                appt_id = int(parts[2])
                item = change_appointment_status(appt_id, action)
            except (ValueError, TypeError):
                item = None
            if item:
                await query.edit_message_reply_markup(reply_markup=None)
                await query.message.reply_text(f"✅ Navbat #{appt_id}: {status_label(action)}")
                await notify_user_status(item)
            else:
                await query.message.reply_text("Navbat topilmadi.")
        return


async def send_booking_confirmation(query: Any, booking: dict[str, Any]) -> None:
    doctor = get_staff_by_id(int(booking["doctor_id"])) or {"name": "Shifokor", "specialty": ""}
    body = (
        "📋 <b>Navbat ma'lumotlarini tekshiring</b>\n\n"
        f"👨‍⚕️ {html.escape(doctor['name'])} — {html.escape(doctor['specialty'])}\n"
        f"📅 {html.escape(booking['appt_date'])} | {html.escape(booking['appt_time'])}\n"
        f"👤 {html.escape(booking['full_name'])}\n"
        f"📞 {html.escape(booking['phone'])}\n"
        f"📝 {html.escape(booking.get('complaint') or 'Ko\'rsatilmagan')}\n\n"
        "Tasdiqlasangiz, navbat klinika tasdig'iga yuboriladi."
    )
    await query.edit_message_text(
        body,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Tasdiqlash", callback_data="bookconfirm")],
            [InlineKeyboardButton("✖️ Bekor qilish", callback_data="bookcancel")],
        ]),
    )


async def contact_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    booking = context.user_data.get("booking")
    if booking and booking.get("stage") == "phone" and update.message and update.message.contact:
        contact = update.message.contact
        if update.effective_user and contact.user_id not in (None, update.effective_user.id):
            await update.message.reply_text("Iltimos, o'zingizning telefon raqamingizni yuboring yoki matn ko'rinishida kiriting.")
            return
        booking["phone"] = contact.phone_number
        booking["stage"] = "complaint"
        context.user_data["booking"] = booking
        await update.message.reply_text(
            "📝 Qabul sababi yoki qisqa izohni yozing (ixtiyoriy). Tashxis yoki maxfiy tibbiy hujjat yubormang.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("O'tkazib yuborish", callback_data="skipcomplaint")]]),
        )
    else:
        await update.message.reply_text("Telefon raqamini faqat navbat olish jarayonida yuborishingiz mumkin.")


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    text_value = (update.message.text or "").strip()
    booking = context.user_data.get("booking")
    if booking and text_value == "Bekor qilish":
        context.user_data.pop("booking", None)
        await update.message.reply_text("Navbat olish bekor qilindi.", reply_markup=main_keyboard())
        return
    menu_texts = {"🗓 Navbat olish", "📋 Mening navbatlarim", "👨‍⚕️ Shifokorlar", "👩‍⚕️ Hamshiralar", "🩺 Xizmatlar", "📍 Manzil va aloqa", "📱 Mini App", "ℹ️ Yordam"}
    if booking and text_value in menu_texts:
        context.user_data.pop("booking", None)
        booking = None
    if booking:
        stage = booking.get("stage")
        if stage == "name":
            if len(text_value) < 3 or len(text_value) > 100:
                await update.message.reply_text("Ism-familiyani to'liq kiriting (3–100 belgi).")
                return
            booking["full_name"] = text_value
            booking["stage"] = "phone"
            context.user_data["booking"] = booking
            phone_keyboard = ReplyKeyboardMarkup(
                [[KeyboardButton("📲 Telefon raqamni yuborish", request_contact=True)], [KeyboardButton("Bekor qilish")]],
                resize_keyboard=True,
                one_time_keyboard=True,
            )
            await update.message.reply_text("📞 Telefon raqamingizni kiriting yoki pastdagi tugma orqali yuboring:", reply_markup=phone_keyboard)
            return
        if stage == "phone":
            digits = re.sub(r"\D", "", text_value)
            if len(digits) < 9 or len(digits) > 15:
                await update.message.reply_text("Telefon raqami noto'g'ri. Masalan: +998901234567")
                return
            booking["phone"] = text_value
            booking["stage"] = "complaint"
            context.user_data["booking"] = booking
            await update.message.reply_text(
                "📝 Qabul sababi yoki qisqa izohni yozing (ixtiyoriy). Tashxis yoki maxfiy tibbiy hujjat yubormang.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("O'tkazib yuborish", callback_data="skipcomplaint")]]),
            )
            return
        if stage == "complaint":
            booking["complaint"] = text_value[:500]
            booking["stage"] = "confirm"
            context.user_data["booking"] = booking
            await update.message.reply_text("Ma'lumotlarni tekshirish:", reply_markup=ReplyKeyboardRemove())
            # Reuse a tiny adapter with the same edit_message_text interface.
            class MessageAdapter:
                def __init__(self, message: Any):
                    self.message = message
                async def edit_message_text(self, *args: Any, **kwargs: Any) -> None:
                    await self.message.reply_text(*args, **kwargs)
            await send_booking_confirmation(MessageAdapter(update.message), booking)
            return

    if text_value == "Bekor qilish":
        context.user_data.pop("booking", None)
        await update.message.reply_text("Jarayon bekor qilindi.", reply_markup=main_keyboard())
    elif text_value in ("🗓 Navbat olish", "/book"):
        await start_booking(update, context)
    elif text_value in ("📋 Mening navbatlarim", "/my"):
        await show_my_appointments(update, context)
    elif text_value in ("👨‍⚕️ Shifokorlar", "/doctors"):
        await show_staff(update, "doctor")
    elif text_value in ("👩‍⚕️ Hamshiralar", "/nurses"):
        await show_staff(update, "nurse")
    elif text_value in ("🩺 Xizmatlar", "/services"):
        await show_services(update)
    elif text_value in ("📍 Manzil va aloqa", "/contacts"):
        await show_contacts(update)
    elif text_value in ("ℹ️ Yordam", "/help"):
        await cmd_help(update, context)
    elif text_value == "📱 Mini App":
        if WEBAPP_URL.startswith("https://"):
            await update.message.reply_text(
                "📱 BONU klinika Mini App:",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Mini App'ni ochish", web_app=WebAppInfo(url=WEBAPP_URL))]]),
            )
        else:
            await update.message.reply_text("Mini App manzili topilmadi. Render'dagi RENDER_EXTERNAL_URL sozlamasini tekshiring.")
    else:
        await update.message.reply_text("Kerakli bo'limni pastdagi menyudan tanlang yoki /help buyrug'ini bosing.", reply_markup=main_keyboard())


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("Telegram update xatosi", exc_info=context.error)


def build_telegram_application(token: str) -> Application:
    application = Application.builder().token(token).build()
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("book", start_booking))
    application.add_handler(CommandHandler("my", show_my_appointments))
    application.add_handler(CommandHandler("doctors", cmd_doctors))
    application.add_handler(CommandHandler("nurses", cmd_nurses))
    application.add_handler(CommandHandler("services", cmd_services))
    application.add_handler(CommandHandler("contacts", cmd_contacts))
    application.add_handler(CommandHandler("admin", cmd_admin))
    application.add_handler(CommandHandler("export", export_csv))
    application.add_handler(CallbackQueryHandler(callback_router))
    application.add_handler(MessageHandler(filters.CONTACT, contact_router))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    application.add_error_handler(error_handler)
    return application


# -------------------------------- Mini App UI -------------------------------
MINI_APP_HTML = r'''<!DOCTYPE html>
<html lang="uz">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no">
<meta name="theme-color" content="#0d766e"><title>BONU Klinika</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{--bg:#f3f7f7;--card:#fff;--ink:#173b3a;--muted:#6d8582;--brand:#087e76;--brand2:#12a594;--line:#e2ecea;--danger:#c74747;--shadow:0 10px 28px rgba(13,74,69,.08)}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}button,input,select,textarea{font:inherit}button{cursor:pointer}.wrap{max-width:720px;margin:auto;padding:16px 15px 36px}.hero{position:relative;overflow:hidden;padding:24px 21px;border-radius:24px;color:#fff;background:linear-gradient(130deg,#075e5b,#0b9486 68%,#35b49e);box-shadow:var(--shadow)}.hero:after{content:"✚";position:absolute;right:20px;top:8px;font-size:100px;opacity:.12;font-weight:900}.brand{font-size:12px;letter-spacing:2px;font-weight:800;opacity:.86}.hero h1{font-size:27px;margin:11px 0 7px;line-height:1.12}.hero p{margin:0;font-size:13px;opacity:.9;max-width:78%;line-height:1.5}.pill{display:inline-flex;margin-top:17px;padding:7px 11px;border-radius:99px;background:#ffffff24;font-size:11px;font-weight:700}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:14px 0}.quick{border:1px solid var(--line);background:var(--card);border-radius:17px;padding:15px;text-align:left;color:var(--ink);box-shadow:var(--shadow);min-height:89px}.quick .ico{font-size:22px;display:block;margin-bottom:8px}.quick b{font-size:13px}.quick small{display:block;color:var(--muted);font-size:11px;margin-top:4px}.tabs{display:flex;gap:7px;overflow-x:auto;padding:3px 0 12px;scrollbar-width:none}.tabs button{white-space:nowrap;border:1px solid var(--line);background:#fff;color:var(--muted);border-radius:99px;padding:9px 13px;font-size:12px;font-weight:700}.tabs button.active{background:var(--brand);border-color:var(--brand);color:#fff}.panel{display:none}.panel.active{display:block}.section-title{font-size:18px;margin:10px 0 4px}.sub{font-size:12px;color:var(--muted);margin:0 0 14px;line-height:1.5}.card{background:var(--card);border:1px solid var(--line);border-radius:18px;padding:16px;margin:10px 0;box-shadow:var(--shadow)}.field{margin:12px 0}.field label{display:block;font-size:12px;font-weight:750;margin:0 0 7px}.field input,.field select,.field textarea{width:100%;border:1px solid #d9e7e4;border-radius:12px;padding:12px 13px;background:#fbfdfd;color:var(--ink);outline:none}.field textarea{min-height:78px;resize:vertical}.field input:focus,.field select:focus,.field textarea:focus{border-color:var(--brand)}.btn{display:inline-flex;align-items:center;justify-content:center;border:0;border-radius:13px;background:var(--brand);color:#fff;padding:13px 16px;font-weight:800;width:100%;margin-top:8px}.btn.secondary{background:#eaf4f2;color:var(--brand)}.btn.danger{background:#fff0f0;color:var(--danger)}.btn:disabled{opacity:.45;cursor:not-allowed}.staff{display:flex;gap:12px;align-items:flex-start}.avatar{width:44px;height:44px;border-radius:14px;background:#e2f4ef;color:var(--brand);display:grid;place-items:center;font-size:21px;flex:none}.staff h3{font-size:14px;margin:1px 0 4px}.staff p{font-size:12px;color:var(--muted);margin:0;line-height:1.5}.tag{display:inline-block;margin-top:7px;font-size:10px;font-weight:800;color:var(--brand);background:#e9f6f3;border-radius:20px;padding:5px 8px}.price{font-size:12px;color:var(--brand);font-weight:800;margin-top:9px}.appointment h3{font-size:14px;margin:0 0 8px}.appointment p{font-size:12px;color:var(--muted);margin:5px 0}.status{font-size:11px;font-weight:800}.notice{padding:12px 13px;border-radius:13px;background:#fff8e8;color:#765b1d;font-size:12px;line-height:1.5;margin:12px 0}.success{background:#e9f8f0;color:#176b49}.error{background:#fff0f0;color:#a62d2d}.empty{text-align:center;padding:26px 10px;color:var(--muted);font-size:13px}.admin-title{font-size:13px;font-weight:850;margin:20px 0 8px}.foot{text-align:center;color:#9aabaa;font-size:10px;padding:20px 0 5px}.spinner{display:none;text-align:center;color:var(--muted);padding:12px;font-size:12px}@media(min-width:600px){.wrap{padding-top:24px}.hero{padding:30px}.hero h1{font-size:33px}}
</style></head>
<body><main class="wrap">
<header class="hero"><div class="brand">BONU CLINIC · SOG'LIQ MARKAZI</div><h1>Sog'lig'ingiz —<br>bizning e'tiborimizda</h1><p>Qabulga qulay yoziling, shifokorlar bilan tanishing va navbatlaringizni boshqaring.</p><span class="pill">✦ Ishonchli xizmat · Qulay navbat</span></header>
<div class="card" id="clinicInfo" style="font-size:12px;line-height:1.7"><b>📍 Klinika ma'lumotlari</b><br>Manzil va aloqa yuklanmoqda…</div>
<div class="grid"><button class="quick" onclick="showTab('booking')"><span class="ico">🗓️</span><b>Navbat olish</b><small>Shifokor va vaqtni tanlang</small></button><button class="quick" onclick="showTab('mine')"><span class="ico">📋</span><b>Mening navbatlarim</b><small>Qabul holatini kuzating</small></button></div>
<nav class="tabs"><button class="active" data-tab="booking" onclick="showTab('booking')">Navbat olish</button><button data-tab="staff" onclick="showTab('staff')">Jamoa</button><button data-tab="services" onclick="showTab('services')">Xizmatlar</button><button data-tab="mine" onclick="showTab('mine')">Navbatlarim</button><button id="adminTab" data-tab="admin" onclick="showTab('admin')" style="display:none">Admin</button></nav>
<section id="booking" class="panel active"><h2 class="section-title">Qabulga yozilish</h2><p class="sub">Ma'lumotlarni kiriting. So'rov klinika administratori tasdiqlagandan keyin navbat tasdiqlanadi.</p><div class="card">
<div class="field"><label>Shifokor</label><select id="doctor"><option value="">Shifokorni tanlang</option></select></div>
<div class="field"><label>Qabul sanasi</label><select id="apptDate" disabled><option value="">Avval shifokorni tanlang</option></select></div>
<div class="field"><label>Bo'sh vaqt</label><select id="apptTime" disabled><option value="">Avval sanani tanlang</option></select></div>
<div class="field"><label>Ism-familiya</label><input id="fullName" maxlength="100" placeholder="Masalan: Ali Valiyev" autocomplete="name"></div>
<div class="field"><label>Telefon raqami</label><input id="phone" maxlength="20" type="tel" placeholder="+998 90 123 45 67" autocomplete="tel"></div>
<div class="field"><label>Izoh (ixtiyoriy)</label><textarea id="complaint" maxlength="500" placeholder="Qabul sababi haqida qisqacha. Tashxis yoki maxfiy hujjat yubormang."></textarea></div>
<button class="btn" id="bookBtn" onclick="bookAppointment()">Navbat so'rovini yuborish</button><div id="bookMessage"></div></div></section>
<section id="staff" class="panel"><h2 class="section-title">Bizning jamoa</h2><p class="sub">BONU klinika mutaxassislari bilan tanishing.</p><div id="staffList"></div></section>
<section id="services" class="panel"><h2 class="section-title">Xizmatlar</h2><p class="sub">Xizmat narxlari klinika tomonidan tasdiqlanadi.</p><div id="servicesList"></div></section>
<section id="mine" class="panel"><h2 class="section-title">Mening navbatlarim</h2><p class="sub">Qabul so'rovlari va ularning holati.</p><div id="mineList"><div class="empty">Yuklanmoqda…</div></div><button class="btn secondary" onclick="loadMine()">Yangilash</button></section>
<section id="admin" class="panel"><h2 class="section-title">Administrator paneli</h2><p class="sub">Navbatlarni tasdiqlash va xodimlar ro'yxatini boshqarish.</p><div class="admin-title">Navbatlar</div><div id="adminAppointments"></div><button class="btn secondary" onclick="loadAdmin()">Ro'yxatni yangilash</button>
<div class="admin-title">Yangi xodim qo'shish</div><div class="card"><div class="field"><label>Ism-familiya</label><input id="staffName" maxlength="100" placeholder="Xodim ism-familiyasi"></div><div class="field"><label>Lavozim</label><select id="staffRole"><option value="doctor">Shifokor</option><option value="nurse">Hamshira</option></select></div><div class="field"><label>Mutaxassislik</label><input id="staffSpecialty" maxlength="100" placeholder="Masalan: Terapevt"></div><div class="field"><label>Qisqa ma'lumot</label><textarea id="staffBio" maxlength="300" placeholder="Tajriba yoki xizmat yo'nalishi"></textarea></div><button class="btn" onclick="addStaff()">Xodimni saqlash</button><div id="staffMessage"></div></div>
<div class="admin-title">Faol xodimlar</div><div id="adminStaff"></div></section>
<div class="notice">🔒 Shaxsiy ma'lumotlaringiz navbatni tashkil qilish uchun ishlatiladi. Bot orqali karta raqami, parol yoki ortiqcha tibbiy ma'lumot yubormang. Shoshilinch holatda tez yordamga murojaat qiling.</div>
<div class="foot">BONU KLINIKA · Sog'lig'ingiz biz uchun muhim</div><div class="spinner" id="loading">Ma'lumotlar yuklanmoqda…</div>
</main>
<script>
const tg=window.Telegram?.WebApp; if(tg){tg.ready();tg.expand();}
const initData=tg?.initData||''; let boot=null;
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(path,opts={}){const headers={'Content-Type':'application/json','X-Telegram-Init-Data':initData,...(opts.headers||{})};const r=await fetch(path,{...opts,headers});let data={};try{data=await r.json()}catch(e){}if(!r.ok)throw new Error(data.detail||'Server bilan bog\'lanishda xatolik.');return data;}
function showMsg(id,text,type='notice'){const el=$(id);el.innerHTML=text?`<div class="notice ${type}">${esc(text)}</div>`:'';}
function showTab(id){document.querySelectorAll('.panel').forEach(p=>p.classList.toggle('active',p.id===id));document.querySelectorAll('.tabs button').forEach(b=>b.classList.toggle('active',b.dataset.tab===id));if(id==='mine')loadMine();if(id==='admin')loadAdmin();if(tg)tg.HapticFeedback?.selectionChanged();}
function dateLabel(s){const [y,m,d]=s.split('-');return `${d}.${m}.${y}`;}
async function loadSlots(){const doctor=$('doctor').value,day=$('apptDate').value;const t=$('apptTime');t.innerHTML='<option value="">Vaqtni tanlang</option>';t.disabled=true;if(!doctor||!day)return;try{const data=await api(`/api/slots?doctor_id=${encodeURIComponent(doctor)}&date=${encodeURIComponent(day)}`);data.slots.forEach(x=>{const o=document.createElement('option');o.value=x;o.textContent=x;t.appendChild(o)});t.disabled=false;if(!data.slots.length)t.innerHTML='<option value="">Bo\'sh vaqt qolmagan</option>';}catch(e){showMsg('bookMessage',e.message,'error');}}
function renderBase(){const docs=boot.staff.filter(s=>s.role==='doctor'),dates=boot.dates;$('clinicInfo').innerHTML=`<b>📍 ${esc(boot.clinic.name)}</b><br>Manzil: ${esc(boot.clinic.address)}<br>Telefon: ${esc(boot.clinic.phone)}<br>🕒 ${esc(boot.clinic.hours)}`;$('doctor').innerHTML='<option value="">Shifokorni tanlang</option>'+docs.map(d=>`<option value="${d.id}">${esc(d.name)} · ${esc(d.specialty)}</option>`).join('');$('apptDate').innerHTML='<option value="">Sanani tanlang</option>'+dates.map(d=>`<option value="${d}">${dateLabel(d)}</option>`).join('');$('doctor').onchange=()=>{$('apptDate').disabled=!$('doctor').value;$('apptTime').disabled=true;loadSlots()};$('apptDate').onchange=loadSlots;
const groups=[['doctor','👨‍⚕️ Shifokor'],['nurse','👩‍⚕️ Hamshira']];$('staffList').innerHTML=groups.map(([role,label])=>`<h3 class="section-title">${label}</h3>`+boot.staff.filter(s=>s.role===role).map(s=>`<div class="card staff"><div class="avatar">${role==='doctor'?'✚':'♡'}</div><div><h3>${esc(s.name)}</h3><p><b>${esc(s.specialty)}</b><br>${esc(s.bio)}</p>${s.name.toLowerCase().includes('namuna')?'<span class="tag">NAMUNAVIY MA\'LUMOT</span>':''}</div></div>`).join('')).join('');
$('servicesList').innerHTML=boot.services.map(s=>`<div class="card"><h3 style="font-size:14px;margin:0 0 7px">${esc(s.name)}</h3><p class="sub" style="margin:0">${esc(s.description)}</p><div class="price">${esc(s.price_text)}</div></div>`).join('')||'<div class="empty">Xizmatlar topilmadi.</div>';
if(boot.is_admin){$('adminTab').style.display='inline-block';}}
async function bookAppointment(){const btn=$('bookBtn');btn.disabled=true;showMsg('bookMessage','');try{const payload={doctor_id:Number($('doctor').value),appt_date:$('apptDate').value,appt_time:$('apptTime').value,full_name:$('fullName').value.trim(),phone:$('phone').value.trim(),complaint:$('complaint').value.trim()};if(!payload.doctor_id||!payload.appt_date||!payload.appt_time)throw new Error('Shifokor, sana va vaqtni tanlang.');if(payload.full_name.length<3)throw new Error('Ism-familiyani to\'liq kiriting.');if(payload.phone.replace(/\D/g,'').length<9)throw new Error('Telefon raqamini to\'g\'ri kiriting.');const result=await api('/api/appointments',{method:'POST',body:JSON.stringify(payload)});showMsg('bookMessage',`Navbat so'rovi #${result.id} yuborildi. Klinikadan tasdiq xabari keladi.`,'success');$('complaint').value='';await loadMine();if(tg)tg.HapticFeedback?.notificationOccurred('success');}catch(e){showMsg('bookMessage',e.message,'error');if(tg)tg.HapticFeedback?.notificationOccurred('error');}finally{btn.disabled=false;}}
async function loadMine(){try{const data=await api('/api/my-appointments');$('mineList').innerHTML=data.items.length?data.items.map(a=>`<div class="card appointment"><h3>Qabul · ${dateLabel(a.appt_date)} · ${esc(a.appt_time)}</h3><p>👨‍⚕️ ${esc(a.doctor_name||'Shifokor')} — ${esc(a.doctor_specialty||'')}</p><p>👤 ${esc(a.full_name)} · 📞 ${esc(a.phone)}</p><p class="status">${esc(a.status_label)}</p>${['pending','confirmed'].includes(a.status)?`<button class="btn danger" onclick="cancelMine(${a.id})">Navbatni bekor qilish</button>`:''}</div>`).join(''):'<div class="empty">Hozircha navbatlaringiz yo\'q.</div>';}catch(e){$('mineList').innerHTML=`<div class="notice error">${esc(e.message)}</div>`;}}
async function cancelMine(id){if(!confirm('Ushbu navbatni bekor qilmoqchimisiz?'))return;try{await api(`/api/appointments/${id}/cancel`,{method:'POST'});await loadMine();}catch(e){alert(e.message)}}
async function loadAdmin(){if(!boot?.is_admin)return;try{const data=await api('/api/admin/appointments');$('adminAppointments').innerHTML=data.items.length?data.items.map(a=>`<div class="card appointment"><h3>#${a.id} · ${dateLabel(a.appt_date)} · ${esc(a.appt_time)}</h3><p>${esc(a.full_name)} · ${esc(a.phone)}</p><p>${esc(a.doctor_name||'')} — ${esc(a.doctor_specialty||'')}</p><p class="status">${esc(a.status_label)}</p><div class="grid"><button class="btn" onclick="setStatus(${a.id},'confirmed')">Tasdiqlash</button><button class="btn secondary" onclick="setStatus(${a.id},'completed')">Yakunlash</button><button class="btn danger" onclick="setStatus(${a.id},'cancelled')">Bekor qilish</button></div></div>`).join(''):'<div class="empty">Faol navbatlar topilmadi.</div>';$('adminStaff').innerHTML=boot.staff.map(s=>`<div class="card appointment"><h3>${esc(s.name)}</h3><p>${esc(s.role==='doctor'?'Shifokor':'Hamshira')} · ${esc(s.specialty)}</p><button class="btn danger" onclick="removeStaff(${s.id})">Faol ro\'yxatdan chiqarish</button></div>`).join('')||'<div class="empty">Xodimlar yo\'q.</div>';}catch(e){$('adminAppointments').innerHTML=`<div class="notice error">${esc(e.message)}</div>`;}}
async function setStatus(id,status){try{await api(`/api/admin/appointments/${id}`,{method:'PATCH',body:JSON.stringify({status})});await loadAdmin();}catch(e){alert(e.message)}}
async function addStaff(){try{const p={name:$('staffName').value.trim(),role:$('staffRole').value,specialty:$('staffSpecialty').value.trim(),bio:$('staffBio').value.trim()};await api('/api/admin/staff',{method:'POST',body:JSON.stringify(p)});showMsg('staffMessage','Xodim saqlandi.','success');$('staffName').value='';$('staffSpecialty').value='';$('staffBio').value='';boot=await api('/api/bootstrap');renderBase();await loadAdmin();}catch(e){showMsg('staffMessage',e.message,'error')}}
async function removeStaff(id){if(!confirm('Xodimni faol ro\'yxatdan chiqarasizmi?'))return;try{await api(`/api/admin/staff/${id}`,{method:'DELETE'});boot=await api('/api/bootstrap');renderBase();await loadAdmin();}catch(e){alert(e.message)}}
(async()=>{try{if(!initData)throw new Error('Mini App faqat Telegram ichidan ochilganda ishlaydi. Botdagi Mini App tugmasini bosing.');boot=await api('/api/bootstrap');renderBase();await loadMine();}catch(e){document.querySelector('.wrap').insertAdjacentHTML('beforeend',`<div class="notice error">${esc(e.message)}</div>`);}})();
</script></body></html>'''


# -------------------------------- FastAPI models -----------------------------
class AppointmentPayload(BaseModel):
    doctor_id: int
    appt_date: str
    appt_time: str
    full_name: str = Field(min_length=3, max_length=100)
    phone: str = Field(min_length=9, max_length=30)
    complaint: str = Field(default="", max_length=500)


class StatusPayload(BaseModel):
    status: str


class StaffPayload(BaseModel):
    name: str = Field(min_length=3, max_length=100)
    role: str
    specialty: str = Field(min_length=2, max_length=100)
    bio: str = Field(default="", max_length=300)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global telegram_app
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN topilmadi. Render → Environment bo'limida BOT_TOKEN kiriting.")
    if not ADMIN_IDS:
        raise RuntimeError("ADMIN_ID topilmadi. Render → Environment bo'limida ADMIN_ID (Telegram raqamli ID) kiriting.")
    init_db()
    telegram_app = build_telegram_application(BOT_TOKEN)
    await telegram_app.initialize()
    try:
        await telegram_app.bot.set_my_commands([
            BotCommand("start", "Botni boshlash"),
            BotCommand("book", "Navbat olish"),
            BotCommand("my", "Mening navbatlarim"),
            BotCommand("doctors", "Shifokorlar"),
            BotCommand("nurses", "Hamshiralar"),
            BotCommand("services", "Xizmatlar"),
            BotCommand("contacts", "Manzil va aloqa"),
            BotCommand("help", "Yordam"),
            BotCommand("admin", "Administrator paneli"),
        ])
        if WEBAPP_URL.startswith("https://"):
            await telegram_app.bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="BONU Mini App", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        else:
            log.warning("WEBAPP_URL aniqlanmadi; RENDER_EXTERNAL_URL yoki WEBAPP_URL sozlamasini tekshiring.")
        await telegram_app.updater.start_polling(drop_pending_updates=False)
        await telegram_app.start()
        log.info("BONU Telegram bot ishga tushdi. Mini App URL: %s", WEBAPP_URL or "yo'q")
        yield
    finally:
        try:
            if telegram_app.updater and telegram_app.updater.running:
                await telegram_app.updater.stop()
            if telegram_app.running:
                await telegram_app.stop()
            await telegram_app.shutdown()
        finally:
            telegram_app = None


app = FastAPI(title="BONU Clinic Bot", version="1.0.0", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
async def mini_app() -> HTMLResponse:
    return HTMLResponse(MINI_APP_HTML)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "BONU Clinic Bot", "timezone": TIMEZONE_NAME}


@app.get("/api/bootstrap")
async def api_bootstrap(user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    dates: list[str] = []
    for offset in range(14):
        day = now_local().date() + timedelta(days=offset)
        if is_open_day(day):
            dates.append(day.isoformat())
    return {
        "user": {"id": user["id"], "first_name": user.get("first_name", "")},
        "is_admin": int(user["id"]) in ADMIN_IDS,
        "staff": get_staff(),
        "services": get_services(),
        "dates": dates,
        "clinic": {"name": "BONU klinika", "address": CLINIC_ADDRESS, "phone": CLINIC_PHONE, "hours": CLINIC_HOURS},
    }


@app.get("/api/slots")
async def api_slots(doctor_id: int, date: str, user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    if not get_staff_by_id(doctor_id):
        raise HTTPException(status_code=404, detail="Shifokor topilmadi.")
    try:
        selected = Date.fromisoformat(date)
    except ValueError:
        raise HTTPException(status_code=400, detail="Sana noto'g'ri.")
    if selected < now_local().date() or selected > now_local().date() + timedelta(days=30):
        raise HTTPException(status_code=400, detail="Sana 30 kunlik qabul oralig'idan tashqarida.")
    return {"slots": get_available_slots(doctor_id, date)}


@app.post("/api/appointments")
async def api_create_appointment(payload: AppointmentPayload, user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    digits = re.sub(r"\D", "", payload.phone)
    if not 9 <= len(digits) <= 15:
        raise HTTPException(status_code=400, detail="Telefon raqami noto'g'ri.")
    try:
        appointment_id = create_appointment(
            telegram_id=int(user["id"]),
            username=str(user.get("username", "")),
            full_name=payload.full_name,
            phone=payload.phone,
            doctor_id=payload.doctor_id,
            appt_date=payload.appt_date,
            appt_time=payload.appt_time,
            complaint=payload.complaint,
            source="mini_app",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not appointment_id:
        raise HTTPException(status_code=409, detail="Tanlangan vaqt band bo'lib qoldi. Boshqa vaqtni tanlang.")
    item = get_appointment(appointment_id)
    await send_admin_new_appointment(item)
    return {"ok": True, "id": appointment_id, "status": item["status"]}


@app.get("/api/my-appointments")
async def api_my_appointments(user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    items = user_appointments(int(user["id"]))
    for item in items:
        item["status_label"] = status_label(item["status"])
    return {"items": items}


@app.post("/api/appointments/{appointment_id}/cancel")
async def api_cancel_appointment(appointment_id: int, user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    ok = cancel_user_appointment(appointment_id, int(user["id"]))
    if not ok:
        raise HTTPException(status_code=404, detail="Navbat topilmadi yoki uni bekor qilib bo'lmaydi.")
    await notify_admin_cancellation(get_appointment(appointment_id))
    return {"ok": True}


@app.get("/api/admin/appointments")
async def api_admin_appointments(user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    require_admin(user)
    items = admin_appointments(None, 100)
    for item in items:
        item["status_label"] = status_label(item["status"])
    return {"items": items}


@app.patch("/api/admin/appointments/{appointment_id}")
async def api_admin_update_appointment(appointment_id: int, payload: StatusPayload, user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    require_admin(user)
    try:
        item = change_appointment_status(appointment_id, payload.status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not item:
        raise HTTPException(status_code=404, detail="Navbat topilmadi.")
    await notify_user_status(item)
    return {"ok": True, "status": item["status"]}


@app.post("/api/admin/staff")
async def api_admin_add_staff(payload: StaffPayload, user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    require_admin(user)
    if payload.role not in {"doctor", "nurse"}:
        raise HTTPException(status_code=400, detail="Lavozim doctor yoki nurse bo'lishi kerak.")
    with db_connect() as conn:
        cursor = conn.execute(
            "INSERT INTO staff(name, role, specialty, bio, created_at) VALUES(?,?,?,?,?)",
            (payload.name.strip(), payload.role, payload.specialty.strip(), payload.bio.strip(), now_local().isoformat()),
        )
        staff_id = int(cursor.lastrowid)
    return {"ok": True, "id": staff_id}


@app.delete("/api/admin/staff/{staff_id}")
async def api_admin_remove_staff(staff_id: int, user: dict[str, Any] = Depends(get_webapp_user)) -> dict[str, Any]:
    require_admin(user)
    with db_connect() as conn:
        cursor = conn.execute("UPDATE staff SET active=0 WHERE id=? AND active=1", (staff_id,))
    if cursor.rowcount == 0:
        raise HTTPException(status_code=404, detail="Faol xodim topilmadi.")
    return {"ok": True}


@app.get("/robots.txt")
async def robots() -> JSONResponse:
    return JSONResponse({"message": "BONU clinic service"})
