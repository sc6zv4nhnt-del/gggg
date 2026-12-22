import os, re, json, sqlite3, logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from gspread.utils import PasteType
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, filters)

load_dotenv()
logging.basicConfig(level=logging.WARNING)
OWNER = int(os.getenv("OWNER_ID", "0"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))

# Ключ сервисного аккаунта: JSON целиком в переменной GOOGLE_CREDENTIALS
# (для хостинга), либо файл service_account.json рядом (для локального запуска)
if os.getenv("GOOGLE_CREDENTIALS"):
    creds = json.loads(os.environ["GOOGLE_CREDENTIALS"])
    gc = gspread.service_account_from_dict(creds)
else:
    gc = gspread.service_account("service_account.json")
book = gc.open_by_key(os.environ["SHEET_ID"])
db = sqlite3.connect("money.db")
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS ops(id INTEGER PRIMARY KEY, kind TEXT, day TEXT,
  amount REAL, category TEXT, note TEXT, row INTEGER);
CREATE TABLE IF NOT EXISTS words(word TEXT, kind TEXT, category TEXT,
  PRIMARY KEY(word, kind));
""")

# Стартовые подсказки; остальное бот запоминает по твоим нажатиям
HINTS = {"кофе": "Еда вне дома", "обед": "Еда вне дома", "продукты": "Продукты",
         "бенз": "Транспорт", "мойка": "Мойка авто", "бар": "Бары и рестораны",
         "чаевые": "Чаевые", "чай": "Чаевые", "зарплата": "Зарплата", "кешбэк": "Кешбэк"}


def categories(kind):
    col = 2 if kind == "exp" else 9   # лист «Справочники»: B и I
    return [v for v in book.worksheet("Справочники").col_values(col)[1:] if v.strip()]


def parse(text):
    """'кофе 250', '+5000 зарплата', 'вчера такси 2 010,50'"""
    text = text.strip()
    day = datetime.now(TZ).date()
    if text.lower().startswith("вчера "):
        day, text = day - timedelta(days=1), text[6:]
    m = re.search(r"(\+)?(\d{1,3}(?: \d{3})+|\d+)([.,]\d{1,2})?", text)
    if not m:
        return None
    amount = float(m[2].replace(" ", "") + (m[3] or "").replace(",", "."))
    note = (text[:m.start()] + text[m.end():]).strip()
    return bool(m[1]), day.isoformat(), amount, note


def guess(note, kind):
    low = note.lower()
    cats = categories(kind)
    for c in cats:
        if c.strip().lower() in low:
            return c
    for w in re.findall(r"\w+", low):
        row = db.execute("SELECT category FROM words WHERE word=? AND kind=?", (w, kind)).fetchone()
        name = row["category"] if row else HINTS.get(w)
        for c in cats:
            if name and c.strip() == name.strip():
                return c
    return None


def write(op):
    """Пишет операцию в первую свободную строку и возвращает её номер."""
    safe = "'" + op["note"] if op["note"][:1] in "=+-" else op["note"]
    if op["kind"] == "exp":
        ws = book.worksheet("Расходы")
        date_col, first, last, formulas = 1, "A", "D", ("E", "F")
        values = [op["day"], op["category"], op["amount"], safe]
    else:
        ws = book.worksheet("Доходы")
        date_col, first, last, formulas = 2, "B", "D", ("A",)
        values = [op["day"], op["category"], op["amount"]]
    row = len(ws.col_values(date_col)) + 1
    if row > ws.row_count:
        ws.add_rows(200)
    ws.update(values=[values], range_name=f"{first}{row}:{last}{row}",
              value_input_option="USER_ENTERED")
    for col in formulas:   # если протянутые формулы закончились
        if not ws.acell(f"{col}{row}", value_render_option="FORMULA").value:
            ws.copy_range(f"{col}2", f"{col}{row}", paste_type=PasteType.formula)
    return row


async def save(op_id, send):
    op = db.execute("SELECT * FROM ops WHERE id=?", (op_id,)).fetchone()
    if not op or op["row"]:
        return
    try:
        row = write(op)
        db.execute("UPDATE ops SET row=? WHERE id=?", (row, op_id))
        db.commit()
        status = "Записал"
    except Exception:
        logging.exception("sheet")
        status = "Сохранил в боте, в таблицу не ушло (повторить: /sync)"
    note = f" ({op['note']})" if op["note"] else ""
    await send(f"{status}: {op['amount']:g} ₽, {op['category'].strip()}{note}, {op['day']}",
               reply_markup=Kb([[Btn("Отменить", callback_data=f"u:{op_id}")]]))


async def on_text(update: Update, _):
    if update.effective_user.id != OWNER:
        await update.message.reply_text(f"Это личный бот. Твой ID: {update.effective_user.id}")
        return
    p = parse(update.message.text)
    if not p:
        await update.message.reply_text("Напиши так: кофе 250 или +5000 зарплата")
        return
    plus, day, amount, note = p
    kind = "inc" if plus or guess(note, "inc") else "exp"
    cat = guess(note, kind)
    cur = db.execute("INSERT INTO ops(kind,day,amount,category,note) VALUES(?,?,?,?,?)",
                     (kind, day, amount, cat, note))
    db.commit()
    if cat:
        await save(cur.lastrowid, update.message.reply_text)
    else:
        buttons = [Btn(c.strip(), callback_data=f"c:{cur.lastrowid}:{i}")
                   for i, c in enumerate(categories(kind))]
        await update.message.reply_text(
            "Какая категория?",
            reply_markup=Kb([buttons[i:i + 2] for i in range(0, len(buttons), 2)]))


async def on_button(update: Update, _):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != OWNER:
        return
    action, op_id, *rest = q.data.split(":")
    op = db.execute("SELECT * FROM ops WHERE id=?", (op_id,)).fetchone()
    if not op:
        return
    if action == "c" and not op["category"]:
        cat = categories(op["kind"])[int(rest[0])]
        db.execute("UPDATE ops SET category=? WHERE id=?", (cat, op_id))
        for w in re.findall(r"[^\W\d]{3,}", op["note"].lower()):
            db.execute("INSERT OR REPLACE INTO words VALUES(?,?,?)", (w, op["kind"], cat))
        db.commit()
        await save(op["id"], q.edit_message_text)
    elif action == "u":
        if op["row"]:
            name, rng = (("Расходы", "A{0}:D{0}") if op["kind"] == "exp"
                         else ("Доходы", "B{0}:D{0}"))
            book.worksheet(name).batch_clear([rng.format(op["row"])])
        db.execute("DELETE FROM ops WHERE id=?", (op_id,))
        db.commit()
        await q.edit_message_text("Отменил")


async def report(update: Update, _):
    if update.effective_user.id != OWNER:
        return
    today = datetime.now(TZ).date().isoformat()
    since = today if update.message.text.startswith("/today") else today[:8] + "01"
    rows = db.execute("""SELECT kind, category, SUM(amount) s FROM ops
        WHERE day>=? AND category IS NOT NULL GROUP BY kind, category ORDER BY s DESC""",
                      (since,)).fetchall()
    out = []
    for kind, title in (("inc", "Доходы"), ("exp", "Расходы")):
        part = [r for r in rows if r["kind"] == kind]
        out.append(f"{title}: {sum(r['s'] for r in part):g} ₽")
        out += [f"  {r['category'].strip()}: {r['s']:g}" for r in part]
    await update.message.reply_text("Из записанного через бота\n" + "\n".join(out))


async def sync(update: Update, _):
    if update.effective_user.id != OWNER:
        return
    ids = db.execute("SELECT id FROM ops WHERE row IS NULL AND category IS NOT NULL").fetchall()
    if not ids:
        await update.message.reply_text("Всё уже в таблице")
    for r in ids:
        await save(r["id"], update.message.reply_text)


app = Application.builder().token(os.environ["BOT_TOKEN"]).build()
app.add_handler(CommandHandler(["today", "month"], report))
app.add_handler(CommandHandler("sync", sync))
app.add_handler(CallbackQueryHandler(on_button))
app.add_handler(MessageHandler(filters.TEXT, on_text))
app.run_polling()
