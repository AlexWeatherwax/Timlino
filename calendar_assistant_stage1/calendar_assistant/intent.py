"""Проверка полей, полученных от модели, по исходному сообщению."""

import re
from datetime import date, timedelta

from .config import parse_clock
from .planning import _DAY, _DURATION, _read_duration, parse_day

YES = re.compile(r"(?:да(?:вай)?|хорошо|ладно|соглас(?:на|ен)|ок(?:ей)?|подтверждаю|верно|точно|так и сделай|"
                 r"сохрани|сохраняй|запиши|записывай|добавь|переноси|удаляй|подходит|вс[её] верно|правильно)"
                 r"(?:[,\s]+(?:да|спасибо|давай|сохраняй|запиши|записывай|добавь|переноси|удаляй|подтверждаю|"
                 r"пожалуйста|так и сделай|вс[её] верно|верно|подходит|правильно))*[.!👍\s]*", re.I)
NO = re.compile(r"(?:нет|отмена|отмени|отставить|передумал[а]?|не надо|оставь как (?:есть|было)|"
                r"давай не будем|не (?:сохраняй|записывай|удаляй|переноси|меняй))[.!?\s]*", re.I)
ORDINAL = re.compile(r"(?:давай |выбираю |возьми |вариант |номер )?(перв\w*|втор\w*|трет\w*|четв[ёе]рт\w*|"
                     r"пят\w*|шест\w*|седьм\w*|восьм\w*|девят\w*|десят\w*|\d{1,2})(?:\s+(?:вариант|из них))?[.! ]*", re.I)
WEEKDAYS = ("понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье")
WEEK = re.compile(r"\b(понедельник|вторник|сред[ауые]|четверг|пятниц[ауые]|суббот[ауые]|воскресень[ея])\w*\b", re.I)
SHIFT = re.compile(r"\b(?:(?:на\s+)?(полчаса|полтора часа|час|два часа|три часа|\d+\s*(?:час\w*|ч|мин\w*))"
                   r"\s+(?:по)?(позже|раньше|позднее|впер[её]д|назад))\b", re.I)
MOVE = re.compile(r"\b(?:перенес\w*|перен[её]с\w*|перенос\w*|сдвин\w*|передвин\w*|подвин\w*|"
                  r"поменя\w*|исправ\w*|измени\w*|теперь|вместо|позже|раньше|попозже|продли\w*|"
                  r"задерж\w*|переимен\w*|скорректир\w*|обнов\w*)\b", re.I)
TICKET = re.compile(r"\b(?:(?:авиа)?билет\w*|вылет\w*|прил[её]т\w*|рейс\w*|самол[её]т\w*|посадочн\w*)\b", re.I)
NEW_TICKET = re.compile(r"^(?:(?:вот|у меня|держи|добавь|запиши|сохрани|(?:я )?купил[аи]?|"
                        r"(?:я )?взял[аи]?|(?:я )?забронировал[аи]?)\s+){1,3}"
                        r"(?:нов\w+\s+|электронн\w+\s+)?(?:авиа)?билет(?:ы|ик)?\b", re.I)
TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3])[:.]([0-5]\d)(?![\d.:])")
CLOCK_WORDS = "ноль один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать".split()
SPOKEN = re.compile(r"\b(?:во?|с|на|к|до)\s+(" + "|".join(CLOCK_WORDS) + r"|\d{1,2})(?![\w:.])"
                    r"(?:\s+час(?:а|ов)?)?\s+(утра|утром|вечера|вечером|ночи|дня|дн[её]м)\b", re.I)


def day_words(text):
    def weekday(match):
        return next(day for day in WEEKDAYS if match[0].lower().startswith(day[:4]))
    text = WEEK.sub(weekday, text)
    return re.sub(r"\b(сегодня|завтра|послезавтра)шн\w*", lambda m: m[1], text, flags=re.I)


def model_date(value, today):
    match = _DAY.search(day_words(value))
    if not match:
        raise ValueError("Уточни, пожалуйста, дату.")
    return parse_day(match[0], today).isoformat()


def dates(intent, text, now):
    today = now.date()
    action = intent["action"]
    raw = day_words(text)
    found = list(_DAY.finditer(raw))
    resolved = [parse_day(m[0], today) for m in found]
    if action in ("add", "plan") and len(resolved) == 1:
        intent["day"] = resolved[0].isoformat()
    elif action.startswith(("edit_", "delete_", "show_")) and len(resolved) == 1:
        before = raw[:found[0].start()]
        phrase = raw[found[0].start():found[0].end()]
        destination = (re.search(r"\bна\s*$", before) or phrase.startswith("на ")
                       or re.search(r"\b(?:будет|теперь|давай|лучше|поставь|сделай|перенеси)\s*$", before))
        if action.startswith(("delete_", "show_")) or not destination and (
                "шн" in text or re.search(r"\bс\s*$", before) or "source_day" in intent and "day" not in intent):
            intent["source_day"] = resolved[0].isoformat()
            intent.pop("day", None)
        elif "end_day" not in intent:
            intent["day"] = resolved[0].isoformat()
            intent.pop("source_day", None)
    elif action.startswith("edit_") and len(resolved) == 2 and "end_day" not in intent:
        intent["source_day"], intent["day"] = (d.isoformat() for d in resolved)
    if not found and not re.search(r"сегодня|вчера|завтра|недел|дн[яей]|через|выходн|месяц|сутк|числ|\d+/\d+|"
                                   r"январ|феврал|март|апрел|ма[яй]|ию[нл]|август|сентябр|октябр|ноябр|декабр", text):
        for key in ("source_day", "day", "end_day"):
            intent.pop(key, None)
    for key in ("day", "source_day", "end_day"):
        if key in intent:
            intent[key] = model_date(intent[key], today)
            if abs((date.fromisoformat(intent[key]) - today).days) > 36525:
                raise ValueError("Уточни, пожалуйста, год события.")


def relative_length(intent, text):
    if not intent["action"].startswith("edit_") or SPOKEN.search(text):
        return False
    length = _DURATION.search(text)
    if not length:
        return False
    minutes = _read_duration(length) // timedelta(minutes=1)
    if re.search(r"\b(?:длиннее|дольше|продли\w*|увелич\w*|удлини\w*|добав\w* ещё)\b", text):
        intent["extend_minutes"] = minutes
    elif re.search(r"\b(?:короче|сократи\w*|уменьш\w*|укороти\w*)\b", text):
        intent["extend_minutes"] = -minutes
    elif re.search(r"\b(?:сдвин\w*|смести\w*|отложи\w*|передвин\w*)\b", text):
        intent["shift_minutes"] = -minutes if re.search(r"раньше|назад", text) else minutes
        return False
    else:
        return False
    for key in ("shift_minutes", "duration_minutes", "end_time", "time"):
        intent.pop(key, None)
    return True


def seat_note(intent, text):
    row = re.search(r"\bряд(?:е|а)?\s*(?:на|№|номер)?\s*(\d{1,3})\b", text)
    seat = re.search(r"\b(?:мест[оае]|кресл[оае])\s*(?:на|№|номер)?\s*(\d{1,3}[a-zа-я]?)\b", text)
    if not row:
        row = re.search(r"\b(\d{1,3})\s*(?:-?[йм])?\s+ряд(?:у|е)?\b", text)
    if row and seat:
        intent["note"] = f"Ряд {row[1]}, место {seat[1].upper()}"
        if intent.get("location") in ("-", row[1], seat[1]):
            intent.pop("location")


def times(intent, text):
    if relative_length(intent, text):
        return
    shift = SHIFT.search(text)
    if shift:
        amount = shift[1]
        minutes = {"полчаса": 30, "час": 60, "полтора часа": 90, "два часа": 120, "три часа": 180}.get(amount)
        if not minutes:
            minutes = int(re.match(r"\d+", amount)[0]) * (1 if "мин" in amount else 60)
        intent["shift_minutes"] = -minutes if shift[2] in ("раньше", "назад") else minutes
    if intent.get("shift_minutes"):
        for key in ("duration_minutes", "time", "end_time", "source_time"):
            intent.pop(key, None)
        return
    exact = [f"{int(m[1]):02}:{m[2]}" for m in TIME.finditer(text) if ":" in m[0]]
    spoken = SPOKEN.search(text)
    if spoken and not exact:
        num = int(spoken[1]) if spoken[1].isdigit() else CLOCK_WORDS.index(spoken[1])
        if 1 <= num <= 12:
            hour = num % 12 + (0 if spoken[2] in {"утра", "утром", "ночи"} else 12)
            exact.append(f"{hour:02}:00")
    action = intent["action"]
    if len(exact) == 1:
        value = exact[0]
        keep_end = re.search(r"(?:прил[её]т\w*|окончан\w*|конец|конца).{0,14}(?:остав\w*|без измен\w*|не меня\w*|как был\w*)"
                             r"|(?:не меня\w*|остав\w*).{0,14}(?:прил[её]т\w*|окончан\w*|конец)"
                             r"|только\s+(?:время\s+)?(?:вылет\w*|начал\w*)", text)
        if keep_end and action.startswith("edit_"):
            intent.update(time=value, keep_end=True)
            for key in ("end_time", "duration_minutes", "source_time"):
                intent.pop(key, None)
        elif action.startswith(("show_", "delete_")):
            intent["source_time"] = value
        elif re.search(r"\b(?:до|прил[её]т\w*|прилет\w*|конец|окончан\w*|законч\w*)\b", text):
            intent["end_time"] = value
            intent.pop("time", None)
        elif action == "add" or "source_time" not in intent or re.search(r"\b(?:на|теперь|начало|вылет\w*)\b", text):
            intent["time"] = value
            if intent.get("source_time") == value:
                intent.pop("source_time", None)
    elif len(exact) == 2:
        if action.startswith("edit_") and re.search(r"(?:\bс\s+\d\d?:\d\d\s+на|\bвместо)\b", text):
            intent["source_time"], intent["time"] = exact
            intent.pop("end_time", None)
        elif "source_time" not in intent or re.search(r"\b(?:до|прил[её]т\w*)\b|[–—-]", text):
            intent["time"], intent["end_time"] = exact
            intent.pop("source_time", None)
    if intent.get("time") and intent.get("time") == intent.get("end_time"):
        intent.pop("end_time")
    length = _DURATION.search(text)
    if length and not spoken and not re.search(r"\b(?:через|раньше|позже|сдвин\w*)\b", text):
        intent["duration_minutes"] = _read_duration(length) // timedelta(minutes=1)
    for key in ("time", "source_time", "end_time"):
        if key in intent:
            intent[key] = parse_clock(intent[key]).strftime("%H:%M")


def checked(intent, text, now, focus, pending):
    intent = dict(intent)
    text = text.strip().lower()
    action = intent["action"]
    if NEW_TICKET.match(text) and not MOVE.search(text) and not re.search(r"в (?:расписание|календарь)", text):
        return {"action": "add_ticket"}
    if NO.fullmatch(text) and pending:
        return {"action": "dismiss"}
    if pending.get("type") in ("edit", "draft", "ticket_ready", "ticket_conflict") and YES.fullmatch(text):
        return {"action": "confirm"}
    if action == "reply" and re.search(r"кбжу|белки|калори\w*|дневник питания|рецепт\w*|меню на", text):
        return {"action": "reply", "reply": "Питание отложили до следующей версии. Сейчас я помогаю с расписанием и билетами."}
    if action == "confirm" and not pending:
        return {"action": "reply", "reply": "Что ты хочешь добавить или изменить?"}
    if action == "confirm" and not (MOVE.search(text) or SHIFT.search(text) or TIME.search(text)):
        return {"action": "reply", "reply": "Для подтверждения нажми кнопку под предложением или напиши «да»."}
    if action == "confirm":
        action = "edit_ticket" if focus.get("kind") == "ticket" else "edit_event"
    if pending.get("type") == "select" or focus.get("kind") == "tickets":
        number = ORDINAL.fullmatch(text)
        if number:
            ordinal = number[1].replace("ё", "е")
            index = int(ordinal) if ordinal.isdigit() else next(
                i for i, prefix in enumerate(("пер", "вто", "тре", "чет", "пят", "шес", "сед", "вос", "дев", "дес"), 1)
                if ordinal.startswith(prefix))
            return {"action": "choose", "option": index}
    if action in ("reply", "add", "confirm") and focus.get("kind") in {"draft", "event", "ticket"} and SHIFT.search(text):
        action = "edit_ticket" if focus["kind"] == "ticket" else "edit_event"
    if action in ("reply", "choose", "dismiss", "tickets", "fill_ticket"):
        return intent
    if action == "add" and TICKET.search(text) and re.search(r"\b(?:купил[аи]?|у меня|вот|добавь|сохрани)\b", text):
        action = "add_ticket"
    if action in ("add", "add_ticket") and MOVE.search(text):
        action = "edit_ticket" if TICKET.search(text) or focus.get("kind") == "ticket" else "edit_event"
    if action == "edit_event" and (TICKET.search(text) or
            (focus.get("kind") == "ticket" and (not intent.get("target") or
             intent["target"].casefold() == focus.get("title", "").casefold()))):
        action = "edit_ticket"
    if action == "add_ticket":
        return {"action": action}
    intent["action"] = action
    dates(intent, text, now)
    times(intent, text)
    if action == "edit_ticket":
        seat_note(intent, text)
    if action.startswith("edit_"):
        if not re.search(r"назов|назыв|назван|заголов|переимен|вместо|замени|тема|теперь это|пусть будет|имену", text):
            intent.pop("title", None)
        if not re.search(r"ряд|кресл|мест[оае]|примечан|запомн|сектор|вход|добавь|впиши|багаж|заметк|терминал|гейт", text):
            intent.pop("note", None)
        if not re.search(r"\b(?:на|во?|с|к|из|от)\s+\S+|врем|начал|час|минут|позже|раньше|\d+[:.]\d+", text):
            for key in ("time", "end_time", "source_time", "duration_minutes"):
                intent.pop(key, None)
    if intent.get("location") and (intent["location"].casefold() == intent.get("title", "").casefold()
                                    or _DAY.search(intent["location"]) or TIME.search(intent["location"])):
        intent.pop("location")
    if intent.get("target") and intent["target"].casefold() in {"билет", "этот билет", "билета", "событие", "дело",
                                                           "его", "её", "ее", "это", "запись", "встреча с ней"}:
        intent.pop("target")
    if action.startswith(("edit_", "show_", "delete_")) and intent.get("target"):
        if intent["target"].casefold() == focus.get("title", "").casefold() and intent["target"].casefold() not in text:
            intent.pop("target")
    return intent
