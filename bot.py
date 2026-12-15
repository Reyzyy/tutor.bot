import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta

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
MONTHS = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]

router = Router()
admin = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

# Дополнительные сообщения, которые нужно удалить при переходе в другой раздел
TRAIL: dict[int, list[int]] = {}

DEFAULT_FEEDBACK = ("✉️ Здесь можно написать мне вопрос, жалобу или предложение. "
                    "Нажмите кнопку ниже и отправьте сообщение — я отвечу вам прямо в этом боте.")


class Feedback(StatesGroup):
    text = State()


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


def db_insert(sql, args=()):
    con = sqlite3.connect(DB_PATH)
    try:
        cur = con.execute(sql, args)
        con.commit()
        return cur.lastrowid
    finally:
        con.close()


def init_db():
    db("CREATE TABLE IF NOT EXISTS slots (id INTEGER PRIMARY KEY, dt TEXT UNIQUE, "
       "booked_by INTEGER, booked_name TEXT)")
    db("CREATE TABLE IF NOT EXISTS tariffs (id INTEGER PRIMARY KEY, title TEXT, price TEXT, "
       "descr TEXT, photo TEXT)")
    db("CREATE TABLE IF NOT EXISTS links (id INTEGER PRIMARY KEY, title TEXT, url TEXT)")
    db("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    db("CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT, "
       "username TEXT, text TEXT, photo TEXT, answered INTEGER DEFAULT 0, created TEXT)")
    try:  # для баз, созданных старой версией бота
        db("ALTER TABLE tariffs ADD COLUMN photo TEXT")
    except sqlite3.OperationalError:
        pass


def get_setting(key):
    r = db("SELECT value FROM settings WHERE key=?", (key,), fetch=True)
    return r[0]["value"] if r else None


def set_setting(key, value):
    db("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def del_setting(key):
    db("DELETE FROM settings WHERE key=?", (key,))


def get_welcome():
    value = get_setting("welcome")
    return value if value and value.strip() else DEFAULT_WELCOME


def get_welcome_photo():
    return get_setting("welcome_photo") or None


# ---------- Вспомогательное ----------
def esc(s):
    return html.escape(s or "")


def fmt_dt(dt_str):
    d = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
    return f"{d:%d.%m} ({WEEKDAYS[d.weekday()]}) {d:%H:%M}"


def monday_of(day):
    return day - timedelta(days=day.weekday())


def week_label(monday):
    sunday = monday + timedelta(days=6)
    if monday.month == sunday.month:
        rng = f"{monday.day}–{sunday.day} {MONTHS[sunday.month - 1]}"
    else:
        rng = f"{monday.day} {MONTHS[monday.month - 1]} – {sunday.day} {MONTHS[sunday.month - 1]}"
    this_monday = monday_of(datetime.now().date())
    if monday == this_monday:
        return f"Эта неделя · {rng}"
    if monday == this_monday + timedelta(days=7):
        return f"Следующая · {rng}"
    return rng


def tariff_text(r):
    parts = []
    if r["title"]:
        parts.append(f"<b>{esc(r['title'])}</b>")
    if r["price"]:
        parts.append(esc(r["price"]))
    head = " — ".join(parts)
    return "\n".join(x for x in (head, esc(r["descr"])) if x)


def tariff_label(r):
    name = " — ".join(p for p in (r["title"], r["price"]) if p) or "Только фото"
    return ("📷 " if r["photo"] else "") + name


def user_link(r):
    link = f'<a href="tg://user?id={r["user_id"]}">{esc(r["name"])}</a>'
    return link + (f" (@{esc(r['username'])})" if r["username"] else "")


def fb_card(r):
    status = "✅ отвечено" if r["answered"] else "🆕 ждёт ответа"
    body = esc(r["text"])
    return (f"📩 <b>Обращение #{r['id']}</b> · {r['created']}\n"
            f"От: {user_link(r)}\nID: <code>{r['user_id']}</code>\n"
            f"Статус: {status}" + (f"\n\n{body}" if body else ""))


async def clean_trail(bot, chat_id):
    for mid in TRAIL.pop(chat_id, []):
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass


async def send_screen(bot, chat_id, text, kb=None, photo=None, track=False):
    """Отправляет экран: фото с подписью (если есть фото) или обычный текст."""
    sent = None
    if photo:
        try:
            if len(text) <= 1024:
                sent = await bot.send_photo(chat_id, photo, caption=text or None, reply_markup=kb)
            else:  # подпись к фото ограничена 1024 символами
                extra = await bot.send_photo(chat_id, photo)
                TRAIL.setdefault(chat_id, []).append(extra.message_id)
        except Exception:
            logging.exception("Не удалось отправить фото")
    if sent is None:
        sent = await bot.send_message(chat_id, text or "📷", reply_markup=kb)
    if track:
        TRAIL.setdefault(chat_id, []).append(sent.message_id)
    return sent


async def show(target, text, kb=None, photo=None):
    """Показывает экран: правит текущее сообщение или отправляет новое (если нужно фото)."""
    if isinstance(target, CallbackQuery):
        msg = target.message
        chat_id = msg.chat.id
        await clean_trail(target.bot, chat_id)
        done = False
        if not photo and not getattr(msg, "photo", None):
            try:
                await msg.edit_text(text, reply_markup=kb)
                done = True
            except Exception as e:
                if "not modified" in str(e):
                    done = True
        if not done:
            try:
                await msg.delete()
            except Exception:
                pass
            await send_screen(target.bot, chat_id, text, kb, photo)
        try:
            await target.answer()
        except Exception:
            pass
    else:
        await clean_trail(target.bot, target.chat.id)
        await send_screen(target.bot, target.chat.id, text, kb, photo)


def main_menu(user_id):
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Свободные окошки", callback_data="slots")
    kb.button(text="💳 Тарифы", callback_data="tariffs")
    kb.button(text="📜 Правила", callback_data="rules")
    kb.button(text="✉️ Обратная связь", callback_data="feedback")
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
    await show(m, esc(get_welcome()), main_menu(m.from_user.id), photo=get_welcome_photo())


@router.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c, esc(get_welcome()), main_menu(c.from_user.id), photo=get_welcome_photo())


def free_slots():
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    return db("SELECT id, dt FROM slots WHERE booked_by IS NULL AND dt > ? ORDER BY dt",
              (now,), fetch=True)


# Уровень 1: недели
@router.callback_query(F.data == "slots")
async def slots(c: CallbackQuery):
    weeks = {}
    for r in free_slots():
        mon = monday_of(datetime.strptime(r["dt"], "%Y-%m-%d %H:%M").date())
        weeks[mon] = weeks.get(mon, 0) + 1
    kb = InlineKeyboardBuilder()
    for mon in sorted(weeks)[:12]:
        kb.button(text=f"{week_label(mon)} ({weeks[mon]})", callback_data=f"wk:{mon:%Y%m%d}")
    kb.adjust(1)
    kb.row(back_btn())
    text = ("📅 <b>Свободные окошки</b>\nВыберите неделю (в скобках — сколько свободных окошек):"
            if weeks else "Свободных окошек пока нет. Загляните позже или напишите мне в соцсетях 🙂")
    await show(c, text, kb.as_markup())


# Уровень 2: дни недели
@router.callback_query(F.data.startswith("wk:"))
async def week_view(c: CallbackQuery):
    await render_week(c, datetime.strptime(c.data.split(":")[1], "%Y%m%d").date())


async def render_week(c: CallbackQuery, mon):
    sun = mon + timedelta(days=6)
    days = {}
    for r in free_slots():
        d = datetime.strptime(r["dt"], "%Y-%m-%d %H:%M").date()
        if mon <= d <= sun:
            days[d] = days.get(d, 0) + 1
    if not days:
        return await slots(c)
    kb = InlineKeyboardBuilder()
    for d in sorted(days):
        kb.button(text=f"{WEEKDAYS[d.weekday()]} {d:%d.%m} ({days[d]})", callback_data=f"day:{d:%Y%m%d}")
    kb.adjust(2)
    kb.row(back_btn("slots"))
    await show(c, f"📅 <b>{week_label(mon)}</b>\nВыберите день:", kb.as_markup())


# Уровень 3: время в выбранный день
@router.callback_query(F.data.startswith("day:"))
async def day_view(c: CallbackQuery):
    day = datetime.strptime(c.data.split(":")[1], "%Y%m%d").date()
    prefix = f"{day:%Y-%m-%d}"
    rows = [r for r in free_slots() if r["dt"].startswith(prefix)]
    if not rows:
        return await render_week(c, monday_of(day))
    kb = InlineKeyboardBuilder()
    for r in rows:
        kb.button(text=r["dt"][-5:], callback_data=f"slot:{r['id']}")
    kb.adjust(3)
    kb.row(back_btn(f"wk:{monday_of(day):%Y%m%d}"))
    await show(c, f"📅 <b>{WEEKDAYS[day.weekday()]}, {day:%d.%m}</b>\nВыберите время:", kb.as_markup())


@router.callback_query(F.data.startswith("slot:"))
async def slot_confirm(c: CallbackQuery):
    sid = int(c.data.split(":")[1])
    r = db("SELECT dt, booked_by FROM slots WHERE id=?", (sid,), fetch=True)
    if not r or r[0]["booked_by"]:
        await c.answer("Это окошко уже занято", show_alert=True)
        return await slots(c)
    day = datetime.strptime(r[0]["dt"], "%Y-%m-%d %H:%M").date()
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Записаться", callback_data=f"book:{sid}")
    kb.row(back_btn(f"day:{day:%Y%m%d}"))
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
    rows = [r for r in db("SELECT * FROM tariffs ORDER BY id", fetch=True)
            if tariff_text(r) or r["photo"]]
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Выбрать время", callback_data="slots")
    kb.row(back_btn())
    kb.adjust(1)
    if not rows:
        return await show(c, "Тарифы скоро появятся 🙂", kb.as_markup())
    if not any(r["photo"] for r in rows):
        text = "💳 <b>Тарифы</b>\n\n" + "\n\n".join(tariff_text(r) for r in rows)
        return await show(c, text, kb.as_markup())
    # есть фото: каждый тариф отдельным сообщением, кнопки под последним
    msg = c.message
    chat_id = msg.chat.id
    await clean_trail(c.bot, chat_id)
    try:
        await msg.delete()
    except Exception:
        pass
    try:
        await c.answer()
    except Exception:
        pass
    await send_screen(c.bot, chat_id, "💳 <b>Тарифы</b>", track=True)
    for i, r in enumerate(rows):
        last = i == len(rows) - 1
        await send_screen(c.bot, chat_id, tariff_text(r), kb.as_markup() if last else None,
                          r["photo"], track=not last)


@router.callback_query(F.data == "feedback")
async def feedback(c: CallbackQuery, state: FSMContext):
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="✍️ Написать", callback_data="fb:write")
    kb.row(back_btn())
    kb.adjust(1)
    text = get_setting("fb_text")
    await show(c, esc(text) if text and text.strip() else DEFAULT_FEEDBACK, kb.as_markup(),
               photo=get_setting("fb_photo") or None)


WRITE_PROMPT = ("Напишите ваше сообщение: можно отправить текст или фото с подписью. "
                "Я увижу его и отвечу вам здесь, в боте.")


def cancel_kb():
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="✖️ Отмена", callback_data="feedback"))
    return kb.as_markup()


@router.callback_query(F.data == "fb:write")
async def feedback_write(c: CallbackQuery, state: FSMContext):
    await state.set_state(Feedback.text)
    await show(c, WRITE_PROMPT, cancel_kb())


@router.callback_query(F.data == "fb:wnew")
async def feedback_write_new(c: CallbackQuery, state: FSMContext):
    # из ответа репетитора: новое сообщение, чтобы не удалять сам ответ
    await state.set_state(Feedback.text)
    await c.message.answer(WRITE_PROMPT, reply_markup=cancel_kb())
    await c.answer()


@router.message(Feedback.text)
async def feedback_receive(m: Message, state: FSMContext, bot: Bot):
    text = (m.text or m.caption or "").strip()
    photo = m.photo[-1].file_id if m.photo else None
    if not text and not photo:
        return await m.answer("Отправьте текст или фото (можно с подписью).")
    if len(text) > 3000:
        return await m.answer("Сообщение слишком длинное. Сократите его до 3000 символов.")
    u = m.from_user
    fid = db_insert(
        "INSERT INTO feedback (user_id, name, username, text, photo, created) VALUES (?,?,?,?,?,?)",
        (u.id, u.full_name, u.username or "", text, photo, datetime.now().strftime("%d.%m %H:%M")))
    r = db("SELECT * FROM feedback WHERE id=?", (fid,), fetch=True)[0]
    kb = InlineKeyboardBuilder()
    kb.button(text="✉️ Ответить", callback_data=f"fb:reply:{fid}")
    for admin_id in ADMIN_IDS:
        try:
            await send_screen(bot, admin_id, fb_card(r), kb.as_markup(), photo)
        except Exception:
            logging.exception("Не удалось отправить обращение админу %s", admin_id)
    await state.clear()
    kb2 = InlineKeyboardBuilder()
    kb2.button(text="✍️ Написать ещё", callback_data="fb:write")
    kb2.button(text="⬅️ В меню", callback_data="menu")
    kb2.adjust(1)
    await m.answer("Спасибо! Сообщение отправлено ✅ Я отвечу вам в этом чате.",
                   reply_markup=kb2.as_markup())


@router.callback_query(F.data == "rules")
async def rules(c: CallbackQuery):
    text = get_setting("rules")
    kb = InlineKeyboardBuilder()
    kb.row(back_btn())
    if text and text.strip():
        await show(c, "📜 <b>Правила</b>\n\n" + esc(text), kb.as_markup(),
                   photo=get_setting("rules_photo") or None)
    else:
        await show(c, "Правила скоро появятся 🙂", kb.as_markup())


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
    photo = State()


class EditTariffPhoto(StatesGroup):
    photo = State()


class AddLink(StatesGroup):
    title = State()
    url = State()


class EditWelcome(StatesGroup):
    text = State()


class EditWelcomePhoto(StatesGroup):
    photo = State()


class EditRules(StatesGroup):
    text = State()


class EditRulesPhoto(StatesGroup):
    photo = State()


class AddTariffPhotos(StatesGroup):
    photo = State()


class FbReply(StatesGroup):
    text = State()


class EditFbText(StatesGroup):
    text = State()


class EditFbPhoto(StatesGroup):
    photo = State()


def admin_menu():
    kb = InlineKeyboardBuilder()
    kb.button(text="📅 Окошки", callback_data="adm:slots")
    kb.button(text="💳 Тарифы", callback_data="adm:tariffs")
    kb.button(text="📜 Правила", callback_data="adm:rules")
    n = db("SELECT COUNT(*) AS n FROM feedback WHERE answered=0", fetch=True)[0]["n"]
    kb.button(text=f"📩 Обращения ({n})" if n else "📩 Обращения", callback_data="adm:fb")
    kb.button(text="💬 Раздел «Обратная связь»", callback_data="adm:fbset")
    kb.button(text="🔗 Соцсети", callback_data="adm:links")
    kb.button(text="👋 Приветствие", callback_data="adm:welcome")
    kb.row(back_btn())
    kb.adjust(1)
    return kb.as_markup()


@admin.message(Command("admin"))
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("⚙️ <b>Админ-панель</b>", reply_markup=admin_menu())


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
        kb.button(text=tariff_label(r), callback_data=f"adm:tariff:{r['id']}")
    kb.adjust(1)
    kb.row(InlineKeyboardButton(text="➕ Добавить тариф", callback_data="adm:addtariff"))
    kb.row(InlineKeyboardButton(text="🖼 Добавить только фото", callback_data="adm:addtariffphoto"))
    kb.row(back_btn("adm"))
    await show(c, "💳 <b>Тарифы</b>\nНажмите на тариф, чтобы прикрепить фото или удалить его "
                  "(📷 — фото уже есть).", kb.as_markup())


async def render_tariff_admin(c: CallbackQuery, tid: int, state: FSMContext):
    r = db("SELECT * FROM tariffs WHERE id=?", (tid,), fetch=True)
    if not r:
        return await adm_tariffs(c, state)
    r = r[0]
    kb = InlineKeyboardBuilder()
    kb.button(text="📷 Заменить фото" if r["photo"] else "📷 Прикрепить фото",
              callback_data=f"adm:tphoto:{tid}")
    if r["photo"]:
        kb.button(text="🧹 Убрать фото", callback_data=f"adm:tphotodel:{tid}")
    kb.button(text="❌ Удалить тариф", callback_data=f"adm:deltariff:{tid}")
    kb.adjust(1)
    kb.row(back_btn("adm:tariffs"))
    await show(c, tariff_text(r) or "🖼 Тариф только с фото", kb.as_markup(), photo=r["photo"])


@admin.callback_query(F.data.startswith("adm:tariff:"))
async def adm_tariff_view(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await render_tariff_admin(c, int(c.data.split(":")[2]), state)


@admin.callback_query(F.data.startswith("adm:deltariff:"))
async def adm_deltariff(c: CallbackQuery, state: FSMContext):
    db("DELETE FROM tariffs WHERE id=?", (int(c.data.split(":")[2]),))
    await adm_tariffs(c, state)


@admin.callback_query(F.data.startswith("adm:tphotodel:"))
async def adm_tphoto_del(c: CallbackQuery, state: FSMContext):
    tid = int(c.data.split(":")[2])
    db("UPDATE tariffs SET photo=NULL WHERE id=?", (tid,))
    r = db("SELECT * FROM tariffs WHERE id=?", (tid,), fetch=True)
    if r and not tariff_text(r[0]):  # тариф был только с фото — без фото он пустой
        db("DELETE FROM tariffs WHERE id=?", (tid,))
        return await adm_tariffs(c, state)
    await render_tariff_admin(c, tid, state)


@admin.callback_query(F.data.startswith("adm:tphoto:"))
async def adm_tphoto(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditTariffPhoto.photo)
    await state.update_data(tid=int(c.data.split(":")[2]))
    await show(c, "Пришлите фото для этого тарифа (как обычное фото, не как файл).")


@admin.message(EditTariffPhoto.photo, F.photo)
async def adm_tphoto_save(m: Message, state: FSMContext):
    tid = (await state.get_data())["tid"]
    db("UPDATE tariffs SET photo=? WHERE id=?", (m.photo[-1].file_id, tid))
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 К тарифу", callback_data=f"adm:tariff:{tid}")
    await m.answer("Фото сохранено ✅", reply_markup=kb.as_markup())


@admin.message(EditTariffPhoto.photo)
async def adm_tphoto_wrong(m: Message):
    await m.answer("Нужно именно фото (не файл и не текст). Отправьте ещё раз.")


@admin.callback_query(F.data == "adm:addtariff")
async def adm_addtariff(c: CallbackQuery, state: FSMContext):
    await state.set_state(AddTariff.title)
    await show(c, "Название тарифа? (например: «Разовое занятие 60 мин»). "
                  "Если название не нужно — отправьте «-»")


@admin.message(AddTariff.title)
async def adm_tariff_title(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Отправьте название текстом.")
    await state.update_data(title="" if m.text.strip() == "-" else m.text)
    await state.set_state(AddTariff.price)
    await m.answer("Цена? (например: 2000 ₽). Если не нужна — отправьте «-»")


@admin.message(AddTariff.price)
async def adm_tariff_price(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Отправьте цену текстом.")
    await state.update_data(price="" if m.text.strip() == "-" else m.text)
    await state.set_state(AddTariff.descr)
    await m.answer("Описание? Если не нужно — отправьте «-»")


@admin.message(AddTariff.descr)
async def adm_tariff_descr(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Отправьте описание текстом или «-», чтобы пропустить.")
    await state.update_data(descr="" if m.text.strip() == "-" else m.text)
    await state.set_state(AddTariff.photo)
    await m.answer("Пришлите фото для тарифа или «-», чтобы пропустить. "
                   "Фото можно добавить и позже.")


@admin.message(AddTariff.photo)
async def adm_tariff_photo(m: Message, state: FSMContext):
    if m.photo:
        photo = m.photo[-1].file_id
    elif (m.text or "").strip() == "-":
        photo = None
    else:
        return await m.answer("Пришлите фото или «-», чтобы пропустить.")
    d = await state.get_data()
    if not (d["title"] or d["price"] or d["descr"] or photo):
        await state.clear()
        return await m.answer("Тариф получился пустым, ничего не сохранено. "
                              "Откройте «Тарифы» и попробуйте снова.")
    db("INSERT INTO tariffs (title, price, descr, photo) VALUES (?,?,?,?)",
       (d["title"], d["price"], d["descr"], photo))
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 К тарифам", callback_data="adm:tariffs")
    await m.answer("Тариф добавлен ✅", reply_markup=kb.as_markup())


# --- тарифы: только фото ---
def done_kb(to="adm:tariffs"):
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Готово", callback_data=to)
    return kb.as_markup()


@admin.callback_query(F.data == "adm:addtariffphoto")
async def adm_addtariffphoto(c: CallbackQuery, state: FSMContext):
    await state.set_state(AddTariffPhotos.photo)
    await show(c, "Пришлите фото (как обычное фото, не как файл). Можно отправить несколько, "
                  "лучше по одному. Когда закончите, нажмите «Готово».", done_kb())


@admin.message(AddTariffPhotos.photo, F.photo)
async def adm_addtariffphoto_save(m: Message):
    db("INSERT INTO tariffs (title, price, descr, photo) VALUES ('', '', '', ?)", (m.photo[-1].file_id,))
    await m.answer("Фото добавлено в тарифы ✅ Пришлите ещё или нажмите «Готово».", reply_markup=done_kb())


@admin.message(AddTariffPhotos.photo)
async def adm_addtariffphoto_wrong(m: Message):
    await m.answer("Нужно именно фото (не файл и не текст). Отправьте ещё раз или нажмите «Готово».",
                   reply_markup=done_kb())


# --- обращения (обратная связь) ---
@admin.callback_query(F.data == "adm:fb")
async def adm_fb(c: CallbackQuery, state: FSMContext):
    await state.clear()
    rows = db("SELECT * FROM feedback ORDER BY id DESC LIMIT 20", fetch=True)
    kb = InlineKeyboardBuilder()
    for r in rows:
        mark = "✅" if r["answered"] else "🆕"
        preview = (r["text"] or "фото")[:25].replace("\n", " ")
        kb.button(text=f"{mark} #{r['id']} {r['name'][:15]}: {preview}", callback_data=f"adm:fbview:{r['id']}")
    kb.adjust(1)
    kb.row(back_btn("adm"))
    text = ("📩 <b>Обращения</b>\n🆕 — без ответа, ✅ — отвечено. Показаны последние 20."
            if rows else "📩 Обращений пока нет.")
    await show(c, text, kb.as_markup())


@admin.callback_query(F.data.startswith("adm:fbview:"))
async def adm_fb_view(c: CallbackQuery, state: FSMContext):
    await state.clear()
    r = db("SELECT * FROM feedback WHERE id=?", (int(c.data.split(":")[2]),), fetch=True)
    if not r:
        return await adm_fb(c, state)
    r = r[0]
    kb = InlineKeyboardBuilder()
    kb.button(text="✉️ Ответить", callback_data=f"fb:reply:{r['id']}")
    kb.button(text="🗑 Удалить", callback_data=f"adm:fbdel:{r['id']}")
    kb.adjust(1)
    kb.row(back_btn("adm:fb"))
    await show(c, fb_card(r), kb.as_markup(), photo=r["photo"])


@admin.callback_query(F.data.startswith("adm:fbdel:"))
async def adm_fb_del(c: CallbackQuery, state: FSMContext):
    db("DELETE FROM feedback WHERE id=?", (int(c.data.split(":")[2]),))
    await adm_fb(c, state)


@admin.callback_query(F.data.startswith("fb:reply:"))
async def fb_reply_start(c: CallbackQuery, state: FSMContext):
    fid = int(c.data.split(":")[2])
    r = db("SELECT * FROM feedback WHERE id=?", (fid,), fetch=True)
    if not r:
        return await c.answer("Обращение не найдено", show_alert=True)
    await state.set_state(FbReply.text)
    await state.update_data(fid=fid)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="✖️ Отмена", callback_data="adm"))
    # новым сообщением, чтобы обращение осталось перед глазами
    await c.message.answer(f"✉️ Ответ для {user_link(r[0])} (обращение #{fid}).\n"
                           "Отправьте текст или фото с подписью.", reply_markup=kb.as_markup())
    await c.answer()


@admin.message(FbReply.text)
async def fb_reply_send(m: Message, state: FSMContext, bot: Bot):
    fid = (await state.get_data())["fid"]
    r = db("SELECT * FROM feedback WHERE id=?", (fid,), fetch=True)
    if not r:
        await state.clear()
        return await m.answer("Обращение уже удалено.")
    text = (m.text or m.caption or "").strip()
    photo = m.photo[-1].file_id if m.photo else None
    if not text and not photo:
        return await m.answer("Отправьте текст или фото (можно с подписью).")
    kb = InlineKeyboardBuilder()
    kb.button(text="✍️ Ответить", callback_data="fb:wnew")
    kb.button(text="⬅️ В меню", callback_data="menu")
    kb.adjust(1)
    body = "💬 <b>Ответ от репетитора</b>" + (f"\n\n{esc(text)}" if text else "")
    try:
        await send_screen(bot, r[0]["user_id"], body, kb.as_markup(), photo)
    except Exception:
        logging.exception("Не удалось отправить ответ пользователю")
        await state.clear()
        return await m.answer("Не удалось доставить ответ: возможно, человек заблокировал бота. "
                              "Можно написать ему напрямую по юзернейму.")
    db("UPDATE feedback SET answered=1 WHERE id=?", (fid,))
    await state.clear()
    kb2 = InlineKeyboardBuilder()
    kb2.button(text="📩 К обращениям", callback_data="adm:fb")
    await m.answer("Ответ отправлен ✅", reply_markup=kb2.as_markup())


# --- раздел «Обратная связь»: текст и фото для учеников ---
@admin.callback_query(F.data == "adm:fbset")
async def adm_fbset(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text = get_setting("fb_text")
    photo = get_setting("fb_photo") or None
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Изменить текст", callback_data="adm:fbset_text")
    kb.button(text="📷 Заменить фото" if photo else "📷 Прикрепить фото", callback_data="adm:fbset_photo")
    if photo:
        kb.button(text="🧹 Убрать фото", callback_data="adm:fbset_photo_del")
    if text:
        kb.button(text="↩️ Вернуть стандартный текст", callback_data="adm:fbset_text_del")
    kb.adjust(1)
    kb.row(back_btn("adm"))
    body = esc(text) if text and text.strip() else DEFAULT_FEEDBACK
    await show(c, "💬 <b>Раздел «Обратная связь»</b> (так его видят ученики):\n\n" + body,
               kb.as_markup(), photo=photo)


@admin.callback_query(F.data == "adm:fbset_text")
async def adm_fbset_text(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditFbText.text)
    await show(c, "Отправьте новый текст раздела обычным сообщением.")


@admin.message(EditFbText.text)
async def adm_fbset_text_save(m: Message, state: FSMContext):
    if not m.text or not m.text.strip():
        return await m.answer("Отправьте текст обычным сообщением.")
    if len(m.text) > 3500:
        return await m.answer("Слишком длинно. Сократите текст до 3500 символов.")
    set_setting("fb_text", m.text)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="💬 К разделу", callback_data="adm:fbset")
    await m.answer("Текст сохранён ✅", reply_markup=kb.as_markup())


@admin.callback_query(F.data == "adm:fbset_text_del")
async def adm_fbset_text_del(c: CallbackQuery, state: FSMContext):
    del_setting("fb_text")
    await adm_fbset(c, state)


@admin.callback_query(F.data == "adm:fbset_photo")
async def adm_fbset_photo(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditFbPhoto.photo)
    await show(c, "Пришлите фото для раздела (как обычное фото, не как файл).")


@admin.message(EditFbPhoto.photo, F.photo)
async def adm_fbset_photo_save(m: Message, state: FSMContext):
    set_setting("fb_photo", m.photo[-1].file_id)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="💬 К разделу", callback_data="adm:fbset")
    await m.answer("Фото сохранено ✅", reply_markup=kb.as_markup())


@admin.message(EditFbPhoto.photo)
async def adm_fbset_photo_wrong(m: Message):
    await m.answer("Нужно именно фото (не файл и не текст). Отправьте ещё раз.")


@admin.callback_query(F.data == "adm:fbset_photo_del")
async def adm_fbset_photo_del(c: CallbackQuery, state: FSMContext):
    del_setting("fb_photo")
    await adm_fbset(c, state)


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
    if not m.text:
        return await m.answer("Отправьте название текстом.")
    await state.update_data(title=m.text)
    await state.set_state(AddLink.url)
    await m.answer("Ссылка? (https://... или @username для Telegram)")


@admin.message(AddLink.url)
async def adm_link_url(m: Message, state: FSMContext):
    if not m.text:
        return await m.answer("Отправьте ссылку текстом.")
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
    await state.clear()
    photo = get_welcome_photo()
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Изменить текст", callback_data="adm:welcome_text")
    kb.button(text="📷 Заменить фото" if photo else "📷 Прикрепить фото", callback_data="adm:welcome_photo")
    if photo:
        kb.button(text="🧹 Убрать фото", callback_data="adm:welcome_photo_del")
    kb.adjust(1)
    kb.row(back_btn("adm"))
    await show(c, "👋 <b>Приветствие</b> (так его видят ученики):\n\n" + esc(get_welcome()),
               kb.as_markup(), photo=photo)


@admin.callback_query(F.data == "adm:welcome_text")
async def adm_welcome_text(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditWelcome.text)
    await show(c, "Отправьте новый текст приветствия обычным сообщением.")


@admin.message(EditWelcome.text)
async def adm_welcome_save(m: Message, state: FSMContext):
    if not m.text or not m.text.strip():
        await m.answer("Отправьте текст обычным сообщением.")
        return
    set_setting("welcome", m.text)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="👋 К приветствию", callback_data="adm:welcome")
    await m.answer("Приветствие обновлено ✅", reply_markup=kb.as_markup())


@admin.callback_query(F.data == "adm:welcome_photo")
async def adm_welcome_photo(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditWelcomePhoto.photo)
    await show(c, "Пришлите фото для приветствия (как обычное фото, не как файл).")


@admin.message(EditWelcomePhoto.photo, F.photo)
async def adm_welcome_photo_save(m: Message, state: FSMContext):
    set_setting("welcome_photo", m.photo[-1].file_id)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="👋 К приветствию", callback_data="adm:welcome")
    await m.answer("Фото приветствия сохранено ✅", reply_markup=kb.as_markup())


@admin.message(EditWelcomePhoto.photo)
async def adm_welcome_photo_wrong(m: Message):
    await m.answer("Нужно именно фото (не файл и не текст). Отправьте ещё раз.")


@admin.callback_query(F.data == "adm:welcome_photo_del")
async def adm_welcome_photo_del(c: CallbackQuery, state: FSMContext):
    del_setting("welcome_photo")
    await adm_welcome(c, state)


# --- правила ---
@admin.callback_query(F.data == "adm:rules")
async def adm_rules(c: CallbackQuery, state: FSMContext):
    await state.clear()
    text = get_setting("rules")
    photo = get_setting("rules_photo") or None
    kb = InlineKeyboardBuilder()
    kb.button(text="✏️ Изменить текст" if text else "✏️ Добавить текст", callback_data="adm:rules_text")
    kb.button(text="📷 Заменить фото" if photo else "📷 Прикрепить фото", callback_data="adm:rules_photo")
    if photo:
        kb.button(text="🧹 Убрать фото", callback_data="adm:rules_photo_del")
    if text:
        kb.button(text="❌ Удалить правила", callback_data="adm:rules_del")
    kb.adjust(1)
    kb.row(back_btn("adm"))
    body = esc(text) if text and text.strip() else "Правила пока не заданы."
    await show(c, "📜 <b>Правила</b> (так их видят ученики):\n\n" + body, kb.as_markup(), photo=photo)


@admin.callback_query(F.data == "adm:rules_text")
async def adm_rules_text(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditRules.text)
    await show(c, "Отправьте текст правил обычным сообщением (до 3500 символов).")


@admin.message(EditRules.text)
async def adm_rules_save(m: Message, state: FSMContext):
    if not m.text or not m.text.strip():
        return await m.answer("Отправьте текст обычным сообщением.")
    if len(m.text) > 3500:
        return await m.answer("Слишком длинно. Сократите текст до 3500 символов и отправьте снова.")
    set_setting("rules", m.text)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="📜 К правилам", callback_data="adm:rules")
    await m.answer("Правила сохранены ✅", reply_markup=kb.as_markup())


@admin.callback_query(F.data == "adm:rules_photo")
async def adm_rules_photo(c: CallbackQuery, state: FSMContext):
    await state.set_state(EditRulesPhoto.photo)
    await show(c, "Пришлите фото для раздела «Правила» (как обычное фото, не как файл).")


@admin.message(EditRulesPhoto.photo, F.photo)
async def adm_rules_photo_save(m: Message, state: FSMContext):
    set_setting("rules_photo", m.photo[-1].file_id)
    await state.clear()
    kb = InlineKeyboardBuilder()
    kb.button(text="📜 К правилам", callback_data="adm:rules")
    await m.answer("Фото сохранено ✅", reply_markup=kb.as_markup())


@admin.message(EditRulesPhoto.photo)
async def adm_rules_photo_wrong(m: Message):
    await m.answer("Нужно именно фото (не файл и не текст). Отправьте ещё раз.")


@admin.callback_query(F.data == "adm:rules_photo_del")
async def adm_rules_photo_del(c: CallbackQuery, state: FSMContext):
    del_setting("rules_photo")
    await adm_rules(c, state)


@admin.callback_query(F.data == "adm:rules_del")
async def adm_rules_del(c: CallbackQuery, state: FSMContext):
    del_setting("rules")
    del_setting("rules_photo")
    await adm_rules(c, state)


# ---------- Запуск ----------
async def main():
    logging.basicConfig(level=logging.INFO)
    logging.info("=== ВЕРСИЯ КОДА: v5 (обратная связь + тарифы только с фото) ===")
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
