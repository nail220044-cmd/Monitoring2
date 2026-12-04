import asyncio
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramRetryAfter, TelegramAPIError, TelegramBadRequest

# ------------------- ЗАГРУЗКА ПЕРЕМЕННЫХ ОКРУЖЕНИЯ -------------------
load_dotenv()

TOKEN = os.getenv("BOT_TOKEN")
SECRET_PASSWORD = os.getenv("SECRET_PASSWORD")

if not TOKEN or not SECRET_PASSWORD:
    print("❌ ОШИБКА: Переменные BOT_TOKEN или SECRET_PASSWORD не найдены в файле .env!")
    sys.exit(1)

# Персистентная папка на ботхосте (сохраняется между пересборками контейнера)
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except Exception:
    DATA_DIR = "."  # локальный запуск / нет прав на /app/data - сохраняем рядом со скриптом

DATA_FILE = os.path.join(DATA_DIR, "data.json")
# Базовый список кнопок валют. Поверх него кнопки автоматически добавляются для любых валют, которые указаны
# у заведённых мерчантов (см. get_currency_list), так что новую валюту можно завести просто через /add_chat.
CURRENCIES = ["EGP", "ARS", "UZS", "AUD", "AZN", "KGS", "MNT",
              "INR", "PKR", "AED", "TRY", "MAD", "JOD", "USD", "TND", "DZD", "KZT"]
CURRENCY_RE = re.compile(r"[A-Z]{3}")  # код валюты - ровно 3 латинские буквы

# Для этих валют после выбора валюты обязательно выбирается метод - он попадает в текст оповещения мерчантам.
CURRENCY_METHODS = {
    "EGP": [("instapay", "InstaPay"), ("orange", "Orange Cash"), ("vodafone", "Vodafone Cash")],
}

# Смещение для отображения времени в "🔍 Подробнее" (по умолчанию МСК, UTC+3). Можно задать TZ_OFFSET_HOURS в .env
try:
    TZ_OFFSET_HOURS = float(os.getenv("TZ_OFFSET_HOURS", "3"))
except ValueError:
    TZ_OFFSET_HOURS = 3.0
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS))

# ------------------- КАНАЛЫ (ПРИЁМНЫЙ / ВЫПЛАТНОЙ) -------------------
CHANNEL_DEPOSIT = "deposit"
CHANNEL_PAYOUT = "payout"
CHANNEL_ORDER = [CHANNEL_DEPOSIT, CHANNEL_PAYOUT]

CHANNEL_BUTTON_LABELS = {
    CHANNEL_DEPOSIT: "📥 Приёмный канал",
    CHANNEL_PAYOUT: "📤 Выплатной канал",
}
CHANNEL_ICONS = {CHANNEL_DEPOSIT: "📥", CHANNEL_PAYOUT: "📤"}
CHANNEL_ADMIN_NAMES = {CHANNEL_DEPOSIT: "📥 Приёмный", CHANNEL_PAYOUT: "📤 Выплатной"}

# Фразы, которые подставляются в тексты для мерчантов. Ключ - какие каналы затронуты:
# deposit / payout / both / none (none - запасной вариант, если каналы не заданы).
CHANNEL_PHRASES = {
    "RU": {
        "on": {
            "deposit": "по приёмному каналу",
            "payout": "по выплатному каналу",
            "both": "по приёмному и выплатному каналам",
            "none": "по данной валюте",
        },
        "affecting": {
            "deposit": "по приёмному каналу",
            "payout": "по выплатному каналу",
            "both": "по приёмному и выплатному каналам",
            "none": "по данной валюте",
        },
        "restored": {
            "deposit": "приёмный канал восстановлен",
            "payout": "выплатной канал восстановлен",
            "both": "приёмный и выплатной каналы восстановлены",
            "none": "сервис восстановлен",
        },
        # фраза про НЕзатронутый канал - чтобы мерчант не отключал всё подряд (только когда затронут один канал)
        "unaffected": {
            "deposit": " По выплатному каналу ограничений нет.",
            "payout": " По приёмному каналу ограничений нет.",
            "both": "",
            "none": "",
        },
    },
    "EN": {
        "on": {
            "deposit": "on the deposit channel",
            "payout": "on the payout channel",
            "both": "on the deposit and payout channels",
            "none": "for this currency",
        },
        "affecting": {
            "deposit": "affecting the deposit channel",
            "payout": "affecting the payout channel",
            "both": "affecting the deposit and payout channels",
            "none": "affecting this currency",
        },
        "restored": {
            "deposit": "the deposit channel has been restored",
            "payout": "the payout channel has been restored",
            "both": "the deposit and payout channels have been restored",
            "none": "the service has been restored",
        },
        "unaffected": {
            "deposit": " There are no restrictions on the payout channel.",
            "payout": " There are no restrictions on the deposit channel.",
            "both": "",
            "none": "",
        },
    },
}

CHANNEL_PHRASES["RU"]["nom"] = {
    "deposit": "приёмный канал",
    "payout": "выплатной канал",
    "both": "приёмный и выплатной каналы",
    "none": "сервис",
}
CHANNEL_PHRASES["EN"]["nom"] = {
    "deposit": "the deposit channel",
    "payout": "the payout channel",
    "both": "the deposit and payout channels",
    "none": "the service",
}

# ------------------- СЛОВАРЬ ШАБЛОНОВ (RU / EN) -------------------
# Плейсхолдеры: {curr}, {provider_part} (банк в скобках или пусто), {affecting}/{channels_on} (каналы),
# {unaffected} (фраза про незатронутый канал), {restored}/{remaining_on} (для восстановления).
TEMPLATES = {
    "std": {
        "RU": "⚠️ **[{curr}]{provider_part}** Коллеги, на стороне банка наблюдаются технические трудности {affecting}, из-за чего могут происходить отмены и задержки платежей. Трафик приостанавливать не требуется. Мы сообщим вам о восстановлении.",
        "EN": "⚠️ **[{curr}]{provider_part}** Colleagues, technical issues are observed on the bank's side {affecting}, which may cause cancellations and payment delays. There is no need to pause traffic. We will notify you once it is restored."
    },
    "stop": {
        "RU": "⚠️ **[{curr}]{provider_part}** Коллеги, на стороне банка ведутся технические работы {affecting}, в связи с чем могут быть отмены и снижение конверсии.\n🛑 **Просим временно остановить трафик {channels_on}.**{unaffected}\nМы сообщим вам о восстановлении.",
        "EN": "⚠️ **[{curr}]{provider_part}** Colleagues, technical maintenance is undergoing on the bank's side {affecting}, which may result in higher failure rates and lower conversion.\n🛑 **Please temporarily stop processing traffic {channels_on}.**{unaffected}\nWe will let you know once restored."
    },
    "short_std": {
        "RU": "⚠️ **[{curr}]{provider_part}** Коллеги, в данный момент наблюдаются временные технические трудности {affecting}. Часть платежей может отменяться или проходить с задержкой. Останавливать трафик не нужно. О восстановлении сообщим дополнительно.",
        "EN": "⚠️ **[{curr}]{provider_part}** Colleagues, we are currently experiencing temporary technical issues {affecting}. Some payments may be cancelled or delayed. There is no need to pause traffic. We will notify you once it is resolved."
    },
    "short_stop": {
        "RU": "⚠️ **[{curr}]{provider_part}** Коллеги, в данный момент наблюдаются временные технические трудности {affecting}, в связи с чем возможны отмены платежей и снижение конверсии.\n🛑 **Просим временно приостановить трафик {channels_on}.**{unaffected}\nО восстановлении сообщим дополнительно.",
        "EN": "⚠️ **[{curr}]{provider_part}** Colleagues, we are currently experiencing temporary technical issues {affecting}, which may result in failed transactions and lower conversion.\n🛑 **Please temporarily pause traffic {channels_on}.**{unaffected}\nWe will notify you once resolved."
    },
    # восстановление без каналов (старые просадки, созданные до появления каналов)
    "resolve": {
        "RU": "✅ **[{curr}]{provider_part}** Коллеги, сервис работает в штатном режиме. Технические работы завершены.{resume}",
        "EN": "✅ **[{curr}]{provider_part}** Colleagues, the service is fully operational. Maintenance resolved.{resume}"
    },
    # восстановление: все затронутые каналы восстановлены
    "resolve_channels": {
        "RU": "✅ **[{curr}]{provider_part}** Коллеги, {restored}, сервис работает в штатном режиме. Технические работы завершены.{resume}",
        "EN": "✅ **[{curr}]{provider_part}** Colleagues, {restored}, and the service is fully operational. Maintenance resolved.{resume}"
    },
    # восстановление: вернулся один канал, по второму ограничения сохраняются
    "resolve_partial": {
        "RU": "✅ **[{curr}]{provider_part}** Коллеги, {restored}.{resume_partial}\n⚠️ Ограничения {remaining_on} сохраняются, о восстановлении сообщим дополнительно.",
        "EN": "✅ **[{curr}]{provider_part}** Colleagues, {restored}.{resume_partial}\n⚠️ Restrictions {remaining_on} remain in place; we will notify you once resolved."
    },
}

# фраза про возобновление трафика - только если мерчантов просили его остановить
RESUME_SENTENCES = {"RU": " Можете возобновить трафик.", "EN": " You can resume traffic."}
RESUME_PARTIAL_SENTENCES = {"RU": " Можете возобновить трафик {on}.", "EN": " You can resume traffic {on}."}

TEMPLATES["resolve_methods"] = {
    "RU": "✅ **[{curr}]{provider_part}** Коллеги, работа {restored} восстановлена{resume}.",
    "EN": "✅ **[{curr}]{provider_part}** Colleagues, operations {restored} have been restored{resume}.",
}
TEMPLATES["resolve_methods_partial"] = {
    "RU": ("✅ **[{curr}]{provider_part}** Коллеги, работа {restored} восстановлена{resume}.\n"
           "⚠️ Ограничения сохраняются: {remaining}. О восстановлении сообщим дополнительно."),
    "EN": ("✅ **[{curr}]{provider_part}** Colleagues, operations {restored} have been restored{resume}.\n"
           "⚠️ Restrictions remain in place: {remaining}. We will notify you once resolved."),
}

# Сообщения «не инцидент»: уходят мерчантам, но в список просадок не попадают и восстановления не требуют
TEMPLATES["payout_boost"] = {
    "RU": "📤 **[{curr}]{provider_part}** Коллеги, просим по возможности увеличить количество выплат.",
    "EN": "📤 **[{curr}]{provider_part}** Colleagues, please increase the number of payouts where possible.",
}
NO_INCIDENT_TYPES = {"payout_boost", "info_custom"}

TYPE_LABELS = {
    "std": "⚠️ Стандарт (проблема банка)",
    "stop": "🛑 Стандарт (банк) + СТОП трафик",
    "short_std": "⚠️ Стандарт (временные трудности)",
    "short_stop": "🛑 Стандарт (временные трудности) + СТОП",
}


# ------------------- ХРАНИЛИЩЕ ДАННЫХ (JSON) -------------------
def load_data():
    if not os.path.exists(DATA_FILE):
        return {"chats": {}, "active_incidents": [], "authorized_users": [], "next_incident_id": 1}

    with open(DATA_FILE, "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except Exception:
            data = {"chats": {}, "active_incidents": [], "authorized_users": [], "next_incident_id": 1}

        if "authorized_users" not in data:
            data["authorized_users"] = []
        if "chats" not in data:
            data["chats"] = {}
        if "active_incidents" not in data or isinstance(data["active_incidents"], dict):
            data["active_incidents"] = []
        if "next_incident_id" not in data:
            # миграция со старой схемы (id = len(active_incidents)+1): берём максимум уже
            # выданных id среди активных инцидентов + 1, чтобы не выдать повторный номер
            existing_ids = [inc.get("id", 0) for inc in data["active_incidents"]]
            data["next_incident_id"] = (max(existing_ids) + 1) if existing_ids else 1
        return data


def save_data(data):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=4)


def is_authorized(user_id: int) -> bool:
    data = load_data()
    return user_id in data.get("authorized_users", [])


def authorize_user(user_id: int):
    data = load_data()
    if user_id not in data["authorized_users"]:
        data["authorized_users"].append(user_id)
        save_data(data)


async def answer_safe(message: types.Message, text: str, **kwargs):
    """Markdown-ответ с запасным вариантом: если Telegram не смог разобрать разметку (одинокое подчёркивание и т.п.),
    отправляем тот же текст без форматирования, чтобы сообщение точно дошло, а не маскировалось под «Ошибку формата»."""
    kwargs.setdefault("parse_mode", "Markdown")
    try:
        return await message.answer(text, **kwargs)
    except TelegramBadRequest as e:
        if "parse entities" not in str(e).lower():
            raise
        log_error(f"[markdown fallback] {str(e)[:140]}")
        kwargs.pop("parse_mode", None)
        return await message.answer(text.replace("`", "").replace("**", "").replace("\\", ""), **kwargs)


def escape_md(text: str) -> str:
    """Экранирует спецсимволы legacy Markdown (_, *, `, [), чтобы они не ломали парсинг
    (например подчёркивания в тегах вида @team_24h_monitoring)."""
    if not text:
        return text
    for ch in ("\\", "_", "*", "`", "["):
        text = text.replace(ch, "\\" + ch)
    return text


def provider_part(provider: str, currency: str = "") -> str:
    """Для текста, уходящего мерчантам: ' (Provider)' если провайдер указан, иначе пусто -
    чтобы не оставались пустые скобки '()' в сообщении, если шаг с провайдером пропустили.
    Если в скобки по ошибке вписали саму валюту (вышло бы «USD (USD)»), скобки тоже не показываем."""
    p = (provider or "").strip()
    if not p or (currency and p.casefold() == str(currency).strip().casefold()):
        return ""
    return f" ({escape_md(p)})"


def provider_display(provider: str) -> str:
    """Для служебных сообщений/отчётов бота: показываем название или пометку, что не указан."""
    p = (provider or "").strip()
    return escape_md(p) if p else "не указан"


def provider_paren_display(provider: str) -> str:
    """То же самое, но в скобках, для мест вида 'CURR (Provider)' в отчётах - пустых скобок не будет."""
    p = (provider or "").strip()
    return f" ({escape_md(p)})" if p else ""


def normalize_channels(channels):
    """Приводит список каналов к каноничному виду (только известные, в фиксированном порядке)."""
    return [c for c in CHANNEL_ORDER if c in (channels or [])]


def channel_phrase(lang: str, kind: str, channels) -> str:
    ch = normalize_channels(channels)
    key = "both" if len(ch) >= 2 else (ch[0] if ch else "none")
    table = CHANNEL_PHRASES.get(lang, CHANNEL_PHRASES["RU"])
    return table[kind][key]


def normalize_methods(methods, currency=None) -> list:
    """Строка / список / None -> список названий методов (для валюты с известными методами - в порядке из CURRENCY_METHODS)."""
    if not methods:
        return []
    if isinstance(methods, str):
        methods = [m.strip() for m in methods.split(",") if m.strip()]
    methods = list(dict.fromkeys(methods))
    order = [name for _, name in CURRENCY_METHODS.get(currency, [])] if currency else []
    if order:
        methods = [m for m in order if m in methods] + [m for m in methods if m not in order]
    return methods


def curr_display(currency: str, methods="") -> str:
    """'EGP' или 'EGP · InstaPay' или 'EGP · InstaPay, Vodafone Cash' (без экранирования - для заголовков и подписей)."""
    ms = normalize_methods(methods, currency)
    return f"{currency} · {', '.join(ms)}" if ms else currency


def method_unaffected(lang: str, currency: str, methods) -> str:
    """Фраза про остальные методы валюты - чтобы мерчант не останавливал трафик по всей валюте.
    Если затронуты ВСЕ методы валюты, фраза не нужна."""
    ms = normalize_methods(methods, currency)
    if not ms:
        return ""
    all_names = [name for _, name in CURRENCY_METHODS.get(currency, [])]
    if all_names and set(all_names) <= set(ms):
        return ""
    if lang == "EN":
        return f" There are no restrictions on other {currency} methods."
    return f" По остальным методам {currency} ограничений нет."


def render_template(key: str, lang: str, currency: str, provider: str, channels=None, restored=None, remaining=None,
                    methods=None, traffic_stopped=None) -> str:
    """Собирает текст для мерчанта из шаблона: валюта (и методы), банк в скобках (если указан), каналы."""
    lang = lang if lang in ("RU", "EN") else "RU"
    unaffected = channel_phrase(lang, "unaffected", channels) + method_unaffected(lang, currency, methods)
    resume = RESUME_SENTENCES[lang] if traffic_stopped else ""
    resume_partial = (RESUME_PARTIAL_SENTENCES[lang].format(on=channel_phrase(lang, "on", restored))
                      if traffic_stopped and restored else "")
    return TEMPLATES[key][lang].format(
        resume=resume,
        resume_partial=resume_partial,
        curr=escape_md(curr_display(currency, methods)),
        provider_part=provider_part(provider, currency),
        channels_on=channel_phrase(lang, "on", channels),
        affecting=channel_phrase(lang, "affecting", channels),
        unaffected=unaffected,
        restored=channel_phrase(lang, "restored", restored),
        remaining_on=channel_phrase(lang, "on", remaining),
    )


def render_method_resolve(lang: str, currency: str, provider: str, restored_pairs: dict, remaining_pairs: dict,
                          traffic_stopped: bool = True) -> str:
    """Восстановление по методам: 'по приёмному каналу (InstaPay); ...' - сколько методов вернулось и что ещё ограничено."""
    lang = lang if lang in ("RU", "EN") else "RU"
    key = "resolve_methods_partial" if remaining_pairs else "resolve_methods"
    return TEMPLATES[key][lang].format(
        curr=escape_md(currency),
        provider_part=provider_part(provider, currency),
        restored=outage_group_phrase(lang, restored_pairs, "on"),
        resume=RESUME_PHRASES[lang] if traffic_stopped else "",
        remaining=outage_group_phrase(lang, remaining_pairs, "nom") if remaining_pairs else "",
    )


def pairs_keys(incident: dict, selected_ids=None, order=None) -> list:
    """Ключи (валюты сбоя или методы), по которым ещё есть ограничения. Порядок - как в order, остальные по алфавиту."""
    found = set()
    for m in incident.get("messages", []):
        cid = str(m.get("chat_key", m.get("chat_id")))
        if selected_ids is not None and cid not in selected_ids:
            continue
        found.update((m.get("pairs") or {}).keys())
    order = order or []
    return [k for k in order if k in found] + sorted(k for k in found if k not in order)


def has_method_pairs(incident: dict) -> bool:
    """Обычная просадка по валюте с методами (EGP), у чатов которой ограничения хранятся по методам."""
    return incident.get("kind") != "outage" and any(m.get("pairs") for m in incident.get("messages", []))


def incident_methods(incident: dict) -> list:
    """Методы просадки: новые просадки хранят список 'methods', старые - строку 'method'."""
    return normalize_methods(incident.get("methods") or incident.get("method"), incident.get("currency"))


def incident_currency_label(incident: dict) -> str:
    """Как показывать валюту просадки админу: 'UZS', 'EGP · InstaPay, Vodafone Cash' или (сбой на площадке) 'UZS, KGS'."""
    if incident.get("kind") == "outage":
        return incident.get("currency") or ", ".join(incident.get("currencies", []))
    currency = incident.get("currency", "")
    if has_method_pairs(incident):
        # показываем только методы, по которым ограничения ещё действуют
        order = [name for _, name in CURRENCY_METHODS.get(currency, [])]
        return curr_display(currency, pairs_keys(incident, None, order))
    return curr_display(currency, incident_methods(incident))


def get_currency_list(data=None) -> list:
    """Кнопки валют: базовый список + любые валюты, которые указаны у мерчантов (новые - в конце по алфавиту)."""
    data = data if data is not None else load_data()
    extras = set()
    for info in data.get("chats", {}).values():
        for c in info.get("currencies", []):
            c = (c or "").strip().upper()
            if CURRENCY_RE.fullmatch(c) and c not in CURRENCIES:
                extras.add(c)
    return list(CURRENCIES) + sorted(extras)


def active_channels(incident: dict) -> list:
    """Каналы, по которым просадка ещё активна (объединение по всем чатам просадки)."""
    found = set()
    for m in incident.get("messages", []):
        found.update(m.get("channels") or [])
        for chs in (m.get("pairs") or {}).values():
            found.update(chs)
    return normalize_channels(found)


def channels_of_selected(incident: dict, selected_ids) -> list:
    found = set()
    for m in incident.get("messages", []):
        cid = str(m.get("chat_key", m.get("chat_id")))
        if cid in selected_ids:
            found.update(m.get("channels") or [])
    return normalize_channels(found)


def channel_icons(channels) -> str:
    return "".join(CHANNEL_ICONS[c] for c in normalize_channels(channels))


def channel_names_admin(channels) -> str:
    return ", ".join(CHANNEL_ADMIN_NAMES[c] for c in normalize_channels(channels))


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def format_local_time(iso_str):
    """ISO-время (UTC) -> '29.09.2026 05:12 (UTC+3)'. Если времени нет или оно битое - None."""
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(LOCAL_TZ)
    except Exception:
        return None
    sign = "+" if TZ_OFFSET_HOURS >= 0 else "-"
    return local.strftime("%d.%m.%Y %H:%M") + f" (UTC{sign}{abs(TZ_OFFSET_HOURS):g})"


def notified_merchants(incident: dict, chats_registry: dict) -> list:
    """Названия мерчантов, которых оповестили. Для старых просадок берём из текущих чатов."""
    names = incident.get("notified_names")
    if names:
        return list(names)
    result = []
    for m in incident.get("messages", []):
        name = m.get("name")
        if not name:
            cid = str(m.get("chat_key", m.get("chat_id")))
            name = chats_registry.get(cid, {}).get("name", cid)
        result.append(name)
    return result


def incident_chat_status(incident: dict, chats_registry: dict, names: list):
    """Делит оповещённых мерчантов на тех, кто ещё в просадке (с остатком каналов/валют), и на уже восстановленных.
    Возвращает (active, restored, partial): active - список строк, restored - список имён, partial - есть ли частичное восстановление."""
    initial_ch = normalize_channels(incident.get("channels"))
    active = []
    active_names = []
    partial = False
    for m in incident.get("messages", []):
        name = m.get("name")
        if not name:
            cid = str(m.get("chat_key", m.get("chat_id")))
            name = chats_registry.get(cid, {}).get("name", cid)
        active_names.append(name)
        detail = ""
        pairs = m.get("pairs")
        if pairs:
            if len(pairs) <= 4:
                detail = ", ".join(f"{k} {channel_icons(v)}".strip() for k, v in pairs.items())
            else:
                detail = f"{len(pairs)} вал./метод."
        elif m.get("channels") and initial_ch and normalize_channels(m.get("channels")) != initial_ch:
            detail = channel_icons(m.get("channels"))
            partial = True
        active.append(escape_md(name) + (f" ({escape_md(detail)})" if detail else ""))
    remaining = {}
    for n in active_names:
        remaining[n] = remaining.get(n, 0) + 1
    restored = []
    for n in names:
        if remaining.get(n, 0) > 0:
            remaining[n] -= 1
        else:
            restored.append(n)
    return active, restored, partial


def build_incident_details(incident: dict, chats_registry: dict) -> str:
    """Текст карточки '🔍 Подробнее': название, валюта/метод, каналы, время, мерчанты, тип и сам текст оповещения."""
    is_outage = incident.get("kind") == "outage"
    is_methods = has_method_pairs(incident)
    label = incident.get("label") or incident.get("provider") or "без названия"
    provider = (incident.get("provider") or "").strip()
    provider_shown = escape_md(provider) if provider else "ничего (без скобок)"
    type_label = incident.get("type_label", "неизвестно (создана старой версией бота)")
    created = format_local_time(incident.get("created_at")) or "неизвестно (создана старой версией бота)"
    initial_ch = normalize_channels(incident.get("channels"))
    now_ch = active_channels(incident)

    lines = [
        f"🔍 **Подробности просадки id {incident['id']}**",
        "",
        f"Название: **{escape_md(label)}**",
    ]
    if is_outage:
        lines.append("Вид: **🛠 Сбой на площадке**")
        lines.append(f"Валюты при создании: **{escape_md(', '.join(incident.get('currencies', [])))}**")
    else:
        lines.append(f"Валюта: **{escape_md(incident_currency_label(incident))}**")
        if is_methods:
            lines.append(f"Методы при создании: **{escape_md(', '.join(incident_methods(incident)))}**")
    if initial_ch:
        if now_ch == initial_ch:
            lines.append(f"Каналы: **{channel_names_admin(now_ch)}**")
        else:
            lines.append(f"Каналы сейчас: **{channel_names_admin(now_ch) or '—'}** (изначально: {channel_names_admin(initial_ch)})")
    if not is_outage:
        lines.append(f"Мерчантам показано: **{provider_shown}**")
    lines += [
        f"Тип оповещения: **{escape_md(type_label)}**",
        f"Создана: **{created}**",
    ]
    if is_outage or is_methods:
        ts = incident_traffic_stopped(incident)
        lines.append("Просили приостановить трафик: **" + {True: "да", False: "нет", None: "уточним при восстановлении"}[ts] + "**")

    names = notified_merchants(incident, chats_registry)
    limit = 30
    shown = ", ".join(escape_md(n) for n in names[:limit])
    if len(names) > limit:
        shown += f" и ещё {len(names) - limit}"
    active_items, restored_names, partial = incident_chat_status(incident, chats_registry, names)
    if restored_names or partial:
        # часть мерчантов уже восстановлена - показываем отдельно, кто ещё в просадке, а кто нет
        def _cut(items):
            out = ", ".join(items[:limit])
            return out + (f" и ещё {len(items) - limit}" if len(items) > limit else "")
        lines.append(f"Оповещено при создании: **{len(names)}**")
        lines.append(f"🔴 Сейчас в просадке (**{len(active_items)}**): {_cut(active_items) if active_items else '—'}")
        if restored_names:
            lines.append(f"✅ Уже восстановлены (**{len(restored_names)}**): {_cut([escape_md(n) for n in restored_names])}")
    else:
        lines.append(f"Оповещены ({len(names)}): {shown if shown else '—'}")
        lines.append(f"Сейчас активна в: **{len(incident.get('messages', []))}** чат(ах)")

    if is_methods:
        lines.append("Активно сейчас по методам:")
        order = [name for _, name in CURRENCY_METHODS.get(incident.get("currency"), [])]
        for method in pairs_keys(incident, None, order):
            chats_n = 0
            chans = set()
            for m in incident.get("messages", []):
                pairs = m.get("pairs") or {}
                if method in pairs:
                    chats_n += 1
                    chans.update(pairs[method])
            lines.append(f"• {method} — {chats_n} чат(ах) {channel_icons(chans)}")

    if is_outage:
        lines.append("Активно сейчас по валютам:")
        for cur in outage_active_currencies(incident):
            chats_n = 0
            chans = set()
            for m in incident.get("messages", []):
                pairs = m.get("pairs") or {}
                if cur in pairs:
                    chats_n += 1
                    chans.update(pairs[cur])
            lines.append(f"• {cur} — {chats_n} чат(ах) {channel_icons(chans)}")

    text_ru = incident.get("text_ru")
    text_en = incident.get("text_en")
    sample_note = " (пример - у каждого мерчанта свой список валют)" if is_outage else ""
    details = "\n".join(lines)
    if text_ru:
        details += f"\n\n**Текст (RU){sample_note}:**\n{text_ru}"
    if text_en and text_en != text_ru:
        details += f"\n\n**Текст (EN){sample_note}:**\n{text_en}"
    if not text_ru and not text_en:
        details += "\n\n_Текст не сохранён - просадка создана до этой функции._"
    return details


_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−﹣－"), "-")
_INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)


def clean_cmd_text(text: str) -> str:
    """Чинит то, что ломается при копировании команд из мессенджеров и заметок: длинное тире/«умный» минус вместо дефиса
    (из-за него /add_chat падал с «Ошибка формата»), невидимые символы, неразрывные пробелы."""
    return (text or "").translate(_DASHES).translate(_INVISIBLE).replace(" ", " ")


# ------------------- ПОЛИТИКА ВРЕМЕНИ: ТОЛЬКО UTC -------------------
# Мерчантам нельзя писать время по МСК и другим поясам - работаем только в UTC. Фильтр стоит на всех местах, где оператор
# вписывает текст сам (свой текст RU/EN, провайдер, сбой на площадке, правка старых сообщений).
TIME_POLICY_ALLOW_UTC_TIMES = True  # True: время в тексте можно, если указано, что оно в UTC. False: любое время запрещено
TIME_POLICY_REMINDER = "⏰ Время - только в UTC. МСК и любые другие часовые пояса бот не пропустит."

_TZ_PATTERNS = [re.compile(x, re.I) for x in (
    r"(?<![а-яёa-z])мск(?![а-яёa-z])", r"(?<![a-z])msk(?![a-z])",
    r"по\s+москв\w*", r"моск\w*\s+врем\w*", r"moscow\s+(?:time|tz)", r"по\s+moscow",
    r"по\s+(?:киев\w*|минск\w*|ташкент\w*|баку|каир\w*|стамбул\w*|дубаю|алмат\w*|астан\w*|бишкек\w*|тбилис\w*|ереван\w*)",
    r"(?:киев|минск|ташкент|баку|каир|стамбул|дубай|алма-?ат|бишкек)\w*\s+врем\w*",
    r"(?<![a-z])(?:eet|eest|cet|cest|ist|pkt|gst|trt|msd|gmt)(?![a-z])",
    r"по\s+местн\w*\s+врем\w*", r"local\s+time",
)]
_TIME_PATTERNS = [re.compile(x, re.I) for x in (
    r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)",
    r"(?<![а-яёa-z])с\s*\d{1,2}(?::\d{2})?\s*до\s*\d{1,2}(?::\d{2})?(?!\s*(?:мин|сек|дн|нед|мес))",
    r"(?<![а-яёa-z])с\s*\d{1,2}\s*[-–—]\s*\d{1,2}(?!\d)(?!\s*(?:мин|сек|дн|нед|мес))",
    r"(?<![а-яёa-z])(?:в|до|после|около|к|с)\s*\d{1,2}\s*(?:час\w*|утра|вечера|ночи|дня)(?![а-яёa-z])",
    r"(?<![a-z])(?:from|until|till|at)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm|h|hrs?|to\s+\d{1,2})(?![a-z])",
    r"(?<!\d)\d{1,2}\s*(?:am|pm)(?![a-z])",
)]


def time_policy_violation(text: str):
    """None - текст допустим. Иначе (вид, найденный фрагмент): 'zone' - указан не-UTC часовой пояс,
    'time' - указано время без UTC (или любое время, если TIME_POLICY_ALLOW_UTC_TIMES = False)."""
    t = clean_cmd_text(text or "")
    low = t.lower()
    for pat in _TZ_PATTERNS:
        m = pat.search(low)
        if m:
            return ("zone", t[m.start():m.end()])
    has_utc = re.search(r"(?<![a-z])utc(?![a-z])", low) is not None
    for pat in _TIME_PATTERNS:
        m = pat.search(low)
        if m and (not has_utc or not TIME_POLICY_ALLOW_UTC_TIMES):
            return ("time", t[m.start():m.end()])
    return None


def time_policy_message(violation) -> str:
    kind, frag = violation
    if kind == "zone":
        return (f"⛔ Текст не принят: указан часовой пояс, отличный от UTC (найдено: «{frag}»).\n"
                "У нас время указывается только в UTC. Уберите время или запишите его в UTC (например «05:00–12:00 UTC») "
                "и отправьте текст ещё раз.")
    if not TIME_POLICY_ALLOW_UTC_TIMES:
        return f"⛔ Текст не принят: в нём указано время (найдено: «{frag}»). Время в оповещениях указывать нельзя - уберите его и отправьте текст ещё раз."
    return (f"⛔ Текст не принят: в нём есть время (найдено: «{frag}»), но не указано, что оно в UTC.\n"
            "Допишите UTC (например «с 05:00 до 12:00 UTC») или уберите время и отправьте текст ещё раз.")


def parse_chat_id(raw_id: str):
    """Разбирает ID вида '-10044442718018_1' на chat_id (-10044442718018) и thread_id (1)"""
    raw_id = clean_cmd_text(raw_id).strip()
    if "_" in raw_id:
        parts = raw_id.split("_")
        return int(parts[0]), int(parts[1])
    return int(raw_id), None


# ------------------- ЛОГ ОШИБОК В ФАЙЛ (раз на ботхосте нет консоли) -------------------
LOG_FILE = os.path.join(DATA_DIR, "errors.log")


def log_error(text: str):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception:
        pass


# ------------------- ИНИЦИАЛИЗАЦИЯ -------------------
bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())


class AuthState(StatesGroup):
    waiting_for_password = State()


class IncidentState(StatesGroup):
    waiting_for_currency = State()
    selecting_method = State()
    waiting_for_label = State()
    waiting_for_provider = State()
    selecting_chats = State()
    waiting_for_type = State()
    selecting_channels = State()
    waiting_for_custom_text_ru = State()
    waiting_for_custom_text_en = State()
    waiting_for_custom_stop = State()


class ResolveState(StatesGroup):
    selecting_resolve_chats = State()
    selecting_resolve_channels = State()
    selecting_outage_currencies = State()
    selecting_outage_channels = State()
    selecting_methods = State()
    selecting_method_channels = State()
    asking_traffic = State()
    selecting_related = State()


class OutageState(StatesGroup):
    selecting_currencies = State()
    selecting_chats = State()
    selecting_channels = State()
    waiting_for_type = State()
    waiting_for_custom_ru = State()
    waiting_for_custom_en = State()
    confirming = State()


# ------------------- КЛАВИАТУРЫ -------------------
MENU_BUTTON_TEXTS = {
    "🚨 Оповестить о просадке",
    "🛠 Сбой на площадке",
    "✅ Зафиксировать восстановление",
    "📊 Показать имеющиеся просадки",
}


def is_menu_button(text: str) -> bool:
    return (text or "").strip() in MENU_BUTTON_TEXTS


def is_reserved_input(text: str) -> bool:
    """Считает 'зарезервированным' любой текст, который не должен восприниматься как ввод -
    кнопки меню и любые команды (начинаются с /). Нужно, чтобы завис<ший диалог не проглатывал
    команды вроде /force_resolve, воспринимая их как обычный текст."""
    t = (text or "").strip()
    return t in MENU_BUTTON_TEXTS or t.startswith("/")


def main_keyboard():
    kb = [
        [KeyboardButton(text="🚨 Оповестить о просадке")],
        [KeyboardButton(text="🛠 Сбой на площадке")],
        [KeyboardButton(text="✅ Зафиксировать восстановление")],
        [KeyboardButton(text="📊 Показать имеющиеся просадки")]
    ]
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True, selective=True)


def cancel_button_row():
    return [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_flow")]


def currencies_keyboard(currencies=None):
    currencies = currencies or get_currency_list()
    buttons = [InlineKeyboardButton(text=curr, callback_data=f"curr_{curr}") for curr in currencies]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]  # по 3 кнопки в ряд
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_chats_selection_keyboard(target_chats: dict, selected_chat_ids: list, action_type="alert"):
    buttons = []
    selected_chat_ids_str = [str(x) for x in selected_chat_ids]

    for cid_str, info in target_chats.items():
        is_selected = cid_str in selected_chat_ids_str
        icon = "✅" if is_selected else "❌"
        btn_text = f"{icon} {info.get('name', cid_str)} ({info.get('lang', 'RU')})"
        if info.get("_mark"):
            btn_text += f" · {info['_mark']}"

        prefix = "togglechat_" if action_type == "alert" else "toggleresolve_"
        buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"{prefix}{cid_str}")])

    done_btn_text = "➡️ ПРОДОЛЖИТЬ" if action_type == "alert" else "➡️ ПОДТВЕРДИТЬ ВОССТАНОВЛЕНИЕ"
    done_callback = "chats_done" if action_type == "alert" else "finish_resolve_done"

    buttons.append([InlineKeyboardButton(text=done_btn_text, callback_data=done_callback)])
    buttons.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def cancel_only_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[cancel_button_row()])


def build_channels_keyboard(selected, available=None, mode="alert"):
    """Кнопки выбора каналов. mode='alert' - при создании оповещения, mode='resolve' - при восстановлении."""
    selected = set(normalize_channels(selected))
    shown = normalize_channels(available) if available else list(CHANNEL_ORDER)
    toggle_prefix = "togglech_" if mode == "alert" else "toggleresch_"

    rows = []
    for ch in shown:
        icon = "✅" if ch in selected else "❌"
        rows.append([InlineKeyboardButton(text=f"{icon} {CHANNEL_BUTTON_LABELS[ch]}", callback_data=f"{toggle_prefix}{ch}")])

    if mode == "alert":
        rows.append([InlineKeyboardButton(text="➡️ ПРОДОЛЖИТЬ", callback_data="channels_done")])
    else:
        rows.append([InlineKeyboardButton(text="➡️ ПОДТВЕРДИТЬ ВЫБРАННОЕ", callback_data="resch_done")])
        rows.append([InlineKeyboardButton(text="✅ Всё восстановилось", callback_data="resch_all")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "cancel_flow")
async def cancel_flow(callback: types.CallbackQuery, state: FSMContext):
    """Универсальная отмена - работает на любом шаге сценария оповещения/восстановления."""
    await state.clear()
    await callback.answer("Отменено")
    try:
        await callback.message.edit_text("❌ Действие отменено.")
    except Exception:
        pass
    await callback.message.answer("Главное меню:", reply_markup=main_keyboard())


@dp.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: types.Message, state: FSMContext):
    """Текстовый аналог кнопки отмены - на случай, если инлайн-кнопки не видно (старое сообщение и т.п.)."""
    await state.clear()
    await message.answer("❌ Действие отменено.", reply_markup=main_keyboard())


# ------------------- БЕСШУМНАЯ ОЧИСТКА КЛАВИАТУРЫ -------------------
@dp.message(Command("clean_kb"))
async def clean_keyboard(message: types.Message):
    try:
        msg = await message.answer(".", reply_markup=ReplyKeyboardRemove())
        await message.delete()
        await msg.delete()
    except Exception:
        pass


# команды-ответы в группах (run_reply_fix ниже) должны стоять ДО общего catch_chat_id, иначе он забирает любое сообщение
@dp.message(Command("edit_here"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_edit_here(message: types.Message):
    await run_reply_fix(message, "edit")


@dp.message(Command("delete_here"), F.chat.type.in_({"group", "supergroup"}))
async def cmd_delete_here(message: types.Message):
    await run_reply_fix(message, "delete")


@dp.message(F.chat.type != "private")
async def catch_chat_id(message: types.Message):
    thread_suffix = f"_{message.message_thread_id}" if message.message_thread_id else ""
    full_id = f"{message.chat.id}{thread_suffix}"
    print(f"\n🎯 НАСТОЯЩИЙ ID ЧАТА '{message.chat.title}': {full_id}\n")


# ------------------- АВТОРИЗАЦИЯ -------------------
@dp.message(Command("start"), F.chat.type == "private")
async def cmd_start(message: types.Message, state: FSMContext):
    if is_authorized(message.from_user.id):
        await message.answer("Добро пожаловать! Бот готов к работе.", reply_markup=main_keyboard())
    else:
        await state.set_state(AuthState.waiting_for_password)
        await message.answer("🔒 Доступ ограничен. Пожалуйста, введите пароль для доступа к боту:")


@dp.message(Command("start"))
async def cmd_start_group(message: types.Message):
    pass


@dp.message(AuthState.waiting_for_password, F.chat.type == "private")
async def process_password(message: types.Message, state: FSMContext):
    try:
        await message.delete()
    except Exception:
        pass

    if message.text.strip() == SECRET_PASSWORD:
        authorize_user(message.from_user.id)
        await state.clear()
        await message.answer("🔑 Пароль верен! Доступ предоставлен.", reply_markup=main_keyboard())
    else:
        await message.answer("❌ Неверный пароль! Попробуйте ввести снова:")


# ------------------- УПРАВЛЕНИЕ ЧАТАМИ -------------------
@dp.message(Command("add_chat"), F.chat.type == "private")
async def cmd_add_chat(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    try:
        raw_args = clean_cmd_text(message.text).split()[1:]

        if len(raw_args) < 2:
            raise ValueError("Недостаточно аргументов: нужны chat_id и валюты")

        chat_key = raw_args[0].strip()
        try:
            chat_id, thread_id = parse_chat_id(chat_key)
        except ValueError:
            return await message.answer(
                f"⚠️ Не понял chat_id: `{chat_key}`\n"
                "Это должно быть число вида `-1001234567890` (для чата с веткой `-1001234567890_1`): минус и цифры без пробелов и букв. "
                "Если копировали команду из другого места, введите chat_id с клавиатуры.",
                parse_mode="Markdown"
            )
        currencies = [c.strip().upper() for c in raw_args[1].split(",") if c.strip()]

        bad_codes = [c for c in currencies if not CURRENCY_RE.fullmatch(c)]
        if not currencies or bad_codes:
            return await message.answer(
                f"⚠️ Некорректный код валюты: `{', '.join(bad_codes) if bad_codes else raw_args[1]}`\n"
                "Код валюты — ровно 3 латинские буквы (например `UZS`). Несколько валют — через запятую без пробелов: `UZS,KGS`.",
                parse_mode="Markdown"
            )

        lang = "RU"
        merchant_name = "Без названия"
        tags = []

        if len(raw_args) >= 3 and raw_args[2].upper() in ["RU", "EN"]:
            lang = raw_args[2].upper()
            rem_args = raw_args[3:]
        else:
            rem_args = raw_args[2:]

        if rem_args:
            if "@" in rem_args[-1]:
                tags = [t.strip() for t in rem_args[-1].split(",") if t.strip().startswith("@")]
                merchant_name = " ".join(rem_args[:-1]) if len(rem_args) > 1 else merchant_name
            else:
                merchant_name = " ".join(rem_args)

        data = load_data()
        known_currencies = set(get_currency_list(data))  # какие кнопки валют были до этого мерчанта
        dup_keys = [k for k, v in data["chats"].items()
                    if k != chat_key and (v.get("chat_id"), v.get("thread_id")) == (chat_id, thread_id)]
        new_currencies = [c for c in currencies if c not in known_currencies]
        data["chats"][chat_key] = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "name": merchant_name,
            "currencies": currencies,
            "lang": lang,
            "tags": tags,
            "is_active": True
        }
        save_data(data)

        tags_str = ", ".join(escape_md(t) for t in tags) if tags else "нет"
        thread_info = f" (Ветка ID: {thread_id})" if thread_id else ""
        answer_text = (
            f"✅ Чат `{chat_key}`{thread_info} (**{escape_md(merchant_name)}**) зарегистрирован!\n"
            f"• Валюты: **{', '.join(currencies)}**\n"
            f"• Язык общения: **{lang}**\n"
            f"• Теги ответственных: **{tags_str}**"
        )
        if new_currencies:
            answer_text += (
                f"\n\n🆕 Новая валюта: **{', '.join(new_currencies)}** — кнопка появится автоматически. "
                "Если это опечатка, отправьте `/add_chat` для этого чата ещё раз с верным кодом."
            )
        if dup_keys:
            answer_text += (
                f"\n\n⚠️ Этот чат уже записан под другим ключом: {', '.join('`' + k + '`' for k in dup_keys)}. "
                "Мерчант получал бы сообщения дважды - удалите лишнюю запись командой `/del_chat`."
            )
        await answer_safe(message, answer_text)
    except Exception as e:
        await message.answer(
            "⚠️ **Ошибка формата.**" + (f"\nПричина: {escape_md(str(e)[:120])}" if str(e) else "") +
            "\nИспользуйте: `/add_chat <chat_id> <валюты> <RU/EN> <Имя_мерча> [теги]`\n"
            "*Обычный чат:* `/add_chat -1005459446650 KGS,UZS RU PINCO @alex`\n"
            "*Чат с веткой:* `/add_chat -10044442718018_1 KGS,UZS RU PINCO @alex`",
            parse_mode="Markdown"
        )


@dp.message(Command("bulk_add"), F.chat.type == "private")
async def cmd_bulk_add_chats(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    raw_text = clean_cmd_text(message.text).split(maxsplit=1)
    if len(raw_text) < 2:
        return await message.answer(
            "⚠️ **Формат массового импорта:**\n\n"
            "```text\n"
            "/bulk_add\n"
            "-1005459446650 KGS,UZS RU PINCO @alex\n"
            "-10044442718018_1 EGP EN Mostbet @john\n"
            "```",
            parse_mode="Markdown"
        )

    lines = raw_text[1].strip().split("\n")
    data = load_data()
    known_currencies = set(get_currency_list(data))  # какие кнопки валют были до этой загрузки
    new_currencies = []
    added_count = 0
    errors = []

    for idx, line in enumerate(lines, start=1):
        line = line.strip()
        if not line:
            continue

        parts = line.split()
        if len(parts) < 2:
            errors.append(f"Строка {idx}: недостаточно данных")
            continue

        try:
            chat_key = parts[0].strip()
            chat_id, thread_id = parse_chat_id(chat_key)
            currencies = [c.strip().upper() for c in parts[1].split(",") if c.strip()]

            bad_codes = [c for c in currencies if not CURRENCY_RE.fullmatch(c)]
            if not currencies or bad_codes:
                errors.append(f"Строка {idx}: некорректный код валюты (`{', '.join(bad_codes) if bad_codes else parts[1]}`) — нужно 3 латинские буквы")
                continue

            lang = "RU"
            rem_args = parts[2:]

            if rem_args and rem_args[0].upper() in ["RU", "EN"]:
                lang = rem_args[0].upper()
                rem_args = rem_args[1:]

            tags = []
            merchant_name = "Без названия"

            if rem_args:
                if "@" in rem_args[-1]:
                    tags = [t.strip() for t in rem_args[-1].split(",") if t.strip().startswith("@")]
                    merchant_name = " ".join(rem_args[:-1]) if len(rem_args) > 1 else merchant_name
                else:
                    merchant_name = " ".join(rem_args)

            data["chats"][chat_key] = {
                "chat_id": chat_id,
                "thread_id": thread_id,
                "name": merchant_name,
                "currencies": currencies,
                "lang": lang,
                "tags": tags,
                "is_active": True
            }
            added_count += 1
            for c in currencies:
                if c not in known_currencies and c not in new_currencies:
                    new_currencies.append(c)
        except Exception:
            errors.append(f"Строка {idx}: ошибка формата ID (`{parts[0]}`)")

    save_data(data)

    report = f"🎉 **Успешно заведено чатов: {added_count}**\n"
    if new_currencies:
        report += f"\n🆕 Новые валюты (кнопки появятся автоматически): **{', '.join(new_currencies)}**\n"
    if errors:
        report += "\n⚠️ **Ошибки в строках:**\n" + "\n".join(errors)

    await message.answer(report, parse_mode="Markdown")


@dp.message(Command("del_chat"), F.chat.type == "private")
async def cmd_del_chat(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    try:
        raw_args = message.text.split()[1:]
        chat_key = raw_args[0].strip()

        data = load_data()
        if chat_key in data["chats"]:
            name = data["chats"][chat_key].get("name", "Без названия")
            del data["chats"][chat_key]
            save_data(data)
            await message.answer(f"🗑 Чат `{chat_key}` ({escape_md(name)}) успешно удален из базы.", parse_mode="Markdown")
        else:
            await message.answer(f"❌ Чат с ID `{chat_key}` не найден в базе.", parse_mode="Markdown")
    except Exception:
        await message.answer("⚠️ Формат команды: `/del_chat <chat_id>`", parse_mode="Markdown")


@dp.message(Command("clear_all_chats"), F.chat.type == "private")
async def cmd_clear_all_chats(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    args = message.text.split()[1:]
    if not args or args[0] != "confirm":
        return await message.answer(
            "⚠️ **ВНИМАНИЕ! Эта команда полностью удалит ВСЕ чаты из базы!**\n\n"
            "Чтобы подтвердить полное удаление, отправьте:\n"
            "`/clear_all_chats confirm`",
            parse_mode="Markdown"
        )

    data = load_data()
    count = len(data.get("chats", {}))
    data["chats"] = {}
    save_data(data)

    await message.answer(f"💥 **База полностью очищена!** Удалено чатов: **{count}**.", parse_mode="Markdown")


@dp.message(Command("list_chats"), F.chat.type == "private")
async def cmd_list_chats(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    data = load_data()
    chats = data.get("chats", {})

    if not chats:
        return await message.answer("📋 Список зарегистрированных чатов пуст.")

    text = f"📋 **Зарегистрированные чаты (всего {len(chats)}):**\n\n"
    for cid, info in chats.items():
        tags = info.get("tags", [])
        safe_tags = [escape_md(t) for t in tags]
        tags_str = f" | cc: {' '.join(safe_tags)}" if safe_tags else ""
        safe_name = escape_md(info['name'])
        text += f"• `{cid}` | **{safe_name}** | [{info.get('lang', 'RU')}] | Валюты: {', '.join(info['currencies'])}{tags_str}\n"

    dups = find_duplicate_chats(chats)
    if dups:
        text += "\n⚠️ **Дубли: один и тот же чат записан несколько раз (мерчант получает сообщения по нескольку раз):**\n"
        for keys in dups:
            text += "• " + ", ".join(f"`{k}`" for k in keys) + "\n"
        text += "Лишнюю запись удалите командой `/del_chat` с её ключом.\n"

    for chunk_start in range(0, len(text), 3500):
        await answer_safe(message, text[chunk_start:chunk_start + 3500])


# ------------------- ДИАГНОСТИКА: ПРОВЕРИТЬ ДОСТУПНОСТЬ ЧАТОВ -------------------
@dp.message(Command("check_chats"), F.chat.type == "private")
async def cmd_check_chats(message: types.Message):
    """Проходит по всем зарегистрированным чатам и проверяет, может ли бот туда писать."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    data = load_data()
    chats = data.get("chats", {})

    if not chats:
        return await message.answer("📋 Список зарегистрированных чатов пуст.")

    await message.answer(f"🔎 Проверяю {len(chats)} чат(ов), это может занять время...")

    ok_list = []
    fail_list = []

    for cid_str, info in chats.items():
        chat_id = info.get("chat_id")
        thread_id = info.get("thread_id")
        if not chat_id:
            chat_id, thread_id = parse_chat_id(cid_str)

        try:
            member = await bot.get_chat_member(chat_id, bot.id)
            status = member.status
            if status in ("kicked", "left"):
                fail_list.append(f"`{cid_str}` ({escape_md(info.get('name','?'))}) — бот статус: **{status}**")
            else:
                can_send = getattr(member, "can_post_messages", True)
                if status == "restricted" and not can_send:
                    fail_list.append(f"`{cid_str}` ({escape_md(info.get('name','?'))}) — бот **restricted**, нет прав писать")
                else:
                    ok_list.append(f"`{cid_str}` ({escape_md(info.get('name','?'))}) — ok ({status})")
        except TelegramAPIError as e:
            fail_list.append(f"`{cid_str}` ({escape_md(info.get('name','?'))}) — ошибка: `{e}`")
        except Exception as e:
            fail_list.append(f"`{cid_str}` ({escape_md(info.get('name','?'))}) — ошибка: `{e}`")

        await asyncio.sleep(0.1)

    report = f"✅ **Доступны:** {len(ok_list)}\n❌ **Проблемные:** {len(fail_list)}\n\n"
    if fail_list:
        report += "**Проблемные чаты:**\n" + "\n".join(fail_list)

    # Разбивка на части, если отчёт слишком длинный для одного сообщения
    for chunk_start in range(0, len(report), 3500):
        await message.answer(report[chunk_start:chunk_start + 3500], parse_mode="Markdown")


# ------------------- ПРИНУДИТЕЛЬНОЕ ЗАКРЫТИЕ ЗАВИСШЕГО ЧАТА В ИНЦИДЕНТЕ -------------------
@dp.message(Command("force_resolve"), F.chat.type == "private")
async def cmd_force_resolve(message: types.Message):
    """Убирает конкретный чат из активного инцидента без попытки реально отправить сообщение -
    для случаев, когда чат навсегда недоступен (бота кикнули, ветка не восстановится)."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    args = message.text.split()[1:]
    if len(args) < 2:
        return await message.answer(
            "⚠️ Формат: `/force_resolve <inc_id> <chat_id>`\n"
            "Узнать inc_id и chat_id можно в «📊 Показать имеющиеся просадки» (валюта → «Оповещения») "
            "или из отчёта об ошибке отправки (там chat_id уже указан).",
            parse_mode="Markdown"
        )

    try:
        inc_id = int(args[0])
    except ValueError:
        return await message.answer("⚠️ inc_id должен быть числом.")

    target_cid = args[1].strip()

    data = load_data()
    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident:
        return await message.answer(f"❌ Инцидент с id `{inc_id}` не найден (возможно, уже закрыт).", parse_mode="Markdown")

    before_count = len(incident.get("messages", []))
    incident["messages"] = [
        m for m in incident.get("messages", [])
        if str(m.get("chat_key", m.get("chat_id"))) != target_cid
    ]
    after_count = len(incident["messages"])

    if before_count == after_count:
        return await message.answer(
            f"❌ Чат `{target_cid}` не найден в инциденте `{inc_id}` (уже закрыт или ID указан неверно).",
            parse_mode="Markdown"
        )

    if not incident["messages"]:
        data["active_incidents"] = [x for x in data["active_incidents"] if x["id"] != inc_id]
        save_data(data)
        await message.answer(
            f"✅ Чат `{target_cid}` принудительно закрыт.\n🟢 Это был последний чат — просадка **{escape_md(incident_currency_label(incident))} ({escape_md(incident.get('label') or incident.get('provider') or 'без названия')})** полностью закрыта.",
            parse_mode="Markdown"
        )
    else:
        save_data(data)
        await message.answer(
            f"✅ Чат `{target_cid}` принудительно закрыт (реальное сообщение о восстановлении НЕ отправлялось).\n⚠️ Осталось чатов в просадке: **{len(incident['messages'])}**.",
            parse_mode="Markdown"
        )


# ------------------- УДАЛЕНИЕ ОШИБОЧНО ОТПРАВЛЕННОГО ОПОВЕЩЕНИЯ ВО ВСЕХ ЧАТАХ -------------------
MSG_LINK_RE = re.compile(r"(?:https?://)?t\.me/(c/)?([A-Za-z0-9_]+)/(?:\d+/)?(\d+)")
STALE_TEXT = "ℹ️ Сообщение неактуально."


def parse_message_targets(text: str):
    """Разбирает список сообщений для правки/удаления. Строка - ссылка на сообщение (t.me/c/123/456, t.me/name/456)
    или 'chat_id message_id'. Строка 'Текст: ...' задаёт новый текст. Возвращает (цели, текст, нераспознанные строки)."""
    targets, bad, new_text = [], [], None
    lines = (text or "").split("\n")
    first = lines[0].split(None, 1)
    lines[0] = first[1] if len(first) > 1 else ""  # убираем саму команду
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith("текст:"):
            new_text = line.split(":", 1)[1].strip()
            continue
        m = MSG_LINK_RE.search(line)
        if m:
            internal, who, mid = m.groups()
            target = (int("-100" + who) if internal else "@" + who, int(mid))
        else:
            parts = line.split()
            if len(parts) == 2 and re.fullmatch(r"-?\d+", parts[0]) and parts[1].isdigit():
                target = (int(parts[0]), int(parts[1]))
            else:
                bad.append(line)
                continue
        if target not in targets:
            targets.append(target)
    return targets, new_text, bad


async def run_message_fix(message: types.Message, action: str):
    """Правка или удаление старых сообщений бота по ссылке / chat_id + message_id (для закрытых оповещений, у которых
    в базе уже нет записи). Правка работает и на старых сообщениях, удаление - только младше 48 часов (ограничение Telegram)."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")
    targets, new_text, bad = parse_message_targets(message.text)
    cmd = "/edit_message" if action == "edit" else "/delete_message"
    if not targets:
        extra = "\nТекст: ℹ️ Сообщение неактуально." if action == "edit" else ""
        note = ("Заменит текст сообщения бота (по умолчанию «" + STALE_TEXT + "»). Работает и на старых сообщениях."
                if action == "edit" else
                "Удалит сообщение бота. Telegram позволяет удалять только сообщения младше 48 часов.")
        return await message.answer(
            f"⚠️ Формат (по одному сообщению в строке):\n{cmd}\nhttps://t.me/c/1234567890/456\n-1001234567890 457{extra}\n\n"
            "Ссылку на сообщение берите так: правый клик (или долгое нажатие) на сообщение → «Копировать ссылку».\n"
            "Если ссылку скопировать нельзя: в самом чате ответьте на сообщение бота командой /edit_here (или /delete_here).\n"
            + note)
    if len(targets) > 100:
        return await message.answer("⚠️ За раз можно не больше 100 сообщений.")
    if action == "edit":
        new_text = (new_text or STALE_TEXT)[:4000]
        v = time_policy_violation(new_text)
        if v:
            return await message.answer(time_policy_message(v))
    data = load_data()

    def chat_name(cid):
        for v in data.get("chats", {}).values():
            if str(v.get("chat_id")) == str(cid):
                return v.get("name") or str(cid)
        return str(cid)

    ok, failed = [], []
    for cid, mid in targets:
        label = f"{chat_name(cid)} (сообщение {mid})"
        try:
            if action == "edit":
                await bot.edit_message_text(text=new_text, chat_id=cid, message_id=mid, parse_mode=None)
            else:
                await bot.delete_message(chat_id=cid, message_id=mid)
            ok.append(label)
        except Exception as e:
            if "not modified" in str(e).lower():
                ok.append(label + " - уже с этим текстом")
            else:
                log_error(f"[{action}_message] {cid}/{mid}: {e}")
                failed.append(f"• {label}: {str(e)[:140]}")
        await asyncio.sleep(0.05)

    verb = "Изменено" if action == "edit" else "Удалено"
    out = f"{verb}: {len(ok)} из {len(targets)}"
    if ok:
        out += "\n" + "\n".join("✅ " + x for x in ok[:40]) + (f"\n… и ещё {len(ok) - 40}" if len(ok) > 40 else "")
    if failed:
        out += "\n\n❌ Не получилось:\n" + "\n".join(failed[:40])
    if bad:
        out += "\n\n❔ Не распознал строки:\n" + "\n".join("• " + b[:100] for b in bad[:10])
    for i in range(0, len(out), 3500):
        await message.answer(out[i:i + 3500])


async def run_reply_fix(message: types.Message, action: str):
    """Команда-ответ на старое сообщение бота прямо в чате: правит/удаляет именно его. Нужна, когда ссылку на сообщение
    скопировать нельзя (обычные группы без ссылок). Работает только у авторизованных операторов, в чате ничего не пишет -
    результат приходит оператору в личку."""
    if not message.from_user or not is_authorized(message.from_user.id):
        return
    uid = message.from_user.id
    target = message.reply_to_message
    if target is None or target.from_user is None or target.from_user.id != bot.id:
        try:
            await bot.send_message(uid, "⚠️ Команду нужно отправить ОТВЕТОМ на сообщение бота в чате.")
        except Exception:
            pass
        return
    args = (message.text or "").split(None, 1)
    title = message.chat.title or str(message.chat.id)
    try:
        if action == "edit":
            text = ((args[1].strip() if len(args) > 1 else "") or STALE_TEXT)[:4000]
            v = time_policy_violation(text)
            if v:
                await bot.send_message(uid, time_policy_message(v))
                return
            await bot.edit_message_text(text=text, chat_id=message.chat.id, message_id=target.message_id, parse_mode=None)
            result = f"✅ Изменено в чате «{title}» (сообщение {target.message_id})"
        else:
            await bot.delete_message(chat_id=message.chat.id, message_id=target.message_id)
            result = f"✅ Удалено в чате «{title}» (сообщение {target.message_id})"
    except Exception as e:
        if action == "edit" and "not modified" in str(e).lower():
            result = f"✅ В чате «{title}» уже этот текст (сообщение {target.message_id})"
        else:
            log_error(f"[{action}_here] {message.chat.id}/{target.message_id}: {e}")
            result = f"❌ Чат «{title}», сообщение {target.message_id}: {str(e)[:140]}"
    try:
        await bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)  # свою команду убираем, если есть права
    except Exception:
        result += "\nВашу команду в чате можно удалить самому: «Удалить для всех»."
    try:
        await bot.send_message(uid, result)
    except Exception:
        pass


@dp.message(Command("edit_message"), F.chat.type == "private")
async def cmd_edit_message(message: types.Message):
    await run_message_fix(message, "edit")


@dp.message(Command("delete_message"), F.chat.type == "private")
async def cmd_delete_message(message: types.Message):
    await run_message_fix(message, "delete")


@dp.message(Command("set_stop"), F.chat.type == "private")
async def cmd_set_stop(message: types.Message):
    """/set_stop <id> да|нет - вручную отметить, просили ли по оповещению остановить трафик (для оповещений со своим текстом)."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")
    parts = (message.text or "").split()
    yes, no = {"да", "yes", "y", "1", "стоп"}, {"нет", "no", "n", "0"}
    if len(parts) != 3 or not parts[1].isdigit() or parts[2].lower() not in (yes | no):
        return await message.answer(
            "⚠️ Формат: /set_stop <id оповещения> да|нет\n"
            "Пример: /set_stop 171 нет - по оповещению 171 трафик остановить НЕ просили.\n"
            "id оповещения виден в списке просадок и в «Подробнее».")
    inc_id, val = int(parts[1]), parts[2].lower() in yes
    data = load_data()
    inc = next((i for i in data.get("active_incidents", []) if i["id"] == inc_id), None)
    if not inc:
        return await message.answer(f"⚠️ Активное оповещение id {inc_id} не найдено.")
    inc["traffic_stopped"] = val
    save_data(data)
    await message.answer(f"✅ Оповещение id {inc_id}: " + ("просили остановить трафик." if val else "трафик остановить НЕ просили."))


@dp.message(Command("delete_alert"), F.chat.type == "private")
async def cmd_delete_alert(message: types.Message):
    """Удаляет сообщения инцидента из всех чатов, куда они были отправлены (по chat_id + message_id,
    сохранённым при рассылке). Полезно для отзыва ошибочно отправленного оповещения.
    Ограничение Telegram: удалить можно только сообщение младше 48 часов и там, где у бота есть права."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    args = message.text.split()[1:]
    if not args:
        return await message.answer(
            "⚠️ Формат: `/delete_alert <inc_id>`\n"
            "inc_id возьми в «📊 Показать имеющиеся просадки» (валюта → «Оповещения»).\n"
            "⚠️ Удалит сообщение ВО ВСЕХ чатах этого инцидента без возможности отмены.",
            parse_mode="Markdown"
        )

    try:
        inc_id = int(args[0])
    except ValueError:
        return await message.answer("⚠️ inc_id должен быть числом.")

    data = load_data()
    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident:
        return await message.answer(f"❌ Инцидент с id `{inc_id}` не найден.", parse_mode="Markdown")

    deleted = []
    failed = []

    for item in incident.get("messages", []):
        cid_str = str(item.get("chat_key", item.get("chat_id")))
        chat_id = item.get("chat_id")
        message_id = item.get("message_id")
        name = data.get("chats", {}).get(cid_str, {}).get("name", cid_str)

        try:
            await bot.delete_message(chat_id=chat_id, message_id=message_id)
            deleted.append(f"• `{cid_str}` ({escape_md(name)})")
        except Exception as e:
            log_error(f"[delete_alert] {cid_str} ({name}): {e}")
            failed.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(str(e))}")

    # инцидент закрываем полностью - сообщения либо удалены, либо их всё равно больше не восстановить штатно
    data["active_incidents"] = [x for x in data["active_incidents"] if x["id"] != inc_id]
    save_data(data)

    report = f"🗑 Удаление сообщений инцидента `{inc_id}` завершено.\n\n✅ **Удалено ({len(deleted)}):**\n" + ("\n".join(deleted) if deleted else "—")
    if failed:
        report += f"\n\n❌ **Не удалось удалить ({len(failed)}) - удали вручную в самом чате:**\n" + "\n".join(failed)

    for chunk_start in range(0, len(report), 3500):
        await message.answer(report[chunk_start:chunk_start + 3500], parse_mode="Markdown")


# ------------------- ХЕНДЛЕР 1: ОПОВЕСТИТЬ О ПРОСАДКЕ -------------------
@dp.message(F.text == "🚨 Оповестить о просадке", F.chat.type == "private")
async def start_incident(message: types.Message, state: FSMContext):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    await state.set_state(IncidentState.waiting_for_currency)
    await message.answer("Выберите валюту, по которой возникла просадка:", reply_markup=currencies_keyboard())


@dp.callback_query(IncidentState.waiting_for_currency, F.data.startswith("curr_"))
async def process_currency(callback: types.CallbackQuery, state: FSMContext):
    currency = callback.data.split("_")[1]
    data = load_data()

    target_chats = {str(cid): dict(info) for cid, info in data["chats"].items() if currency in info["currencies"]}

    if not target_chats:
        await state.clear()
        return await callback.message.edit_text(f"❌ Нет чатов, привязанных к валюте **{currency}**.",
                                                parse_mode="Markdown")

    # мерчанты без трафика по этой валюте (по данным мониторинга) - пометим 💤 и по умолчанию не выберем
    await mark_inactive_chats(target_chats, currency)

    await state.update_data(selected_currency=currency, target_chats=target_chats, methods=[])

    if currency in CURRENCY_METHODS:
        # для этой валюты метод обязателен - спрашиваем сразу после выбора валюты (можно несколько)
        await state.set_state(IncidentState.selecting_method)
        await callback.message.edit_text(
            f"Валюта: **{currency}**.\nВыберите метод - можно отметить несколько (по умолчанию ничего не выбрано). "
            "Методы попадут в текст оповещения:",
            parse_mode="Markdown",
            reply_markup=build_methods_keyboard(currency, [])
        )
        return

    await ask_label(callback.message, state, currency, [])


def build_methods_keyboard(currency: str, selected):
    sel = set(normalize_methods(selected, currency))
    rows = [[InlineKeyboardButton(text=f"{'✅' if name in sel else '❌'} {name}", callback_data=f"methodtg_{key}")]
            for key, name in CURRENCY_METHODS[currency]]
    rows.append([InlineKeyboardButton(text="➡️ ПРОДОЛЖИТЬ", callback_data="method_done")])
    rows.append([InlineKeyboardButton(text="✅ Все методы (сразу дальше)", callback_data="method_all")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def ask_label(target_msg, state: FSMContext, currency: str, method: str):
    """Шаг 'как назовём просадку' (после выбора валюты и, если нужно, метода)."""
    await state.set_state(IncidentState.waiting_for_label)
    await target_msg.edit_text(
        f"Валюта: **{escape_md(curr_display(currency, method))}**.\nКак назовём эту просадку? (для внутренней истории, мерчанты этого не увидят):",
        parse_mode="Markdown",
        reply_markup=cancel_only_keyboard()
    )


@dp.callback_query(IncidentState.selecting_method, F.data.startswith("methodtg_"))
async def toggle_method(callback: types.CallbackQuery, state: FSMContext):
    key = callback.data[len("methodtg_"):]
    d = await state.get_data()
    currency = d["selected_currency"]
    name = next((n for k, n in CURRENCY_METHODS.get(currency, []) if k == key), None)
    if not name:
        return await callback.answer()
    selected = normalize_methods(d.get("methods", []), currency)
    if name in selected:
        selected.remove(name)
    else:
        selected.append(name)
    selected = normalize_methods(selected, currency)
    await state.update_data(methods=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_methods_keyboard(currency, selected))


@dp.callback_query(IncidentState.selecting_method, F.data == "method_done")
async def methods_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    currency = d["selected_currency"]
    selected = normalize_methods(d.get("methods", []), currency)
    if not selected:
        return await callback.answer("⚠️ Выберите хотя бы один метод!", show_alert=True)
    await callback.answer()
    await ask_label(callback.message, state, currency, selected)


@dp.callback_query(IncidentState.selecting_method, F.data == "method_all")
async def methods_all(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    currency = d["selected_currency"]
    names = [n for _, n in CURRENCY_METHODS.get(currency, [])]
    await state.update_data(methods=names)
    await callback.answer()
    await ask_label(callback.message, state, currency, names)


@dp.message(IncidentState.waiting_for_label, F.chat.type == "private")
async def process_label(message: types.Message, state: FSMContext):
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer(
            "⚠️ Действие отменено (получена кнопка меню или команда вместо текста).\n"
            "Если это была команда - отправьте её ещё раз, теперь она сработает.",
            reply_markup=main_keyboard()
        )

    label = message.text.strip()
    if not label:
        return await message.answer(
            "⚠️ Название не может быть пустым. Введите текст ещё раз:",
            reply_markup=cancel_only_keyboard()
        )

    await state.update_data(label=label)

    # уже есть активная просадка по этой валюте с таким же названием? Тогда бот примет новую за её повтор
    d = await state.get_data()
    same = same_label_incidents(d.get("selected_currency"), label)
    if same:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Ввести другое название", callback_data="label_retry")],
            [InlineKeyboardButton(text="➡️ Это повтор той же просадки - продолжить", callback_data="label_dupok")],
            cancel_button_row()
        ])
        ids = ", ".join(str(i["id"]) for i in same)
        return await message.answer(
            f"⚠️ По {d.get('selected_currency')} уже есть активная просадка с названием «{label}» (id {ids}).\n"
            "Если это ДРУГАЯ проблема (другой банк или причина) - введите другое название, например с банком: «MBank сбой», "
            "«O!Bank задержки». Иначе при восстановлении одной закроется и вторая.\n"
            "Если это повтор той же просадки (например, теперь со стопом трафика) - продолжайте.",
            reply_markup=kb
        )
    await ask_provider(message, state, label)


def same_label_incidents(currency: str, label: str) -> list:
    """Активные обычные просадки этой валюты с таким же названием (без учёта регистра, пробелов и знаков)."""
    def norm(x):
        return re.sub(r"[^0-9a-zа-яё]+", "", (x or "").casefold())
    n = norm(label)
    return [i for i in load_data().get("active_incidents", [])
            if i.get("kind") != "outage" and i.get("currency") == currency and n and norm(i.get("label")) == n]


async def ask_provider(answer_target, state: FSMContext, label: str):
    await state.set_state(IncidentState.waiting_for_provider)
    provider_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➡️ Пропустить (не показывать мерчантам)", callback_data="skip_provider")],
        cancel_button_row()
    ])
    await answer_target.answer(
        f"Просадка: **{escape_md(label)}**.\nЧто показать мерчантам в скобках? (например метод) - можно пропустить, тогда скобок в сообщении не будет вообще:",
        parse_mode="Markdown",
        reply_markup=provider_kb
    )


@dp.callback_query(IncidentState.waiting_for_label, F.data == "label_retry")
async def label_retry(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await callback.message.edit_text("✏️ Введите другое название просадки (например, с банком или причиной):",
                                     reply_markup=cancel_only_keyboard())


@dp.callback_query(IncidentState.waiting_for_label, F.data == "label_dupok")
async def label_dup_ok(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("label"):
        return await callback.answer("Введите название ещё раз", show_alert=True)
    await callback.answer()
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await ask_provider(callback.message, state, d["label"])


async def proceed_to_chat_selection(answer_target, state: FSMContext, provider: str):
    """Общий переход от 'указан/пропущен провайдер (для мерчантов)' к выбору чатов - используется и для
    текстового ввода, и для нажатия кнопки 'Пропустить'."""
    user_data = await state.get_data()
    target_chats = user_data["target_chats"]
    currency = curr_display(user_data["selected_currency"], user_data.get("methods", []))
    label = user_data["label"]
    selected_chat_ids = [str(cid) for cid, info in target_chats.items() if not info.get("_inactive")]
    inactive_n = len(target_chats) - len(selected_chat_ids)

    await state.update_data(
        provider=provider,
        selected_chat_ids=selected_chat_ids
    )
    await state.set_state(IncidentState.selecting_chats)

    kb = build_chats_selection_keyboard(target_chats, selected_chat_ids, action_type="alert")
    provider_shown = escape_md(provider) if provider.strip() else "ничего (скобок не будет)"
    await answer_target.answer(
        f"Просадка: **{escape_md(label)}** | Валюта: **{escape_md(currency)}**\nМерчантам покажем: **{provider_shown}**\nОтметьте чаты, в которые нужно отправить сообщение:"
        + (f"\n\n💤 Сняты по умолчанию: **{inactive_n}** - у них нет трафика по этой валюте {int(INACTIVE_DAYS)}+ дн. "
           "Если нужно оповестить и их - просто отметьте."
           + (f" (данные мониторинга на {ACTIVITY_INFO['checked']} МСК)" if ACTIVITY_INFO.get("checked") else "")
           if inactive_n else ""),
        reply_markup=kb,
        parse_mode="Markdown"
    )


@dp.callback_query(IncidentState.waiting_for_provider, F.data == "skip_provider")
async def skip_provider(callback: types.CallbackQuery, state: FSMContext):
    await callback.answer()
    await proceed_to_chat_selection(callback.message, state, "")


@dp.message(IncidentState.waiting_for_provider, F.chat.type == "private")
async def process_provider(message: types.Message, state: FSMContext):
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer(
            "⚠️ Действие отменено (получена кнопка меню или команда вместо текста).\n"
            "Если это была команда - отправьте её ещё раз, теперь она сработает.",
            reply_markup=main_keyboard()
        )

    v = time_policy_violation(message.text)
    if v:
        return await message.answer(time_policy_message(v), reply_markup=cancel_only_keyboard())

    provider = message.text.strip()
    await proceed_to_chat_selection(message, state, provider)


@dp.callback_query(IncidentState.selecting_chats, F.data.startswith("togglechat_"))
async def toggle_chat_selection(callback: types.CallbackQuery, state: FSMContext):
    chat_id = str(callback.data.split("togglechat_")[1])
    user_data = await state.get_data()

    target_chats = user_data["target_chats"]
    selected_chat_ids = [str(x) for x in user_data["selected_chat_ids"]]

    if chat_id in selected_chat_ids:
        selected_chat_ids.remove(chat_id)
    else:
        selected_chat_ids.append(chat_id)

    await state.update_data(selected_chat_ids=selected_chat_ids)

    kb = build_chats_selection_keyboard(target_chats, selected_chat_ids, action_type="alert")
    await callback.message.edit_reply_markup(reply_markup=kb)


@dp.callback_query(IncidentState.selecting_chats, F.data == "chats_done")
async def finish_chat_selection(callback: types.CallbackQuery, state: FSMContext):
    user_data = await state.get_data()
    selected_chat_ids = user_data["selected_chat_ids"]
    currency = curr_display(user_data["selected_currency"], user_data.get("methods", []))
    provider = user_data["provider"]
    label = user_data["label"]

    if not selected_chat_ids:
        return await callback.answer("⚠️ Выберите хотя бы один чат!", show_alert=True)

    await state.set_state(IncidentState.waiting_for_type)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⚠️ Стандарт (проблема банка)", callback_data="type_std")],
        [InlineKeyboardButton(text="🛑 Стандарт (банк) + СТОП трафик", callback_data="type_stop")],
        [InlineKeyboardButton(text="⚠️ Стандарт (временные трудности)", callback_data="type_short_std")],
        [InlineKeyboardButton(text="🛑 Стандарт (временные трудности) + СТОП", callback_data="type_short_stop")],
        [InlineKeyboardButton(text="✏️ Ввести свой текст", callback_data="type_custom")],
        [InlineKeyboardButton(text="📤 Просьба увеличить выплаты (не инцидент)", callback_data="type_payout_boost")],
        [InlineKeyboardButton(text="📣 Свой текст без восстановления (не инцидент)", callback_data="type_info_custom")],
        cancel_button_row()
    ])

    provider_shown = escape_md(provider) if provider.strip() else "ничего (скобок не будет)"
    await callback.message.edit_text(
        f"Просадка: **{escape_md(label)}** | Валюта: **{escape_md(currency)}**\nМерчантам покажем: **{provider_shown}**\nЧатов: **{len(selected_chat_ids)}**.\nВыберите тип оповещения:",
        reply_markup=kb,
        parse_mode="Markdown"
    )


@dp.callback_query(IncidentState.waiting_for_type, F.data.startswith("type_"))
async def process_type(callback: types.CallbackQuery, state: FSMContext):
    msg_type = callback.data[len("type_"):]  # всё после "type_" - чтобы не ломалось на "short_std"/"short_stop"

    if msg_type == "payout_boost":
        # просьба увеличить выплаты: каналы не спрашиваем, просадку не создаём
        user_data = await state.get_data()
        await callback.answer()
        await state.clear()
        return await send_alert(
            edit_target=True, target_msg=callback.message, currency=user_data["selected_currency"],
            provider=user_data["provider"], label=user_data["label"], target_chats=user_data["target_chats"],
            selected_chat_ids=user_data["selected_chat_ids"], template_key="payout_boost", channels=[],
            methods=user_data.get("methods", []), no_incident=True)
    if msg_type == "info_custom":
        # свой текст без восстановления: сразу текст, без каналов и без вопроса про стоп трафика
        await state.update_data(alert_type="info_custom", channels=[], no_incident=True)
        await state.set_state(IncidentState.waiting_for_custom_text_ru)
        await callback.answer()
        return await callback.message.edit_text(
            "📣 Сообщение БЕЗ восстановления: уйдёт выбранным мерчантам, но в список просадок не попадёт.\n"
            "✏️ Введите текст на **русском** (уйдёт в чаты с языком RU, отправляется 1 в 1).\n" + TIME_POLICY_REMINDER,
            parse_mode="Markdown", reply_markup=cancel_only_keyboard())

    # после выбора типа - выбор затронутых каналов (по умолчанию ничего не выбрано, нужно выбрать осознанно)
    await state.update_data(alert_type=msg_type, channels=[])
    await state.set_state(IncidentState.selecting_channels)
    await callback.answer()
    await callback.message.edit_text(
        "Какие каналы затронуты? Отметьте один или оба - это попадёт в текст оповещения, "
        "чтобы мерчанты понимали, по какому направлению трудности:",
        reply_markup=build_channels_keyboard([])
    )


@dp.callback_query(IncidentState.selecting_channels, F.data.startswith("togglech_"))
async def toggle_channel(callback: types.CallbackQuery, state: FSMContext):
    ch = callback.data[len("togglech_"):]
    if ch not in CHANNEL_ORDER:
        return await callback.answer()

    user_data = await state.get_data()
    selected = normalize_channels(user_data.get("channels", []))
    if ch in selected:
        selected.remove(ch)
    else:
        selected.append(ch)
    selected = normalize_channels(selected)

    await state.update_data(channels=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_channels_keyboard(selected))


@dp.callback_query(IncidentState.selecting_channels, F.data == "channels_done")
async def finish_channel_selection(callback: types.CallbackQuery, state: FSMContext):
    user_data = await state.get_data()
    selected = normalize_channels(user_data.get("channels", []))

    if not selected:
        return await callback.answer("⚠️ Выберите хотя бы один канал!", show_alert=True)

    alert_type = user_data["alert_type"]

    if alert_type == "custom":
        await state.set_state(IncidentState.waiting_for_custom_text_ru)
        await callback.answer()
        await callback.message.edit_text(
            "✏️ Введите текст на **русском** (уйдёт в чаты с языком RU, отправляется 1 в 1).\n"
            "ℹ️ В свой текст ничего не подставляется автоматически (ни банк, ни каналы) - впишите нужное сами.\n" + TIME_POLICY_REMINDER,
            parse_mode="Markdown",
            reply_markup=cancel_only_keyboard()
        )
        return

    await callback.answer()
    await send_alert(
        edit_target=True,
        target_msg=callback.message,
        currency=user_data["selected_currency"],
        provider=user_data["provider"],
        label=user_data["label"],
        target_chats=user_data["target_chats"],
        selected_chat_ids=user_data["selected_chat_ids"],
        template_key=alert_type,
        channels=selected,
        methods=user_data.get("methods", [])
    )
    await state.clear()


@dp.message(IncidentState.waiting_for_custom_text_ru, F.chat.type == "private")
async def process_custom_text_ru(message: types.Message, state: FSMContext):
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer(
            "⚠️ Действие отменено (получена кнопка меню или команда вместо текста).\n"
            "Если это была команда - отправьте её ещё раз, теперь она сработает.",
            reply_markup=main_keyboard()
        )

    v = time_policy_violation(message.text)
    if v:
        return await message.answer(time_policy_message(v), reply_markup=cancel_only_keyboard())

    await state.update_data(custom_text_ru=message.text)
    user_data = await state.get_data()

    target_chats = user_data["target_chats"]
    selected_chat_ids = [str(x) for x in user_data["selected_chat_ids"]]
    has_en_chat = any(target_chats.get(cid, {}).get("lang", "RU") == "EN" for cid in selected_chat_ids)

    if not has_en_chat:
        # среди выбранных чатов нет ни одного EN — не отвлекаем вторым вопросом
        await state.update_data(custom_text_en=message.text)
        if user_data.get("no_incident"):
            return await send_info_custom(message, state)
        return await ask_custom_stop(message, state)

    await state.set_state(IncidentState.waiting_for_custom_text_en)
    await message.answer(
        "✏️ Теперь введите текст на **английском** (уйдёт в чаты с языком EN, отправляется 1 в 1):\n" + TIME_POLICY_REMINDER,
        parse_mode="Markdown",
        reply_markup=cancel_only_keyboard()
    )


@dp.message(IncidentState.waiting_for_custom_text_en, F.chat.type == "private")
async def process_custom_text_en(message: types.Message, state: FSMContext):
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer(
            "⚠️ Действие отменено (получена кнопка меню или команда вместо текста).\n"
            "Если это была команда - отправьте её ещё раз, теперь она сработает.",
            reply_markup=main_keyboard()
        )

    v = time_policy_violation(message.text)
    if v:
        return await message.answer(time_policy_message(v), reply_markup=cancel_only_keyboard())

    await state.update_data(custom_text_en=message.text)
    if (await state.get_data()).get("no_incident"):
        return await send_info_custom(message, state)
    await ask_custom_stop(message, state)


async def send_info_custom(message: types.Message, state: FSMContext):
    """Отправка своего текста «не инцидент»: без вопроса про стоп трафика и без создания просадки."""
    d = await state.get_data()
    await state.clear()
    ru = d["custom_text_ru"]
    await send_alert(
        target_msg=message, currency=d["selected_currency"], provider=d["provider"], label=d["label"],
        target_chats=d["target_chats"], selected_chat_ids=[str(x) for x in d["selected_chat_ids"]],
        custom_texts={"RU": ru, "EN": d.get("custom_text_en") or ru}, channels=[], methods=d.get("methods", []),
        no_incident=True)


@dp.errors()
async def on_handler_error(event: types.ErrorEvent):
    """Любая ошибка внутри обработчика: пишем в errors.log и не оставляем оператора с «зависшей» кнопкой.
    Типичный случай - устаревшее окно: диалог уже завершён другим нажатием, а по старой кнопке нажали ещё раз."""
    exc = event.exception
    log_error(f"[handler error] {type(exc).__name__}: {str(exc)[:300]}")
    cq = event.update.callback_query if event.update else None
    if cq is not None:
        try:
            await cq.answer("⚠️ Это окно устарело или уже обработано. Начните действие заново из меню.", show_alert=True)
        except Exception:
            pass
    return True


@dp.message(IncidentState.waiting_for_custom_stop)
async def custom_stop_waiting_text(message: types.Message, state: FSMContext):
    """Пока бот ждёт ответ «просите остановить трафик?», текст не отправляется - напоминаем про кнопки."""
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer("⚠️ Отправка своего текста отменена. Нажмите нужную кнопку меню ещё раз.", reply_markup=main_keyboard())
    await message.answer("👆 Текст уже принят. Ответьте кнопкой выше: просите ли вы мерчантов остановить трафик? "
                         "Ничего не отправится, пока вы не выберете ответ.")


async def ask_custom_stop(message: types.Message, state: FSMContext):
    """Для своего текста бот не знает, просили ли вы остановить трафик, - спрашиваем один раз перед отправкой.
    Ответ сохраняется в просадке: от него зависит блок «НЕ просили остановить» в сводке и текст при восстановлении."""
    await state.set_state(IncidentState.waiting_for_custom_stop)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛑 Да, просим остановить трафик", callback_data="cstop_yes")],
        [InlineKeyboardButton(text="📣 Нет, только информируем", callback_data="cstop_no")],
        cancel_button_row()
    ])
    await message.answer(
        "Вы просите мерчантов приостановить трафик этим оповещением?\n"
        "Ответ попадёт в сводку (кого стопнули, а кого нет) и в текст при восстановлении.",
        reply_markup=kb)


@dp.callback_query(IncidentState.waiting_for_custom_stop, F.data.in_({"cstop_yes", "cstop_no"}))
async def custom_stop_chosen(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if "custom_text_ru" not in d:  # быстрый двойной тап: первое нажатие уже запустило отправку
        return await callback.answer("Уже отправляется")
    await state.clear()
    await callback.answer()
    ru = d["custom_text_ru"]
    await send_alert(
        target_msg=callback.message,
        currency=d["selected_currency"],
        provider=d["provider"],
        label=d["label"],
        target_chats=d["target_chats"],
        selected_chat_ids=[str(x) for x in d["selected_chat_ids"]],
        custom_texts={"RU": ru, "EN": d.get("custom_text_en") or ru},
        channels=d.get("channels", []),
        methods=d.get("methods", []),
        traffic_stopped=(callback.data == "cstop_yes"),
        edit_target=True
    )


async def safe_send(chat_id, thread_id, text, reply_to_message_id=None, retries=2):
    """Отправка с ретраем на TelegramRetryAfter (flood control)."""
    attempt = 0
    while True:
        try:
            return await bot.send_message(
                chat_id=chat_id,
                message_thread_id=thread_id,
                text=text,
                reply_to_message_id=reply_to_message_id,
                parse_mode="Markdown"
            )
        except TelegramRetryAfter as e:
            attempt += 1
            if attempt > retries:
                raise
            await asyncio.sleep(e.retry_after + 0.5)


async def send_with_thread_fallback(chat_id, thread_id, text, reply_to_message_id=None):
    """Отправляет сообщение; если Telegram отвечает "ветка не найдена" (топик удалён/закрыт),
    автоматически повторяет без привязки к ветке - сообщение уйдёт в General.
    Возвращает (msg, использованный_thread_id, произошёл_ли_fallback)."""
    try:
        msg = await safe_send(chat_id, thread_id, text, reply_to_message_id=reply_to_message_id)
        return msg, thread_id, False
    except Exception as e:
        thread_missing = thread_id is not None and "thread" in str(e).lower()
        if not thread_missing:
            raise
        msg = await safe_send(chat_id, None, text, reply_to_message_id=reply_to_message_id)
        return msg, None, True


async def send_alert(*args, edit_target: bool = False, **kwargs):
    target_msg = kwargs.get("target_msg") or args[0]
    key = ("alert", target_msg.chat.id)
    if not try_lock(key):
        return await target_msg.answer("⏳ Оповещение уже отправляется - повторное нажатие проигнорировано.")
    try:
        fp = alert_fingerprint(kwargs)
        dup = find_recent_duplicate(fp)
        if not dup and kwargs.get("no_incident"):
            seen_at = RECENT_NO_INCIDENT.get(fp)
            now_ts = datetime.now(timezone.utc).timestamp()
            if seen_at and now_ts - seen_at <= DUP_WINDOW_SEC:
                return await target_msg.answer(
                    f"⚠️ Точно такое же сообщение уже отправлено {int(now_ts - seen_at)} сек. назад - второй раз не отправляю.")
        if dup:
            inc, age = dup
            return await target_msg.answer(
                f"⚠️ Точно такое же оповещение (просадка id {inc['id']}) уже отправлено {age} сек. назад - второй раз не отправляю, "
                "чтобы мерчантам не пришло дважды.\n"
                "Если это не случайный повтор, измените название или повторите через пару минут.")
        n = len(kwargs.get("selected_chat_ids") or [])
        progress = await start_progress(
            target_msg, f"⏳ Отправляю оповещение в {n} чат(ов)...\nПодождите и не нажимайте кнопки повторно - отчёт появится здесь.",
            edit_target)
        return await _send_alert(*args, progress_msg=progress, fingerprint=fp, **kwargs)
    finally:
        unlock(key)


async def _send_alert(target_msg: types.Message, currency: str, provider: str, label: str, target_chats: dict, selected_chat_ids: list,
                     template_key: str = None, custom_texts: dict = None, channels: list = None, methods: list = None,
                     progress_msg=None, fingerprint: str = None, traffic_stopped: bool = None, no_incident: bool = False):
    data = load_data()
    channels = normalize_channels(channels)
    methods = normalize_methods(methods, currency)
    sent_messages = []
    failed = []
    warnings = []
    selected_chat_ids_str = [str(x) for x in selected_chat_ids]
    seen_targets = set()  # куда уже отправили в этой рассылке (защита от дубля записи одного чата в базе)

    # базовый текст (без тегов cc, которые у каждого чата свои) - для отображения в "🔍 Подробнее"
    if custom_texts:
        text_ru = escape_md(custom_texts.get("RU", ""))
        text_en = escape_md(custom_texts.get("EN", custom_texts.get("RU", "")))
        type_label = "Свой текст"
    else:
        text_ru = render_template(template_key, "RU", currency, provider, channels, methods=methods)
        text_en = render_template(template_key, "EN", currency, provider, channels, methods=methods)
        type_label = TYPE_LABELS.get(template_key, template_key)

    for cid_str in selected_chat_ids_str:
        info = target_chats.get(cid_str, {})
        lang = info.get("lang", "RU")
        tags = info.get("tags", [])
        name = info.get("name", cid_str)

        chat_id = info.get("chat_id")
        thread_id = info.get("thread_id")

        if not chat_id:
            chat_id, thread_id = parse_chat_id(cid_str)

        if (chat_id, thread_id) in seen_targets:
            failed.append(f"• `{cid_str}` ({escape_md(name)}): дубль - этот чат уже получил сообщение (записан в базе несколько раз)")
            continue

        if custom_texts:
            # берём версию под язык конкретного чата; если её нет - используем RU как запасной вариант
            raw_text = custom_texts.get(lang, custom_texts.get("RU", ""))
            alert_text = escape_md(raw_text)
        else:
            alert_text = render_template(template_key, lang, currency, provider, channels, methods=methods)

        if tags:
            safe_tags = [escape_md(t) for t in tags]
            alert_text += f"\n\n📌 **cc:** {' '.join(safe_tags)}"

        fell_back_note = ""
        try:
            msg, used_thread_id, fell_back = await send_with_thread_fallback(chat_id, thread_id, alert_text)
            seen_targets.add((chat_id, thread_id))
            seen_targets.add((chat_id, used_thread_id))
            if fell_back:
                fell_back_note = "ветка недоступна, сообщение ушло в General"
            item = {
                "chat_key": cid_str, "chat_id": chat_id, "thread_id": used_thread_id,
                "message_id": msg.message_id, "lang": lang, "name": name
            }
            if methods:
                # валюта с методами (EGP): ограничения хранятся по методам, чтобы восстанавливать каждый отдельно
                item["pairs"] = {m: list(channels) for m in methods}
            else:
                item["channels"] = list(channels)
            sent_messages.append(item)
        except Exception as e:
            err_str = str(e)
            log_error(f"[send_alert] {cid_str} ({name}): {err_str}")
            failed.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(err_str)}")
            continue
        if fell_back_note:
            warnings.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(fell_back_note)}")

    label_shown = escape_md(label or provider or "без названия")
    icons = channel_icons(channels)
    icons_part = f" {icons}" if icons else ""

    if sent_messages and no_incident:
        # сообщение «не инцидент»: просадку не создаём, восстанавливать нечего
        RECENT_NO_INCIDENT[fingerprint] = datetime.now(timezone.utc).timestamp()
        kind = "Просьба увеличить выплаты" if template_key == "payout_boost" else "Сообщение"
        report = (f"📣 {kind} по **{escape_md(curr_display(currency, methods))} ({label_shown})** отправлено в {len(sent_messages)} чат(ов).\n"
                  "Это не инцидент - в список просадок не добавлено, восстанавливать не нужно.")
    elif sent_messages:
        data = load_data()  # свежие данные: пока шла рассылка, файл мог измениться
        incident_id = data.get("next_incident_id", 1)
        data["next_incident_id"] = incident_id + 1
        data["active_incidents"].append({
            "id": incident_id,
            "currency": currency,
            "method": ", ".join(methods),
            "methods": methods,
            "traffic_stopped": traffic_stopped if traffic_stopped is not None else (None if custom_texts else (template_key in ("stop", "short_stop"))),
            "fingerprint": fingerprint,
            "provider": provider,
            "label": label,
            "channels": list(channels),
            "created_at": now_iso(),
            "notified_names": [m["name"] for m in sent_messages],
            "type_label": type_label,
            "text_ru": text_ru,
            "text_en": text_en,
            "messages": sent_messages
        })
        save_data(data)
        report = f"✅ Оповещение по **{escape_md(curr_display(currency, methods))} ({label_shown})**{icons_part} отправлено в {len(sent_messages)} чат(ов)!"
    else:
        # ни одно сообщение не ушло - пустую просадку не создаём (её нельзя было бы нормально восстановить)
        report = f"❌ Оповещение по **{escape_md(curr_display(currency, methods))} ({label_shown})**{icons_part} не отправлено ни в один чат - просадка не создана."

    if warnings:
        report += f"\n\n⚠️ **Автоматически перенаправлено в General ({len(warnings)}):**\n" + "\n".join(warnings)
    if failed:
        report += f"\n\n❌ **Не отправлено в {len(failed)} чат(ов):**\n" + "\n".join(failed)

    await send_report(target_msg, progress_msg, report)


# ------------------- ХЕНДЛЕР 2: ВОССТАНОВЛЕНИЕ С ВЫБОРОМ ИНЦИДЕНТА -------------------
@dp.message(F.text == "✅ Зафиксировать восстановление", F.chat.type == "private")
async def resolve_incident_start(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    data = load_data()
    active = data.get("active_incidents", [])

    if not active:
        return await message.answer("🟢 На данный момент нет активных просадок.")

    hidden = hidden_duplicate_incidents(active)
    buttons = []
    for inc in active:
        if inc["id"] in hidden:
            continue
        label = inc.get("label") or inc.get("provider") or "без названия"
        chat_count = len(inc.get("messages", []))
        icons = channel_icons(active_channels(inc))
        icons_prefix = f"{icons} " if icons else ""
        if inc.get("kind") == "outage":
            btn_text = f"{icons_prefix}🛠 {label} ({chat_count} чат)"
        else:
            btn_text = f"{icons_prefix}{incident_currency_label(inc)} — {label} ({chat_count} чат)"
        buttons.append([InlineKeyboardButton(text=btn_text, callback_data=f"resolveinc_{inc['id']}")])

    kb = InlineKeyboardMarkup(inline_keyboard=buttons + [cancel_button_row()])
    text = "Выберите конкретную просадку для восстановления:"
    if hidden:
        text += f"\n\nℹ️ Скрыто повторных оповещений: {len(hidden)} - это повтор той же просадки (то же название, валюта и метод), все её мерчанты уже есть в оповещении со стопом трафика и закроются вместе с ним."
    await message.answer(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("resolveinc_"))
async def resolve_incident_select_chats(callback: types.CallbackQuery, state: FSMContext):
    inc_id = int(callback.data.split("_")[1])
    data = load_data()

    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident or not incident.get("messages"):
        return await callback.message.edit_text("❌ Ошибка: Инцидент не найден или уже закрыт.")

    active_incident_chats = {}
    for msg_info in incident["messages"]:
        cid_str = str(msg_info.get("chat_key", msg_info["chat_id"]))
        if cid_str in data["chats"]:
            chat_meta = data["chats"][cid_str]
        else:
            chat_meta = {"name": f"Чат {cid_str}", "lang": msg_info.get("lang", "RU")}

        active_incident_chats[cid_str] = chat_meta

    selected_resolve_ids = [str(x) for x in active_incident_chats.keys()]

    await state.update_data(
        resolve_inc_id=inc_id,
        resolve_target_chats=active_incident_chats,
        selected_resolve_ids=selected_resolve_ids
    )
    await state.set_state(ResolveState.selecting_resolve_chats)

    if incident.get("kind") == "outage" and len(active_incident_chats) > MAX_CHAT_BUTTONS:
        # слишком много чатов для одного сообщения с кнопками (лимит Telegram - 100) - выбор чатов пропускаем,
        # восстановление применяется ко всем чатам просадки, а сузить можно выбором валют и каналов
        await callback.answer()
        return await start_outage_resolve(callback, state, incident, selected_resolve_ids)

    kb = build_chats_selection_keyboard(active_incident_chats, selected_resolve_ids, action_type="resolve")
    await callback.message.edit_text(
        f"Восстановление: **{escape_md(incident_currency_label(incident))} ({escape_md(incident.get('label') or incident.get('provider') or 'без названия')})**.\nОтметьте чаты, в которых нужно зафиксировать восстановление:",
        reply_markup=kb,
        parse_mode="Markdown"
    )


@dp.callback_query(ResolveState.selecting_resolve_chats, F.data.startswith("toggleresolve_"))
async def toggle_resolve_chat(callback: types.CallbackQuery, state: FSMContext):
    chat_id = str(callback.data.split("toggleresolve_")[1])
    user_data = await state.get_data()

    resolve_target_chats = user_data["resolve_target_chats"]
    selected_resolve_ids = [str(x) for x in user_data["selected_resolve_ids"]]

    if chat_id in selected_resolve_ids:
        selected_resolve_ids.remove(chat_id)
    else:
        selected_resolve_ids.append(chat_id)

    await state.update_data(selected_resolve_ids=selected_resolve_ids)

    kb = build_chats_selection_keyboard(resolve_target_chats, selected_resolve_ids, action_type="resolve")
    await callback.message.edit_reply_markup(reply_markup=kb)


@dp.callback_query(ResolveState.selecting_resolve_chats, F.data == "finish_resolve_done")
async def finish_resolve_process(callback: types.CallbackQuery, state: FSMContext):
    user_data = await state.get_data()
    inc_id = user_data["resolve_inc_id"]
    selected_resolve_ids = [str(x) for x in user_data["selected_resolve_ids"]]

    if not selected_resolve_ids:
        return await callback.answer("⚠️ Выберите хотя бы один чат для восстановления!", show_alert=True)

    data = load_data()
    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident or not incident.get("messages"):
        await state.clear()
        return await callback.message.edit_text("❌ Ошибка: Инцидент уже закрыт.")

    if incident.get("kind") == "outage":
        # сбой на площадке восстанавливается по валютам и каналам - отдельный сценарий
        await callback.answer()
        return await start_outage_resolve(callback, state, incident, selected_resolve_ids)

    if has_method_pairs(incident):
        # просадка по методам (EGP) восстанавливается по методам и каналам
        await callback.answer()
        return await start_method_resolve(callback, state, incident, selected_resolve_ids)

    # какие каналы ещё активны в выбранных чатах
    union = channels_of_selected(incident, selected_resolve_ids)

    await callback.answer()
    if len(union) >= 2:
        # активны оба канала - спрашиваем, что именно восстановилось
        await state.update_data(resolve_available_channels=union, selected_resolve_channels=[])
        await state.set_state(ResolveState.selecting_resolve_channels)
        await callback.message.edit_text(
            "Какие каналы восстановились? Отметьте то, что реально заработало "
            "(или нажмите «Всё восстановилось»):",
            reply_markup=build_channels_keyboard([], available=union, mode="resolve")
        )
        return

    # активен один канал (или это старая просадка без каналов) - спрашивать нечего
    await run_resolve(callback, state, restored=union)


@dp.callback_query(ResolveState.selecting_resolve_channels, F.data.startswith("toggleresch_"))
async def toggle_resolve_channel(callback: types.CallbackQuery, state: FSMContext):
    ch = callback.data[len("toggleresch_"):]
    user_data = await state.get_data()
    available = normalize_channels(user_data.get("resolve_available_channels", []))
    if ch not in available:
        return await callback.answer()

    selected = normalize_channels(user_data.get("selected_resolve_channels", []))
    if ch in selected:
        selected.remove(ch)
    else:
        selected.append(ch)
    selected = normalize_channels(selected)

    await state.update_data(selected_resolve_channels=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(
        reply_markup=build_channels_keyboard(selected, available=available, mode="resolve")
    )


@dp.callback_query(ResolveState.selecting_resolve_channels, F.data == "resch_done")
async def confirm_resolve_channels(callback: types.CallbackQuery, state: FSMContext):
    user_data = await state.get_data()
    selected = normalize_channels(user_data.get("selected_resolve_channels", []))
    if not selected:
        return await callback.answer("⚠️ Отметьте хотя бы один восстановившийся канал!", show_alert=True)
    await callback.answer()
    await run_resolve(callback, state, restored=selected)


@dp.callback_query(ResolveState.selecting_resolve_channels, F.data == "resch_all")
async def resolve_all_channels(callback: types.CallbackQuery, state: FSMContext):
    user_data = await state.get_data()
    available = normalize_channels(user_data.get("resolve_available_channels", []))
    await callback.answer()
    await run_resolve(callback, state, restored=available)


async def run_resolve(callback: types.CallbackQuery, state: FSMContext, restored: list, traffic=None):
    d = await state.get_data()
    key = ("resolve", d.get("resolve_inc_id"))
    if not try_lock(key):
        return await callback.answer("⏳ Восстановление уже отправляется, подождите.", show_alert=True)
    try:
        return await _run_resolve(callback, state, restored, traffic)
    finally:
        unlock(key)


async def _run_resolve(callback: types.CallbackQuery, state: FSMContext, restored: list, traffic=None):
    """Отправляет сообщения о восстановлении в выбранные чаты. restored - какие каналы восстановились
    (пусто - старая просадка без каналов). Если в чате остался невосстановленный канал, чат остаётся
    в просадке только с этим каналом."""
    user_data = await state.get_data()
    inc_id = user_data["resolve_inc_id"]
    selected_resolve_ids = [str(x) for x in user_data["selected_resolve_ids"]]
    restored = normalize_channels(restored)

    data = load_data()
    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident or not incident.get("messages"):
        await state.clear()
        return await callback.message.edit_text("❌ Ошибка: Инцидент уже закрыт.")

    if traffic is None:
        traffic = incident_traffic_stopped(incident)
        if traffic is None:
            return await ask_traffic(callback, state, incident, "channels", list(restored), [])

    await show_resolve_progress(callback, incident, selected_resolve_ids)
    resolved_count = 0
    partial_count = 0
    skipped_count = 0
    failed = []
    warnings = []
    remaining_messages = []
    restored_map = {}
    currency = incident["currency"]
    provider = incident["provider"]
    label = incident.get("label") or provider or "без названия"
    snapshot = load_data()

    for item in incident["messages"]:
        cid_str = str(item.get("chat_key", item["chat_id"]))

        if cid_str not in selected_resolve_ids:
            remaining_messages.append(item)
            continue

        item_channels = normalize_channels(item.get("channels"))
        if item_channels:
            restored_here = [c for c in item_channels if c in restored]
            if not restored_here:
                # выбранные восстановившиеся каналы к этому чату не относятся - оставляем как есть
                skipped_count += 1
                remaining_messages.append(item)
                continue
            remaining_here = [c for c in item_channels if c not in restored_here]
            template_key = "resolve_partial" if remaining_here else "resolve_channels"
        else:
            restored_here, remaining_here = [], []
            template_key = "resolve"

        lang = item.get("lang", "RU")
        name = item.get("name") or data.get("chats", {}).get(cid_str, {}).get("name", cid_str)
        tags = data.get("chats", {}).get(cid_str, {}).get("tags", [])

        chat_id = item.get("chat_id")
        thread_id = item.get("thread_id")
        if not chat_id:
            chat_id, thread_id = parse_chat_id(cid_str)

        # если в соседнем оповещении этой валюты мерчанта просили остановить трафик - пишем «можно возобновить»
        traffic_here = True if (traffic is not True and dup_traffic_stop(snapshot, currency, inc_id, cid_str)) else traffic
        resolve_text = render_template(template_key, lang, currency, provider, restored=restored_here, remaining=remaining_here,
                                       methods=incident_methods(incident), traffic_stopped=traffic_here)
        if tags:
            safe_tags = [escape_md(t) for t in tags]
            resolve_text += f"\n\n📌 **cc:** {' '.join(safe_tags)}"

        sent_ok = False
        try:
            _, _, fell_back = await send_with_thread_fallback(chat_id, thread_id, resolve_text, reply_to_message_id=item["message_id"])
            sent_ok = True
        except Exception as e:
            log_error(f"[resolve reply] {cid_str} ({name}): {e}")
            try:
                _, _, fell_back = await send_with_thread_fallback(chat_id, thread_id, resolve_text)
                sent_ok = True
            except Exception as ex:
                log_error(f"[resolve plain] {cid_str} ({name}): {ex}")
                failed.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(str(ex))}")

        if not sent_ok:
            # чат не восстановлен - оставляем его в активном инциденте как был
            remaining_messages.append(item)
            continue

        resolved_count += 1
        restored_map[cid_str] = set(restored_here) if item_channels else None
        if fell_back:
            warnings.append(f"• `{cid_str}` ({escape_md(name)}): ветка недоступна, ушло в General")
        if remaining_here:
            # восстановился только один канал - чат остаётся в просадке с оставшимся каналом
            item["channels"] = remaining_here
            remaining_messages.append(item)
            partial_count += 1

    head = f"**{escape_md(incident_currency_label(incident))} ({escape_md(label)})**"
    if remaining_messages:
        incident["messages"] = remaining_messages
        status_msg = f"🟢 Восстановление по {head} зафиксировано в {resolved_count} чат(ах)."
        if partial_count:
            status_msg += f"\n📌 Из них частично (один канал ещё не восстановлен): **{partial_count}**."
        if skipped_count:
            status_msg += f"\nℹ️ Не затронуты выбранным каналом и остались как были: **{skipped_count}**."
        status_msg += f"\n⚠️ Осталось чатов в этой просадке: **{len(remaining_messages)}**."
        still = active_channels(incident)
        if still:
            status_msg += f"\nАктивные каналы: {channel_names_admin(still)}."
    else:
        data["active_incidents"] = [x for x in data["active_incidents"] if x["id"] != inc_id]
        status_msg = f"🟢 Просадка по {head} полностью закрыта!"

    if failed:
        status_msg += f"\n\n❌ **Не удалось отправить восстановление в {len(failed)} чат(ов):**\n" + "\n".join(failed)
    if warnings:
        status_msg += f"\n\n⚠️ **Автоматически перенаправлено в General ({len(warnings)}):**\n" + "\n".join(warnings)

    commit_incident_state(inc_id, incident, closed=not remaining_messages, extra={"traffic_stopped": traffic})
    swept = sweep_duplicate_restores(currency, inc_id, restored_map, dup_key=incident_dup_key(incident))
    if swept:
        parts = []
        for sid, names, closed in swept:
            shown = ", ".join(escape_md(n) for n in names[:10]) + (f" и ещё {len(names) - 10}" if len(names) > 10 else "")
            parts.append(f"• id {sid}: {shown}" + (" - оповещение закрыто" if closed else ""))
        status_msg += "\n\n🧹 **Заодно убрал из повторных оповещений этой же просадки** (то же название, валюта и метод, повторных сообщений им не отправлял):\n" + "\n".join(parts)

    # другие просадки этой валюты с теми же мерчантами (например «без стопа» после «со стопом» или другой банк) -
    # не закрываем сами, а спрашиваем оператора
    related = related_incidents(currency, inc_id, restored_map)
    await state.clear()

    for chunk_start in range(0, len(status_msg), 3500):
        if chunk_start == 0:
            await callback.message.edit_text(status_msg[:3500], parse_mode="Markdown")
        else:
            await callback.message.answer(status_msg[chunk_start:chunk_start + 3500], parse_mode="Markdown")

    if related:
        await state.set_state(ResolveState.selecting_related)
        await state.update_data(
            rel_currency=currency, rel_source_id=inc_id, rel_related=related, rel_selected=[],
            rel_restored_map={k: (sorted(v) if v is not None else None) for k, v in restored_map.items()})
        await callback.message.answer(
            f"ℹ️ У этих мерчантов по {currency} есть ещё активные просадки.\n"
            "Если это та же проблема (например, сначала отправляли без стопа, потом со стопом) - отметьте их, "
            "и бот тихо уберёт из них восстановленных мерчантов. Мерчантам повторно ничего не отправится.\n"
            "Если это другая проблема (другой банк/причина) - не отмечайте.",
            reply_markup=build_related_keyboard(related, []))


@dp.callback_query(ResolveState.selecting_related, F.data.startswith("relsw_"))
async def related_toggle(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    related = d.get("rel_related") or []
    action = callback.data[len("relsw_"):]
    if action == "keep":
        await state.clear()
        await callback.answer("Оставлено как есть")
        try:
            await callback.message.edit_text("↩️ Другие просадки оставлены как есть.")
        except Exception:
            pass
        return
    if action == "done":
        selected = set(d.get("rel_selected") or [])
        await state.clear()
        await callback.answer()
        if not selected:
            try:
                await callback.message.edit_text("↩️ Ничего не отмечено - другие просадки оставлены как есть.")
            except Exception:
                pass
            return
        swept = sweep_duplicate_restores(d["rel_currency"], d["rel_source_id"], d["rel_restored_map"], only_ids=selected)
        lines = []
        for sid, names, closed in swept:
            label = next((r["label"] for r in related if r["id"] == sid), str(sid))
            shown = ", ".join(names[:10]) + (f" и ещё {len(names) - 10}" if len(names) > 10 else "")
            lines.append(f"• {label} (id {sid}): убраны {shown}" + (" - просадка закрыта" if closed else ""))
        text = "🧹 Готово, повторных сообщений мерчантам не отправлял:\n" + ("\n".join(lines) if lines else "нечего было убирать")
        try:
            await callback.message.edit_text(text)
        except Exception:
            await callback.message.answer(text)
        return
    try:
        rid = int(action)
    except ValueError:
        return await callback.answer()
    if rid not in [r["id"] for r in related]:
        return await callback.answer()
    selected = list(d.get("rel_selected") or [])
    if rid in selected:
        selected.remove(rid)
    else:
        selected.append(rid)
    await state.update_data(rel_selected=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_related_keyboard(related, selected))


# ------------------- ВОССТАНОВЛЕНИЕ ПРОСАДКИ ПО МЕТОДАМ (EGP) -------------------
def build_method_resolve_keyboard(available: list, selected: list, counts: dict):
    sel = set(selected)
    rows = [[InlineKeyboardButton(text=f"{'✅' if m in sel else '❌'} {m} ({counts.get(m, 0)})", callback_data=f"mrtg_{i}")]
            for i, m in enumerate(available)]
    rows.append([InlineKeyboardButton(text="➡️ ДАЛЕЕ", callback_data="mr_done")])
    rows.append([InlineKeyboardButton(text="✅ Всё восстановилось (все методы и каналы)", callback_data="mr_all")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_method_resolve_channels_keyboard(available: list, selected: list):
    sel = set(normalize_channels(selected))
    rows = [[InlineKeyboardButton(text=f"{'✅' if ch in sel else '❌'} {CHANNEL_BUTTON_LABELS[ch]}", callback_data=f"mrchtg_{ch}")]
            for ch in available]
    rows.append([InlineKeyboardButton(text="➡️ ПОДТВЕРДИТЬ ВЫБРАННОЕ", callback_data="mrch_done")])
    if len(available) > 1:
        rows.append([InlineKeyboardButton(text="✅ Оба канала (сразу)", callback_data="mrch_both")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def start_method_resolve(callback: types.CallbackQuery, state: FSMContext, incident: dict, selected_ids: list):
    order = [name for _, name in CURRENCY_METHODS.get(incident.get("currency"), [])]
    avail = pairs_keys(incident, selected_ids, order)
    if not avail:
        await state.clear()
        return await callback.message.edit_text("ℹ️ В выбранных чатах уже нет активных ограничений.")

    await state.update_data(mr_available=avail, mr_selected=[], mr_channels=[])
    if len(avail) == 1:
        # метод один - спрашивать нечего
        await state.update_data(mr_selected=avail)
        return await method_resolve_after_methods(callback, state, incident, selected_ids, avail)

    await state.set_state(ResolveState.selecting_methods)
    counts = outage_currency_counts(incident, selected_ids)
    await callback.message.edit_text(
        "Какие методы восстановились? Отметьте то, что реально заработало (или нажмите «Всё восстановилось»). "
        "В скобках - сколько выбранных мерчантов ещё ограничено:",
        reply_markup=build_method_resolve_keyboard(avail, [], counts)
    )


async def method_resolve_after_methods(callback, state, incident, selected_ids, methods):
    chans = outage_active_channels(incident, selected_ids, methods)
    if len(chans) <= 1:
        # активен один канал - спрашивать нечего
        return await run_method_resolve(callback, state, methods, chans)
    await state.update_data(mr_available_channels=chans, mr_channels=[])
    await state.set_state(ResolveState.selecting_method_channels)
    await callback.message.edit_text(
        f"Методы: **{', '.join(methods)}**.\nПо каким каналам восстановилась работа? (применится ко всем отмеченным методам)",
        parse_mode="Markdown",
        reply_markup=build_method_resolve_channels_keyboard(chans, [])
    )


@dp.callback_query(ResolveState.selecting_methods, F.data.startswith("mrtg_"))
async def method_resolve_toggle(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    avail = d["mr_available"]
    try:
        method = avail[int(callback.data[len("mrtg_"):])]
    except (ValueError, IndexError):
        return await callback.answer()
    selected = list(d["mr_selected"])
    if method in selected:
        selected.remove(method)
    else:
        selected.append(method)
    selected = [m for m in avail if m in selected]
    await state.update_data(mr_selected=selected)
    incident = _find_incident(load_data(), d["resolve_inc_id"])
    counts = outage_currency_counts(incident, [str(x) for x in d["selected_resolve_ids"]]) if incident else {}
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_method_resolve_keyboard(avail, selected, counts))


@dp.callback_query(ResolveState.selecting_methods, F.data == "mr_done")
async def method_resolve_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    selected = d["mr_selected"]
    if not selected:
        return await callback.answer("⚠️ Отметьте хотя бы один восстановившийся метод!", show_alert=True)
    incident = _find_incident(load_data(), d["resolve_inc_id"])
    if not incident:
        await state.clear()
        return await callback.message.edit_text("❌ Ошибка: Инцидент уже закрыт.")
    await callback.answer()
    await method_resolve_after_methods(callback, state, incident, [str(x) for x in d["selected_resolve_ids"]], selected)


@dp.callback_query(ResolveState.selecting_methods, F.data == "mr_all")
async def method_resolve_all(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await callback.answer()
    await run_method_resolve(callback, state, d["mr_available"], list(CHANNEL_ORDER))


@dp.callback_query(ResolveState.selecting_method_channels, F.data.startswith("mrchtg_"))
async def method_resolve_toggle_channel(callback: types.CallbackQuery, state: FSMContext):
    ch = callback.data[len("mrchtg_"):]
    d = await state.get_data()
    avail = normalize_channels(d["mr_available_channels"])
    if ch not in avail:
        return await callback.answer()
    selected = normalize_channels(d.get("mr_channels", []))
    if ch in selected:
        selected.remove(ch)
    else:
        selected.append(ch)
    selected = normalize_channels(selected)
    await state.update_data(mr_channels=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_method_resolve_channels_keyboard(avail, selected))


@dp.callback_query(ResolveState.selecting_method_channels, F.data == "mrch_done")
async def method_resolve_channels_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    selected = normalize_channels(d.get("mr_channels", []))
    if not selected:
        return await callback.answer("⚠️ Отметьте хотя бы один восстановившийся канал!", show_alert=True)
    await callback.answer()
    await run_method_resolve(callback, state, d["mr_selected"], selected)


@dp.callback_query(ResolveState.selecting_method_channels, F.data == "mrch_both")
async def method_resolve_channels_both(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await callback.answer()
    await run_method_resolve(callback, state, d["mr_selected"], list(CHANNEL_ORDER))


async def run_method_resolve(callback: types.CallbackQuery, state: FSMContext, restored_methods: list, restored_channels: list,
                             traffic=None):
    d = await state.get_data()
    key = ("resolve", d.get("resolve_inc_id"))
    if not try_lock(key):
        return await callback.answer("⏳ Восстановление уже отправляется, подождите.", show_alert=True)
    try:
        return await _run_method_resolve(callback, state, restored_methods, restored_channels, traffic)
    finally:
        unlock(key)


async def _run_method_resolve(callback: types.CallbackQuery, state: FSMContext, restored_methods: list, restored_channels: list,
                              traffic=None):
    """Восстановление по методам и каналам. Мерчант получает ОДНО сообщение только про то, что у него реально вернулось;
    остальное остаётся в просадке. Просадка закрывается, когда ограничений не осталось."""
    d = await state.get_data()
    inc_id = d["resolve_inc_id"]
    selected_ids = [str(x) for x in d["selected_resolve_ids"]]
    restored_methods = list(restored_methods)
    restored_channels = normalize_channels(restored_channels)

    data = load_data()
    incident = _find_incident(data, inc_id)
    if not incident or not incident.get("messages"):
        await state.clear()
        return await callback.message.edit_text("❌ Ошибка: Инцидент уже закрыт.")

    if traffic is None:
        traffic = incident_traffic_stopped(incident)
        if traffic is None:
            return await ask_traffic(callback, state, incident, "methods", restored_methods, restored_channels)

    await show_resolve_progress(callback, incident, selected_ids)
    currency = incident["currency"]
    provider = incident.get("provider", "")
    resolved_count = partial_count = skipped_count = 0
    failed, warnings, remaining_messages = [], [], []
    head = f"**{escape_md(incident_currency_label(incident))} ({escape_md(incident.get('label') or provider or 'без названия')})**"

    for item in incident["messages"]:
        cid_str = str(item.get("chat_key", item["chat_id"]))
        if cid_str not in selected_ids:
            remaining_messages.append(item)
            continue

        pairs = {m: normalize_channels(chs) for m, chs in (item.get("pairs") or {}).items()}
        restored_pairs, new_pairs = {}, {}
        for method, chs in pairs.items():
            if method in restored_methods:
                r = [ch for ch in chs if ch in restored_channels]
                rest = [ch for ch in chs if ch not in restored_channels]
            else:
                r, rest = [], chs
            if r:
                restored_pairs[method] = r
            if rest:
                new_pairs[method] = rest

        if not restored_pairs:
            skipped_count += 1
            remaining_messages.append(item)
            continue

        lang = item.get("lang", "RU")
        name = item.get("name") or data.get("chats", {}).get(cid_str, {}).get("name", cid_str)
        tags = data.get("chats", {}).get(cid_str, {}).get("tags", [])
        chat_id = item.get("chat_id")
        thread_id = item.get("thread_id")
        if not chat_id:
            chat_id, thread_id = parse_chat_id(cid_str)

        text = render_method_resolve(lang, currency, provider, restored_pairs, new_pairs, traffic_stopped=traffic)
        if tags:
            text += f"\n\n📌 **cc:** {' '.join(escape_md(t) for t in tags)}"

        sent_ok = False
        fell_back = False
        try:
            _, _, fell_back = await send_with_thread_fallback(chat_id, thread_id, text, reply_to_message_id=item["message_id"])
            sent_ok = True
        except Exception as e:
            log_error(f"[method resolve reply] {cid_str} ({name}): {e}")
            try:
                _, _, fell_back = await send_with_thread_fallback(chat_id, thread_id, text)
                sent_ok = True
            except Exception as ex:
                log_error(f"[method resolve plain] {cid_str} ({name}): {ex}")
                failed.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(str(ex))}")

        if not sent_ok:
            remaining_messages.append(item)  # не отправилось - оставляем как было
            continue

        resolved_count += 1
        if fell_back:
            warnings.append(f"• `{cid_str}` ({escape_md(name)}): ветка недоступна, ушло в General")
        if new_pairs:
            item["pairs"] = new_pairs
            remaining_messages.append(item)
            partial_count += 1

    if remaining_messages:
        incident["messages"] = remaining_messages
        status = f"🟢 Восстановление по {head} зафиксировано в {resolved_count} чат(ах)."
        if partial_count:
            status += f"\n📌 Из них частично (часть методов/каналов ещё ограничена): **{partial_count}**."
        if skipped_count:
            status += f"\nℹ️ Не затронуты выбранным и остались как были: **{skipped_count}**."
        status += f"\n⚠️ Осталось чатов в этой просадке: **{len(remaining_messages)}**."
        order = [name for _, name in CURRENCY_METHODS.get(currency, [])]
        parts = []
        for method in pairs_keys(incident, None, order):
            chans = set()
            for m in remaining_messages:
                chans.update((m.get("pairs") or {}).get(method, []))
            parts.append(f"{method} {channel_icons(chans)}")
        if parts:
            status += "\nАктивно: " + ", ".join(parts)
    else:
        status = f"🟢 Просадка по {head} полностью закрыта!"

    if failed:
        status += f"\n\n❌ **Не удалось отправить восстановление в {len(failed)} чат(ов):**\n" + "\n".join(failed)
    if warnings:
        status += f"\n\n⚠️ **Автоматически перенаправлено в General ({len(warnings)}):**\n" + "\n".join(warnings)

    commit_incident_state(inc_id, incident, closed=not remaining_messages, extra={"traffic_stopped": traffic})
    await state.clear()

    for chunk_start in range(0, len(status), 3500):
        if chunk_start == 0:
            await callback.message.edit_text(status[:3500], parse_mode="Markdown")
        else:
            await callback.message.answer(status[chunk_start:chunk_start + 3500], parse_mode="Markdown")


# ------------------- СБОЙ НА ПЛОЩАДКЕ (общая авария по нескольким валютам) -------------------
MAX_CHAT_BUTTONS = 90  # у Telegram лимит 100 кнопок в одном сообщении, часть уходит на служебные

OUTAGE_TEXTS = {
    "RU": {
        "alert": ("⚠️ Коллеги, в связи с незапланированными техническими работами на площадке наблюдаются сбои "
                  "{channels_on} ({currencies}).\n"
                  "🛑 **Просим временно приостановить трафик {channels_on} ({currencies}).**{unaffected}\n"
                  "О восстановлении сообщим дополнительно."),
        "resolve": "✅ Коллеги, работа {restored} восстановлена{resume}.",
        "resolve_partial": ("✅ Коллеги, работа {restored} восстановлена{resume}.\n"
                            "⚠️ Ограничения сохраняются: {remaining}. О восстановлении сообщим дополнительно."),
        "other_currencies": " По остальным валютам ограничений нет.",
    },
    "EN": {
        "alert": ("⚠️ Colleagues, due to unplanned technical works on the platform, we are experiencing issues "
                  "{channels_on} ({currencies}).\n"
                  "🛑 **Please temporarily pause traffic {channels_on} ({currencies}).**{unaffected}\n"
                  "We will notify you once resolved."),
        "resolve": "✅ Colleagues, operations {restored} have been restored{resume}.",
        "resolve_partial": ("✅ Colleagues, operations {restored} have been restored{resume}.\n"
                            "⚠️ Restrictions remain in place: {remaining}. We will notify you once resolved."),
        "other_currencies": " There are no restrictions on your other currencies.",
    },
}


# Фраза "трафик можно возобновить" пишется ТОЛЬКО если мерчантов просили приостановить трафик
RESUME_PHRASES = {"RU": ", трафик можно возобновить", "EN": ", traffic can be resumed"}


def incident_traffic_stopped(incident: dict):
    """Просили ли мерчантов приостановить трафик: True / False / None (неизвестно - свой текст, спросим при восстановлении).
    Для просадок, созданных прошлыми версиями, определяем по названию типа оповещения."""
    if "traffic_stopped" in incident:
        return incident["traffic_stopped"]
    label = (incident.get("type_label") or "").casefold()
    if "свой текст" in label:
        return None
    if "🛑" in label or "стоп" in label or "стандартный текст" in label:
        return True
    if label.startswith("⚠️"):
        return False
    return None


def group_pairs(pairs: dict) -> list:
    """{валюта: [каналы]} -> [((каналы...), [валюты...])], сгруппировано по одинаковому набору каналов."""
    groups = {}
    for cur, chs in pairs.items():
        key = tuple(normalize_channels(chs))
        if key:
            groups.setdefault(key, []).append(cur)
    return list(groups.items())


def outage_currency_item(code: str) -> str:
    """Валюта для текста мерчанту. Для валют с методами (EGP) перечисляем ВСЕ методы: при сбое на площадке затронуты все."""
    if code in CURRENCY_METHODS:
        return f"{code} · {', '.join(name for _, name in CURRENCY_METHODS[code])}"
    return code


def join_outage_currencies(codes) -> str:
    """'UZS, KGS' - а если среди валют есть валюта с методами, то через ';', чтобы список методов не путался с валютами:
    'EGP · InstaPay, Orange Cash, Vodafone Cash; UZS'."""
    codes = list(codes)
    sep = "; " if any(c in CURRENCY_METHODS for c in codes) else ", "
    return sep.join(outage_currency_item(c) for c in codes)


def outage_group_phrase(lang: str, pairs: dict, kind: str) -> str:
    """'по приёмному каналу (UZS); по выплатному каналу (KGS)' (kind='on') или 'выплатной канал (UZS, KGS)' (kind='nom').
    Ключи - валюты сбоя (EGP раскрывается в методы) либо названия методов (для просадки по методам)."""
    return "; ".join(f"{channel_phrase(lang, kind, list(key))} ({join_outage_currencies(curs)})" for key, curs in group_pairs(pairs))


def chat_currency_codes(info: dict) -> list:
    out = []
    for c in info.get("currencies", []):
        c = (c or "").strip().upper()
        if CURRENCY_RE.fullmatch(c) and c not in out:
            out.append(c)
    return out


def render_outage_alert(lang: str, currencies_here: list, channels, has_other_currencies: bool) -> str:
    lang = lang if lang in ("RU", "EN") else "RU"
    t = OUTAGE_TEXTS[lang]
    unaffected = channel_phrase(lang, "unaffected", channels)
    if has_other_currencies:
        unaffected += t["other_currencies"]
    return t["alert"].format(
        channels_on=channel_phrase(lang, "on", channels),
        currencies=join_outage_currencies(currencies_here),
        unaffected=unaffected,
    )


def render_outage_resolve(lang: str, restored_pairs: dict, remaining_pairs: dict, traffic_stopped: bool = True) -> str:
    lang = lang if lang in ("RU", "EN") else "RU"
    t = OUTAGE_TEXTS[lang]
    restored = outage_group_phrase(lang, restored_pairs, "on")
    resume = RESUME_PHRASES[lang] if traffic_stopped else ""
    if remaining_pairs:
        return t["resolve_partial"].format(restored=restored, resume=resume, remaining=outage_group_phrase(lang, remaining_pairs, "nom"))
    return t["resolve"].format(restored=restored, resume=resume)


def outage_message_text(info: dict, lang: str, currencies: list, channels, custom_texts=None) -> str:
    """Текст сбоя для конкретного мерчанта (без тегов cc): только его валюты из выбранных."""
    lang = lang if lang in ("RU", "EN") else "RU"
    if custom_texts:
        return escape_md(custom_texts.get(lang, custom_texts.get("RU", "")))
    codes = chat_currency_codes(info)
    chat_curs = [c for c in currencies if c in codes]
    has_other = any(c not in currencies for c in codes)
    return render_outage_alert(lang, chat_curs, channels, has_other)


def _traffic_rank(incident: dict) -> int:
    """Важность оповещения: со стопом трафика (2) > свой текст/неизвестно (1) > без стопа (0)."""
    t = incident_traffic_stopped(incident)
    return 2 if t is True else (1 if t is None else 0)


def incident_dup_key(incident: dict) -> tuple:
    """Когда две обычные просадки считаются ДУБЛЯМИ (одно и то же оповещение, отправленное повторно):
    совпадает валюта, то, что показано мерчантам в скобках (метод), И внутреннее название просадки (там обычно банк).
    Так просадки «MBank» и «O!Bank» по одной валюте живут независимо и не закрывают друг друга,
    даже если в скобках у обеих один и тот же метод или ничего."""
    def norm(x):
        return re.sub(r"[^0-9a-zа-яё]+", "", (x or "").casefold())
    return (incident.get("currency"), norm(incident.get("provider")), norm(incident.get("label")))


def hidden_duplicate_incidents(active: list) -> dict:
    """{id скрываемого оповещения: id основного}. Оповещение скрываем из списка восстановления, если ВСЕ его мерчанты
    (с теми же каналами) уже есть в более важном оповещении той же валюты: восстановив основное, закроем и его."""
    plain = [i for i in active if i.get("kind") != "outage" and not has_method_pairs(i) and i.get("messages")]
    allch = set(CHANNEL_ORDER)

    def cover(inc):
        out = {}
        for m in inc["messages"]:
            out[str(m.get("chat_key", m.get("chat_id")))] = set(normalize_channels(m.get("channels"))) or set(allch)
        return out

    covers = {i["id"]: cover(i) for i in plain}
    hidden = {}
    for o in plain:
        for p in plain:
            if p["id"] == o["id"] or p["id"] in hidden or incident_dup_key(p) != incident_dup_key(o):
                continue
            if (_traffic_rank(p), p["id"]) <= (_traffic_rank(o), o["id"]):
                continue
            pc = covers[p["id"]]
            if all(k in pc and chs <= pc[k] for k, chs in covers[o["id"]].items()):
                hidden[o["id"]] = p["id"]
                break
    return hidden


def dup_traffic_stop(data: dict, currency: str, source_id: int, chat_key: str) -> bool:
    """True, если этого мерчанта в ДУБЛЕ этой просадки (та же валюта и тот же банк) просили остановить трафик."""
    source = next((x for x in data.get("active_incidents", []) if x["id"] == source_id), None)
    source_key = incident_dup_key(source) if source else None
    for o in data.get("active_incidents", []):
        if o["id"] == source_id or o.get("kind") == "outage" or o.get("currency") != currency or has_method_pairs(o):
            continue
        if source_key is not None and incident_dup_key(o) != source_key:
            continue
        if incident_traffic_stopped(o) is True and any(str(m.get("chat_key", m.get("chat_id"))) == chat_key for m in o.get("messages", [])):
            return True
    return False


def related_incidents(currency: str, source_id: int, restored_map: dict) -> list:
    """Другие активные обычные просадки этой валюты, в которых есть только что восстановленные мерчанты.
    Например, «без стопа», оставшаяся после восстановления той же проблемы «со стопом», или просадка по другому банку.
    Бот сам их не закрывает - спрашивает оператора."""
    out = []
    for o in load_data().get("active_incidents", []):
        if o["id"] == source_id or o.get("kind") == "outage" or o.get("currency") != currency or has_method_pairs(o):
            continue
        overlap = [m for m in o.get("messages", []) if str(m.get("chat_key", m.get("chat_id"))) in restored_map]
        if overlap:
            out.append({"id": o["id"], "label": o.get("label") or o.get("provider") or "без названия",
                        "provider": (o.get("provider") or "").strip(), "traffic": incident_traffic_stopped(o),
                        "overlap": len(overlap), "total": len(o.get("messages", []))})
    return out


def build_related_keyboard(related: list, selected: list):
    sel = set(selected)
    rows = []
    for r in related:
        mark = {True: "🛑 со стопом", False: "без стопа", None: "свой текст"}[r["traffic"]]
        prov = f" ({r['provider']})" if r["provider"] else ""
        text = f"{'✅' if r['id'] in sel else '❌'} {r['label']}{prov} · {mark} · {r['overlap']} из {r['total']} чат."
        rows.append([InlineKeyboardButton(text=text[:120], callback_data=f"relsw_{r['id']}")])
    rows.append([InlineKeyboardButton(text="➡️ Закрыть отмеченные", callback_data="relsw_done")])
    rows.append([InlineKeyboardButton(text="↩️ Оставить все как есть", callback_data="relsw_keep")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def sweep_duplicate_restores(currency: str, source_id: int, restored_map: dict, dup_key: tuple = None, only_ids=None) -> list:
    """Мерчант восстановлен - убираем его (и восстановленные каналы) из ДРУГИХ активных обычных просадок этой валюты,
    без уведомления чатов (сообщение о восстановлении он уже получил). restored_map: {chat_key: set(каналов) | None (все)}.
    Возвращает [(id просадки, [имена убранных], закрыта ли)]."""
    if not restored_map:
        return []
    fresh = load_data()
    report, changed = [], False
    for o in list(fresh.get("active_incidents", [])):
        if o["id"] == source_id or o.get("kind") == "outage" or o.get("currency") != currency or has_method_pairs(o):
            continue
        if only_ids is not None:
            if o["id"] not in only_ids:
                continue  # оператор выбрал, какие просадки закрыть заодно - остальные не трогаем
        elif dup_key is not None and incident_dup_key(o) != dup_key:
            continue  # другой банк/другая просадка - не трогаем
        kept, removed = [], []
        for m in o.get("messages", []):
            key = str(m.get("chat_key", m.get("chat_id")))
            if key not in restored_map:
                kept.append(m)
                continue
            rest = restored_map[key]
            have = normalize_channels(m.get("channels"))
            name = m.get("name") or fresh.get("chats", {}).get(key, {}).get("name", key)
            if rest is None or not have:
                removed.append(name)
                continue
            left = [c for c in have if c not in rest]
            if left:
                m["channels"] = left
                kept.append(m)
                if len(left) != len(have):
                    changed = True
            else:
                removed.append(name)
        if removed:
            changed = True
            o["messages"] = kept
            closed = not kept
            if closed:
                fresh["active_incidents"] = [x for x in fresh["active_incidents"] if x["id"] != o["id"]]
            report.append((o["id"], removed, closed))
    if changed:
        save_data(fresh)
    return report


def commit_incident_state(inc_id: int, incident: dict, closed: bool, extra: dict = None):
    """Сохраняет итог операции по просадке, не затирая то, что другие операторы изменили, пока шла рассылка
    (рассылка в десятки чатов занимает время - файл мог измениться: новые мерчанты, чужие оповещения)."""
    fresh = load_data()
    if closed:
        fresh["active_incidents"] = [x for x in fresh["active_incidents"] if x["id"] != inc_id]
    else:
        target = next((x for x in fresh["active_incidents"] if x["id"] == inc_id), None)
        if target is not None:
            target["messages"] = incident["messages"]
            if incident.get("kind") == "outage":
                target["currency"] = incident.get("currency", target.get("currency"))
            if extra:
                target.update(extra)
    save_data(fresh)


def unescape_md(text: str) -> str:
    return re.sub(r"\\([\\_*`\[])", r"\1", text or "")


async def ask_traffic(callback: types.CallbackQuery, state: FSMContext, incident: dict, kind: str, pending_a: list, pending_b: list):
    """Для просадки со своим текстом неизвестно, просили ли останавливать трафик - спрашиваем перед отправкой восстановления,
    чтобы не написать мерчантам 'можно возобновить', если они ничего не останавливали."""
    await state.update_data(pending_kind=kind, pending_a=list(pending_a), pending_b=list(pending_b))
    await state.set_state(ResolveState.asking_traffic)
    sample = unescape_md(incident.get("text_ru") or "")
    if len(sample) > 300:
        sample = sample[:300] + "…"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛑 Да, трафик останавливали (напишем «можно возобновить»)", callback_data="trf_yes")],
        [InlineKeyboardButton(text="▶️ Нет, трафик не останавливали", callback_data="trf_no")],
        cancel_button_row()
    ])
    # без Markdown: внутри может быть чужой текст оповещения
    await callback.message.edit_text(
        "Вы просили мерчантов приостановить трафик? От этого зависит текст восстановления: "
        "«трафик можно возобновить» пишем, только если его останавливали.\n\n"
        f"Текст оповещения:\n{sample}",
        reply_markup=kb
    )


@dp.callback_query(ResolveState.asking_traffic, F.data.in_({"trf_yes", "trf_no"}))
async def answer_traffic(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    traffic = callback.data == "trf_yes"
    await callback.answer()
    if d.get("pending_kind") == "methods":
        await run_method_resolve(callback, state, d["pending_a"], d["pending_b"], traffic=traffic)
    elif d.get("pending_kind") == "channels":
        await run_resolve(callback, state, d["pending_a"], traffic=traffic)
    else:
        await run_outage_resolve(callback, state, d["pending_a"], d["pending_b"], traffic=traffic)


# Защита от повторного запуска: пока рассылка идёт (десятки секунд), повторное нажатие той же кнопки
# (двойной тап, "не отвечает - нажму ещё раз") не должно запускать вторую такую же рассылку.
BUSY = set()


def try_lock(key) -> bool:
    if key in BUSY:
        return False
    BUSY.add(key)
    return True


def unlock(key):
    BUSY.discard(key)


DUP_WINDOW_SEC = 120  # столько секунд точно такое же оповещение считается случайным повтором
RECENT_NO_INCIDENT = {}  # отпечаток -> время отправки: защита от двойного нажатия для сообщений «не инцидент»


def make_fingerprint(*parts) -> str:
    raw = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def alert_fingerprint(kw: dict) -> str:
    """'Отпечаток' обычного оповещения: валюта, название, тип/текст, каналы, методы и набор чатов."""
    ct = kw.get("custom_texts") or {}
    return make_fingerprint(
        "alert", kw.get("currency"), kw.get("label") or kw.get("provider"), kw.get("provider"),
        kw.get("template_key") or "custom", sorted(normalize_channels(kw.get("channels"))),
        sorted(kw.get("methods") or []), sorted(str(x) for x in (kw.get("selected_chat_ids") or [])),
        ct.get("RU"), ct.get("EN"), kw.get("traffic_stopped"), bool(kw.get("no_incident")))


def outage_fingerprint(d: dict) -> str:
    return make_fingerprint(
        "outage", sorted(d.get("out_selected") or []), sorted(normalize_channels(d.get("out_channels"))),
        sorted(str(x) for x in (d.get("out_selected_chat_ids") or [])), d.get("out_type"),
        d.get("out_custom_ru"), d.get("out_custom_en"))


def find_recent_duplicate(fp: str):
    """Нашлась ли просадка с таким же отпечатком, созданная меньше DUP_WINDOW_SEC назад: (просадка, возраст в секундах) или None."""
    now = datetime.now(timezone.utc)
    for inc in load_data().get("active_incidents", []):
        if inc.get("fingerprint") != fp:
            continue
        try:
            age = (now - datetime.fromisoformat(inc.get("created_at"))).total_seconds()
        except Exception:
            continue
        if 0 <= age <= DUP_WINDOW_SEC:
            return inc, int(age)
    return None


async def show_resolve_progress(callback, incident: dict, selected_ids):
    """Сразу после нажатия кнопки восстановления окно превращается в 'идёт отправка' - кнопки исчезают, повторно жать нечего.
    Потом это же окно правится на итог."""
    sel = {str(x) for x in selected_ids}
    n = sum(1 for m in incident.get("messages", []) if str(m.get("chat_key", m.get("chat_id"))) in sel)
    await start_progress(callback.message, f"⏳ Отправляю восстановление в {n} чат(ов)... Подождите и не нажимайте кнопки повторно.", True)


async def start_progress(target_msg, text: str, edit_target: bool):
    """Сразу показывает 'идёт отправка'. Для сообщения бота (с кнопкой) - правит его, кнопка исчезает и повторно её не нажать;
    иначе (оператор прислал текст) - отвечает новым сообщением. Это же сообщение потом превращается в отчёт."""
    try:
        if edit_target:
            await target_msg.edit_text(text)
            return target_msg
        return await target_msg.answer(text)
    except Exception:
        return None


async def send_report(target_msg, progress_msg, report: str):
    """Первый кусок отчёта заменяет сообщение 'идёт отправка', остальные кусочки (если отчёт длинный) идут новыми сообщениями."""
    for idx, start in enumerate(range(0, len(report), 3500)):
        chunk = report[start:start + 3500]
        if idx == 0 and progress_msg is not None:
            try:
                # правим напрямую через бота: не зависит от того, привязан ли объект сообщения к боту
                await bot.edit_message_text(chunk, chat_id=progress_msg.chat.id, message_id=progress_msg.message_id,
                                            parse_mode="Markdown")
                continue
            except Exception:
                pass
        await target_msg.answer(chunk, parse_mode="Markdown")


def find_duplicate_chats(chats: dict) -> list:
    """Группы ключей, которые указывают на один и тот же чат (и ветку): мерчант получал бы сообщения по нескольку раз."""
    groups = {}
    for key, info in chats.items():
        chat_id = info.get("chat_id")
        thread_id = info.get("thread_id")
        if not chat_id:
            chat_id, thread_id = parse_chat_id(key)
        groups.setdefault((chat_id, thread_id), []).append(key)
    return [keys for keys in groups.values() if len(keys) > 1]


def _grid3(buttons: list) -> list:
    return [buttons[i:i + 3] for i in range(0, len(buttons), 3)]


def build_outage_currency_keyboard(available: list, selected: list, counts: dict):
    sel = set(selected)
    btns = [InlineKeyboardButton(text=f"{'✅' if c in sel else '❌'} {c} ({counts.get(c, 0)})", callback_data=f"outcurtg_{c}")
            for c in available]
    rows = _grid3(btns)
    rows.append([InlineKeyboardButton(text="➡️ ПРОДОЛЖИТЬ", callback_data="outcur_done")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_outage_chats_keyboard(target_chats: dict, selected_ids: list, currencies: list):
    sel = set(str(x) for x in selected_ids)
    rows = []
    for cid, info in target_chats.items():
        curs = ",".join(c for c in currencies if c in chat_currency_codes(info))
        text = f"{'✅' if cid in sel else '❌'} {info.get('name', cid)} ({info.get('lang', 'RU')}) · {curs}"
        if info.get("_mark"):
            text += " · 💤"
        rows.append([InlineKeyboardButton(text=text, callback_data=f"outchattg_{cid}")])
    rows.append([InlineKeyboardButton(text="➡️ ПРОДОЛЖИТЬ", callback_data="outchats_done")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_outage_channels_keyboard(selected: list):
    sel = set(normalize_channels(selected))
    rows = [[InlineKeyboardButton(text=f"{'✅' if ch in sel else '❌'} {CHANNEL_BUTTON_LABELS[ch]}", callback_data=f"outchtg_{ch}")]
            for ch in CHANNEL_ORDER]
    rows.append([InlineKeyboardButton(text="➡️ ПРОДОЛЖИТЬ", callback_data="outchan_done")])
    rows.append([InlineKeyboardButton(text="✅ Оба канала (сразу дальше)", callback_data="outchan_both")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_outage_confirmation(d: dict) -> str:
    currencies = d["out_selected"]
    channels = normalize_channels(d["out_channels"])
    target = d["out_target_chats"]
    ids = [str(x) for x in d["out_selected_chat_ids"]]
    n_en = sum(1 for cid in ids if target[cid].get("lang", "RU") == "EN")
    custom = d.get("out_type") == "custom"

    custom_texts = None
    if custom:
        def cut(t):
            t = t or ""
            return t[:1500] + ("…" if len(t) > 1500 else "")
        custom_texts = {"RU": cut(d.get("out_custom_ru")), "EN": cut(d.get("out_custom_en", d.get("out_custom_ru")))}

    sample_cid = next((cid for cid in ids if target[cid].get("lang", "RU") != "EN"), ids[0])
    sample_info = target[sample_cid]
    sample_lang = sample_info.get("lang", "RU")
    sample = outage_message_text(sample_info, sample_lang, currencies, channels, custom_texts)

    return (
        "🛠 **Сбой на площадке - проверьте перед отправкой**\n\n"
        f"Валюты: **{', '.join(currencies)}**\n"
        f"Каналы: **{channel_names_admin(channels)}**\n"
        f"Чатов: **{len(ids)}** (RU: {len(ids) - n_en}, EN: {n_en})\n"
        f"Тип: **{'свой текст' if custom else 'стандартный текст'}**\n\n"
        f"**Пример ({sample_lang}) для «{escape_md(sample_info.get('name', sample_cid))}»:**\n{sample}\n\n"
        "Каждый мерчант получит ОДНО сообщение со своими валютами."
    )


@dp.message(F.text == "🛠 Сбой на площадке", F.chat.type == "private")
async def outage_start(message: types.Message, state: FSMContext):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    data = load_data()
    counts = {}
    for info in data.get("chats", {}).values():
        for c in chat_currency_codes(info):
            counts[c] = counts.get(c, 0) + 1
    available = [c for c in get_currency_list(data) if counts.get(c)]
    if not available:
        return await message.answer("❌ В базе нет ни одного мерчанта с валютой.")

    await state.clear()
    await state.set_state(OutageState.selecting_currencies)
    await state.update_data(out_available=available, out_selected=list(available), out_counts=counts)
    await message.answer(
        "🛠 **Сбой на площадке**\nОтметьте валюты, по которым затронуты мерчанты (по умолчанию выбраны все). "
        "В скобках - сколько мерчантов с этой валютой:",
        parse_mode="Markdown",
        reply_markup=build_outage_currency_keyboard(available, available, counts)
    )


@dp.callback_query(OutageState.selecting_currencies, F.data.startswith("outcurtg_"))
async def outage_toggle_currency(callback: types.CallbackQuery, state: FSMContext):
    cur = callback.data[len("outcurtg_"):]
    d = await state.get_data()
    available = d["out_available"]
    if cur not in available:
        return await callback.answer()
    selected = list(d["out_selected"])
    if cur in selected:
        selected.remove(cur)
    else:
        selected.append(cur)
    selected = [c for c in available if c in selected]
    await state.update_data(out_selected=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_outage_currency_keyboard(available, selected, d["out_counts"]))


@dp.callback_query(OutageState.selecting_currencies, F.data == "outcur_done")
async def outage_currencies_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    selected = d["out_selected"]
    if not selected:
        return await callback.answer("⚠️ Выберите хотя бы одну валюту!", show_alert=True)

    data = load_data()
    sel = set(selected)
    target = {str(cid): dict(info) for cid, info in data["chats"].items() if sel & set(chat_currency_codes(info))}
    if not target:
        return await callback.answer("❌ Нет мерчантов с выбранными валютами.", show_alert=True)

    await callback.answer()
    inactive_n = 0
    if len(target) <= MAX_CHAT_BUTTONS:
        # мерчанты без трафика по всем выбранным валютам - пометим 💤 и по умолчанию не выберем
        inactive_n = await mark_inactive_outage(target, selected)
    default_ids = [cid for cid, info in target.items() if not info.get("_inactive")]
    await state.update_data(out_target_chats=target, out_selected_chat_ids=default_ids)

    if len(target) > MAX_CHAT_BUTTONS:
        # слишком много чатов для одного сообщения с кнопками - отправим всем, сузить можно выбором валют
        await state.set_state(OutageState.selecting_channels)
        await state.update_data(out_channels=[])
        await callback.message.edit_text(
            f"Мерчантов с выбранными валютами: **{len(target)}** - это слишком много для списка с кнопками, "
            "поэтому оповещение уйдёт всем (сузить круг можно выбором валют на предыдущем шаге).\n\n"
            "Какие каналы затронуты?",
            parse_mode="Markdown",
            reply_markup=build_outage_channels_keyboard([])
        )
        return

    await state.set_state(OutageState.selecting_chats)
    await callback.message.edit_text(
        f"Валюты: **{', '.join(selected)}**.\nМерчантов: **{len(target)}**. Снимите галочки с тех, кому оповещение не нужно:"
        + (f"\n\n💤 Сняты по умолчанию: **{inactive_n}** - у них нет трафика по выбранным валютам {int(INACTIVE_DAYS)}+ дн. "
           "Если нужно оповестить и их - просто отметьте."
           + (f" (данные мониторинга на {ACTIVITY_INFO['checked']} МСК)" if ACTIVITY_INFO.get("checked") else "")
           if inactive_n else ""),
        parse_mode="Markdown",
        reply_markup=build_outage_chats_keyboard(target, default_ids, selected)
    )


@dp.callback_query(OutageState.selecting_chats, F.data.startswith("outchattg_"))
async def outage_toggle_chat(callback: types.CallbackQuery, state: FSMContext):
    cid = callback.data[len("outchattg_"):]
    d = await state.get_data()
    target = d["out_target_chats"]
    if cid not in target:
        return await callback.answer()
    selected_ids = [str(x) for x in d["out_selected_chat_ids"]]
    if cid in selected_ids:
        selected_ids.remove(cid)
    else:
        selected_ids.append(cid)
    await state.update_data(out_selected_chat_ids=selected_ids)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_outage_chats_keyboard(target, selected_ids, d["out_selected"]))


@dp.callback_query(OutageState.selecting_chats, F.data == "outchats_done")
async def outage_chats_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d["out_selected_chat_ids"]:
        return await callback.answer("⚠️ Выберите хотя бы один чат!", show_alert=True)
    await state.set_state(OutageState.selecting_channels)
    await state.update_data(out_channels=[])
    await callback.answer()
    await callback.message.edit_text(
        "Какие каналы затронуты? Отметьте один или оба (по умолчанию ничего не выбрано) - это попадёт в текст, "
        "чтобы мерчанты понимали, что именно останавливать:",
        reply_markup=build_outage_channels_keyboard([])
    )


@dp.callback_query(OutageState.selecting_channels, F.data.startswith("outchtg_"))
async def outage_toggle_channel(callback: types.CallbackQuery, state: FSMContext):
    ch = callback.data[len("outchtg_"):]
    if ch not in CHANNEL_ORDER:
        return await callback.answer()
    d = await state.get_data()
    selected = normalize_channels(d.get("out_channels", []))
    if ch in selected:
        selected.remove(ch)
    else:
        selected.append(ch)
    selected = normalize_channels(selected)
    await state.update_data(out_channels=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_outage_channels_keyboard(selected))


async def outage_ask_type(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(OutageState.waiting_for_type)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🛑 Стандартный текст (приостановить трафик)", callback_data="outtype_std")],
        [InlineKeyboardButton(text="✏️ Ввести свой текст", callback_data="outtype_custom")],
        cancel_button_row()
    ])
    await callback.message.edit_text("Выберите тип оповещения:", reply_markup=kb)


@dp.callback_query(OutageState.selecting_channels, F.data == "outchan_done")
async def outage_channels_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not normalize_channels(d.get("out_channels", [])):
        return await callback.answer("⚠️ Выберите хотя бы один канал!", show_alert=True)
    await callback.answer()
    await outage_ask_type(callback, state)


@dp.callback_query(OutageState.selecting_channels, F.data == "outchan_both")
async def outage_channels_both(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(out_channels=list(CHANNEL_ORDER))
    await callback.answer()
    await outage_ask_type(callback, state)


async def outage_show_confirmation(answer_fn, state: FSMContext):
    d = await state.get_data()
    await state.set_state(OutageState.confirming)
    if d.get("out_type") == "custom":
        rows = [[InlineKeyboardButton(text="🛑 ОТПРАВИТЬ ВСЕМ: просим остановить трафик", callback_data="outsend_stop")],
                [InlineKeyboardButton(text="📣 ОТПРАВИТЬ ВСЕМ: только информируем (без стопа)", callback_data="outsend_info")]]
    else:
        rows = [[InlineKeyboardButton(text="✅ ОТПРАВИТЬ ВСЕМ", callback_data="outsend")]]
    kb = InlineKeyboardMarkup(inline_keyboard=rows + [cancel_button_row()])
    await answer_fn(build_outage_confirmation(d), reply_markup=kb, parse_mode="Markdown")


@dp.callback_query(OutageState.waiting_for_type, F.data == "outtype_std")
async def outage_type_std(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(out_type="std")
    await callback.answer()
    await outage_show_confirmation(callback.message.edit_text, state)


@dp.callback_query(OutageState.waiting_for_type, F.data == "outtype_custom")
async def outage_type_custom(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(out_type="custom")
    await state.set_state(OutageState.waiting_for_custom_ru)
    await callback.answer()
    await callback.message.edit_text(
        "✏️ Введите текст на **русском** (уйдёт в чаты с языком RU, отправляется 1 в 1).\n"
        "ℹ️ В свой текст ничего не подставляется автоматически (ни валюты, ни каналы) - впишите нужное сами.\n" + TIME_POLICY_REMINDER,
        parse_mode="Markdown",
        reply_markup=cancel_only_keyboard()
    )


@dp.message(OutageState.waiting_for_custom_ru, F.chat.type == "private")
async def outage_custom_ru(message: types.Message, state: FSMContext):
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer(
            "⚠️ Действие отменено (получена кнопка меню или команда вместо текста).\n"
            "Если это была команда - отправьте её ещё раз, теперь она сработает.",
            reply_markup=main_keyboard()
        )

    v = time_policy_violation(message.text)
    if v:
        return await message.answer(time_policy_message(v), reply_markup=cancel_only_keyboard())
    await state.update_data(out_custom_ru=message.text)
    d = await state.get_data()
    target = d["out_target_chats"]
    has_en = any(target[str(cid)].get("lang", "RU") == "EN" for cid in d["out_selected_chat_ids"])
    if not has_en:
        await state.update_data(out_custom_en=message.text)
        return await outage_show_confirmation(message.answer, state)
    await state.set_state(OutageState.waiting_for_custom_en)
    await message.answer(
        "✏️ Теперь введите текст на **английском** (уйдёт в чаты с языком EN, отправляется 1 в 1):\n" + TIME_POLICY_REMINDER,
        parse_mode="Markdown",
        reply_markup=cancel_only_keyboard()
    )


@dp.message(OutageState.waiting_for_custom_en, F.chat.type == "private")
async def outage_custom_en(message: types.Message, state: FSMContext):
    if is_reserved_input(message.text):
        await state.clear()
        return await message.answer(
            "⚠️ Действие отменено (получена кнопка меню или команда вместо текста).\n"
            "Если это была команда - отправьте её ещё раз, теперь она сработает.",
            reply_markup=main_keyboard()
        )

    v = time_policy_violation(message.text)
    if v:
        return await message.answer(time_policy_message(v), reply_markup=cancel_only_keyboard())
    await state.update_data(out_custom_en=message.text)
    await outage_show_confirmation(message.answer, state)


async def send_outage(target_msg: types.Message, d: dict):
    key = ("alert", target_msg.chat.id)
    if not try_lock(key):
        return await target_msg.answer("⏳ Оповещение уже отправляется - повторное нажатие проигнорировано.")
    try:
        fp = outage_fingerprint(d)
        dup = find_recent_duplicate(fp)
        if dup:
            inc, age = dup
            return await target_msg.answer(
                f"⚠️ Точно такой же сбой (просадка id {inc['id']}) уже отправлен {age} сек. назад - второй раз не отправляю, "
                "чтобы мерчантам не пришло дважды.\n"
                "Если это не случайный повтор, повторите через пару минут.")
        # экран 'идёт отправка' уже показал обработчик кнопки - его же потом превращаем в отчёт
        return await _send_outage(target_msg, d, progress_msg=target_msg, fingerprint=fp)
    finally:
        unlock(key)


async def _send_outage(target_msg: types.Message, d: dict, progress_msg=None, fingerprint: str = None):
    """Рассылка сбоя: каждый мерчант получает ОДНО сообщение со своими валютами. Создаёт одну просадку (kind=outage)."""
    data = load_data()
    currencies = list(d["out_selected"])
    channels = normalize_channels(d["out_channels"])
    target = d["out_target_chats"]
    ids = [str(x) for x in d["out_selected_chat_ids"]]
    custom_texts = None
    if d.get("out_type") == "custom":
        custom_texts = {"RU": d.get("out_custom_ru", ""), "EN": d.get("out_custom_en", d.get("out_custom_ru", ""))}

    sent, failed, warnings = [], [], []
    seen_targets = set()  # куда уже отправили в этой рассылке (защита от дубля записи одного чата в базе)

    for cid_str in ids:
        info = target.get(cid_str, {})
        lang = info.get("lang", "RU")
        name = info.get("name", cid_str)
        chat_curs = [c for c in currencies if c in chat_currency_codes(info)]
        if not chat_curs:
            continue

        chat_id = info.get("chat_id")
        thread_id = info.get("thread_id")
        if not chat_id:
            chat_id, thread_id = parse_chat_id(cid_str)

        if (chat_id, thread_id) in seen_targets:
            failed.append(f"• `{cid_str}` ({escape_md(name)}): дубль - этот чат уже получил сообщение (записан в базе несколько раз)")
            continue

        text = outage_message_text(info, lang, currencies, channels, custom_texts)
        tags = info.get("tags", [])
        if tags:
            text += f"\n\n📌 **cc:** {' '.join(escape_md(t) for t in tags)}"

        try:
            msg, used_thread_id, fell_back = await send_with_thread_fallback(chat_id, thread_id, text)
            seen_targets.add((chat_id, thread_id))
            seen_targets.add((chat_id, used_thread_id))
            sent.append({
                "chat_key": cid_str, "chat_id": chat_id, "thread_id": used_thread_id, "message_id": msg.message_id,
                "lang": lang, "name": name, "pairs": {c: list(channels) for c in chat_curs}
            })
            if fell_back:
                warnings.append(f"• `{cid_str}` ({escape_md(name)}): ветка недоступна, сообщение ушло в General")
        except Exception as e:
            log_error(f"[send_outage] {cid_str} ({name}): {e}")
            failed.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(str(e))}")
        await asyncio.sleep(0.05)  # небольшая пауза, чтобы не упереться в лимиты Telegram при массовой рассылке

    now_local = datetime.now(timezone.utc).astimezone(LOCAL_TZ)
    label = f"Сбой на площадке · {now_local.strftime('%d.%m %H:%M')}"
    icons = channel_icons(channels)

    if sent:
        data = load_data()  # свежие данные: пока шла рассылка, файл мог измениться
        incident_id = data.get("next_incident_id", 1)
        data["next_incident_id"] = incident_id + 1
        if custom_texts:
            text_ru, text_en = escape_md(custom_texts["RU"]), escape_md(custom_texts["EN"])
        else:
            text_ru = render_outage_alert("RU", currencies, channels, False)
            text_en = render_outage_alert("EN", currencies, channels, False)
        data["active_incidents"].append({
            "id": incident_id,
            "kind": "outage",
            "fingerprint": fingerprint,
            "traffic_stopped": d.get("out_traffic") if custom_texts else True,
            "currency": ", ".join(currencies),
            "currencies": currencies,
            "provider": "",
            "label": label,
            "channels": list(channels),
            "created_at": now_iso(),
            "notified_names": [m["name"] for m in sent],
            "type_label": "🛠 Сбой на площадке · " + ("свой текст" if custom_texts else "стандартный текст"),
            "text_ru": text_ru,
            "text_en": text_en,
            "messages": sent
        })
        save_data(data)
        report = (f"✅ **{escape_md(label)}**: оповещено {len(sent)} чат(ов).\n"
                  f"Валюты: {', '.join(currencies)} · каналы: {icons}")
    else:
        report = f"❌ **{escape_md(label)}**: не отправлено ни в один чат - просадка не создана."

    if warnings:
        report += f"\n\n⚠️ **Автоматически перенаправлено в General ({len(warnings)}):**\n" + "\n".join(warnings)
    if failed:
        report += f"\n\n❌ **Не отправлено в {len(failed)} чат(ов):**\n" + "\n".join(failed)

    await send_report(target_msg, progress_msg, report)


@dp.callback_query(OutageState.confirming, F.data.in_({"outsend", "outsend_stop", "outsend_info"}))
async def outage_send(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("out_selected_chat_ids"):  # быстрый двойной тап: первое нажатие уже запустило отправку
        return await callback.answer("Уже отправляется")
    if callback.data in ("outsend_stop", "outsend_info"):
        d["out_traffic"] = callback.data == "outsend_stop"
    await state.clear()
    await callback.answer()
    try:
        await callback.message.edit_text(f"⏳ Отправляю в {len(d['out_selected_chat_ids'])} чат(ов)...")
    except Exception:
        pass
    await send_outage(callback.message, d)


# ---------- восстановление сбоя на площадке: по валютам и каналам ----------
def outage_active_currencies(incident: dict, selected_ids=None) -> list:
    return pairs_keys(incident, selected_ids, incident.get("currencies"))


def outage_active_channels(incident: dict, selected_ids, currencies) -> list:
    found = set()
    for m in incident.get("messages", []):
        cid = str(m.get("chat_key", m.get("chat_id")))
        if cid not in selected_ids:
            continue
        for cur, chs in (m.get("pairs") or {}).items():
            if cur in currencies:
                found.update(chs)
    return normalize_channels(found)


def outage_currency_counts(incident: dict, selected_ids) -> dict:
    counts = {}
    for m in incident.get("messages", []):
        cid = str(m.get("chat_key", m.get("chat_id")))
        if cid not in selected_ids:
            continue
        for cur in (m.get("pairs") or {}):
            counts[cur] = counts.get(cur, 0) + 1
    return counts


def build_outage_resolve_currency_keyboard(available: list, selected: list, counts: dict):
    sel = set(selected)
    btns = [InlineKeyboardButton(text=f"{'✅' if c in sel else '❌'} {c} ({counts.get(c, 0)})", callback_data=f"outrcurtg_{c}")
            for c in available]
    rows = _grid3(btns)
    rows.append([InlineKeyboardButton(text="➡️ ДАЛЕЕ", callback_data="outrcur_done")])
    rows.append([InlineKeyboardButton(text="✅ Всё восстановилось (все валюты и каналы)", callback_data="outrcur_all")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_outage_resolve_channels_keyboard(available: list, selected: list):
    sel = set(normalize_channels(selected))
    rows = [[InlineKeyboardButton(text=f"{'✅' if ch in sel else '❌'} {CHANNEL_BUTTON_LABELS[ch]}", callback_data=f"outrchtg_{ch}")]
            for ch in available]
    rows.append([InlineKeyboardButton(text="➡️ ПОДТВЕРДИТЬ ВЫБРАННОЕ", callback_data="outrchan_done")])
    if len(available) > 1:
        rows.append([InlineKeyboardButton(text="✅ Оба канала (сразу)", callback_data="outrchan_both")])
    rows.append(cancel_button_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def start_outage_resolve(callback: types.CallbackQuery, state: FSMContext, incident: dict, selected_ids: list):
    avail = outage_active_currencies(incident, selected_ids)
    if not avail:
        await state.clear()
        return await callback.message.edit_text("ℹ️ В выбранных чатах уже нет активных ограничений.")

    await state.update_data(or_available_currencies=avail, or_selected_currencies=[], or_selected_channels=[])
    if len(avail) == 1:
        # валюта одна - спрашивать нечего
        await state.update_data(or_selected_currencies=avail)
        return await outage_resolve_after_currencies(callback, state, incident, selected_ids, avail)

    await state.set_state(ResolveState.selecting_outage_currencies)
    counts = outage_currency_counts(incident, selected_ids)
    await callback.message.edit_text(
        "Какие валюты восстановились? Отметьте то, что реально заработало (или нажмите «Всё восстановилось»). "
        "В скобках - сколько выбранных мерчантов ещё ограничено:",
        reply_markup=build_outage_resolve_currency_keyboard(avail, [], counts)
    )


async def outage_resolve_after_currencies(callback, state, incident, selected_ids, currencies):
    chans = outage_active_channels(incident, selected_ids, currencies)
    if len(chans) <= 1:
        # активен один канал - спрашивать нечего
        return await run_outage_resolve(callback, state, currencies, chans)
    await state.update_data(or_available_channels=chans, or_selected_channels=[])
    await state.set_state(ResolveState.selecting_outage_channels)
    await callback.message.edit_text(
        f"Валюты: **{', '.join(currencies)}**.\nПо каким каналам восстановилась работа? (применится ко всем отмеченным валютам)",
        parse_mode="Markdown",
        reply_markup=build_outage_resolve_channels_keyboard(chans, [])
    )


def _find_incident(data: dict, inc_id: int):
    return next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)


@dp.callback_query(ResolveState.selecting_outage_currencies, F.data.startswith("outrcurtg_"))
async def outage_resolve_toggle_currency(callback: types.CallbackQuery, state: FSMContext):
    cur = callback.data[len("outrcurtg_"):]
    d = await state.get_data()
    avail = d["or_available_currencies"]
    if cur not in avail:
        return await callback.answer()
    selected = list(d["or_selected_currencies"])
    if cur in selected:
        selected.remove(cur)
    else:
        selected.append(cur)
    selected = [c for c in avail if c in selected]
    await state.update_data(or_selected_currencies=selected)
    incident = _find_incident(load_data(), d["resolve_inc_id"])
    counts = outage_currency_counts(incident, [str(x) for x in d["selected_resolve_ids"]]) if incident else {}
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_outage_resolve_currency_keyboard(avail, selected, counts))


@dp.callback_query(ResolveState.selecting_outage_currencies, F.data == "outrcur_done")
async def outage_resolve_currencies_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    selected = d["or_selected_currencies"]
    if not selected:
        return await callback.answer("⚠️ Отметьте хотя бы одну восстановившуюся валюту!", show_alert=True)
    incident = _find_incident(load_data(), d["resolve_inc_id"])
    if not incident:
        await state.clear()
        return await callback.message.edit_text("❌ Ошибка: Инцидент уже закрыт.")
    await callback.answer()
    await outage_resolve_after_currencies(callback, state, incident, [str(x) for x in d["selected_resolve_ids"]], selected)


@dp.callback_query(ResolveState.selecting_outage_currencies, F.data == "outrcur_all")
async def outage_resolve_all(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await callback.answer()
    await run_outage_resolve(callback, state, d["or_available_currencies"], list(CHANNEL_ORDER))


@dp.callback_query(ResolveState.selecting_outage_channels, F.data.startswith("outrchtg_"))
async def outage_resolve_toggle_channel(callback: types.CallbackQuery, state: FSMContext):
    ch = callback.data[len("outrchtg_"):]
    d = await state.get_data()
    avail = normalize_channels(d["or_available_channels"])
    if ch not in avail:
        return await callback.answer()
    selected = normalize_channels(d.get("or_selected_channels", []))
    if ch in selected:
        selected.remove(ch)
    else:
        selected.append(ch)
    selected = normalize_channels(selected)
    await state.update_data(or_selected_channels=selected)
    await callback.answer()
    await callback.message.edit_reply_markup(reply_markup=build_outage_resolve_channels_keyboard(avail, selected))


@dp.callback_query(ResolveState.selecting_outage_channels, F.data == "outrchan_done")
async def outage_resolve_channels_done(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    selected = normalize_channels(d.get("or_selected_channels", []))
    if not selected:
        return await callback.answer("⚠️ Отметьте хотя бы один восстановившийся канал!", show_alert=True)
    await callback.answer()
    await run_outage_resolve(callback, state, d["or_selected_currencies"], selected)


@dp.callback_query(ResolveState.selecting_outage_channels, F.data == "outrchan_both")
async def outage_resolve_channels_both(callback: types.CallbackQuery, state: FSMContext):
    d = await state.get_data()
    await callback.answer()
    await run_outage_resolve(callback, state, d["or_selected_currencies"], list(CHANNEL_ORDER))


async def run_outage_resolve(callback: types.CallbackQuery, state: FSMContext, restored_currencies: list, restored_channels: list,
                             traffic=None):
    d = await state.get_data()
    key = ("resolve", d.get("resolve_inc_id"))
    if not try_lock(key):
        return await callback.answer("⏳ Восстановление уже отправляется, подождите.", show_alert=True)
    try:
        return await _run_outage_resolve(callback, state, restored_currencies, restored_channels, traffic)
    finally:
        unlock(key)


async def _run_outage_resolve(callback: types.CallbackQuery, state: FSMContext, restored_currencies: list, restored_channels: list,
                              traffic=None):
    """Отправляет восстановление по выбранным валютам и каналам. Мерчант получает ОДНО сообщение только про то,
    что у него реально восстановилось; остальное остаётся в просадке. Просадка закрывается, когда ограничений не осталось."""
    d = await state.get_data()
    inc_id = d["resolve_inc_id"]
    selected_ids = [str(x) for x in d["selected_resolve_ids"]]
    restored_currencies = list(restored_currencies)
    restored_channels = normalize_channels(restored_channels)

    data = load_data()
    incident = _find_incident(data, inc_id)
    if not incident or not incident.get("messages"):
        await state.clear()
        return await callback.message.edit_text("❌ Ошибка: Инцидент уже закрыт.")

    if traffic is None:
        traffic = incident_traffic_stopped(incident)
        if traffic is None:
            return await ask_traffic(callback, state, incident, "outage", restored_currencies, restored_channels)

    await show_resolve_progress(callback, incident, selected_ids)
    resolved_count = partial_count = skipped_count = 0
    failed, warnings, remaining_messages = [], [], []

    for item in incident["messages"]:
        cid_str = str(item.get("chat_key", item["chat_id"]))
        if cid_str not in selected_ids:
            remaining_messages.append(item)
            continue

        pairs = {c: normalize_channels(chs) for c, chs in (item.get("pairs") or {}).items()}
        restored_pairs, new_pairs = {}, {}
        for cur, chs in pairs.items():
            if cur in restored_currencies:
                r = [ch for ch in chs if ch in restored_channels]
                rest = [ch for ch in chs if ch not in restored_channels]
            else:
                r, rest = [], chs
            if r:
                restored_pairs[cur] = r
            if rest:
                new_pairs[cur] = rest

        if not restored_pairs:
            skipped_count += 1
            remaining_messages.append(item)
            continue

        lang = item.get("lang", "RU")
        name = item.get("name") or data.get("chats", {}).get(cid_str, {}).get("name", cid_str)
        tags = data.get("chats", {}).get(cid_str, {}).get("tags", [])
        chat_id = item.get("chat_id")
        thread_id = item.get("thread_id")
        if not chat_id:
            chat_id, thread_id = parse_chat_id(cid_str)

        text = render_outage_resolve(lang, restored_pairs, new_pairs, traffic_stopped=traffic)
        if tags:
            text += f"\n\n📌 **cc:** {' '.join(escape_md(t) for t in tags)}"

        sent_ok = False
        fell_back = False
        try:
            _, _, fell_back = await send_with_thread_fallback(chat_id, thread_id, text, reply_to_message_id=item["message_id"])
            sent_ok = True
        except Exception as e:
            log_error(f"[outage resolve reply] {cid_str} ({name}): {e}")
            try:
                _, _, fell_back = await send_with_thread_fallback(chat_id, thread_id, text)
                sent_ok = True
            except Exception as ex:
                log_error(f"[outage resolve plain] {cid_str} ({name}): {ex}")
                failed.append(f"• `{cid_str}` ({escape_md(name)}): {escape_md(str(ex))}")

        if not sent_ok:
            remaining_messages.append(item)  # не отправилось - оставляем как было
            continue

        resolved_count += 1
        if fell_back:
            warnings.append(f"• `{cid_str}` ({escape_md(name)}): ветка недоступна, ушло в General")
        if new_pairs:
            item["pairs"] = new_pairs
            remaining_messages.append(item)
            partial_count += 1
        await asyncio.sleep(0.05)

    head = f"**🛠 {escape_md(incident.get('label') or 'Сбой на площадке')}**"
    if remaining_messages:
        incident["messages"] = remaining_messages
        active = outage_active_currencies(incident)
        incident["currency"] = ", ".join(active)
        status = f"🟢 Восстановление по {head} зафиксировано в {resolved_count} чат(ах)."
        if partial_count:
            status += f"\n📌 Из них частично (часть валют/каналов ещё ограничена): **{partial_count}**."
        if skipped_count:
            status += f"\nℹ️ Не затронуты выбранным и остались как были: **{skipped_count}**."
        status += f"\n⚠️ Осталось чатов в этой просадке: **{len(remaining_messages)}**."
        if active:
            parts = []
            for cur in active:
                chans = set()
                for m in remaining_messages:
                    chans.update((m.get("pairs") or {}).get(cur, []))
                parts.append(f"{cur} {channel_icons(chans)}")
            status += "\nАктивно: " + ", ".join(parts)
    else:
        data["active_incidents"] = [x for x in data["active_incidents"] if x["id"] != inc_id]
        status = f"🟢 {head} полностью закрыта!"

    if failed:
        status += f"\n\n❌ **Не удалось отправить восстановление в {len(failed)} чат(ов):**\n" + "\n".join(failed)
    if warnings:
        status += f"\n\n⚠️ **Автоматически перенаправлено в General ({len(warnings)}):**\n" + "\n".join(warnings)

    commit_incident_state(inc_id, incident, closed=not remaining_messages, extra={"traffic_stopped": traffic})
    await state.clear()

    for chunk_start in range(0, len(status), 3500):
        if chunk_start == 0:
            await callback.message.edit_text(status[:3500], parse_mode="Markdown")
        else:
            await callback.message.answer(status[chunk_start:chunk_start + 3500], parse_mode="Markdown")


# ------------------- ХЕНДЛЕР 3: ПОКАЗАТЬ ИМЕЮЩИЕСЯ ПРОСАДКИ -------------------
# Просадки одной валюты (хоть десять оповещений по разным мерчантам) показываются ОДНОЙ строкой.
# Сами записи остаются отдельными (у каждой свой текст/каналы/тип, на них завязано восстановление),
# а на экране они собираются в сводку по валюте.
GEO_LIST_LIMIT = 30  # сколько имён показывать в одной строке сводки, дальше "и ещё N"


def short_since(iso) -> str:
    """'08:02' если сегодня, иначе '19.10 08:02'. Пусто, если время неизвестно (старая просадка)."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso).astimezone(LOCAL_TZ)
    except Exception:
        return ""
    today = datetime.now(timezone.utc).astimezone(LOCAL_TZ).date()
    return dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%d.%m %H:%M")


def group_active_incidents(active: list):
    """({валюта: [просадки по возрастанию id]}, [сбои на площадке])."""
    geos, outages = {}, []
    for inc in active:
        if inc.get("kind") == "outage":
            outages.append(inc)
        else:
            geos.setdefault(inc.get("currency") or "?", []).append(inc)
    for incs in geos.values():
        incs.sort(key=lambda x: x["id"])
    return geos, outages


def _merge_traffic(a, b):
    """Просили ли остановить трафик, если мерчант в нескольких оповещениях: да > неизвестно > нет."""
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


def geo_merchants(incs: list, chats: dict) -> dict:
    """Мерчанты валюты из ВСЕХ её активных оповещений: {chat_key: {name, traffic, channels, methods}}."""
    out = {}
    for inc in incs:
        traffic = incident_traffic_stopped(inc)
        for m in inc.get("messages", []):
            key = str(m.get("chat_key", m.get("chat_id")))
            name = m.get("name") or chats.get(key, {}).get("name", key)
            if key not in out:
                out[key] = {"name": name, "traffic": traffic, "channels": set(), "methods": []}
            else:
                out[key]["traffic"] = _merge_traffic(out[key]["traffic"], traffic)
            rec = out[key]
            pairs = m.get("pairs") or {}
            if pairs:
                for method, chs in pairs.items():
                    if method not in rec["methods"]:
                        rec["methods"].append(method)
                    rec["channels"].update(chs)
            else:
                rec["channels"].update(m.get("channels") or inc.get("channels") or [])
    return out


def _merchant_label(rec: dict) -> str:
    """'Имя', 'Имя 📥' (ограничен только один канал), 'Имя (InstaPay)' (методы EGP)."""
    label = escape_md(rec["name"])
    if rec["methods"]:
        label += f" ({escape_md(', '.join(rec['methods']))})"
    chans = normalize_channels(rec["channels"])
    if len(chans) == 1:
        label += f" {channel_icons(chans)}"
    return label


def _cut_names(items: list) -> str:
    shown = ", ".join(items[:GEO_LIST_LIMIT])
    return shown + (f" и ещё {len(items) - GEO_LIST_LIMIT}" if len(items) > GEO_LIST_LIMIT else "")


def _traffic_counts(merch: dict):
    recs = list(merch.values())
    return (sum(1 for r in recs if r["traffic"] is True),
            sum(1 for r in recs if r["traffic"] is False),
            sum(1 for r in recs if r["traffic"] is None))


def outages_for_currency(cur: str, outages: list) -> list:
    """Сбои на площадке, которые затрагивают эту валюту."""
    return [o for o in (outages or []) if any(cur in (m.get("pairs") or {}) for m in o.get("messages", []))]


def outage_merchants_for(cur: str, outages: list, chats: dict) -> dict:
    """Мерчанты, которых по валюте оповестили через «Сбой на площадке»: {chat_key: {name, traffic}}."""
    out = {}
    for o in outages or []:
        traffic = incident_traffic_stopped(o)
        for m in o.get("messages", []):
            if cur in (m.get("pairs") or {}):
                key = str(m.get("chat_key", m.get("chat_id")))
                name = m.get("name") or chats.get(key, {}).get("name", key)
                if key in out:
                    out[key]["traffic"] = _merge_traffic(out[key]["traffic"], traffic)
                else:
                    out[key] = {"name": name, "traffic": traffic}
    return out


def geo_all_merchants(cur: str, incs: list, outages: list, chats: dict) -> dict:
    """Все затронутые мерчанты валюты: из обычных оповещений и из сбоя на площадке. 'src' - откуда мерчант."""
    merch = geo_merchants(incs, chats)
    for r in merch.values():
        r["src"] = {"plain"}
    for key, rec in outage_merchants_for(cur, outages, chats).items():
        if key in merch:
            merch[key]["traffic"] = _merge_traffic(merch[key]["traffic"], rec["traffic"])
            merch[key]["src"].add("outage")
        else:
            merch[key] = {"name": rec["name"], "traffic": rec["traffic"], "channels": set(), "methods": [], "src": {"outage"}}
    return merch


def build_incidents_overview(data: dict):
    """Главный экран: одна строка на валюту + отдельные строки для сбоев на площадке. None - просадок нет."""
    active = data.get("active_incidents", [])
    if not active:
        return None
    chats = data.get("chats", {})
    geos, outages = group_active_incidents(active)

    text = "🔴 **Активные просадки:**\n\n"
    buttons = []
    for cur in sorted(geos, key=lambda c: geos[c][0]["id"]):
        incs = geos[cur]
        outs = outages_for_currency(cur, outages)
        merch = geo_all_merchants(cur, incs, outs, chats)
        stop, nostop, unknown = _traffic_counts(merch)
        parts = [f"**{len(merch)}** мерч."]
        if stop:
            parts.append(f"🛑 {stop}")
        if nostop:
            parts.append(f"⚠️ {nostop}")
        if unknown:
            parts.append(f"❔ {unknown}")
        parts.append(f"оповещений: {len(incs) + len(outs)}")
        since = short_since(min((i.get("created_at") for i in list(incs) + outs if i.get("created_at")), default=None))
        if since:
            parts.append(f"с {since}")
        icons = channel_icons(set().union(*[set(active_channels(i)) for i in incs]))
        icons_part = f" {icons}" if icons else ""
        text += f"• **{escape_md(cur)}**{icons_part} — " + " · ".join(parts) + "\n"
        buttons.append([InlineKeyboardButton(text=f"🔍 {cur} · {len(merch)} мерч.", callback_data=f"geo_{cur}")])

    for inc in outages:
        label = inc.get("label") or "Сбой на площадке"
        icons = channel_icons(active_channels(inc))
        icons_part = f"{icons} " if icons else ""
        text += (f"• `id {inc['id']}` 🛠 {icons_part}**{escape_md(incident_currency_label(inc))}** ({escape_md(label)}) — "
                 f"активна в {len(inc.get('messages', []))} чат(ах)\n")
        buttons.append([
            InlineKeyboardButton(text=f"🔍 Подробнее id {inc['id']}", callback_data=f"incdetails_{inc['id']}"),
            InlineKeyboardButton(text=f"🗑 Удалить id {inc['id']}", callback_data=f"silentremove_{inc['id']}")
        ])

    text += "\n🛑 - просили остановить трафик · ⚠️ - НЕ просили · ❔ - свой текст, стоп не отмечен"
    if geos:
        text += "\nНажмите на валюту, чтобы увидеть, кто в просадке и кого не стопнули."
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


def build_geo_summary(cur: str, incs: list, chats: dict, outages: list = None) -> str:
    """Сводка по валюте: кого просили остановить трафик, кого НЕ просили, у кого стоп не отмечен, кого не оповещали."""
    outs = outages_for_currency(cur, outages)
    merch = geo_all_merchants(cur, incs, outs, chats)
    stop, nostop, unknown = _traffic_counts(merch)
    since = short_since(min((i.get("created_at") for i in list(incs) + outs if i.get("created_at")), default=None))
    head = f"Затронуто: **{len(merch)}** мерч. · оповещений: **{len(incs) + len(outs)}**" + (f" · с {since}" if since else "")
    lines = [f"🔍 **{escape_md(cur)} - сводка**", "", head, ""]

    def names(flag):
        return sorted((_merchant_label(r) + (" 🛠" if r["src"] == {"outage"} else "")
                       for r in merch.values() if r["traffic"] is flag), key=str.casefold)

    if stop:
        lines.append(f"🛑 **Просили остановить трафик ({stop}):** {_cut_names(names(True))}")
    if nostop:
        lines.append(f"⚠️ **НЕ просили остановить трафик ({nostop}):** {_cut_names(names(False))}")
    if unknown:
        lines.append(f"❔ **Свой текст, стоп не отмечен ({unknown}):** {_cut_names(names(None))}")

    silent = sorted((escape_md(info.get("name", k)) for k, info in chats.items()
                     if cur in info.get("currencies", []) and info.get("is_active", True)
                     and k not in merch), key=str.casefold)
    if silent:
        lines.append(f"⚪ **Не оповещены по {escape_md(cur)} ({len(silent)}):** {_cut_names(silent)}")
    elif any(cur in info.get("currencies", []) for info in chats.values()):
        lines.append(f"✅ Все мерчанты по {escape_md(cur)} оповещены")
    lines.append("")
    if any(r["src"] == {"outage"} for r in merch.values()):
        lines.append("🛠 - оповещён только через «Сбой на площадке»")
    unk_ids = sorted({i["id"] for i in list(incs) + outs if incident_traffic_stopped(i) is None})
    if unknown and unk_ids:
        lines.append("Отметить вручную: " + ", ".join(f"`/set_stop {i} да|нет`" for i in unk_ids))
    lines.append("Подробности и удаление отдельных оповещений - кнопка «Оповещения».")
    return "\n".join(lines)


def build_geo_alerts(cur: str, incs: list):
    """Подэкран: список оповещений валюты с кнопками 'Подробнее' / 'Удалить'."""
    shown = incs[-45:]  # у Telegram лимит кнопок на сообщение
    lines = [f"📋 **{escape_md(cur)} - оповещения ({len(incs)})**", ""]
    buttons = []
    for inc in shown:
        ts = incident_traffic_stopped(inc)
        mark = {True: "🛑", False: "⚠️", None: "❔"}[ts]
        icons = channel_icons(active_channels(inc))
        since = short_since(inc.get("created_at"))
        label = inc.get("label") or inc.get("provider") or "без названия"
        lines.append(f"• `id {inc['id']}` {mark} {icons + ' ' if icons else ''}{escape_md(label)} - {len(inc.get('messages', []))} чат(ах)"
                     + (f" · {since}" if since else ""))
        buttons.append([
            InlineKeyboardButton(text=f"🔍 id {inc['id']}", callback_data=f"incdetails_{inc['id']}"),
            InlineKeyboardButton(text=f"🗑 id {inc['id']}", callback_data=f"silentremove_{inc['id']}")
        ])
    if len(incs) > len(shown):
        lines.append(f"\n(показаны последние {len(shown)})")
    buttons.append([InlineKeyboardButton(text="⬅️ К сводке", callback_data=f"geo_{cur}"),
                    InlineKeyboardButton(text="⬅️ К списку", callback_data="geoback")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def _show_screen(callback: types.CallbackQuery, text: str, kb):
    """Меняет текущее окно на новый экран (без нового сообщения); если не вышло - присылает новым."""
    for kwargs in ({"parse_mode": "Markdown"}, {}):
        try:
            return await callback.message.edit_text(text, reply_markup=kb, **kwargs)
        except Exception:
            continue
    await callback.message.answer(text, reply_markup=kb)


@dp.message(F.text == "📊 Показать имеющиеся просадки", F.chat.type == "private")
async def show_incidents(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")

    view = build_incidents_overview(load_data())
    if not view:
        return await message.answer("🟢 **Все системы работают штатно.** Активных просадок нет.", parse_mode="Markdown")

    text, kb = view
    await message.answer(text, reply_markup=kb, parse_mode="Markdown")


@dp.callback_query(F.data == "geoback")
async def geo_back(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return await callback.answer("🛑 Нет доступа", show_alert=True)
    view = build_incidents_overview(load_data())
    await callback.answer()
    if not view:
        return await _show_screen(callback, "🟢 **Все системы работают штатно.** Активных просадок нет.", None)
    await _show_screen(callback, *view)


@dp.callback_query(F.data.startswith("geo_"))
async def show_geo_summary(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return await callback.answer("🛑 Нет доступа", show_alert=True)
    cur = callback.data[len("geo_"):]
    data = load_data()
    geos, outages = group_active_incidents(data.get("active_incidents", []))
    incs = geos.get(cur)
    if not incs:
        return await callback.answer("Уже закрыта или не найдена", show_alert=True)
    await callback.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📋 Оповещения ({len(incs)})", callback_data=f"geoalerts_{cur}")],
        [InlineKeyboardButton(text="⬅️ К списку", callback_data="geoback")]
    ])
    await _show_screen(callback, build_geo_summary(cur, incs, data.get("chats", {}), outages), kb)


@dp.callback_query(F.data.startswith("geoalerts_"))
async def show_geo_alerts(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return await callback.answer("🛑 Нет доступа", show_alert=True)
    cur = callback.data[len("geoalerts_"):]
    geos, _ = group_active_incidents(load_data().get("active_incidents", []))
    incs = geos.get(cur)
    if not incs:
        return await callback.answer("Уже закрыта или не найдена", show_alert=True)
    await callback.answer()
    await _show_screen(callback, *build_geo_alerts(cur, incs))


@dp.callback_query(F.data.startswith("incdetails_"))
async def show_incident_details(callback: types.CallbackQuery):
    """Показывает подробности инцидента: название, валюту, что видят мерчанты, тип оповещения и сам текст."""
    if not is_authorized(callback.from_user.id):
        return await callback.answer("🛑 Нет доступа", show_alert=True)

    inc_id = int(callback.data.split("_")[1])
    data = load_data()
    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident:
        return await callback.answer("Уже закрыт или не найден", show_alert=True)

    await callback.answer()

    details = build_incident_details(incident, data.get("chats", {}))

    for chunk_start in range(0, len(details), 3500):
        chunk = details[chunk_start:chunk_start + 3500]
        try:
            await callback.message.answer(chunk, parse_mode="Markdown")
        except Exception:
            # если разметка сломалась (например, из-за разрезания длинного текста) - отправляем без форматирования
            await callback.message.answer(chunk)


@dp.callback_query(F.data.startswith("silentremove_"))
async def silent_remove_incident(callback: types.CallbackQuery):
    """Убирает инцидент целиком из active_incidents БЕЗ отправки сообщения о восстановлении -
    для случаев, когда мерчантов уже оповестили по другому каналу, но фиксировать это в боте не нужно."""
    if not is_authorized(callback.from_user.id):
        return await callback.answer("🛑 Нет доступа", show_alert=True)

    inc_id = int(callback.data.split("_")[1])
    data = load_data()
    incident = next((x for x in data.get("active_incidents", []) if x["id"] == inc_id), None)

    if not incident:
        return await callback.answer("Уже закрыт или не найден", show_alert=True)

    data["active_incidents"] = [x for x in data["active_incidents"] if x["id"] != inc_id]
    save_data(data)

    await callback.answer("Удалено без уведомления чатов")
    await callback.message.edit_text(
        f"🗑 Просадка **{escape_md(incident_currency_label(incident))} ({escape_md(incident.get('label') or incident.get('provider') or 'без названия')})** удалена из списка активных.\n"
        f"Сообщения о восстановлении никуда не отправлялись.",
        parse_mode="Markdown"
    )


# ------------------- АВТО-СИНХРОНИЗАЦИЯ ВАЛЮТ ИЗ МОНИТОРИНГА -------------------
# Закрытый Telegram-канал, куда скрипт таблицы мониторинга кладёт и закрепляет файл gambet_sync.json
SYNC_CHAT_ID = (os.getenv("SYNC_CHAT_ID") or "").strip()
try:
    SYNC_INTERVAL_SEC = max(60, int(os.getenv("SYNC_INTERVAL_SEC", "300")))
except ValueError:
    SYNC_INTERVAL_SEC = 300
SYNC_DONE_LIMIT = 5000  # сколько обработанных событий помнить


def norm_merchant_name(name: str) -> str:
    """'Some.Bet ' -> 'somebet', 'Merchant Name @support' -> 'merchantname':
    сравниваем без регистра, пробелов, знаков и приклеенных к названию @тегов."""
    return re.sub(r"[^0-9a-zа-яё]+", "", re.sub(r"@\w+", "", name or "").casefold())


def find_chats_for_merchant(data: dict, dwh_name: str) -> list:
    """Чаты бота для мерчанта из базы: сначала ручная привязка (/link_merchant), потом совпадение по названию."""
    n = norm_merchant_name(dwh_name)
    if not n:
        return []
    linked = [k for k in data.get("merchant_aliases", {}).get(n, []) if k in data.get("chats", {})]
    if linked:
        return linked
    return [k for k, info in data.get("chats", {}).items() if norm_merchant_name(info.get("name")) == n]


_SYNC_FILE_CACHE = {"at": 0.0, "msg_id": None, "payload": None}


async def fetch_sync_payload(max_age_sec: float = 120) -> dict:
    """Читает закреплённый в канале синхронизации файл gambet_sync.json (его публикует скрипт таблицы мониторинга).
    Файл скачивается заново, только если закреплено новое сообщение. Ошибка -> исключение."""
    if not SYNC_CHAT_ID:
        raise RuntimeError("в .env бота нет SYNC_CHAT_ID")
    now = asyncio.get_running_loop().time()
    cache = _SYNC_FILE_CACHE
    if cache["payload"] is not None and now - cache["at"] < max_age_sec:
        return cache["payload"]
    chat = await bot.get_chat(int(SYNC_CHAT_ID))
    pinned = getattr(chat, "pinned_message", None)
    if not pinned or not pinned.document:
        raise RuntimeError("в канале синхронизации нет закреплённого файла (запустите setupSync в скрипте таблицы)")
    if pinned.message_id != cache["msg_id"] or cache["payload"] is None:
        tg_file = await bot.get_file(pinned.document.file_id)
        buf = await bot.download_file(tg_file.file_path)
        payload = json.loads(buf.read().decode("utf-8"))
        cache.update(msg_id=pinned.message_id, payload=payload)
    cache["at"] = now
    return cache["payload"]


async def fetch_sync_items() -> list:
    return (await fetch_sync_payload()).get("events", [])


async def notify_operators(text: str, kb=None):
    """Без Markdown: в названиях мерчантов бывают символы, которые ломают разметку."""
    for uid in load_data().get("authorized_users", []):
        try:
            await bot.send_message(uid, text, reply_markup=kb)
        except Exception as e:
            log_error(f"[currency_sync notify] {uid}: {e}")
        await asyncio.sleep(0.05)


async def run_currency_sync() -> dict:
    """Один проход синхронизации. Возвращает счётчики для /sync_now."""
    items = await fetch_sync_items()  # сеть - ДО чтения файла, чтобы между load и save не было ожиданий

    data = load_data()
    first_run = "sync_done" not in data
    done_list = list(data.get("sync_done", []))
    done = set(done_list)
    added, unmatched, skipped = [], [], 0

    for it in items:
        iid = str(it.get("id") or "")
        if not iid or iid in done:
            continue
        done.add(iid)
        done_list.append(iid)
        if first_run:
            continue  # первый запуск: всё, что уже было в таблице, считаем историей и молча пропускаем

        cur = (it.get("currency") or "").strip().upper()
        name = (it.get("merchant") or "").strip()
        if not CURRENCY_RE.fullmatch(cur) or not name:
            skipped += 1
            continue

        keys = find_chats_for_merchant(data, name)
        if not keys:
            if (name, cur) not in unmatched:
                unmatched.append((name, cur))
            continue
        for k in keys:
            info = data["chats"][k]
            curs = info.setdefault("currencies", [])
            if cur not in curs:
                curs.append(cur)
                added.append((k, info.get("name", k), cur))

    data["sync_done"] = done_list[-SYNC_DONE_LIMIT:]
    save_data(data)

    for k, mname, cur in added:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="↩️ Отменить", callback_data=f"syncundo_{cur}_{k}")
        ]])
        await notify_operators(
            f"🆕 Новая валюта у мерчанта: {mname} → {cur}\n"
            f"По данным мониторинга у мерчанта пошли сделки в {cur}. "
            f"Я добавил {cur} в его чат ({k}) - теперь он будет попадать в оповещения по {cur}.\n"
            f"Если это ошибка - нажмите «Отменить».",
            kb)

    if unmatched:
        # непривязанные события не считаем обработанными, чтобы после /link_merchant они подхватились сами;
        # но напоминаем о каждой паре только один раз (sync_waiting), а не каждые 5 минут
        fresh = load_data()
        drop = {str(it.get("id")) for it in items
                if (str(it.get("merchant") or "").strip(), str(it.get("currency") or "").strip().upper()) in unmatched}
        fresh["sync_done"] = [x for x in fresh.get("sync_done", []) if x not in drop]
        waiting = fresh.setdefault("sync_waiting", {})
        to_notify = [(n, c) for n, c in unmatched if f"{n}|{c}" not in waiting]
        for n, c in to_notify:
            waiting[f"{n}|{c}"] = now_iso()
        save_data(fresh)

        if to_notify:
            lines = "\n".join(f"• {n} → {c}" for n, c in to_notify[:30])
            more = f"\n… и ещё {len(to_notify) - 30}" if len(to_notify) > 30 else ""
            await notify_operators(
                "❔ Новые валюты у мерчантов, которых я не нашёл в боте по названию:\n"
                f"{lines}{more}\n\n"
                "Если мерчант заведён под другим именем, привяжите его один раз:\n"
                "/link_merchant Название из оповещения | chat_id\n"
                "После этого валюта добавится автоматически при следующей проверке (или сразу: /sync_now).\n"
                "Если мерчанта в боте ещё нет - заведите его через /add_chat.")

    return {"added": len(added), "unmatched": len(unmatched), "skipped": skipped, "first_run": first_run}


async def currency_sync_loop():
    if not SYNC_CHAT_ID:
        print("ℹ️ Автодобавление валют выключено: в .env нет SYNC_CHAT_ID")
        return
    print(f"🔄 Автодобавление валют включено, проверка каждые {SYNC_INTERVAL_SEC} сек.")
    while True:
        try:
            await run_currency_sync()
        except Exception as e:
            log_error(f"[currency_sync] {type(e).__name__}: {str(e)[:300]}")
        await asyncio.sleep(SYNC_INTERVAL_SEC)


# ------------------- ПОДСВЕТКА МЕРЧАНТОВ БЕЗ ТРАФИКА ПРИ ОПОВЕЩЕНИИ -------------------
# Из таблицы мониторинга берём, когда у мерчанта последний раз был трафик по валюте. Мерчанты, у которых по выбранной
# валюте нет трафика INACTIVE_DAYS дней и больше, в окне выбора чатов помечаются 💤 и по умолчанию сняты.
try:
    INACTIVE_DAYS = max(1.0, float(os.getenv("INACTIVE_DAYS", "7")))
except ValueError:
    INACTIVE_DAYS = 7.0
_ACTIVITY_CACHE = {"at": 0.0, "value": None}
# если мониторинг давно не запускался (приложение Claude выключено), данные об активности устаревают -
# тогда 💤 не ставим вовсе, чтобы случайно не снять мерчанта, который начал работать уже после последней проверки
try:
    ACTIVITY_MAX_AGE_DAYS = max(1.0, float(os.getenv("ACTIVITY_MAX_AGE_DAYS", "4")))
except ValueError:
    ACTIVITY_MAX_AGE_DAYS = 4.0
ACTIVITY_INFO = {"checked": ""}  # 'dd.mm HH:MM' - на какой момент данные мониторинга, для подсказки оператору
_MSK = timezone(timedelta(hours=3))


def _parse_msk(s):
    try:
        return datetime.strptime(str(s).strip()[:16], "%Y-%m-%d %H:%M").replace(tzinfo=_MSK)
    except Exception:
        return None


async def fetch_activity():
    """{'checked_at': datetime, 'last': {(норм. имя, валюта): datetime}} или None, если данных нет. Кэш 10 минут.
    Любая ошибка -> None: тогда бот работает как раньше, без пометок."""
    if not SYNC_CHAT_ID:
        return None
    now = asyncio.get_running_loop().time()
    if _ACTIVITY_CACHE["value"] is not None and now - _ACTIVITY_CACHE["at"] < 600:
        return _ACTIVITY_CACHE["value"]
    try:
        payload = await fetch_sync_payload(max_age_sec=600)
        checked = _parse_msk(payload.get("checked_at"))
        last = {}
        for it in payload.get("activity", []):
            dt = _parse_msk(it.get("last_seen"))
            key = (norm_merchant_name(it.get("merchant")), (it.get("currency") or "").upper())
            if dt and (key not in last or dt > last[key]):
                last[key] = dt
        if not checked or not last:
            return None
        if (datetime.now(_MSK) - checked).total_seconds() > ACTIVITY_MAX_AGE_DAYS * 86400:
            ACTIVITY_INFO["checked"] = ""
            return None  # данные слишком старые - работаем как раньше, без пометок
        ACTIVITY_INFO["checked"] = checked.strftime("%d.%m %H:%M")
        value = {"checked_at": checked, "last": last}
        _ACTIVITY_CACHE.update(at=now, value=value)
        return value
    except Exception as e:
        log_error(f"[activity] {type(e).__name__}: {str(e)[:200]}")
        return None


def chat_inactivity(activity, data: dict, chat_key: str, info: dict, currency: str):
    """Сколько дней у мерчанта этого чата нет трафика по валюте: число дней, 'never' (за всё время наблюдений не было)
    или None (трафик свежий / данных нет)."""
    if not activity:
        return None
    names = {norm_merchant_name(info.get("name"))}
    for alias, keys in data.get("merchant_aliases", {}).items():
        if chat_key in keys:
            names.add(alias)
    seen = [activity["last"][(n, currency)] for n in names if (n, currency) in activity["last"]]
    if not seen:
        return "never"
    days = (activity["checked_at"] - max(seen)).total_seconds() / 86400
    return days if days >= INACTIVE_DAYS else None


async def mark_inactive_chats(target_chats: dict, currency: str) -> int:
    """Помечает в копии target_chats мерчантов без трафика: info['_inactive']=True, info['_mark']='💤 ...'.
    Возвращает, сколько помечено. Ничего не сохраняет в базу."""
    activity = await fetch_activity()
    if not activity:
        return 0
    data = load_data()
    count = 0
    for cid, info in target_chats.items():
        idle = chat_inactivity(activity, data, cid, info, currency)
        if idle is None:
            continue
        info["_inactive"] = True
        info["_mark"] = (f"💤 нет трафика по {currency} {int(idle)}+ дн." if idle != "never"
                         else f"💤 нет трафика по {currency} давно")
        count += 1
    return count


async def mark_inactive_outage(target_chats: dict, currencies: list) -> int:
    """Для «Сбоя на площадке»: мерчант помечается 💤, если по ВСЕМ его выбранным валютам нет трафика."""
    activity = await fetch_activity()
    if not activity:
        return 0
    data = load_data()
    count = 0
    for cid, info in target_chats.items():
        curs = [c for c in currencies if c in chat_currency_codes(info)]
        if not curs:
            continue
        idle = [c for c in curs if chat_inactivity(activity, data, cid, info, c) is not None]
        if len(idle) == len(curs):
            info["_inactive"] = True
            info["_mark"] = f"💤 нет трафика по {', '.join(curs)} {int(INACTIVE_DAYS)}+ дн."
            count += 1
    return count


@dp.callback_query(F.data.startswith("syncundo_"))
async def sync_undo(callback: types.CallbackQuery):
    if not is_authorized(callback.from_user.id):
        return await callback.answer("🛑 Нет доступа", show_alert=True)
    rest = callback.data[len("syncundo_"):]
    cur, _, chat_key = rest.partition("_")
    data = load_data()
    info = data.get("chats", {}).get(chat_key)
    if not info or cur not in info.get("currencies", []):
        await callback.answer("Уже отменено или чат удалён", show_alert=True)
        return
    if len(info["currencies"]) == 1:
        return await callback.answer("Это единственная валюта мерчанта - уберите вручную через /del_chat", show_alert=True)
    info["currencies"] = [c for c in info["currencies"] if c != cur]
    save_data(data)
    await callback.answer("Отменено")
    try:
        await callback.message.edit_text(callback.message.text + f"\n\n↩️ Отменено: {cur} убрана у {info.get('name', chat_key)}.")
    except Exception:
        pass


def _cmd_lines(text: str, cmd: str) -> list:
    """Команда может прийти пачкой: несколько строк в одном сообщении, каждая со своей /командой или без неё."""
    out = []
    for raw in clean_cmd_text(text).split("\n"):
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("/" + cmd):
            line = line.split(None, 1)[1].strip() if len(line.split(None, 1)) > 1 else ""
        if line:
            out.append(line)
    return out


async def _reply_lines(message: types.Message, lines: list):
    text = "\n".join(lines)
    for i in range(0, len(text), 3500):
        await message.answer(text[i:i + 3500])


@dp.message(Command("add_currency"), F.chat.type == "private")
async def cmd_add_currency(message: types.Message):
    """/add_currency <chat_id> TRY[,AZN] - дописать валюту мерчанту, не перезаводя его. Можно несколько строк сразу."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")
    lines = _cmd_lines(message.text, "add_currency")
    if not lines:
        return await message.answer("⚠️ Формат: /add_currency <chat_id> TRY  (несколько валют: TRY,AZN)\n"
                                    "Можно сразу несколько строк - каждая с новой строки.\nchat_id смотрите в /list_chats.")
    data = load_data()
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            out.append(f"⚠️ Не понял строку: {line[:80]} (нужно: <chat_id> TRY)")
            continue
        chat_key = parts[0].strip()
        curs = [c.strip().upper() for c in parts[1].split(",") if c.strip()]
        bad = [c for c in curs if not CURRENCY_RE.fullmatch(c)]
        if not curs or bad:
            out.append(f"⚠️ {chat_key}: некорректный код валюты {', '.join(bad) or parts[1]} - нужно 3 латинские буквы.")
            continue
        info = data.get("chats", {}).get(chat_key)
        if not info:
            out.append(f"❌ Чат {chat_key} не найден. Посмотрите ключи в /list_chats.")
            continue
        new = [c for c in curs if c not in info.setdefault("currencies", [])]
        info["currencies"].extend(new)
        if new:
            out.append(f"✅ {info.get('name', chat_key)}: добавлено {', '.join(new)} → {', '.join(info['currencies'])}")
        else:
            out.append(f"ℹ️ {info.get('name', chat_key)}: уже есть ({', '.join(info['currencies'])})")
    save_data(data)
    await _reply_lines(message, out)


@dp.message(Command("del_currency"), F.chat.type == "private")
async def cmd_del_currency(message: types.Message):
    """/del_currency <chat_id> TRY - убрать валюту у мерчанта. Можно несколько строк сразу."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")
    lines = _cmd_lines(message.text, "del_currency")
    if not lines:
        return await message.answer("⚠️ Формат: /del_currency <chat_id> TRY")
    data = load_data()
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) != 2:
            out.append(f"⚠️ Не понял строку: {line[:80]} (нужно: <chat_id> TRY)")
            continue
        chat_key, cur = parts[0].strip(), parts[1].strip().upper()
        info = data.get("chats", {}).get(chat_key)
        if not info:
            out.append(f"❌ Чат {chat_key} не найден. Посмотрите ключи в /list_chats.")
        elif cur not in info.get("currencies", []):
            out.append(f"ℹ️ У {info.get('name', chat_key)} нет валюты {cur}.")
        elif len(info["currencies"]) == 1:
            out.append(f"⚠️ {info.get('name', chat_key)}: {cur} - единственная валюта. Если мерчант больше не нужен - /del_chat.")
        else:
            info["currencies"] = [c for c in info["currencies"] if c != cur]
            out.append(f"✅ {info.get('name', chat_key)}: {cur} убрана → {', '.join(info['currencies'])}")
    save_data(data)
    await _reply_lines(message, out)


@dp.message(Command("link_merchant"), F.chat.type == "private")
async def cmd_link_merchant(message: types.Message):
    """/link_merchant Название из базы | chat_id[,chat_id] - если в боте мерчант назван иначе, чем в базе.
    Можно несколько строк сразу."""
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")
    lines = _cmd_lines(message.text, "link_merchant")
    if not lines:
        return await message.answer("⚠️ Формат: /link_merchant Название из оповещения | chat_id\n"
                                    "Пример: /link_merchant Some Merchant | -1001234567890\n"
                                    "Можно сразу несколько строк - каждая с новой строки.")
    data = load_data()
    aliases = data.setdefault("merchant_aliases", {})
    out = []
    for line in lines:
        if "|" not in line:
            out.append(f"⚠️ Не понял строку: {line[:80]} (нужно: Название | chat_id)")
            continue
        dwh_name, _, keys_raw = line.rpartition("|")
        n = norm_merchant_name(dwh_name)
        keys = [k.strip() for k in keys_raw.split(",") if k.strip()]
        missing = [k for k in keys if k not in data.get("chats", {})]
        if not n or not keys or missing:
            out.append(f"❌ «{dwh_name.strip()}»: не нашёл чат(ы) {', '.join(missing) or '—'}. Ключи смотрите в /list_chats.")
            continue
        aliases[n] = keys
        names = ", ".join(data["chats"][k].get("name", k) for k in keys)
        out.append(f"✅ «{dwh_name.strip()}» из базы теперь = {names}")
    # мусорные привязки (например, если несколько команд раньше ушли одним сообщением) - убираем
    for k in [k for k in aliases if len(k) > 60]:
        aliases.pop(k, None)
    save_data(data)
    if any(x.startswith("✅") for x in out):
        out.append("Новые валюты этих мерчантов будут добавляться автоматически. Проверить сейчас: /sync_now")
    await _reply_lines(message, out)


@dp.message(Command("sync_now"), F.chat.type == "private")
async def cmd_sync_now(message: types.Message):
    if not is_authorized(message.from_user.id):
        return await message.answer("🛑 Введите пароль через /start")
    if not SYNC_CHAT_ID:
        return await message.answer("⚠️ Автодобавление выключено: в настройках бота нет SYNC_CHAT_ID.")
    _SYNC_FILE_CACHE["at"] = 0.0  # /sync_now всегда перечитывает закреплённый файл
    try:
        r = await run_currency_sync()
    except Exception as e:
        log_error(f"[sync_now] {e}")
        return await message.answer(f"❌ Не получилось прочитать файл из канала синхронизации: {str(e)[:200]}")
    if r["first_run"]:
        return await message.answer("✅ Связь с каналом синхронизации есть. Первый запуск: всё, что уже было в таблице, считаю историей. "
                                    "Дальше новые валюты будут добавляться автоматически.")
    await message.answer(f"✅ Проверено. Добавлено валют: {r['added']}, мерчантов не нашёл: {r['unmatched']}.")


# ------------------- ЗАПУСК -------------------
# ------------------- КНОПКИ ИЗ УСТАРЕВШИХ ОКОН -------------------
# Регистрируется ПОСЛЕДНИМ: ловит только нажатия, которые не подошли ни одному сценарию (окно уже закрыто,
# диалог завершён другим нажатием, бот перезапускался). Без этого у оператора просто «крутится» кнопка.
@dp.callback_query()
async def stale_button(callback: types.CallbackQuery):
    try:
        await callback.answer("⚠️ Это окно устарело или уже обработано. Начните действие заново из меню.", show_alert=True)
    except Exception:
        pass


async def main():
    await bot.delete_webhook(drop_pending_updates=True)
    asyncio.create_task(currency_sync_loop())  # автодобавление новых валют мерчантам из мониторинга
    print("Старые обновления сброшены. Бот готов к работе!")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
