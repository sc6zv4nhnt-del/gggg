import os, re, json, html, sqlite3, logging
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from gspread.utils import PasteType
from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb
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
db = sqlite3.connect(":memory:")   # только кеш, всё хранится в таблице
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS ops(id INTEGER PRIMARY KEY, kind TEXT, day TEXT,
  amount REAL, category TEXT, note TEXT, row INTEGER);
CREATE TABLE IF NOT EXISTS words(word TEXT, kind TEXT, category TEXT,
  PRIMARY KEY(word, kind));
""")

try:
    db.execute("ALTER TABLE ops ADD COLUMN raw TEXT")
except sqlite3.OperationalError:
    pass

# --- Память бота на листе «Бот_память»: переживает перезапуски ---
try:
    memory = book.worksheet("Бот_память")
except gspread.WorksheetNotFound:
    memory = book.add_worksheet("Бот_память", rows=501, cols=12)


def persist():
    db.commit()
    ops = db.execute("""SELECT id,kind,day,amount,category,note,row,raw FROM ops
        ORDER BY id DESC LIMIT 500""").fetchall()
    words = db.execute("SELECT word,kind,category FROM words LIMIT 500").fetchall()

    def pad(rows, width):
        data = [["" if v is None else v for v in r] for r in rows]
        return data + [[""] * width] * (500 - len(data))
    try:
        memory.batch_update([{"range": "A2:H501", "values": pad(ops, 8)},
                             {"range": "J2:L501", "values": pad(words, 3)}])
    except Exception:
        logging.exception("memory")


def restore():
    for rng, table, width in (("A2:H501", "ops(id,kind,day,amount,category,note,row,raw)", 8),
                              ("J2:L501", "words(word,kind,category)", 3)):
        for r in memory.get(rng, value_render_option="UNFORMATTED_VALUE"):
            if r and r[0] != "":
                r = [None if v == "" else v for v in r + [""] * (width - len(r))]
                if width == 8:
                    r[5] = r[5] or ""
                db.execute(f"INSERT OR REPLACE INTO {table} VALUES({','.join('?' * width)})", r)
    db.commit()


def refresh():
    """Перечитывает все доходы и расходы из таблицы, включая внесённые вручную."""
    db.execute("DROP TABLE IF EXISTS sheet_ops")
    db.execute("CREATE TABLE sheet_ops(kind, day, category, amount, n)")
    for kind, name, rng, d, c, a in (("exp", "Расходы", "A2:C", 0, 1, 2),
                                     ("inc", "Доходы", "B2:D", 0, 1, 2)):
        rows = book.worksheet(name).get(rng, value_render_option="UNFORMATTED_VALUE")
        for n, r in enumerate(rows):
            if len(r) > a and isinstance(r[d], (int, float)) and isinstance(r[a], (int, float)):
                day = date(1899, 12, 30) + timedelta(days=int(r[d]))
                db.execute("INSERT INTO sheet_ops VALUES(?,?,?,?,?)",
                           (kind, day.isoformat(), str(r[c]), r[a], n))


restore()

# Сокращения: слово -> (тип, категория). В комментарий они не попадают.
ALIASES = {}
for kind, cat, words in [
    ("inc", "Чаевые", "чай чаи чаевые чай+ чаев"),
    ("inc", "Зарплата", "зп зпшка зарплата зарплату аванс получка"),
    ("inc", "Такси", "такси тх"),
    ("inc", "Кешбэк", "кешбэк кешбек кэшбэк кэшбек кб"),
    ("inc", "Настойки свои", "настойки настойка"),
    ("exp", "Еда вне дома", "еда"),
    ("exp", "Продукты", "прод продукты проды"),
    ("exp", "Бары и рестораны", "бары рест ресторан"),
    ("exp", "Транспорт", "транс транспорт"),
    ("exp", "Регулярные", "рег регулярные"),
    ("exp", "Здоровье/гигиена", "здоровье гигиена"),
    ("exp", "Одежда", "одежда шмот"),
    ("exp", "Развлечения", "развл развлечения"),
    ("exp", "Мойка авто", "мойка"),
    ("exp", "Спорт", "спорт"),
    ("exp", "Всё для дома", "дом"),
    ("exp", "Квартира: квартплата и хкх", "квартплата жкх хкх коммуналка"),
]:
    for w in words.split():
        ALIASES[w] = (kind, cat)

# Подсказки для категории: эти слова остаются в комментарии
HINTS = {"кофе": "Еда вне дома", "обед": "Еда вне дома", "бенз": "Транспорт",
         "бензин": "Транспорт", "метро": "Транспорт", "аптека": "Здоровье/гигиена",
         "бар": "Бары и рестораны", "кино": "Развлечения", "зал": "Спорт"}

MENU = ReplyKeyboardMarkup([["📊 Сегодня", "📅 Месяц"], ["🧾 Последние", "❓ Помощь"]],
                           resize_keyboard=True)
HELP = ("<b>Пиши коротко</b>\n<code>250 чай</code> — чаевые\n<code>50000 зп</code> — зарплата\n"
        "<code>300 кофе</code> — расход с комментарием\n<code>вчера 2000 бенз</code>\n"
        "<code>+1000 подарок</code> — плюс означает доход\n\nМожно несколько строк сразу.")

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


def match(name, kind):
    return next((c for c in categories(kind) if c.strip() == name.strip()), None)


def classify(note, plus):
    """Возвращает (тип, категория или None, комментарий)."""
    words = re.findall(r"\w+", note.lower())
    allowed = ("inc",) if plus else ("inc", "exp")
    found = None
    for w in words:   # сначала то, что ты выбирал сам
        r = db.execute("SELECT kind, category FROM words WHERE word=?", (w,)).fetchone()
        if r and r["kind"] in allowed:
            found = (r["kind"], r["category"])
            break
    if not found:
        found = next((ALIASES[w] for w in words
                      if w in ALIASES and ALIASES[w][0] in allowed), None)
    if not found:
        found = next((("exp", HINTS[w]) for w in words if w in HINTS and not plus), None)
    if not found:
        found = next(((k, c) for k in allowed for c in categories(k)
                      if c.strip().lower() in note.lower()), None)
    kind, cat = found or ("inc" if plus else "exp", None)
    cat = match(cat, kind) if cat else None
    if cat:   # убираем сокращение и название категории из комментария
        note = re.sub(re.escape(cat.strip()), "", note, flags=re.I)
        note = " ".join(t for t in note.split()
                        if ALIASES.get(t.lower().strip(".,")) != (kind, cat.strip()))
    return kind, cat, note.strip(" ,.-")


def get(op_id):
    return db.execute("SELECT * FROM ops WHERE id=?", (op_id,)).fetchone()


def money(x):
    return f"{x:,.2f}".replace(",", " ").removesuffix(".00") + " ₽"


def total(kind, since, until):
    return db.execute("""SELECT COALESCE(SUM(amount),0) FROM sheet_ops WHERE kind=?
        AND category IS NOT NULL AND day BETWEEN ? AND ?""", (kind, since, until)).fetchone()[0]


def picker(op_id, kind):
    buttons = [Btn(c.strip(), callback_data=f"c:{op_id}:{i}")
               for i, c in enumerate(categories(kind))]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    other = "⇄ Это доход" if kind == "exp" else "⇄ Это расход"
    rows.append([Btn(other, callback_data=f"k:{op_id}"),
                 Btn("✖ Отмена", callback_data=f"u:{op_id}")])
    return Kb(rows)


async def save(op_id, send):
    op = get(op_id)
    if not op or op["row"]:
        return
    try:
        row = write(op)
        db.execute("UPDATE ops SET row=? WHERE id=?", (row, op_id))
        persist()
        status = "✅ в таблице"
    except Exception:
        logging.exception("sheet")
        status = "⚠️ только в боте, повтори /sync"
    icon = "🟢 +" if op["kind"] == "inc" else "🔴 −"
    today = datetime.now(TZ).date().isoformat()
    refresh()
    day_sum = total(op["kind"], today, today)
    label = "Доход" if op["kind"] == "inc" else "Расход"
    note = f"\n💬 {html.escape(op['note'])}" if op["note"] else ""
    await send(f"{icon}<b>{money(op['amount'])}</b>\n🏷 {html.escape(op['category'].strip())}{note}\n"
               f"🗓 {op['day'][8:]}.{op['day'][5:7]} · {status}\n\n"
               f"<i>{label} за сегодня: {money(day_sum)}</i>",
               parse_mode="HTML",
               reply_markup=Kb([[Btn("✏️ Изменить", callback_data=f"e:{op_id}"),
                                 Btn("🗑 Удалить", callback_data=f"u:{op_id}")]]))


def clear_row(op):
    if op["row"]:
        name, rng = (("Расходы", "A{0}:D{0}") if op["kind"] == "exp"
                     else ("Доходы", "B{0}:D{0}"))
        ws = book.worksheet(name)
        cell = ("C" if op["kind"] == "exp" else "D") + str(op["row"])
        if ws.acell(cell, value_render_option="UNFORMATTED_VALUE").value != op["amount"]:
            raise RuntimeError("row changed")
        ws.batch_clear([rng.format(op["row"])])


def report(period):
    refresh()
    now = datetime.now(TZ).date()
    today = now.isoformat()
    since = today if period == "today" else today[:8] + "01"
    title = "📊 Сегодня" if period == "today" else "📅 Этот месяц"
    inc, exp = total("inc", since, today), total("exp", since, today)
    out = [f"<b>{title}</b>", f"🟢 Доходы: <b>{money(inc)}</b>",
           f"🔴 Расходы: <b>{money(exp)}</b>", f"💰 Баланс: <b>{money(inc - exp)}</b>"]
    for kind, name in (("exp", "Расходы"), ("inc", "Доходы")):
        rows = db.execute("""SELECT category, SUM(amount) s FROM sheet_ops WHERE kind=?
            AND category IS NOT NULL AND day BETWEEN ? AND ?
            GROUP BY category ORDER BY s DESC""", (kind, since, today)).fetchall()
        if rows:
            out.append(f"\n<b>{name}</b>")
        for r in rows:
            share = r["s"] / sum(x["s"] for x in rows)
            bar = "▰" * round(share * 10) + "▱" * (10 - round(share * 10))
            out.append(f"{html.escape(r['category'].strip())} · {money(r['s'])}\n"
                       f"<code>{bar}</code> {share:.0%}")
    if period == "month":
        end = now.replace(day=1) - timedelta(days=1)
        same = end.replace(day=min(now.day, end.day))
        before = total("exp", end.replace(day=1).isoformat(), same.isoformat())
        if before:
            out.append(f"\nРасходы к прошлому месяцу на эту дату: {(exp - before) / before:+.0%}")
    out.append("\n<i>По данным твоей таблицы</i>")
    return "\n".join(out)


def recent():
    refresh()
    rows = db.execute("""SELECT * FROM sheet_ops
        ORDER BY day DESC, n DESC LIMIT 10""").fetchall()
    return "\n".join(
        f"{'🟢' if r['kind'] == 'inc' else '🔴'} {r['day'][8:]}.{r['day'][5:7]} · "
        f"<b>{money(r['amount'])}</b> · {html.escape(r['category'].strip())}" for r in rows
    ) or "Пока пусто"


async def on_text(update: Update, _):
    msg = update.message
    if update.effective_user.id != OWNER:
        await msg.reply_text(f"Это личный бот. Твой ID: {update.effective_user.id}")
        return
    text = msg.text.strip()
    screens = {"📊 Сегодня": lambda: report("today"), "/today": lambda: report("today"),
               "📅 Месяц": lambda: report("month"), "/month": lambda: report("month"),
               "🧾 Последние": recent, "❓ Помощь": lambda: HELP, "/start": lambda: HELP}
    if text in screens:
        await msg.reply_text(screens[text](), parse_mode="HTML", reply_markup=MENU)
        return
    for line in filter(None, text.splitlines()):
        p = parse(line)
        if not p:
            await msg.reply_text("Не нашёл сумму. Пример: 250 чай", reply_markup=MENU)
            continue
        plus, day, amount, raw = p
        kind, cat, note = classify(raw, plus)
        cur = db.execute("INSERT INTO ops(kind,day,amount,category,note,raw) VALUES(?,?,?,?,?,?)",
                         (kind, day, amount, cat, note, raw))
        persist()
        if cat:
            await save(cur.lastrowid, msg.reply_text)
        else:
            await msg.reply_text(f"{money(amount)} · {raw}\nКакая категория?",
                                 reply_markup=picker(cur.lastrowid, kind))


async def on_button(update: Update, _):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != OWNER:
        return
    action, op_id, *extra = q.data.split(":")
    op = get(op_id)
    if not op:
        return
    if action in ("e", "k", "u"):
        try:
            clear_row(op)
        except RuntimeError:
            await q.edit_message_text("Эта строка в таблице уже изменилась, поправь её вручную")
            return
    if action == "c" and not op["category"]:
        cat = categories(op["kind"])[int(extra[0])]
        db.execute("UPDATE ops SET category=? WHERE id=?", (cat, op_id))
        for w in re.findall(r"[^\W\d]{2,}", (op["raw"] or "").lower()):
            db.execute("DELETE FROM words WHERE word=?", (w,))
            db.execute("INSERT INTO words VALUES(?,?,?)", (w, op["kind"], cat))
        persist()
        await save(op["id"], q.edit_message_text)
    elif action in ("e", "k"):
        kind = op["kind"]
        if action == "k":
            kind = "inc" if kind == "exp" else "exp"
        db.execute("UPDATE ops SET kind=?, category=NULL, row=NULL, note=? WHERE id=?",
                   (kind, op["raw"] or op["note"], op_id))
        persist()
        await q.edit_message_text(f"{money(op['amount'])}: выбери категорию",
                                  reply_markup=picker(op["id"], kind))
    elif action == "u":
        db.execute("DELETE FROM ops WHERE id=?", (op_id,))
        persist()
        await q.edit_message_text("🗑 Удалено")


async def sync(update: Update, _):
    if update.effective_user.id != OWNER:
        return
    ids = db.execute("SELECT id FROM ops WHERE row IS NULL AND category IS NOT NULL").fetchall()
    if not ids:
        await update.message.reply_text("Всё уже в таблице")
    for r in ids:
        await save(r["id"], update.message.reply_text)


app = Application.builder().token(os.environ["BOT_TOKEN"]).build()
app.add_handler(CommandHandler(["start", "today", "month"], on_text))
app.add_handler(CommandHandler("sync", sync))
app.add_handler(CallbackQueryHandler(on_button))
app.add_handler(MessageHandler(filters.TEXT, on_text))
app.run_polling()
