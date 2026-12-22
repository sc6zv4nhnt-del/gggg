import os, re, json, time, base64, sqlite3, logging, calendar
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
from anthropic import AsyncAnthropic
from gspread.utils import PasteType
from dotenv import load_dotenv
from telegram import (Update, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb,
                      ReplyKeyboardMarkup)
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          CallbackQueryHandler, filters)

load_dotenv()
logging.basicConfig(level=logging.WARNING)
OWNER = int(os.getenv("OWNER_ID", "0"))
TZ = ZoneInfo(os.getenv("TZ_NAME", "Europe/Moscow"))

# Ключ сервисного аккаунта: JSON целиком в GOOGLE_CREDENTIALS либо service_account.json
if os.getenv("GOOGLE_CREDENTIALS"):
    gc = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_CREDENTIALS"]))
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
CREATE TABLE IF NOT EXISTS limits(category TEXT PRIMARY KEY, amount REAL);
""")

# Ключевые слова: * в конце = начало слова. Названия категорий как в «Справочниках»
KEYWORDS = {
    "Бары и рестораны": "ресторан* бар паб пиво суши* пицц*",
    "Еда вне дома": "кофе* обед* завтрак* ужин* столов* кафе шаурм* бургер*",
    "Продукты": "продукт* супермаркет* пятерочк* пятёрочк* магнит перекрест* молоко хлеб* овощ* фрукт*",
    "Транспорт": "бенз* топлив* азс такси метро автобус* парковк* проезд*",
    "Мойка авто": "мойк* автомойк*",
    "Чаевые": "чай чаевые",
    "Зарплата": "зарплат* аванс*",
    "Кешбэк": "кешб* кэшб*",
}
receipts = AsyncAnthropic() if os.getenv("ANTHROPIC_API_KEY") else None
RECEIPT_MODEL = os.getenv("RECEIPT_MODEL", "claude-haiku-5-5")

# лист, колонка даты, диапазон записи, колонки с формулами
SHEETS = {"exp": ("Расходы", 1, "A", "D", ("E", "F")),
          "inc": ("Доходы", 2, "B", "D", ("A",))}

EXP, INC = "➖ Расходы", "➕ Доходы"
STATS, LAST, LIMITS, LISTS = "📊 Статистика", "🧾 Последние", "🎯 Лимиты", "📄 Листы"
MENU = ReplyKeyboardMarkup([[EXP, INC], [STATS, LAST], [LIMITS, LISTS]], resize_keyboard=True)

_cache = {}


def cached(key, load, ttl=60):
    """Чтобы не упираться в лимиты Google на чтение."""
    hit = _cache.get(key)
    if not hit or time.time() - hit[0] > ttl:
        hit = _cache[key] = (time.time(), load())
    return hit[1]


def today():
    return datetime.now(TZ).date()


def money(x):
    return f"{x:,.2f}".replace(",", " ").removesuffix(".00") + " ₽"


def grid(buttons, width=2):
    return Kb([buttons[i:i + width] for i in range(0, len(buttons), width)])


def categories(kind):
    col = 2 if kind == "exp" else 9   # лист «Справочники»: B и I
    return cached(("cats", kind), lambda: [
        v for v in book.worksheet("Справочники").col_values(col)[1:] if v.strip()])


# ---------- чтение таблицы ----------

def to_date(v):
    if isinstance(v, (int, float)):
        return date(1899, 12, 30) + timedelta(days=int(v))
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date()
        except ValueError:
            pass


def to_num(v):
    try:
        return float(re.sub(r"[^\d,.\-]", "", str(v)).rstrip(".").replace(",", "."))
    except ValueError:
        return None


def load(kind):
    """Все операции из листа: (дата, категория, сумма, комментарий)."""
    name, _, first, last, _ = SHEETS[kind]

    def read():
        out = []
        for r in book.worksheet(name).get_values(
                f"{first}2:{last}", value_render_option="UNFORMATTED_VALUE"):
            r = list(r) + [""] * 4
            d = to_date(r[0])
            a = r[2] if isinstance(r[2], (int, float)) else to_num(r[2])
            if d and a is not None:
                note = str(r[3]) if kind == "exp" else ""
                out.append((d, str(r[1]).strip() or "Без категории", a, note))
        return out
    return cached(("ops", kind), read)


def between(kind, start, end):
    return [o for o in load(kind) if start <= o[0] <= end]


def by_category(ops):
    res = {}
    for o in ops:
        res[o[1]] = res.get(o[1], 0) + o[2]
    return sorted(res.items(), key=lambda x: -x[1])


def total(ops):
    return sum(o[2] for o in ops)


def bar(value, top):
    return "▇" * max(1, round(10 * value / top)) if value > 0 and top > 0 else ""


# ---------- статистика ----------

def prev_month(d):
    return (d.replace(day=1) - timedelta(days=1)).replace(day=1)


def summary(title, start, end):
    inc, exp = between("inc", start, end), between("exp", start, end)
    i, e = total(inc), total(exp)
    out = [title, f"Доходы: {money(i)}", f"Расходы: {money(e)}", f"Баланс: {money(i - e)}"]
    if i > 0:
        out.append(f"Отложено: {(i - e) / i:.0%} от дохода")
    for head, ops in (("Расходы", exp), ("Доходы", inc)):
        cats = by_category(ops)
        if cats:
            out.append(f"\n{head} по категориям:")
            whole = total(ops)
            out += [f"{bar(v, cats[0][1])} {c}: {money(v)}"
                    + (f" ({v / whole:.0%})" if whole else "") for c, v in cats]
    return "\n".join(out)


def analysis():
    t = today()
    start = t.replace(day=1)
    days = calendar.monthrange(t.year, t.month)[1]
    p = prev_month(t)
    p_end = p.replace(day=min(t.day, calendar.monthrange(p.year, p.month)[1]))
    cur, old = between("exp", start, t), between("exp", p, p_end)
    c, o = total(cur), total(old)
    out = [f"🔍 Анализ на {t:%d.%m}", f"Расходы с начала месяца: {money(c)}",
           f"За те же дни прошлого: {money(o)}" + (f" ({(c - o) / o:+.0%})" if o else ""),
           f"В среднем в день: {money(round(c / t.day))}",
           f"Прогноз на месяц при таком темпе: {money(round(c / t.day * days))}"]
    a, b = dict(by_category(cur)), dict(by_category(old))
    diff = sorted(((k, a.get(k, 0) - b.get(k, 0)) for k in a.keys() | b.keys()),
                  key=lambda x: -x[1])
    up = [f"  {k}: +{money(v)}" for k, v in diff[:3] if v > 0]
    down = [f"  {k}: −{money(-v)}" for k, v in diff[::-1][:3] if v < 0]
    if up:
        out += ["\nВыросли:"] + up
    if down:
        out += ["\nСократились:"] + down
    if cur:
        out.append("\nСамые крупные траты:")
        out += [f"  {d:%d.%m} {cat}: {money(v)} {n}"
                for d, cat, v, n in sorted(cur, key=lambda x: -x[2])[:5]]
    week = [0] * 7
    for op in between("exp", t - timedelta(days=55), t):
        week[op[0].weekday()] += op[2]
    if max(week) > 0:
        out.append("\nПо дням недели (8 недель, в среднем):")
        out += [f"{n} {bar(v, max(week))} {money(round(v / 8))}"
                for n, v in zip("Пн Вт Ср Чт Пт Сб Вс".split(), week)]
    return "\n".join(out)


def dynamics():
    m, months = today().replace(day=1), []
    for _ in range(6):
        end = m.replace(day=calendar.monthrange(m.year, m.month)[1])
        months.append((m, total(between("inc", m, end)), total(between("exp", m, end))))
        m = prev_month(m)
    top = max(x[2] for x in months)
    return "📈 Последние 6 месяцев\n" + "\n".join(
        f"\n{m:%m.%Y}\nдоход {money(i)}\nрасход {money(e)} {bar(e, top)}\nбаланс {money(i - e)}"
        for m, i, e in reversed(months))


def limit_lines(only=None):
    spent = dict(by_category(between("exp", today().replace(day=1), today())))
    out = []
    for r in db.execute("SELECT * FROM limits"):
        cat, lim = r["category"], r["amount"]
        if only and cat not in (only, "*"):
            continue
        s = sum(spent.values()) if cat == "*" else spent.get(cat, 0)
        mark = "🔴" if s > lim else "🟡" if s > lim * 0.8 else "🟢"
        out.append(f"{mark} {'Всего' if cat == '*' else cat}: {money(s)} из {money(lim)}")
    return out


# ---------- ввод и запись ----------

def parse(text):
    """'250 кофе', '+5000 зарплата', 'вчера такси 2 010,50', '12.12 обед 400'"""
    text, day = text.strip(), today()
    if text.lower().startswith("вчера "):
        day, text = day - timedelta(days=1), text[6:]
    elif d := re.match(r"(\d{1,2})\.(\d{2})(?:\.(\d{4}))?\s+(?=.*\d)", text):
        try:
            day = date(int(d[3] or day.year), int(d[2]), int(d[1]))
            if not d[3] and day > today():
                day = day.replace(year=day.year - 1)
            text = text[d.end():]
        except ValueError:
            pass
    m = re.search(r"(\+)?(\d{1,3}(?: \d{3})+|\d+)([.,]\d{1,2})?", text)
    if not m:
        return None
    amount = float(m[2].replace(" ", "") + (m[3] or "").replace(",", "."))
    note = (text[:m.start()] + text[m.end():]).strip()
    return bool(m[1]), day.isoformat(), amount, note


def keyword(word):
    for name, stems in KEYWORDS.items():
        for k in stems.split():
            if word == k or (k.endswith("*") and word.startswith(k[:-1])):
                return name


def guess(note, kind):
    low, cats = note.lower(), categories(kind)
    words = re.findall(r"\w+", low)
    for w in words:   # сначала то, что вы подтверждали раньше
        row = db.execute("SELECT category FROM words WHERE word=? AND kind=?", (w, kind)).fetchone()
        if row and row["category"] in cats:
            return row["category"]
    for c in cats:
        if c.strip().lower() in low:
            return c
    for w in words:
        name = keyword(w)
        for c in cats:
            if name and c.strip() == name:
                return c


def learn(note, kind, cat):
    for w in re.findall(r"[^\W\d]{3,}", note.lower()):
        db.execute("INSERT OR REPLACE INTO words VALUES(?,?,?)", (w, kind, cat))
    db.commit()


# ---------- черновики: несколько строк и чеки ----------

def preview(key, draft):
    lines, buttons = ["Проверьте, всё верно?"], []
    for n, it in enumerate(draft["items"]):
        sign = "+" if it["kind"] == "inc" else ""
        cat = it["cat"].strip() if it["cat"] else "❓ не определена"
        lines.append(f"{n + 1}. {it['note'][:40]} {sign}{money(it['amount'])} → {cat}")
        buttons.append(Btn(f"✏️ {n + 1}", callback_data=f"e:{key}:{n}"))
    days = sorted({it["day"] for it in draft["items"]})
    lines.append(f"Дата: {', '.join(days)}")
    if draft.get("warn"):
        lines.append(draft["warn"])
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    rows.append([Btn("✅ Всё верно", callback_data=f"ok:{key}"),
                 Btn("✖️ Отмена", callback_data=f"no:{key}")])
    return "\n".join(lines)[:4000], Kb(rows)


async def offer(ctx, send, items, receipt=False, warn=""):
    key = str(time.time_ns())
    draft = ctx.user_data.setdefault("drafts", {})[key] = {
        "items": items, "receipt": receipt, "warn": warn}
    text, kb = preview(key, draft)
    await send(text, reply_markup=kb)


async def confirm(draft, send):
    items = draft["items"]
    for it in items:
        learn(it["note"], it["kind"], it["cat"])
    if draft["receipt"]:   # одна строка в таблице на категорию
        merged = {}
        for it in items:
            m = merged.setdefault((it["day"], it["cat"]), {**it, "amount": 0, "names": []})
            m["amount"] = round(m["amount"] + it["amount"], 2)
            m["names"].append(it["note"])
        items = [{**m, "note": ("Чек: " + ", ".join(m["names"]))[:200]} for m in merged.values()]
    for it in items:
        await save(add_op(it["kind"], it["day"], it["amount"], it["cat"], it["note"]), send)


async def read_receipt(data, mime):
    cats = [c.strip() for c in categories("exp")]
    prompt = (
        "Это фото чека. Верни только JSON: "
        '{"date":"ГГГГ-ММ-ДД или null","currency":"код валюты","total":число,'
        '"items":[{"name":"коротко","amount":число,"category":"..."}]}. '
        "amount это стоимость позиции с учётом количества и скидок. "
        f"category строго из списка: {json.dumps(cats, ensure_ascii=False)}. "
        'Если не подходит ни одна, null. Если это не чек, верни {"items":[]}.')
    r = await receipts.messages.create(
        model=RECEIPT_MODEL, max_tokens=8000,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": mime,
                                         "data": base64.b64encode(data).decode()}},
            {"type": "text", "text": prompt}]}])
    text = "".join(b.text for b in r.content if b.type == "text")
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


async def on_photo(update: Update, ctx):
    msg = update.message
    if update.effective_user.id != OWNER:
        return
    if not receipts:
        await msg.reply_text("Для чеков добавьте ANTHROPIC_API_KEY в .env")
        return
    await msg.reply_text("Читаю чек…")
    src = msg.document or msg.photo[-1]
    mime = msg.document.mime_type if msg.document else "image/jpeg"
    file = await src.get_file()
    res = await read_receipt(bytes(await file.download_as_bytearray()), mime)
    cats = {c.strip(): c for c in categories("exp")}
    day = (to_date(res.get("date")) or today()).isoformat()
    items = []
    for i in res.get("items", []):
        amount, note = to_num(i.get("amount")), str(i.get("name", ""))
        if amount:
            items.append({"kind": "exp", "day": day, "amount": amount, "note": note,
                          "cat": cats.get(i.get("category")) or guess(note, "exp")})
    if not items:
        await msg.reply_text("Не нашёл позиций. Сфотографируйте чек целиком и при хорошем свете.")
        return
    warn = []
    got, need = sum(i["amount"] for i in items), to_num(res.get("total"))
    if need and abs(got - need) > 1:
        warn.append(f"⚠️ Сумма позиций {got:.2f}, а итог чека {need:.2f}")
    if res.get("currency") not in (None, "RUB"):
        warn.append(f"⚠️ Чек в валюте {res['currency']}, суммы не пересчитаны в рубли")
    await offer(ctx, msg.reply_text, items, receipt=True, warn="\n".join(warn))


def write(op):
    """Пишет операцию в первую свободную строку и возвращает её номер."""
    name, date_col, first, last, formulas = SHEETS[op["kind"]]
    ws = book.worksheet(name)
    values = [op["day"], op["category"], op["amount"]]
    if op["kind"] == "exp":
        values.append("'" + op["note"] if op["note"][:1] in "=+-" else op["note"])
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
    ok = False
    try:
        db.execute("UPDATE ops SET row=? WHERE id=?", (write(op), op_id))
        db.commit()
        ok = True
    except Exception:
        logging.exception("sheet")
    _cache.pop(("ops", op["kind"]), None)
    lines = [f"{'✅ Записал' if ok else '⚠️ Сохранил в боте, в таблицу не ушло (/sync)'}: "
             f"{money(op['amount'])}, {op['category'].strip()} {op['note']}, {op['day']}"]
    if ok and op["kind"] == "exp":
        try:
            lines += limit_lines(op["category"].strip())
        except Exception:
            logging.exception("limits")
    await send("\n".join(lines), reply_markup=Kb([[Btn("Отменить", callback_data=f"u:{op_id}")]]))


def add_op(kind, day, amount, cat, note):
    cur = db.execute("INSERT INTO ops(kind,day,amount,category,note) VALUES(?,?,?,?,?)",
                     (kind, day, amount, cat, note))
    db.commit()
    return cur.lastrowid


def undo(op):
    """Стирает строку, только если в ней всё ещё та же операция."""
    if op["row"]:
        name, _, first, last, _ = SHEETS[op["kind"]]
        ws = book.worksheet(name)
        rng = f"{first}{op['row']}:{last}{op['row']}"
        got = ws.get_values(rng, value_render_option="UNFORMATTED_VALUE")
        r = list(got[0] if got else []) + [""] * 3
        if to_date(r[0]) != date.fromisoformat(op["day"]) or to_num(r[2]) != op["amount"]:
            return "Строка в таблице изменилась, не трогаю. Удалите вручную."
        ws.batch_clear([rng])
        _cache.pop(("ops", op["kind"]), None)
    db.execute("DELETE FROM ops WHERE id=?", (op["id"],))
    db.commit()
    return "Отменил"


# ---------- обработчики ----------

async def on_menu(text, update, ctx):
    send = update.message.reply_text
    if text in (EXP, INC):
        kind = "exp" if text == EXP else "inc"
        cats = ctx.user_data["cats"] = categories(kind)
        await send("Выберите категорию:", reply_markup=grid(
            [Btn(c.strip(), callback_data=f"a:{kind}:{i}") for i, c in enumerate(cats)]))
    elif text == STATS:
        names = {"day": "Сегодня", "week": "7 дней", "month": "Этот месяц",
                 "prev": "Прошлый месяц", "year": "Год", "all": "Всё время",
                 "an": "🔍 Анализ", "dyn": "📈 Динамика"}
        await send("Что показать?", reply_markup=grid(
            [Btn(v, callback_data=f"s:{k}") for k, v in names.items()]))
    elif text == LAST:
        ops = [(o, "−") for o in load("exp")] + [(o, "+") for o in load("inc")]
        ops.sort(key=lambda x: x[0][0])
        await send("\n".join(f"{o[0]:%d.%m} {s}{money(o[2])} {o[1]} {o[3]}"
                             for o, s in ops[-15:]) or "Пока пусто")
    elif text == LIMITS:
        cats = ctx.user_data["lim"] = ["*"] + [c.strip() for c in categories("exp")]
        await send("\n".join(limit_lines()) or "Лимитов пока нет.")
        await send("Для чего задать месячный лимит?", reply_markup=grid(
            [Btn("Все расходы" if c == "*" else c, callback_data=f"l:{i}")
             for i, c in enumerate(cats)]))
    elif text == LISTS:
        await send("Листы таблицы:", reply_markup=grid(
            [Btn(w.title, callback_data=f"w:{w.id}") for w in book.worksheets()]))


async def on_text(update: Update, ctx):
    if update.effective_user.id != OWNER:
        await update.message.reply_text(f"Это личный бот. Твой ID: {update.effective_user.id}")
        return
    text, send = update.message.text, update.message.reply_text
    if text.startswith("/start"):
        ctx.user_data.clear()
        await send("Готов. Выберите кнопку или напишите: кофе 250", reply_markup=MENU)
        return
    if text in (EXP, INC, STATS, LAST, LIMITS, LISTS):
        ctx.user_data.pop("wait", None)
        await on_menu(text, update, ctx)
        return
    wait = ctx.user_data.pop("wait", None)
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    parsed = [parse(x) for x in lines]
    if not parsed or not all(parsed):
        bad = [x for x, p in zip(lines, parsed) if not p]
        if wait:
            ctx.user_data["wait"] = wait
        await send("Не вижу сумму: " + "; ".join(bad)[:500], reply_markup=MENU)
        return
    if wait and wait[0] == "limit":
        amount = parsed[0][2]
        if amount:
            db.execute("INSERT OR REPLACE INTO limits VALUES(?,?)", (wait[1], amount))
        else:
            db.execute("DELETE FROM limits WHERE category=?", (wait[1],))
        db.commit()
        await send("\n".join(limit_lines()) or "Лимит убран")
        return
    items = []
    for plus, day, amount, note in parsed:
        if wait:   # категория уже выбрана кнопкой
            kind, cat = wait
        else:
            kind = "inc" if plus or guess(note, "inc") else "exp"
            cat = guess(note, kind)
        items.append({"kind": kind, "day": day, "amount": amount, "note": note, "cat": cat})
    if wait:
        for it in items:
            await save(add_op(it["kind"], it["day"], it["amount"], it["cat"], it["note"]), send)
    else:
        await offer(ctx, send, items)


async def on_button(update: Update, ctx):
    q = update.callback_query
    await q.answer()
    if q.from_user.id != OWNER:
        return
    action, arg, *rest = q.data.split(":")
    send = q.message.reply_text
    if action in ("ok", "no", "e", "set"):
        drafts = ctx.user_data.get("drafts", {})
        draft = drafts.get(arg)
        if not draft:
            await q.edit_message_text("Кнопка устарела, отправьте ещё раз")
            return
        if action == "no":
            drafts.pop(arg)
            await q.edit_message_text("Отменил, ничего не записано")
        elif action == "e":
            it = draft["items"][int(rest[0])]
            cats = it["options"] = categories(it["kind"])
            await q.edit_message_text(
                f"Категория для «{it['note']}» {money(it['amount'])}:",
                reply_markup=grid([Btn(c.strip(), callback_data=f"set:{arg}:{rest[0]}:{i}")
                                   for i, c in enumerate(cats)]))
        elif action == "set":
            it = draft["items"][int(rest[0])]
            it["cat"] = it["options"][int(rest[1])]
            text, kb = preview(arg, draft)
            await q.edit_message_text(text, reply_markup=kb)
        else:
            missing = [str(n + 1) for n, i in enumerate(draft["items"]) if not i["cat"]]
            if missing:
                await send("Сначала выберите категорию для: " + ", ".join(missing))
                return
            drafts.pop(arg)
            await q.edit_message_text("Записываю…")
            await confirm(draft, send)
    elif action == "a":
        cats = ctx.user_data.get("cats") or categories(arg)
        cat = cats[int(rest[0])]
        ctx.user_data["wait"] = (arg, cat)
        await q.edit_message_text(
            f"{cat.strip()}: введите сумму.\nМожно с датой и комментарием: вчера 450 такси")
    elif action == "l":
        cats = ctx.user_data.get("lim")
        if not cats:
            await send("Кнопка устарела, нажмите «Лимиты» ещё раз")
            return
        ctx.user_data["wait"] = ("limit", cats[int(arg)])
        await q.edit_message_text("Введите сумму лимита на месяц (0 — убрать)")
    elif action == "s":
        t = today()
        m = t.replace(day=1)
        periods = {"day": ("Сегодня", t, t),
                   "week": ("Последние 7 дней", t - timedelta(days=6), t),
                   "month": ("Этот месяц", m, t),
                   "prev": ("Прошлый месяц", prev_month(t), m - timedelta(days=1)),
                   "year": (f"{t.year} год", date(t.year, 1, 1), t),
                   "all": ("Всё время", date.min, date.max)}
        text = analysis() if arg == "an" else dynamics() if arg == "dyn" else summary(*periods[arg])
        await send(text[:4000])
    elif action == "w":
        ws = next((w for w in book.worksheets() if str(w.id) == arg), None)
        if ws:
            rows = [" | ".join(c for c in r if c.strip()) for r in ws.get_all_values()]
            rows = [r for r in rows if r]
            if len(rows) > 31:
                rows = rows[:1] + ["…"] + rows[-30:]
            await send(f"📄 {ws.title}\n" + ("\n".join(rows)[:3800] or "Пусто"))
    else:
        op = db.execute("SELECT * FROM ops WHERE id=?", (arg,)).fetchone()
        if not op:
            return
        if action == "u":
            await q.edit_message_text(undo(op))


async def sync(update: Update, _):
    if update.effective_user.id != OWNER:
        return
    ids = db.execute("SELECT id FROM ops WHERE row IS NULL AND category IS NOT NULL").fetchall()
    if not ids:
        await update.message.reply_text("Всё уже в таблице")
    for r in ids:
        await save(r["id"], update.message.reply_text)


async def on_error(update, ctx):
    logging.error("bot", exc_info=ctx.error)
    if isinstance(update, Update) and update.effective_message:
        await update.effective_message.reply_text("Не получилось, попробуйте ещё раз через минуту")


app = Application.builder().token(os.environ["BOT_TOKEN"]).build()
app.add_handler(CommandHandler("sync", sync))
app.add_handler(CallbackQueryHandler(on_button))
app.add_handler(MessageHandler(filters.TEXT, on_text))
app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
app.add_error_handler(on_error)
app.run_polling()
