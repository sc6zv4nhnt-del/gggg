import os, re, json, html, sqlite3, logging, asyncio, time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from gspread.utils import PasteType
from dotenv import load_dotenv
from telegram import ReplyKeyboardMarkup, Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb
from telegram.error import BadRequest
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, filters)

load_dotenv()
logging.basicConfig(level=logging.WARNING)
OWNER = int(os.getenv("OWNER_ID", "0"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))
SUMMARY_TIME = os.getenv("SUMMARY_TIME", "23:00")   # вечерняя сводка

# Ключ сервисного аккаунта: JSON целиком в переменной GOOGLE_CREDENTIALS
# (для хостинга), либо файл service_account.json рядом (для локального запуска)
if os.getenv("GOOGLE_CREDENTIALS"):
    creds = json.loads(os.environ["GOOGLE_CREDENTIALS"])
    gc = gspread.service_account_from_dict(creds, http_client=gspread.BackOffHTTPClient)
else:
    gc = gspread.service_account("service_account.json", http_client=gspread.BackOffHTTPClient)
book = gc.open_by_key(os.environ["SHEET_ID"])
db = sqlite3.connect(":memory:")   # только кеш, всё хранится в таблице
db.row_factory = sqlite3.Row
# Все обращения к Google идут по очереди в одном фоновом потоке, а база sqlite
# используется только в основном: так бот не зависает и записи не пересекаются
google = ThreadPoolExecutor(max_workers=1)
lock = asyncio.Lock()   # чтобы кнопки не срабатывали посреди записи
inflight = set()        # операции, которые сейчас записываются
trash = {}              # удалённое, чтобы можно было вернуть (до перезапуска)
last_id = 0


def new_id():
    """Номера не повторяются, чтобы старые кнопки не попали в новую запись."""
    global last_id
    last_id = max(last_id + 1, int(time.time() * 1000))
    return last_id


async def in_google(func, *args):
    return await asyncio.get_running_loop().run_in_executor(google, func, *args)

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
    google.submit(upload_memory, [{"range": "A2:H501", "values": pad(ops, 8)},
                                  {"range": "J2:L501", "values": pad(words, 3)}])


def upload_memory(data):
    try:
        memory.batch_update(data)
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


SHEETS = {}


def sheet(name):   # каждый поиск листа тратит лимит Google, поэтому запоминаем
    if name not in SHEETS:
        SHEETS[name] = book.worksheet(name)
    return SHEETS[name]


def fetch():
    """Одним запросом читает все операции (включая ручные) и списки категорий."""
    answer = book.values_batch_get(
        ["Расходы!A2:D", "Доходы!B2:D", "Справочники!B2:B", "Справочники!I2:I"],
        params={"valueRenderOption": "UNFORMATTED_VALUE"})
    exp, inc, exp_cats, inc_cats = [r.get("values", []) for r in answer["valueRanges"]]
    result = []
    for kind, rows in (("exp", exp), ("inc", inc)):
        for n, r in enumerate(rows):
            if len(r) > 2 and isinstance(r[0], (int, float)) and isinstance(r[2], (int, float)):
                day = date(1899, 12, 30) + timedelta(days=int(r[0]))
                note = str(r[3]) if kind == "exp" and len(r) > 3 else ""
                result.append((kind, day.isoformat(), str(r[1]), r[2], n, note))
    cats = {kind: [str(r[0]) for r in rows if r and str(r[0]).strip()]
            for kind, rows in (("exp", exp_cats), ("inc", inc_cats))}
    return result, cats


CATS = {}


def apply(data):
    rows, cats = data
    db.execute("DROP TABLE IF EXISTS sheet_ops")
    db.execute("CREATE TABLE sheet_ops(kind, day, category, amount, n, note)")
    db.executemany("INSERT INTO sheet_ops VALUES(?,?,?,?,?,?)", rows)
    CATS.update(cats)


async def refresh():
    apply(await in_google(fetch))


restore()
apply(fetch())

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

MENU = ReplyKeyboardMarkup([["📊 Статистика"], ["🧾 Последние", "❓ Помощь"]],
                           resize_keyboard=True)
HELP = ("<b>Пиши коротко</b>\n<code>250 чай</code> — чаевые\n<code>50000 зп</code> — зарплата\n"
        "<code>300 кофе</code> — расход с комментарием\n<code>вчера 2000 бенз</code>\n"
        "<code>+1000 подарок</code> — плюс означает доход\n\nМожно несколько строк сразу.")

def categories(kind):
    return CATS[kind]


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
        ws = sheet("Расходы")
        date_col, first, last, formulas = 1, "A", "D", ("E", "F")
        values = [op["day"], op["category"], op["amount"], safe]
    else:
        ws = sheet("Доходы")
        date_col, first, last, formulas = 2, "B", "D", ("A",)
        values = [op["day"], op["category"], op["amount"]]
    row = len(ws.col_values(date_col)) + 1
    if row > ws.row_count:
        ws.add_rows(200)
    ws.update(values=[values], range_name=f"{first}{row}:{last}{row}",
              value_input_option="USER_ENTERED")
    try:   # строка уже записана: ошибка здесь не повод писать её второй раз
        for col in formulas:   # если протянутые формулы закончились
            if not ws.acell(f"{col}{row}", value_render_option="FORMULA").value:
                ws.copy_range(f"{col}2", f"{col}{row}", paste_type=PasteType.formula)
    except Exception:
        logging.exception("formulas")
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
    whole = int(Decimal(str(x)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return f"{whole:,}".replace(",", " ") + " ₽"


def total(kind, since, until):
    return db.execute("""SELECT COALESCE(SUM(amount),0) FROM sheet_ops WHERE kind=?
        AND category IS NOT NULL AND day BETWEEN ? AND ?""", (kind, since, until)).fetchone()[0]


def picker(op, kind):
    op_id = op["id"]
    buttons = [Btn(c.strip(), callback_data=f"c:{op_id}:{i}:{kind}")
               for i, c in enumerate(categories(kind))]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    other = "inc" if kind == "exp" else "exp"
    back = f"o:{op_id}" if op["category"] else f"u:{op_id}"
    rows.append([Btn("⇄ Это доход" if kind == "exp" else "⇄ Это расход",
                     callback_data=f"k:{op_id}:{other}"),
                 Btn("✖ Отмена", callback_data=back)])
    return Kb(rows)


def short(op):
    icon = "🟢 +" if op["kind"] == "inc" else "🔴 −"
    note = f" · {html.escape(op['note'])}" if op["note"] else ""
    return (f"{icon}<b>{money(op['amount'])}</b> · "
            f"{html.escape(op['category'].strip())}{note}")


def today_total(kind):
    today = datetime.now(TZ).date().isoformat()
    result = total(kind, today, today)
    for i in inflight:   # ещё не записанные тоже считаем
        p = get(i)
        if p and not p["row"] and p["kind"] == kind and p["day"] == today:
            result += p["amount"]
    return result


def card(op, status):
    icon = "🟢 +" if op["kind"] == "inc" else "🔴 −"
    label = "Доход" if op["kind"] == "inc" else "Расход"
    note = f"\n💬 {html.escape(op['note'])}" if op["note"] else ""
    text = (f"{icon}<b>{money(op['amount'])}</b>\n🏷 {html.escape(op['category'].strip())}{note}\n"
            f"🗓 {op['day'][8:]}.{op['day'][5:7]} · {status}\n\n"
            f"<i>{label} за сегодня: {money(today_total(op['kind']))}</i>")
    i = op["id"]
    other, name = ("inc", "доход") if op["kind"] == "exp" else ("exp", "расход")
    buttons = Kb([[Btn("🏷 Категория", callback_data=f"e:{i}"),
                   Btn("✏️ Сумма и текст", callback_data=f"a:{i}")],
                  [Btn(f"⇄ Это {name}", callback_data=f"k:{i}:{other}"),
                   Btn("🗑 Удалить", callback_data=f"u:{i}")]])
    return {"text": text, "parse_mode": "HTML", "reply_markup": buttons}


def view(ids, failed=()):
    """Карточка одной записи или общая на всю пачку."""
    ops = [op for op in map(get, ids) if op and op["category"]]
    if not ops:
        return None

    def mark(op):
        return "⚠️" if op["id"] in failed else "✅" if op["row"] else "⏳"
    if len(ids) == 1:
        words = {"✅": "✅ в таблице", "⏳": "⏳ записываю…",
                 "⚠️": "⚠️ только в боте, повтори /sync"}
        return card(ops[0], words[mark(ops[0])])
    out = [f"<b>Записей: {len(ops)}</b>"]
    out += [f"{n}. {short(op)} {mark(op)}" for n, op in enumerate(ops, 1)]
    out.append(f"\n<i>За сегодня: доход {money(today_total('inc'))}, "
               f"расход {money(today_total('exp'))}</i>")
    if failed:
        out.append("⚠️ — только в боте, повтори /sync")
    out.append("Изменить запись — нажми её номер.")
    buttons = [Btn(f"✏️ {n}", callback_data=f"o:{op['id']}") for n, op in enumerate(ops, 1)]
    return {"text": "\n".join(out), "parse_mode": "HTML",
            "reply_markup": Kb([buttons[i:i + 4] for i in range(0, len(buttons), 4)])}


async def save(ids, send, app):
    ids = [i for i in ids if (op := get(i)) and not op["row"] and i not in inflight]
    if not ids:
        return
    inflight.update(ids)
    message = None
    try:
        message = await send(**view(ids))
    except Exception:
        logging.exception("card")
    app.create_task(finish(ids, message))


async def finish(ids, message):
    async with lock:
        failed = set()
        try:
            for op_id in ids:
                op = get(op_id)
                if not op or op["row"] or not op["category"]:
                    continue
                try:
                    row = await in_google(write, dict(op))
                    db.execute("UPDATE ops SET row=? WHERE id=?", (row, op_id))
                    db.execute("INSERT INTO sheet_ops VALUES(?,?,?,?,?,?)",
                               (op["kind"], op["day"], op["category"], op["amount"],
                                row - 2, op["note"]))
                    persist()
                except Exception:
                    logging.exception("sheet")
                    failed.add(op_id)
            if not inflight - set(ids):   # перечитываем таблицу один раз
                await safe_refresh()
            shown = view(ids, failed)
            if message and shown:
                await message.edit_text(**shown)
        finally:
            inflight.difference_update(ids)


async def safe_refresh():
    try:
        await refresh()
    except Exception:
        logging.exception("refresh")


def check_row(op):
    """Возвращает лист, убедившись, что в строке всё ещё эта запись."""
    ws = sheet("Расходы" if op["kind"] == "exp" else "Доходы")
    cell = ("C" if op["kind"] == "exp" else "D") + str(op["row"])
    if ws.acell(cell, value_render_option="UNFORMATTED_VALUE").value != op["amount"]:
        raise RuntimeError("row changed")
    return ws


def clear_row(op):
    if op["row"]:
        rng = "A{0}:D{0}" if op["kind"] == "exp" else "B{0}:D{0}"
        check_row(op).batch_clear([rng.format(op["row"])])


def update_row(old, new):
    """Переписывает запись на том же месте."""
    ws = check_row(old)
    note = "'" + new["note"] if new["note"][:1] in "=+-" else new["note"]
    values = [new["day"], new["category"], new["amount"]]
    first = "B"
    if new["kind"] == "exp":
        values, first = values + [note], "A"
    ws.update(values=[values], range_name=f"{first}{old['row']}:D{old['row']}",
              value_input_option="USER_ENTERED")


async def change(old, **fields):
    """Меняет запись в таблице (если она там есть) и в боте."""
    new = {**dict(old), **fields}
    if old["row"]:
        await in_google(update_row, dict(old), new)
    db.execute("UPDATE ops SET day=?, amount=?, category=?, note=? WHERE id=?",
               (new["day"], new["amount"], new["category"], new["note"], new["id"]))
    persist()
    await safe_refresh()


def report(since, until, title, compare=False):
    inc, exp = total("inc", since, until), total("exp", since, until)
    out = [f"<b>{title}</b>", f"🟢 Доходы: <b>{money(inc)}</b>",
           f"🔴 Расходы: <b>{money(exp)}</b>", f"💰 Баланс: <b>{money(inc - exp)}</b>"]
    for kind, name in (("exp", "Расходы"), ("inc", "Доходы")):
        rows = db.execute("""SELECT category, SUM(amount) s FROM sheet_ops WHERE kind=?
            AND category IS NOT NULL AND day BETWEEN ? AND ?
            GROUP BY category ORDER BY s DESC""", (kind, since, until)).fetchall()
        if rows:
            out.append(f"\n<b>{name}</b>")
        for r in rows:
            share = r["s"] / sum(x["s"] for x in rows)
            bar = "▰" * round(share * 10) + "▱" * (10 - round(share * 10))
            out.append(f"{html.escape(r['category'].strip())} · {money(r['s'])}\n"
                       f"<code>{bar}</code> {share:.0%}")
    if compare:
        now = datetime.now(TZ).date()
        end = now.replace(day=1) - timedelta(days=1)
        same = end.replace(day=min(now.day, end.day))
        before = total("exp", end.replace(day=1).isoformat(), same.isoformat())
        if before:
            out.append(f"\nРасходы к прошлому месяцу на эту дату: {(exp - before) / before:+.0%}")
    out.append("\n<i>По данным твоей таблицы</i>")
    return "\n".join(out)


STATS = Kb([[Btn("Сегодня", callback_data="s:today"), Btn("Вчера", callback_data="s:yesterday")],
            [Btn("7 дней", callback_data="s:week"), Btn("Этот месяц", callback_data="s:month")],
            [Btn("Прошлый месяц", callback_data="s:prev"), Btn("Этот год", callback_data="s:year")],
            [Btn("✏️ Своя дата или диапазон", callback_data="s:custom")]])
ASK_DATE = ("Напиши дату или диапазон:\n<code>15.12</code>\n<code>01.12-20.12</code>\n"
            "<code>01.11.2026-30.11.2026</code>")


def period_report(name):
    now = datetime.now(TZ).date()
    month = now.replace(day=1)
    prev_end = month - timedelta(days=1)
    since, until, title = {
        "today": (now, now, "📊 Сегодня"),
        "yesterday": (now - timedelta(days=1), now - timedelta(days=1), "📊 Вчера"),
        "week": (now - timedelta(days=6), now, "📊 За 7 дней"),
        "month": (month, now, "📅 Этот месяц"),
        "prev": (prev_end.replace(day=1), prev_end, "📅 Прошлый месяц"),
        "year": (now.replace(month=1, day=1), now, "📅 Этот год"),
    }[name]
    return report(since.isoformat(), until.isoformat(), title, compare=name == "month")


def parse_range(text):
    """'15.12', '01.12-20.12', '1.11.2025 — 30.11.2025' -> (с, по) или None."""
    one = r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?"
    m = re.fullmatch(rf"\s*{one}(?:\s*[-–—]\s*{one})?\s*", text)
    if not m:
        return None

    def make(d, mon, year, default):
        if year:
            return date(int(year) + (2000 if len(year) == 2 else 0), int(mon), int(d))
        return date(default, int(mon), int(d))
    g = m.groups()
    today = datetime.now(TZ).date()
    end_given = bool(g[3])
    try:
        # без года: начало берём ближайшее прошедшее, конец считаем от начала
        base = make(*g[3:], today.year).year if end_given and g[5] else today.year
        since = make(*g[:3], base)
        if not g[2] and since > today and not (end_given and g[5]):
            since = since.replace(year=since.year - 1)
        if not end_given:
            return since, since
        until = make(*g[3:], since.year)
        if until < since and not g[5]:
            until = until.replace(year=until.year + 1)
        elif until < since and not g[2]:
            since = since.replace(year=since.year - 1)
    except ValueError:
        return None
    return min(since, until), max(since, until)


def recent():
    rows = db.execute("""SELECT * FROM sheet_ops
        ORDER BY day DESC, n DESC LIMIT 10""").fetchall()
    if not rows:
        return {"text": "Пока пусто"}
    out, buttons = ["<b>Последние</b> (нажми номер, чтобы изменить)"], []
    for num, r in enumerate(rows, 1):
        out.append(f"{num}. {r['day'][8:]}.{r['day'][5:7]} {short(r)}")
        buttons.append(Btn(str(num),
                           callback_data=f"l:{r['kind']}:{r['n'] + 2}:{r['day']}:{r['amount']}"))
    return {"text": "\n".join(out), "parse_mode": "HTML",
            "reply_markup": Kb([buttons[i:i + 5] for i in range(0, len(buttons), 5)])}


def adopt(kind, row, day, amount):
    """Находит запись бота для строки таблицы или заводит новую (для ручных строк)."""
    r = db.execute("""SELECT * FROM sheet_ops WHERE kind=? AND n=? AND day=?
        AND amount=?""", (kind, row - 2, day, amount)).fetchone()
    if not r:
        return None
    op = db.execute("""SELECT id FROM ops WHERE kind=? AND row=? AND day=? AND amount=?
        AND category=?""", (kind, row, day, r["amount"], r["category"])).fetchone()
    if op:
        return op["id"]
    op_id = new_id()
    db.execute("INSERT INTO ops(id,kind,day,amount,category,note,row,raw) VALUES(?,?,?,?,?,?,?,?)",
               (op_id, kind, day, r["amount"], r["category"], r["note"], row, r["note"]))
    persist()
    return op_id


async def on_text(update: Update, ctx):
    msg = update.message
    if update.effective_user.id != OWNER:
        await msg.reply_text(f"Это личный бот. Твой ID: {update.effective_user.id}")
        return
    text = msg.text.strip()
    waiting = ctx.user_data.pop("await_date", False)
    editing = ctx.user_data.pop("edit", None)
    if text in ("📊 Статистика", "/stats"):
        await msg.reply_text("За какой период?", reply_markup=STATS)
        return
    # старые кнопки и команды тоже работают и обновляют меню
    old = {"📊 Сегодня": "today", "/today": "today", "📅 Месяц": "month", "/month": "month"}
    if text in old:
        await refresh()
        await msg.reply_text(period_report(old[text]), parse_mode="HTML", reply_markup=MENU)
        return
    if text == "🧾 Последние":
        await refresh()
        await msg.reply_text(**recent())
        return
    if text in ("❓ Помощь", "/start"):
        await msg.reply_text(HELP, parse_mode="HTML", reply_markup=MENU)
        return
    if editing:
        await edit_amount(msg, editing, text)
        return
    if waiting:
        rng = parse_range(text)
        if rng:
            await refresh()
            since, until = rng
            title = f"📊 {since:%d.%m.%Y}" + (f" – {until:%d.%m.%Y}" if until != since else "")
            await msg.reply_text(report(since.isoformat(), until.isoformat(), title),
                                 parse_mode="HTML", reply_markup=MENU)
            return
    ready = []
    for line in filter(None, text.splitlines()):
        p = parse(line)
        if not p:
            await msg.reply_text(f"Не нашёл сумму: {line}. Пример: 250 чай", reply_markup=MENU)
            continue
        plus, day, amount, raw = p
        kind, cat, note = classify(raw, plus)
        op_id = new_id()
        db.execute("INSERT INTO ops(id,kind,day,amount,category,note,raw) VALUES(?,?,?,?,?,?,?)",
                   (op_id, kind, day, amount, cat, note, raw))
        persist()
        if cat:
            ready.append(op_id)
        else:
            await msg.reply_text(f"{money(amount)} · {raw}\nКакая категория?",
                                 reply_markup=picker(get(op_id), kind))
    await save(ready, msg.reply_text, ctx.application)


async def edit_amount(msg, op_id, text):
    p = parse(text)
    async with lock:
        op = get(op_id)
        if not op:
            await msg.reply_text("Эта запись уже удалена")
            return
        if not p:
            await msg.reply_text("Не нашёл сумму, правка отменена")
            return
        _, day, amount, note = p
        fields = {"amount": amount, "note": note or op["note"]}
        if text.lower().startswith("вчера "):
            fields["day"] = day
        try:
            await change(op, **fields)
        except RuntimeError:
            await msg.reply_text("Эта строка в таблице уже изменилась, открой «Последние» заново")
            return
        except Exception:
            logging.exception("edit")
            await msg.reply_text("Не получилось изменить, попробуй ещё раз")
            return
        status = "✅ изменено" if op["row"] else "⚠️ только в боте, повтори /sync"
        await msg.reply_text(**card(get(op_id), status))


async def on_button(update: Update, ctx):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != OWNER:
        return
    action, arg, *extra = q.data.split(":")
    ctx.user_data.pop("edit", None)
    if action == "s":
        if arg == "custom":
            ctx.user_data["await_date"] = True
            await q.edit_message_text(ASK_DATE, parse_mode="HTML")
        else:
            await refresh()
            try:
                await q.edit_message_text(period_report(arg), parse_mode="HTML", reply_markup=STATS)
            except BadRequest as e:   # повторное нажатие той же кнопки
                if "not modified" not in str(e):
                    raise
        return
    async with lock:
        try:
            if action == "l":
                await refresh()
                row, day, amount = extra
                op_id = adopt(arg, int(row), day, float(amount))
                if op_id:
                    await q.message.reply_text(**card(get(op_id), "✅ в таблице"))
                else:
                    await q.message.reply_text("Список устарел, открой «Последние» заново")
            else:
                await on_op(q, ctx, action, int(arg), extra)
        except RuntimeError:
            await q.message.reply_text("Эта строка в таблице уже изменилась, открой «Последние» заново")
        except Exception:
            logging.exception("button")
            await q.message.reply_text("Не получилось, попробуй ещё раз")


async def on_op(q, ctx, action, op_id, extra):
    op = get(op_id)
    if action == "r":   # вернуть удалённое
        data = trash.get(op_id)
        if not data:
            await q.message.reply_text("Уже не могу вернуть эту запись, введи её заново")
            return
        db.execute("INSERT OR REPLACE INTO ops(id,kind,day,amount,category,note,raw) "
                   "VALUES(:id,:kind,:day,:amount,:category,:note,:raw)", data)
        persist()
        del trash[op_id]
        if data["category"]:
            await save([op_id], q.edit_message_text, ctx.application)
        else:
            await q.edit_message_text(f"{money(data['amount'])}: выбери категорию",
                                      reply_markup=picker(get(op_id), data["kind"]))
        return
    if not op:
        await q.message.reply_text("Эта запись уже удалена")
        return
    state = "✅ в таблице" if op["row"] else "⚠️ только в боте, повтори /sync"
    if action == "o":
        if not op["category"]:
            return
        # из общей карточки открываем новой, чтобы она не пропала
        is_batch = (q.message.text or "").startswith("Записей:")
        send = q.message.reply_text if is_batch else q.edit_message_text
        await send(**card(op, state))
    elif action == "a":
        ctx.user_data["edit"] = op_id
        await q.message.reply_text(f"Напиши новую сумму и, если нужно, комментарий.\n"
                                   f"Сейчас: {money(op['amount'])} {op['note']}")
    elif action in ("e", "k"):
        kind = op["kind"]
        if action == "k":
            kind = extra[0] if extra else ("inc" if kind == "exp" else "exp")
        # таблицу не трогаем, пока не выбрана новая категория
        await q.edit_message_text(f"{money(op['amount'])}: выбери категорию",
                                  reply_markup=picker(op, kind))
    elif action == "c":
        kind = extra[1] if len(extra) > 1 else op["kind"]
        cat = categories(kind)[int(extra[0])]
        # разовую смену расход/доход не запоминаем: «чай» останется чаевыми
        if not op["category"] or kind == op["kind"]:
            for w in re.findall(r"[^\W\d]{2,}", (op["raw"] or "").lower()):
                db.execute("DELETE FROM words WHERE word=?", (w,))
                db.execute("INSERT INTO words VALUES(?,?,?)", (w, kind, cat))
        if op["category"] and kind == op["kind"] and op["row"]:
            await change(op, category=cat)
            await q.edit_message_text(**card(get(op_id), "✅ изменено"))
            return
        await in_google(clear_row, dict(op))   # переезд на другой лист
        db.execute("UPDATE ops SET kind=?, category=?, row=NULL WHERE id=?", (kind, cat, op_id))
        persist()
        await safe_refresh()
        await save([op_id], q.edit_message_text, ctx.application)
    elif action == "u":
        await in_google(clear_row, dict(op))
        trash[op_id] = dict(op)
        db.execute("DELETE FROM ops WHERE id=?", (op_id,))
        persist()
        what = " · ".join(filter(None, [money(op["amount"]), (op["category"] or "").strip(), op["note"]]))
        await q.edit_message_text(f"🗑 Удалено: {what}",
                                  reply_markup=Kb([[Btn("↩️ Вернуть", callback_data=f"r:{op_id}")]]))
        await safe_refresh()


async def sync(update: Update, ctx):
    if update.effective_user.id != OWNER:
        return
    ids = db.execute("SELECT id FROM ops WHERE row IS NULL AND category IS NOT NULL").fetchall()
    if not ids:
        await update.message.reply_text("Всё уже в таблице")
    await save([r["id"] for r in ids], update.message.reply_text, ctx.application)


def summary():
    today = datetime.now(TZ).date().isoformat()
    if not db.execute("SELECT 1 FROM sheet_ops WHERE day=?", (today,)).fetchone():
        return "🌙 Сегодня записей нет. Если были траты или доходы, самое время внести."
    return "🌙 <b>Итоги дня</b>\n\n" + period_report("today")


async def send_summary(bot):
    await refresh()
    await bot.send_message(OWNER, summary(), parse_mode="HTML")


async def evening(bot):
    hour, minute = map(int, SUMMARY_TIME.split(":"))
    while True:
        now = datetime.now(TZ)
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        await asyncio.sleep(at.timestamp() - now.timestamp())
        try:
            await send_summary(bot)
        except Exception:
            logging.exception("summary")


async def start_evening(application):
    application.bot_data["evening"] = asyncio.create_task(evening(application.bot))


async def stop_evening(application):
    application.bot_data["evening"].cancel()


app = (Application.builder().token(os.environ["BOT_TOKEN"])
       .post_init(start_evening).post_stop(stop_evening).build())
app.add_handler(CommandHandler(["start", "today", "month", "stats"], on_text))
app.add_handler(CommandHandler("sync", sync))
app.add_handler(CallbackQueryHandler(on_button))
app.add_handler(MessageHandler(filters.TEXT, on_text))
app.run_polling()
