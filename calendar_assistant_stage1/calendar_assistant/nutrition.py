"""Личный дневник питания, примерная оценка порций и меню со списком продуктов."""

import json
import math
import re
from collections import defaultdict
from datetime import date, timedelta
from uuid import uuid4

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from .agenda import reply
from .assistant_ai import AIUnavailable, NUTRIENTS
from .config import parse_clock

KINDS = {"завтрак": "Завтрак", "обед": "Обед", "ужин": "Ужин", "перекус": "Перекус"}
_KIND = re.compile(r"^(?:на\s+)?(завтрак|обед|ужин|перекус)\b[\s:—–,-]*(?:(?:у меня\s+)?был[аио]?\s+)?", re.I)
_ATE = re.compile(r"^(?:я\s+)?(позавтракал[аи]?|пообедал[аи]?|поужинал[аи]?|перекусил[аи]?|съел[аи]?|выпил[аи]?)\b[\s:—–,-]*", re.I)
_SERVING = re.compile(r"\b\d+(?:[,.]\d+)?\s*(?:г|гр|грамм\w*|кг|мл|л|шт\w*|порци\w*|ломтик\w*|ложк\w*|яйц\w*|чашк\w*|стакан\w*)\b", re.I)
_VALUE = r"(-?\d+(?:[.,]\d+)?)"
_LABELS = (
    re.compile(_VALUE + r"\s*(?:ккал|килокалори[йия])\b", re.I),
    re.compile(r"\b(?:б|бел(?:ок|к[аиов]*))\s*[:=]?\s*" + _VALUE, re.I),
    re.compile(r"\b(?:ж|жир[а-я]*)\s*[:=]?\s*" + _VALUE, re.I),
    re.compile(r"\b(?:у|углевод[а-я]*)\s*[:=]?\s*" + _VALUE, re.I),
)
FOOD_HELP = ("Чтобы добавить еду, напиши «На завтрак был омлет» или отправь /food и название блюда. "
             "Укажи порцию для оценки, например «Обед: рис 150 г и курица 120 г». "
             "Можно вписать значения с упаковки для всей порции: «250 ккал, Б 10, Ж 6, У 39».")


def food_fields(text, today, *, explicit=False):
    day = today
    text = text.strip()
    relative = re.match(r"^(?:я\s+)?(вчера|сегодня)\b[\s,:—-]*", text, re.I)
    if relative:
        day -= timedelta(days=relative[1].lower() == "вчера")
        text = text[relative.end():]
    kind_match, verb = _KIND.match(text), _ATE.match(text)
    if not explicit and not (kind_match or verb):
        return None
    if not explicit and ("?" in text or re.search(
            r"\b(?:завтра|послезавтра|будет|буду|хочу|планирую|запланируй|напомни|приготовить|собираюсь|встреча)\b"
            r"|\b(?:в|на)\s+\d{1,2}:\d{2}", text, re.I)):
        return None
    kind = "Приём пищи"
    if kind_match:
        kind = KINDS[kind_match[1].lower()]
        text = text[kind_match.end():]
        verb = _ATE.match(text)
    if verb:
        if not kind_match:
            kind = next((name for prefix, name in (("позавтрак", "Завтрак"), ("пообед", "Обед"),
                        ("поужин", "Ужин"), ("перекус", "Перекус")) if verb[1].lower().startswith(prefix)), kind)
        text = text[verb.end():]
    text = text.strip(" ,:—-.")
    if not text or len(text) > 1000:
        if explicit:
            raise ValueError("Укажи, что было в порции, текстом до 1000 символов.")
        return None
    values = []
    for label in _LABELS:
        match = label.search(text)
        value = float(match[1].replace(",", ".")) if match else None
        if value is not None and not 0 <= value <= 100000:
            raise ValueError("Проверь числа для порции. Значения должны быть от 0 до 100 000.")
        values.append(value)
    return day, kind, text, values


def nutrition_line(values, estimated=False):
    units = (("", " ккал"), ("Б ", " г"), ("Ж ", " г"), ("У ", " г"))
    parts = [f"{prefix}{n:g}{suffix}" for n, (prefix, suffix) in zip(values, units) if n is not None]
    return ("≈ " if estimated and parts else "") + " · ".join(parts)


def diary_day(value, today):
    relative = {"": 0, "сегодня": 0, "вчера": 1, "позавчера": 2}
    if value.lower() in relative:
        return today - timedelta(days=relative[value.lower()])
    try:
        if "." in value:
            d, m, y = value.split(".")
            return date(int(y), int(m), int(d))
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("Укажи «сегодня», «вчера» или дату в формате ДД.ММ.ГГГГ.") from None


class Nutrition:
    def __init__(self, uid, db, ai):
        self.uid, self.db, self.ai = uid, db, ai

    async def record(self, message, fields):
        day, kind, text, values = fields
        with self.db:
            self.db.execute(
                "INSERT INTO meals (id,user_id,message_id,day,kind,note,kcal,protein,fat,carbs) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(user_id,message_id) DO NOTHING",
                (uuid4().hex, self.uid, message.message_id, day.isoformat(), kind, text, *values),
            )
        row = self.db.execute("SELECT id,kind,note,kcal,protein,fat,carbs,estimated FROM meals "
                              "WHERE user_id=? AND message_id=?", (self.uid, message.message_id)).fetchone()
        ident, saved_kind, note, *rest = row
        summary = nutrition_line(rest[:4], rest[4])
        buttons = []
        if None in rest[:4]:
            buttons.append(InlineKeyboardButton("Оценить КБЖУ", callback_data=f"fest:{ident}"))
        buttons.append(InlineKeyboardButton("Убрать запись", callback_data=f"fdel:{ident}"))
        await reply(message, f"В дневнике за {day:%d.%m} — {saved_kind.lower()}: {note}"
                    + (f"\n{summary}" if summary else ""), InlineKeyboardMarkup([buttons]))

    async def diary(self, message, day):
        rows = self.db.execute(
            "SELECT kind,note,kcal,protein,fat,carbs,estimated FROM meals WHERE user_id=? AND day=? ORDER BY message_id",
            (self.uid, day.isoformat()),
        ).fetchall()
        if not rows:
            await reply(message, f"За {day:%d.%m} в дневнике пока пусто.\n\n{FOOD_HELP}")
            return
        lines = [f"Питание за {day:%d.%m.%Y}"]
        totals = [None] * 4
        partial = 0
        for kind, note, *metrics in rows:
            values, estimated = metrics[:4], metrics[4]
            summary = nutrition_line(values, estimated)
            lines.append(f"{kind} — {note}" + (f"\n{summary}" if summary else ""))
            partial += int(None in values)
            for index, value in enumerate(values):
                if value is not None:
                    totals[index] = (totals[index] or 0) + value
        if any(value is not None for value in totals):
            lines.append("Сумма по указанным значениям — " + nutrition_line(totals, any(row[-1] for row in rows)))
        if partial:
            lines.append(f"Записей с неполными данными о КБЖУ — {partial}.")
        await reply(message, "\n\n".join(lines))

    async def remind_at(self, message, value):
        value = value.strip().lower()
        if not value:
            times = [r[0] for r in self.db.execute("SELECT at FROM meal_reminders WHERE user_id=? ORDER BY at", (self.uid,))]
            await reply(message, ("Сейчас — " + ", ".join(times) if times else "Напоминания о еде выключены.")
                        + "\nВыбери своё время, например /mealtimes 09:00 13:30 19:00. Отключить — /mealtimes выкл.")
            return
        times = [] if value in ("выкл", "отключить", "off") else sorted({
            parse_clock(part).strftime("%H:%M") for part in re.split(r"[\s,;]+", value) if part
        })
        if len(times) > 12:
            raise ValueError("Можно выбрать до 12 разных напоминаний в сутки.")
        with self.db:
            self.db.execute("DELETE FROM meal_reminders WHERE user_id=?", (self.uid,))
            self.db.executemany("INSERT INTO meal_reminders VALUES (?,?)", [(self.uid, at) for at in times])
        await reply(message, "Напомню о еде в " + ", ".join(times) + " по твоему часовому поясу."
                    if times else "Напоминания о еде выключены.")

    async def button(self, message, action, ident):
        row = self.db.execute("SELECT note,kcal,protein,fat,carbs FROM meals WHERE user_id=? AND id=?",
                              (self.uid, ident)).fetchone()
        if not row:
            await reply(message, "В твоём дневнике этой записи уже нет.")
        elif action == "fdel":
            with self.db:
                self.db.execute("DELETE FROM meals WHERE user_id=? AND id=?", (self.uid, ident))
                self.db.execute("DELETE FROM meal_prompts WHERE user_id=? AND meal_id=?", (self.uid, ident))
            await reply(message, "Убрала запись из дневника.")
        elif None not in row[1:]:
            await reply(message, "Для этой порции КБЖУ уже указаны. Посмотреть дневник — /food.")
        elif _SERVING.search(row[0]):
            await self.estimate(message, ident, row[0])
        else:
            prompt = await message.reply_text("Сколько было в твоей порции? Ответь на это сообщение, например «200 г» "
                                              "или «2 яйца и 1 ломтик хлеба».",
                                              reply_markup=ForceReply(input_field_placeholder="Размер порции"))
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO meal_prompts VALUES (?,?,?)", (self.uid, prompt.message_id, ident))

    async def portion_reply(self, message):
        parent = message.reply_to_message
        if not parent or not message.text:
            return False
        row = self.db.execute(
            "SELECT m.id,m.note FROM meal_prompts p JOIN meals m ON m.id=p.meal_id AND m.user_id=p.user_id "
            "WHERE p.user_id=? AND p.message_id=?", (self.uid, parent.message_id),
        ).fetchone()
        if not row:
            return False
        portion = message.text.strip()
        if not portion or len(portion) > 250:
            raise ValueError("Опиши количество в порции коротко, например «200 г» или «одна чашка».")
        await self.estimate(message, row[0], row[1] + " · порция: " + portion)
        return True

    async def estimate(self, message, ident, note):
        result = await self.ai.estimate(note)
        values = [result.get(key) for key in NUTRIENTS]
        if any(type(n) not in (int, float) or not math.isfinite(n) or not 0 <= n <= 100000 for n in values):
            raise AIUnavailable("Не удалось оценить эту порцию. Можно вписать КБЖУ с упаковки в дневник.")
        with self.db:
            self.db.execute("UPDATE meals SET kcal=COALESCE(kcal,?),protein=COALESCE(protein,?),fat=COALESCE(fat,?),"
                            "carbs=COALESCE(carbs,?),estimated=1,note=? WHERE user_id=? AND id=?",
                            (*[round(n, 1) for n in values], note, self.uid, ident))
            self.db.execute("DELETE FROM meal_prompts WHERE user_id=? AND meal_id=?", (self.uid, ident))
        actual = self.db.execute("SELECT kcal,protein,fat,carbs FROM meals WHERE user_id=? AND id=?",
                                 (self.uid, ident)).fetchone()
        await reply(message, "Оценка для всей порции — " + nutrition_line(actual, True)
                    + ". Учла её в дневнике. Рецепт и способ приготовления влияют на результат.")

    def saved_menu(self):
        row = self.db.execute("SELECT contents FROM menus WHERE user_id=?", (self.uid,)).fetchone()
        return json.loads(row[0]) if row else None

    async def menu(self, message, wishes):
        meals = self.saved_menu() if not wishes else None
        if not meals:
            result = await self.ai.menu(wishes)
            meals = result.get("meals")
            if not isinstance(meals, list) or len(meals) != 3:
                raise AIUnavailable("Не удалось составить полное меню. Попробуй /menu ещё раз.")
            seen = set()
            for meal in meals:
                if not isinstance(meal, dict) or meal.get("kind") not in {"Завтрак", "Обед", "Ужин"} or not (
                        isinstance(meal.get("dish"), str) and meal["dish"].strip() and
                        isinstance(meal.get("ingredients"), list) and 1 <= len(meal["ingredients"]) <= 12):
                    raise AIUnavailable("Модель не закончила меню. Попробуй /menu ещё раз.")
                seen.add(meal["kind"])
                for item in meal["ingredients"]:
                    if (not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip()
                            or item.get("unit") not in {"г", "мл", "шт"} or type(item.get("qty")) not in (int, float)
                            or not 0 < item["qty"] <= 100000):
                        raise AIUnavailable("Не удалось разобрать продукты в меню. Попробуй /menu ещё раз.")
            if len(seen) != 3:
                raise AIUnavailable("Модель пропустила один приём пищи. Попробуй /menu ещё раз.")
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO menus VALUES (?,?)", (self.uid, json.dumps(meals, ensure_ascii=False)))
        lines = [f"{m['kind']} — {m['dish']}" for m in meals]
        result = "Меню на день\n\n" + "\n".join(lines)
        await reply(message, result + "\n\nПродукты — /shopping. Для другого меню напиши, например, /menu без мяса.")
        return result

    async def shopping(self, message):
        meals = self.saved_menu()
        if not meals:
            await reply(message, "Сначала составим меню, тогда я соберу продукты. Напиши /menu и свои пожелания.")
            return
        totals = defaultdict(float)
        for meal in meals:
            for item in meal["ingredients"]:
                name = " ".join(item["name"].casefold().split())
                totals[name, item["unit"]] += item["qty"]
        lines = [f"• {name} — {n:g} {unit}" for (name, unit), n in sorted(totals.items())]
        await reply(message, "Список покупок по твоему меню\n\n" + "\n".join(lines))
