import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "8824955083:AAF5Vvs-ihI026VbVX698NzIZM5g9TFaMk8").strip()
_render_url = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip() or (f"{_render_url}/app" if _render_url else "")
PORT = int(os.getenv("PORT", "8080"))
REMINDER_HOUR = int(os.getenv("REMINDER_HOUR", "9"))
REMINDER_MINUTE = int(os.getenv("REMINDER_MINUTE", "0"))
TZ_OFFSET = int(os.getenv("TIMEZONE_OFFSET_HOURS", "5"))
TASHKENT_TZ = timezone(timedelta(hours=TZ_OFFSET))

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "moliya.db"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("umarov_moliya_bot")

router = Router()


class AddTxState(StatesGroup):
    waiting_amount = State()
    waiting_category = State()
    waiting_note = State()


class AddDebtState(StatesGroup):
    waiting_type = State()
    waiting_person = State()
    waiting_amount = State()
    waiting_due_date = State()


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                full_name TEXT,
                username TEXT,
                created_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                tx_type TEXT NOT NULL, -- 'expense' | 'income'
                category TEXT NOT NULL, -- 'Taksi', 'Avtobus', 'Ovqat', ...
                amount INTEGER NOT NULL,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS debts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                debt_type TEXT NOT NULL, -- 'taken' (qarz oldim) | 'given' (qarz berdim)
                person TEXT NOT NULL,
                amount INTEGER NOT NULL,
                due_date TEXT NOT NULL, -- YYYY-MM-DD
                note TEXT DEFAULT '',
                status TEXT DEFAULT 'active', -- 'active' | 'closed'
                last_reminded_date TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS trading_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                action TEXT NOT NULL, -- 'allocate' | 'withdraw'
                amount INTEGER NOT NULL,
                note TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS installments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                monthly_amount INTEGER NOT NULL,
                total_months INTEGER NOT NULL,
                paid_months INTEGER DEFAULT 0,
                due_date TEXT NOT NULL,
                last_reminded_date TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS recurring_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                amount INTEGER NOT NULL,
                day_of_month INTEGER NOT NULL,
                last_reminded_month TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def ensure_user(user_id: int, full_name: str, username: str | None) -> None:
    now_iso = datetime.now(TASHKENT_TZ).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, full_name, username, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                full_name = excluded.full_name,
                username = excluded.username
            """,
            (user_id, full_name, username or "", now_iso),
        )
        conn.commit()


def format_uzs(amount: int) -> str:
    return f"{amount:,}".replace(",", " ") + " so'm"


def get_monthly_summary(user_id: int, offset_months: int = 0) -> dict:
    now = datetime.now(TASHKENT_TZ)
    y, m = now.year, now.month + offset_months
    while m <= 0:
        m += 12
        y -= 1
    month_prefix = f"{y:04d}-{m:02d}"
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT tx_type, category, SUM(amount) AS total
            FROM transactions
            WHERE user_id = ? AND substr(created_at, 1, 7) = ?
            GROUP BY tx_type, category
            """,
            (user_id, month_prefix),
        ).fetchall()

        debts = conn.execute(
            """
            SELECT debt_type, SUM(amount) AS total
            FROM debts
            WHERE user_id = ? AND status = 'active'
            GROUP BY debt_type
            """,
            (user_id,),
        ).fetchall()

    expenses_by_cat = {}
    total_expense = 0
    total_income = 0
    for r in rows:
        if r["tx_type"] == "expense":
            expenses_by_cat[r["category"]] = r["total"]
            total_expense += r["total"]
        else:
            total_income += r["total"]

    debt_taken = 0
    debt_given = 0
    for d in debts:
        if d["debt_type"] == "taken":
            debt_taken = d["total"]
        elif d["debt_type"] == "given":
            debt_given = d["total"]

    return {
        "month": month_prefix,
        "total_income": total_income,
        "total_expense": total_expense,
        "expenses_by_cat": expenses_by_cat,
        "debt_taken": debt_taken,
        "debt_given": debt_given,
    }


def main_keyboard() -> ReplyKeyboardMarkup:
    buttons = []
    if WEBAPP_URL:
        buttons.append([KeyboardButton(text="\U0001f4f1 Moliya Ilovasini Ochish", web_app=WebAppInfo(url=WEBAPP_URL))])
    buttons.append([KeyboardButton(text="\u2795 Xarajat qo'shish"), KeyboardButton(text="\U0001f91d Qarz qo'shish")])
    buttons.append([KeyboardButton(text="\U0001f4ca Oylik hisobot"), KeyboardButton(text="\U0001f4cb Qarzlarim")])
    buttons.append([KeyboardButton(text="\U0001f4c8 Treyd balansi")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


@router.message(Command("start"))
async def cmd_start(message: Message) -> None:
    ensure_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    text = (
        f"Assalomu alaykum, {message.from_user.first_name}!\n\n"
        "Men sizning shaxsiy moliyaviy yordamchingizman.\n"
        "\u2022 Taksi, Avtobus, Ovqat va boshqa oylik xarajatlarni kuzataman\n"
        "\u2022 Qarz oldim / qarz berdim hisobini yuritaman\n"
        "\u2022 Qarz qaytarish yoki olish kuni kelganda sizga avtomatik eslatma yuboraman"
    )
    await message.answer(text, reply_markup=main_keyboard())


def build_report_text(user_id: int, offset_months: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    s = get_monthly_summary(user_id, offset_months=offset_months)
    cats = s["expenses_by_cat"]
    title = "Bu oy" if offset_months == 0 else "O'tgan oy"
    lines = [
        f"\U0001f4ca <b>{title} ({s['month']}) hisoboti</b>",
        f"\u2022 Kirim: <b>{format_uzs(s['total_income'])}</b>",
        f"\u2022 Jami xarajat: <b>{format_uzs(s['total_expense'])}</b>",
        "",
        "<b>Kategoriyalar bo'yicha xarajatlar:</b>",
        f"\U0001f695 Taksi: {format_uzs(cats.get('Taksi', 0))}",
        f"\U0001f68c Avtobus: {format_uzs(cats.get('Avtobus', 0))}",
        f"\U0001f37d\ufe0f Ovqat: {format_uzs(cats.get('Ovqat', 0))}",
    ]
    for k, v in cats.items():
        if k not in {"Taksi", "Avtobus", "Ovqat"}:
            lines.append(f"\u2022 {k}: {format_uzs(v)}")

    lines.extend(
        [
            "",
            "<b>Faol qarzlar:</b>",
            f"\U0001f534 Mening qarzim (oldim): <b>{format_uzs(s['debt_taken'])}</b>",
            f"\U0001f7e2 Menga berishlari kerak (berdim): <b>{format_uzs(s['debt_given'])}</b>",
        ]
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\U0001f4c5 Bu oy", callback_data="report:0"),
                InlineKeyboardButton(text="\u25c0\ufe0f O'tgan oy", callback_data="report:-1"),
            ]
        ]
    )
    return "\n".join(lines), kb


@router.message(Command("hisobot"))
@router.message(F.text == "\U0001f4ca Oylik hisobot")
async def cmd_report(message: Message) -> None:
    text, kb = build_report_text(message.from_user.id, offset_months=0)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("report:"))
async def cb_report_month(callback: CallbackQuery) -> None:
    offset = int(callback.data.split(":")[1])
    text, kb = build_report_text(callback.from_user.id, offset_months=offset)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()


@router.message(Command("qarzlar"))
@router.message(F.text == "\U0001f4cb Qarzlarim")
async def cmd_debts(message: Message) -> None:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, debt_type, person, amount, due_date
            FROM debts
            WHERE user_id = ? AND status = 'active'
            ORDER BY due_date ASC
            """,
            (message.from_user.id,),
        ).fetchall()

    if not rows:
        await message.answer("Sizda hozircha faol qarzlar yo'q.")
        return

    lines = ["\U0001f4cb <b>Faol qarzlar ro'yxati:</b>\n"]
    kb_rows = []
    for r in rows:
        label = "\U0001f534 Qarz oldim" if r["debt_type"] == "taken" else "\U0001f7e2 Qarz berdim"
        lines.append(f"{label} — <b>{r['person']}</b>: {format_uzs(r['amount'])} (Sana: {r['due_date']})")
        kb_rows.append(
            [InlineKeyboardButton(text=f"\u2705 Yopish: {r['person']} ({r['due_date']})", callback_data=f"close_debt:{r['id']}")]
        )

    await message.answer(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
    )


@router.callback_query(F.data.startswith("close_debt:"))
async def cb_close_debt(callback: CallbackQuery) -> None:
    debt_id = int(callback.data.split(":")[1])
    with get_conn() as conn:
        conn.execute(
            "UPDATE debts SET status = 'closed' WHERE id = ? AND user_id = ?",
            (debt_id, callback.from_user.id),
        )
        conn.commit()
    await callback.answer("Qarz yopildi!")
    await callback.message.edit_text("\u2705 Ushbu qarz yopilgan deb belgilandi.")


@router.message(F.text == "\u2795 Xarajat qo'shish")
async def start_add_tx(message: Message, state: FSMContext) -> None:
    await state.set_state(AddTxState.waiting_amount)
    await message.answer("Xarajat summasini kiriting (masalan: <code>25000</code>):", parse_mode="HTML")


@router.message(AddTxState.waiting_amount)
async def tx_amount(message: Message, state: FSMContext) -> None:
    digits = "".join(ch for ch in (message.text or "") if ch.isdigit())
    if not digits:
        await message.answer("Iltimos, faqat raqam kiriting (masalan: 25000):")
        return
    await state.update_data(amount=int(digits))
    await state.set_state(AddTxState.waiting_category)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\U0001f695 Taksi", callback_data="cat:Taksi"),
                InlineKeyboardButton(text="\U0001f68c Avtobus", callback_data="cat:Avtobus"),
            ],
            [
                InlineKeyboardButton(text="\U0001f37d\ufe0f Ovqat", callback_data="cat:Ovqat"),
                InlineKeyboardButton(text="\U0001f6cd\ufe0f Bozor", callback_data="cat:Bozor"),
            ],
            [
                InlineKeyboardButton(text="\U0001f4a1 Kommunal", callback_data="cat:Kommunal"),
                InlineKeyboardButton(text="\U0001f4e6 Boshqa", callback_data="cat:Boshqa"),
            ],
        ]
    )
    await message.answer("Kategoriyani tanlang:", reply_markup=kb)


@router.callback_query(AddTxState.waiting_category, F.data.startswith("cat:"))
async def tx_category(callback: CallbackQuery, state: FSMContext) -> None:
    category = callback.data.split(":", 1)[1]
    data = await state.get_data()
    amount = data["amount"]
    now_iso = datetime.now(TASHKENT_TZ).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO transactions (user_id, tx_type, category, amount, note, created_at)
            VALUES (?, 'expense', ?, ?, '', ?)
            """,
            (callback.from_user.id, category, amount, now_iso),
        )
        conn.commit()
    await state.clear()
    await callback.answer("Saqlandi!")
    await callback.message.edit_text(f"\u2705 Saqlandi: <b>{category}</b> — {format_uzs(amount)}", parse_mode="HTML")


@router.message(F.text == "\U0001f91d Qarz qo'shish")
async def start_add_debt(message: Message, state: FSMContext) -> None:
    await state.set_state(AddDebtState.waiting_type)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="\U0001f534 Qarz oldim", callback_data="dtype:taken"),
                InlineKeyboardButton(text="\U0001f7e2 Qarz berdim", callback_data="dtype:given"),
            ]
        ]
    )
    await message.answer("Qarz turini tanlang:", reply_markup=kb)


@router.callback_query(AddDebtState.waiting_type, F.data.startswith("dtype:"))
async def debt_type_chosen(callback: CallbackQuery, state: FSMContext) -> None:
    dtype = callback.data.split(":", 1)[1]
    await state.update_data(debt_type=dtype)
    await state.set_state(AddDebtState.waiting_person)
    prompt = "Kimdan qarz oldingiz? (Ism kiriting)" if dtype == "taken" else "Kimga qarz berdingiz? (Ism kiriting)"
    await callback.message.edit_text(prompt)


@router.message(AddDebtState.waiting_person)
async def debt_person(message: Message, state: FSMContext) -> None:
    await state.update_data(person=(message.text or "").strip())
    await state.set_state(AddDebtState.waiting_amount)
    await message.answer("Qarz summasini kiriting (masalan: <code>500000</code>):", parse_mode="HTML")


@router.message(AddDebtState.waiting_amount)
async def debt_amount(message: Message, state: FSMContext) -> None:
    digits = "".join(ch for ch in (message.text or "") if ch.isdigit())
    if not digits:
        await message.answer("Iltimos, summani raqamda kiriting:")
        return
    await state.update_data(amount=int(digits))
    await state.set_state(AddDebtState.waiting_due_date)
    today = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")
    await message.answer(
        f"Qaytarish/olish sanasini kiriting (<code>YYYY-MM-DD</code> formatda, masalan: <code>{today}</code>):",
        parse_mode="HTML",
    )


@router.message(AddDebtState.waiting_due_date)
async def debt_due_date(message: Message, state: FSMContext) -> None:
    raw = (message.text or "").strip()
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        await message.answer("Sana formati noto'g'ri. Masalan: 2026-12-05 ko'rinishida kiriting:")
        return

    data = await state.get_data()
    now_iso = datetime.now(TASHKENT_TZ).isoformat()
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO debts (user_id, debt_type, person, amount, due_date, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?)
            """,
            (message.from_user.id, data["debt_type"], data["person"], data["amount"], raw, now_iso),
        )
        conn.commit()
    await state.clear()
    label = "Qarz oldim" if data["debt_type"] == "taken" else "Qarz berdim"
    await message.answer(
        f"\u2705 Qarz saqlandi!\n\u2022 Turi: {label}\n\u2022 Shaxs: <b>{data['person']}</b>\n"
        f"\u2022 Summa: {format_uzs(data['amount'])}\n\u2022 Eslatma sanasi: <b>{raw}</b>",
        parse_mode="HTML",
    )


@router.message(Command("treyd"))
@router.message(F.text == "\U0001f4c8 Treyd balansi")
async def cmd_treyd(message: Message) -> None:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT action, SUM(amount) AS total FROM trading_logs WHERE user_id = ? GROUP BY action",
            (message.from_user.id,),
        ).fetchall()
    allocated = sum(r["total"] for r in rows if r["action"] == "allocate")
    withdrawn = sum(r["total"] for r in rows if r["action"] == "withdraw")
    net_bal = max(0, allocated - withdrawn)
    await message.answer(
        f"\U0001f4c8 <b>Treyd hisobi:</b>\n"
        f"\u2022 Jami ajratilgan: <b>{format_uzs(allocated)}</b>\n"
        f"\u2022 Treyddan yechilgan: <b>{format_uzs(withdrawn)}</b>\n"
        f"\u2022 Qolgan treyd balansi: <b>{format_uzs(net_bal)}</b>",
        parse_mode="HTML",
    )


@router.message(F.web_app_data)
async def handle_webapp_data(message: Message) -> None:
    """Mini App dan Telegram.WebApp.sendData() orqali kelgan ma'lumotlarni saqlaydi."""
    try:
        payload = json.loads(message.web_app_data.data)
    except json.JSONDecodeError:
        return

    action = payload.get("action")
    now_iso = datetime.now(TASHKENT_TZ).isoformat()
    if action == "add_tx":
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO transactions (user_id, tx_type, category, amount, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    message.from_user.id,
                    payload.get("tx_type", "expense"),
                    payload.get("category", "Boshqa"),
                    int(payload.get("amount", 0)),
                    payload.get("note", ""),
                    now_iso,
                ),
            )
            conn.commit()
        await message.answer(f"\u2705 Mini App dan saqlandi: {payload.get('category')} — {format_uzs(int(payload.get('amount', 0)))}")
    elif action in ("trade_allocate", "trade_withdraw"):
        t_act = "allocate" if action == "trade_allocate" else "withdraw"
        amt = int(payload.get("amount", 0))
        note = payload.get("note", "")
        tx_type = "expense" if t_act == "allocate" else "income"
        cat = "Treydga ajratish" if t_act == "allocate" else "Treyddan yechish"
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO trading_logs (user_id, action, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
                (message.from_user.id, t_act, amt, note, now_iso),
            )
            conn.execute(
                "INSERT INTO transactions (user_id, tx_type, category, amount, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (message.from_user.id, tx_type, cat, amt, note, now_iso),
            )
            conn.commit()
        msg_txt = f"\U0001f4c8 Treydga ajratildi: {format_uzs(amt)}" if t_act == "allocate" else f"\U0001f4b8 Treyddan yechildi: {format_uzs(amt)}"
        await message.answer(msg_txt)
    elif action == "add_nasiya":
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO installments (user_id, title, monthly_amount, total_months, paid_months, due_date, created_at) VALUES (?, ?, ?, ?, 0, ?, ?)",
                (
                    message.from_user.id,
                    payload.get("title", "Nasiya"),
                    int(payload.get("monthly_amount", 0)),
                    int(payload.get("total_months", 6)),
                    payload.get("due_date", datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")),
                    now_iso,
                ),
            )
            conn.commit()
        await message.answer(f"\U0001f6cd\ufe0f Nasiya saqlandi: {payload.get('title')} ({payload.get('due_date')})")
    elif action == "add_recurring":
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO recurring_payments (user_id, title, amount, day_of_month, created_at) VALUES (?, ?, ?, ?, ?)",
                (
                    message.from_user.id,
                    payload.get("title", "To'lov"),
                    int(payload.get("amount", 0)),
                    int(payload.get("day_of_month", 1)),
                    now_iso,
                ),
            )
            conn.commit()
        await message.answer(f"\U0001f3e0 Doimiy to'lov saqlandi: {payload.get('title')} (har oyning {payload.get('day_of_month')}-kuni)")
    elif action == "add_debt":
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO debts (user_id, debt_type, person, amount, due_date, note, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    message.from_user.id,
                    payload.get("debt_type", "taken"),
                    payload.get("person", "Noma'lum"),
                    int(payload.get("amount", 0)),
                    payload.get("due_date", datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")),
                    payload.get("note", ""),
                    now_iso,
                ),
            )
            conn.commit()
        await message.answer(f"\u2705 Qarz eslatmasi saqlandi: {payload.get('person')} ({payload.get('due_date')})")


async def send_due_debt_reminders(bot: Bot) -> None:
    """Bugun yoki ertaga muddati keladigan qarzlar bo'yicha foydalanuvchilarga xabar yuboradi."""
    today = datetime.now(TASHKENT_TZ).date()
    today_str = today.strftime("%Y-%m-%d")
    tomorrow_str = (today + timedelta(days=1)).strftime("%Y-%m-%d")

    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT id, user_id, debt_type, person, amount, due_date, last_reminded_date
            FROM debts
            WHERE status = 'active'
              AND due_date IN (?, ?)
              AND last_reminded_date != ?
            """,
            (today_str, tomorrow_str, today_str),
        ).fetchall()

        for r in rows:
            is_today = r["due_date"] == today_str
            day_text = "BUGUN" if is_today else "ERTAGA"
            if r["debt_type"] == "taken":
                msg = (
                    f"\u23f0 <b>Qarz eslatmasi!</b>\n"
                    f"Siz <b>{day_text}</b> ({r['due_date']}) <b>{r['person']}</b>ga "
                    f"<b>{format_uzs(r['amount'])}</b> qarz beradigan (qaytaradigan) kuningiz!"
                )
            else:
                msg = (
                    f"\u23f0 <b>Qarz eslatmasi!</b>\n"
                    f"Siz <b>{day_text}</b> ({r['due_date']}) <b>{r['person']}</b>dan "
                    f"<b>{format_uzs(r['amount'])}</b> qarz oladigan kuningiz!"
                )
            try:
                await bot.send_message(r["user_id"], msg, parse_mode="HTML")
                conn.execute(
                    "UPDATE debts SET last_reminded_date = ? WHERE id = ?",
                    (today_str, r["id"]),
                )
                conn.commit()
            except Exception as exc:
                logger.warning("Eslatma yuborishda xatolik (user_id=%s): %s", r["user_id"], exc)

        # Nasiya eslatmalari
        inst_rows = conn.execute(
            """
            SELECT id, user_id, title, monthly_amount, due_date
            FROM installments
            WHERE paid_months < total_months
              AND due_date IN (?, ?)
              AND last_reminded_date != ?
            """,
            (today_str, tomorrow_str, today_str),
        ).fetchall()
        for ir in inst_rows:
            day_text = "BUGUN" if ir["due_date"] == today_str else "ERTAGA"
            msg = (
                f"\u23f0 <b>Nasiya to'lovi eslatmasi!</b>\n"
                f"<b>{day_text}</b> ({ir['due_date']}) <b>{ir['title']}</b> uchun "
                f"<b>{format_uzs(ir['monthly_amount'])}</b> to'lash kuningiz."
            )
            try:
                await bot.send_message(ir["user_id"], msg, parse_mode="HTML")
                conn.execute("UPDATE installments SET last_reminded_date = ? WHERE id = ?", (today_str, ir["id"]))
                conn.commit()
            except Exception as exc:
                logger.warning("Nasiya eslatmasida xatolik: %s", exc)

        # Uy ijarasi / 1Fit va boshqa oylik to'lovlar eslatmasi
        month_key = today.strftime("%Y-%m")
        rec_rows = conn.execute(
            """
            SELECT id, user_id, title, amount, day_of_month
            FROM recurring_payments
            WHERE day_of_month = ? AND last_reminded_month != ?
            """,
            (today.day, month_key),
        ).fetchall()
        for rr in rec_rows:
            msg = (
                f"\u23f0 <b>Oylik to'lov eslatmasi!</b>\n"
                f"Bugun <b>{rr['title']}</b> uchun <b>{format_uzs(rr['amount'])}</b> to'laydigan kuningiz."
            )
            try:
                await bot.send_message(rr["user_id"], msg, parse_mode="HTML")
                conn.execute("UPDATE recurring_payments SET last_reminded_month = ? WHERE id = ?", (month_key, rr["id"]))
                conn.commit()
            except Exception as exc:
                logger.warning("Oylik to'lov eslatmasida xatolik: %s", exc)


async def reminder_scheduler(bot: Bot) -> None:
    """Har daqiqada vaqtni tekshirib, belgilangan soatda eslatmalarni ishga tushiradi."""
    while True:
        now = datetime.now(TASHKENT_TZ)
        if now.hour == REMINDER_HOUR and now.minute == REMINDER_MINUTE:
            await send_due_debt_reminders(bot)
            await asyncio.sleep(65)
        await asyncio.sleep(20)


async def start_web_server() -> web.AppRunner:
    """Render.com health-check va Mini App faylini ulashish uchun yengil HTTP server."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": "umarov-moliya-bot"})

    async def serve_app(_request: web.Request) -> web.Response:
        index_file = BASE_DIR / "index.html"
        if index_file.exists():
            return web.FileResponse(index_file)
        return web.Response(text="index.html topilmadi", status=404)

    app.router.add_get("/", health)
    app.router.add_get("/app", serve_app)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info("HTTP server %s portda ishga tushdi", PORT)
    return runner


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN .env faylida ko'rsatilmagan!")

    init_db()
    bot = Bot(token=BOT_TOKEN)
    dp = Dispatcher()
    dp.include_router(router)

    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Moliya", web_app=WebAppInfo(url=WEBAPP_URL))
            )
        except Exception as exc:
            logger.warning("Menu button o'rnatilmadi: %s", exc)

    runner = await start_web_server()
    scheduler_task = asyncio.create_task(reminder_scheduler(bot))
    try:
        await dp.start_polling(bot)
    finally:
        scheduler_task.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
