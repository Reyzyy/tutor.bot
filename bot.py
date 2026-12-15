import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
DB_PATH = os.getenv("DB_PATH", "bot.db")

DEFAULT_WELCOME = (
    "Привет! 👋 Я бот репетитора по английскому.\n\n"
    "Здесь можно посмотреть свободные окошки, выбрать тариф и найти мои соцсети."
)
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

router = Router()
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))


# ---------- База данных ----------
def db(sql, args=(), fetch=False):
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(sql, args)
        rows = cur.fetchall() if fetch else cur.rowcount
        con.commit()
        return rows
    finally:
        con.close()


def init_db():
    db("CREATE TABLE IF NOT EXISTS slots (id INTEGER PRIMARY KEY, dt TEXT UNIQUE, "
       "booked_by INTEGER, booked_name TEXT)")
    db("CREATE TABLE IF NOT EXISTS tariffs (id INTEGER PRIMARY KEY, title TEXT, price TEXT, descr TEXT)")
    db("CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY, title TEXT, url TEXT)")
    db("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")


def get_welcome():
    r = db("SELECT value FROM settings WHERE key='welcome'", fetch=True)
    value = r[0]["value"] if r else None
    return value if value and value.strip() else DEFAULT_WELCOME


def fmt_dt(dt_str):
    d = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
    return f"{d:%d.%m} ({WEEKDAYS[d.weekday()]}) {d:%H:%M}"


def esc(s):
    return html.escape(s or "")


async def show(target, text, kb=None):
    """Редактирует сообщение при нажатии кнопки, иначе отправляет новое."""
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=kb)
        except Exception:
            await target.message.answer(text, reply_markup=kb)
        await target.answer()
    else:
        await target.answer(text, reply_markup=kb)


def main_menu(user_id):
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Свободные окошки", callback_data="slots")
    kb.button(text="💳 Тарифы", callback_data="tariffs")
    kb.button(text="🔗 Мои соцсети", callback_data="links")
    if user_id in ADMIN_IDS:
        kb.button(text="⚙️ Админ-панель", callback_data="adm")
    kb.adjust(1)
    return kb.as_markup()


def back_btn(to="menu"):
    return InlineKeyboardButton(text="⬅️ Назад", callback_data=to)


# ---------- Для учеников ----------
@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(esc(get_welcome()), reply_markup=main_menu(m.from_user.id))


@router.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, esc(get_welcome()), main_menu(c.from_user.id))


@router.callback_query(F.data == "slots")
async def slots(c: CallbackQuery):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    rows = db("SELECT id, dt FROM slots WHERE booked_by IS NULL AND dt > ? ORDER BY dt LIMIT 40",
              (now,), fetch=True)
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=fmt_dt(r["dt"]), callback_data=f"slot:{r['id']}")
    kb.adjust(2)
    kb.row(back_btn())
    text = ("📅 <b>Свободные окошки</b>\nНажмите на удобное время, чтобы записаться:"
            if rows else "Свободных окошек пока нет. Загляните позже или напишите мне в соцсетях 🙂")
    await show(c, text, kb.as_markup())


@router.callback_query(F.data.startswith("slot:"))
async def slot_confirm(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    r = db("SELECT dt, booked_by FROM slots WHERE id=?", (sid,), fetch=True)
    if not r or r[0]["booked_by"]:
        await c.answer("Это окошко уже занято", show_alert=True)
        return await slots(c)
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Записаться", callback_data=f"book:{sid}")
    kb.row(back_btn("slots"))
    await show(c, f"Записаться на <b>{fmt_dt(r[0]['dt'])}</b>?", kb.as_markup())


@router.callback_query(F.data.startswith("book:"))
async def book(c: CallbackQuery, bot: Bot):
    sid = int(c.data.split(":")[1])
    u = c.from_user
    name = u.full_name + (f" (@{u.username})" if u.username else "")
    changed = db("UPDATE slots SET booked_by=?, booked_name=? WHERE id=? AND booked_by IS NULL",
                 (u.id, name, sid))
    if not changed:
        await c.answer("Увы, окошко уже заняли", show_alert=True)
        return await slots(c)
    dt = fmt_dt(db("SELECT dt FROM slots WHERE id=?", (sid,), fetch=True)[0]["dt"])
    kb = InlineKeyboardBuilder()
    kb.row(back_btn())
    await show(c, f"Готово! Вы записаны на <b>{dt}</b> ✅\nЯ скоро напишу вам для подтверждения.",
               kb.as_markup())
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(
                admin_id,
                f"🔔 Новая запись: <b>{dt}</b>\n"
                f"<a href=\"tg://user?id={u.id}\">{esc(u.full_name)}</a>"
                + (f" @{esc(u.username)}" if u.username else ""))
        except Exception:
            logging.exception("Не удалось уведомить админа %s", admin_id)


@router.callback_query(F.data == "tariffs")
async def tariffs(c: CallbackQuery):
    rows = db("SELECT * FROM tariffs ORDER BY id", fetch=True)
    if rows:
        text = "💳 <b>Тарифы</b>\n\n" + "\n\n".join(
            f"<b>{esc(r['title'])}</b> — {esc(r['price'])}" + (f"\n{esc(r['descr'])}" if r["descr"] else "")
            for r in rows)
    else:
        text = "Тарифы скоро появятся 🙂"
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Выбрать время", callback_data="slots")
    kb.row(back_btn())
    kb.adjust(1)
    await show(c, text, kb.as_markup())


@router.callback_query(F.data == "links")
async def links(c: CallbackQuery):
    rows = db("SELECT * FROM links ORDER BY id", fetch=True)
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.row(InlineKeyboardButton(text=r["title"], url=r["url"]))
    kb.row(back_btn())
    await show(c, "🔗 <b>Мои соцсети</b>" if rows else "Соцсети скоро появятся 🙂", kb.as_markup())


# ---------- Админ-панель ----------
class AddSlot(StatesGroup):
    text = State()


class AddTariff(StatesGroup):
    title = State()
    price = State()
    descr = State()


class AddLink(StatesGroup):
    title = State()
    url = State()


class EditWelcome(StatesGroup):
    text = State()


@admin.message(Command("admin"))
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙️ <b>Админ-панель</b>", reply_markup=admin_menu())


def admin_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Окошки", callback_data="adm:slots")
    kb.button(text="💳 Тарифы", callback_data="adm:tariffs")
    kb.button(text="🔗 Соцсети", callback_data="adm:links")
    kb.button(text="👋 Текст приветствия", callback_data="adm:welcome")
    kb.row(back_btn())
    kb.adjust(1)
    return kb.as_markup()


@admin.callback_query(F.data == "adm")
async def adm(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, "⚙️ <b>Админ-панель</b>", admin_menu())


# --- окошки ---
@admin.callback_query(F.data == "adm:slots")
async def adm_slots(c: CallbackQuery, state: FSMContext):
    await state.clear()
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    db("DELETE FROM slots WHERE dt < ?", (now,))  # убираем прошедшие
    rows = db("SELECT * FROM slots ORDER BY dt", fetch=True)
    kb = InlineKeyboardBuilder()
    for r in rows:
        mark = f" 🔒 {r['booked_name']}" if r["booked_by"] else ""
        kb.button(text=f"🗑 {fmt_dt(r['dt'])}{mark}", callback_data=f"adm:delslot:{r['id']}")
    kb.adjust(1)
    kb.row(InlineKeyboardButton(text="➕ Добавить окошки", callback_data="adm:addslot"))
    kb.row(back_btn("adm"))
    await show(c, "📅 <b>Окошки</b>\nНажмите на окошко, чтобы удалить (🔒 — занято):", kb.as_markup())


@admin.callback_query(F.data.startswith("adm:delslot:"))
async def adm_delslot(c: CallbackQuery, state: FSMContext):
    db("DELETE FROM slots WHERE id=?", (int(c.data.split(":")[2]),))
    await adm_slots(c, state)


@admin.callback_query(F.data == "adm:addslot")
async def adm_addslot(c: CallbackQuery, state: FSMContext):
    await state.set_state(AddSlot.text)
    await show(c, "Отправьте окошки в формате <code>ДД.ММ время время ...</code>, "
                  "по одному дню на строку. Например:\n\n"
                  "<code>25.12 10:00 12:00 15:30\n26.12 18:00 19:00</code>")


@admin.message(AddSlot.text)
async def adm_addslot_text(m: Message, state: FSMContext):
    added, errors = 0, []
    year_now = datetime.now()
    for line in (m.text or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        for t in parts[1:]:
            try:
                d = datetime.strptime(f"{parts[0]}.{year_now.year} {t}", "%d.%m.%Y %H:%M")
                if d < year_now:
                    d = d.replace(year=d.year + 1)
                added += db("INSERT OR IGNORE INTO slots (dt) VALUES (?)", (d.strftime("%Y-%m-%d %H:%M"),))
            except ValueError:
                errors.append(f"{parts[0]} {t}")
    await state.clear()
    text = f"Добавлено окошек: {added}"
    if errors:
        text += "\nНе удалось разобрать: " + ", ".join(errors)
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 К окошкам", callback_data="adm:slots")
    await m.answer(text, reply_markup=kb.as_markup())


# --- тарифы ---
@admin.callback_query(F.data == "adm:tariffs")
async def adm_tariffs(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = db("SELECT * FROM tariffs ORDER BY id", fetch=True)
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"🗑 {r['title']} — {r['price']}", callback_data=f"adm:deltariff:{r['id']}")
    kb.adjust(1)
    kb.row(InlineKeyboardButton(text="➕ Добавить тариф", callback_data="adm:addtariff"))
    kb.row(back_btn("adm"))
    await show(c, "💳 <b>Тарифы</b>\nНажмите на тариф, чтобы удалить. "
                  "Чтобы изменить — удалите и добавьте заново.", kb.as_markup())


@admin.callback_query(F.data.startswith("adm:deltariff:"))
async def adm_deltariff(c: CallbackQuery, state: FSMContext):
    db("DELETE FROM tariffs WHERE id=?", (int(c.data.split(":")[2]),))
    await adm_tariffs(c, state)


@admin.callback_query(F.data == "adm:addtariff")
async def adm_addtariff(c: CallbackQuery, state: FSMContext):
    await state.set_state(AddTariff.title)
    await show(c, "Название тарифа? (например: «Разовое занятие 60 мин»)")


@admin.message(AddTariff.title)
async def adm_tariff_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text)
    await state.set_state(AddTariff.price)
    await m.answer("Цена? (например: 2000 ₽)")


@admin.message(AddTariff.price)
async def adm_tariff_price(m: Message, state: FSMContext):
    await state.update_data(price=m.text)
    await state.set_state(AddTariff.descr)
    await m.answer("Описание? Если не нужно — отправьте «-»")


@admin.message(AddTariff.descr)
async def adm_tariff_descr(m: Message, state: FSMContext):
    d = await state.get_data()
    descr = "" if (m.text or "-").strip() == "-" else m.text
    db("INSERT INTO tariffs (title, price, descr) VALUES (?,?,?)", (d["title"], d["price"], descr))
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 К тарифам", callback_data="adm:tariffs")
    await m.answer("Тариф добавлен ✅", reply_markup=kb.as_markup())


# --- соцсети ---
@admin.callback_query(F.data == "adm:links")
async def adm_links(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = db("SELECT * FROM links ORDER BY id", fetch=True)
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=f"🗑 {r['title']}", callback_data=f"adm:dellink:{r['id']}")
    kb.adjust(1)
    kb.row(InlineKeyboardButton(text="➕ Добавить ссылку", callback_data="adm:addlink"))
    kb.row(back_btn("adm"))
    await show(c, "🔗 <b>Соцсети</b>\nНажмите на ссылку, чтобы удалить:", kb.as_markup())


@admin.callback_query(F.data.startswith("adm:dellink:"))
async def adm_dellink(c: CallbackQuery, state: FSMContext):
    db("DELETE FROM links WHERE id=?", (int(c.data.split(":")[2]),))
    await adm_links(c, state)


@admin.callback_query(F.data == "adm:addlink")
async def adm_addlink(c: CallbackQuery, state: FSMContext):
    await state.set_state(AddLink.title)
    await show(c, "Название кнопки? (например: «Instagram» или «Мой канал»)")


@admin.message(AddLink.title)
async def adm_link_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text)
    await state.set_state(AddLink.url)
    await m.answer("Ссылка? (https://... или @username для Telegram)")


@admin.message(AddLink.url)
async def adm_link_url(m: Message, state: FSMContext):
    url = m.text.strip()
    if url.startswith("@"):
        url = "https://t.me/" + url[1:]
    elif not url.startswith(("http://", "https://", "tg://")):
        url = "https://" + url
    d = await state.get_data()
    db("INSERT INTO links (title, url) VALUES (?,?)", (d["title"], url))
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="🔗 К соцсетям", callback_data="adm:links")
    await m.answer("Ссылка добавлена ✅", reply_markup=kb.as_markup())


# --- приветствие ---
@admin.callback_query(F.data == "adm:welcome")
async def adm_welcome(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditWelcome.text)
    await show(c, "Отправьте новый текст приветствия.\n\nСейчас:\n\n" + esc(get_welcome()))


@admin.message(EditWelcome.text)
async def adm_welcome_save(m: Message, state: FSMContext):
    if not m.text or not m.text.strip():
        await m.answer("Отправьте текст обычным сообщением.")
        return
    db("INSERT OR REPLACE INTO settings (key, value) VALUES ('welcome', ?)", (m.text,))
    await state.clear()
    await m.answer("Приветствие обновлено ✅", reply_markup=admin_menu())


# ---------- Запуск ----------
async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN or not ADMIN_IDS:
        raise SystemExit("Заполните BOT_TOKEN и ADMIN_IDS в файле .env")
    init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(admin)  # админ-роутер первым, чтобы его состояния имели приоритет
    dp.include_router(router)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
