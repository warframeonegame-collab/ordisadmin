"""Русская локализация данных Warframe.

Названия предметов взяты из официальной русской локализации Digital Extremes
(сгенерировано из публичного API warframestat.us, поле ``name`` при
``?language=ru``). Используется и ботом (cogs/warframe.py), и сайтом
(admin/app.py), чтобы не держать две разные таблицы переводов.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

_DATA_FILE = Path(__file__).with_name("warframe_i18n_ru.json")

# Состояния циклов мира (ключи приходят из API по-английски)
CYCLE_TRANSLATIONS = {
    "day": "День",
    "night": "Ночь",
    "warm": "Тепло",
    "cold": "Холод",
    "fass": "Фэз",
    "vome": "Воум",
}

# Эмоции Цепи Дувири
DUVIRI_STATE_TRANSLATIONS = {
    "anger": "Гнев",
    "joy": "Радость",
    "envy": "Зависть",
    "sorrow": "Печаль",
    "fear": "Страх",
}

PLANET_TRANSLATIONS = {
    "earth": "Земля",
    "venus": "Венера",
    "mercury": "Меркурий",
    "mars": "Марс",
    "phobos": "Фобос",
    "deimos": "Деймос",
    "ceres": "Церера",
    "jupiter": "Юпитер",
    "europa": "Европа",
    "saturn": "Сатурн",
    "uranus": "Уран",
    "neptune": "Нептун",
    "pluto": "Плутон",
    "sedna": "Седна",
    "eris": "Эрида",
    "lua": "Луна",
    "kuva fortress": "Крепость Кувы",
    "void": "Бездна",
}

RELAY_TRANSLATIONS = {
    "larunda": "Ларунда",
    "strata": "Страта",
    "vesper": "Веспер",
    "kronia": "Крония",
    "orcus": "Оркус",
}

# Позиции, которых нет в списке предметов (наборы ресурсов и чертежи),
# а также ручные исправления/алиасы старых названий Баро
BARO_EXTRA_ITEMS = {
    "3x Forma": "3 формы",
    "10k Kuva": "10 000 кувы",
    "50,000 Kuva": "50 000 кувы",
    "30,000 Endo": "30 000 эндо",
    "Relic Pack": "Набор реликвий",
    "Orokin Catalyst Blueprint": "Чертёж: Орокин-катализатор",
    "Orokin Reactor Blueprint": "Чертёж: Орокин-реактор",
    "Exilus Weapon Adapter Blueprint": "Чертёж: Эксилус-адаптер для оружия",
    "Stance Forma Blueprint": "Чертёж: Форма: Стойка",
    "Umbra Forma Blueprint": "Чертёж: Форма: Умбра",
    # Алиасы старых/ошибочных написаний
    "Dakka Prime Set": "Дакра Прайм (набор)",
    "KuvaZarr": "Зарр Кува",
    "Primed Scorch": "Обжиг Прайм",
    "Primed Chamber": "Заряженный патронник",
    "KuvaAyanga": "Аянга Кува",
    "Trio Orbit Ephermera": "Эфемера: Орбитальное трио",
    # Предметы, для которых нет точного совпадения в API
    "Kamas Prime Set": "Кама Прайм (набор)",
    "Strun Vandal": "Стран Вандал",
    "Arcane Phoenix": "Мистический феникс",
    "Tenet Flux": "Потоковая винтовка Догмат",
    "Primary Arcane Adapter": "Адаптер для мистификатора основного оружия",
    "Secondary Arcane Adapter": "Адаптер для мистификатора вторичного оружия",
    "Bishamo Pauldrons Blueprint": "Чертёж: наплечники Бишамо",
    "Bishamo Cuirass Blueprint": "Чертёж: кираса Бишамо",
    "Bishamo Helmet Blueprint": "Чертёж: шлем Бишамо",
    "Bishamo Greaves Blueprint": "Чертёж: поножи Бишамо",
}

TWITCH_DROP_TRANSLATIONS = {
    "TennoCon 2026 Is Live – Watch Now!": "TennoCon 2026 — смотрите прямой эфир!",
    "TennoCon 2026 Merch Available Now!": "Мерч TennoCon 2026 уже доступен!",
    "TennoCon 2026 Darvo Deals": "Предложения Дарво на TennoCon 2026",
    "Watch Now: Official Cosplay Contest": "Смотрите: официальный конкурс косплея",
    "Watch Now: TennoConcert 2026": "Смотрите: TennoConcert 2026",
    "Mesa Heirloom Collection Available Now": "Коллекция Мисы «Наследие» уже доступна",
    "Baro Ki'Teer's Relay Now Open": "Реле Баро Ки'Тира теперь открыто",
    "Mesa Heirloom: Hotfix 43.0.7": "Mesa Heirloom: хотфикс 43.0.7",
    "TennoCon 2026 Is Live": "TennoCon 2026 в прямом эфире",
}

_RELAY_RE = re.compile(r"^\s*(?P<relay>.+?)\s+Relay\s*\((?P<planet>.+?)\)\s*$", re.IGNORECASE)
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")
_EXTRA_ITEMS_LOWER = {key.lower(): value for key, value in BARO_EXTRA_ITEMS.items()}


@lru_cache(maxsize=1)
def _items() -> dict[str, str]:
    try:
        return json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


@lru_cache(maxsize=1)
def _items_lower() -> dict[str, str]:
    return {key.lower(): value for key, value in _items().items()}


def translate_item(name: str | None) -> str:
    """Переводит название предмета Warframe на русский.

    Сначала проверяет ручные исправления и алиасы, затем точное совпадение
    с официальной локализацией, затем регистронезависимое, потом служебные
    варианты (наборы, чертежи). Если перевода нет — возвращает исходное
    название.
    """
    if not name:
        return ""
    name = str(name).strip()
    if not name:
        return ""

    if name in BARO_EXTRA_ITEMS:
        return BARO_EXTRA_ITEMS[name]

    lower_extras = _EXTRA_ITEMS_LOWER
    if name.lower() in lower_extras:
        return lower_extras[name.lower()]

    items = _items()
    if name in items:
        return items[name]

    lower = _items_lower()
    if name.lower() in lower:
        return lower[name.lower()]

    # «Braton Prime Set» -> «Братон Прайм (набор)»
    if name.lower().endswith(" set"):
        base = name[:-4].strip()
        translated = translate_item(base)
        if translated != base:
            return f"{translated} (набор)"

    # «Exilus Weapon Adapter Blueprint» -> «Чертёж: Эксилус-адаптер для оружия»
    if name.lower().endswith(" blueprint"):
        base = name[: -len(" blueprint")].strip()
        translated = translate_item(base)
        if translated != base:
            return f"Чертёж: {translated}"

    return name


def translate_items(names) -> list[str]:
    """Переводит список названий предметов."""
    return [translate_item(name) for name in (names or [])]


def translate_baro_location(location: str | None) -> str:
    """Переводит локацию Баро Ки'Тира: «Kronia Relay (Saturn)» -> «Реле Крония (Сатурн)»."""
    if not location:
        return "Неизвестно"

    location = str(location).strip()
    if not location:
        return "Неизвестно"

    if _CYRILLIC_RE.search(location):
        return location

    match = _RELAY_RE.match(location)
    if match:
        relay_raw = match.group("relay").strip()
        planet_raw = match.group("planet").strip()
        relay = RELAY_TRANSLATIONS.get(relay_raw.lower(), relay_raw)
        planet = PLANET_TRANSLATIONS.get(planet_raw.lower(), planet_raw)
        return f"Реле {relay} ({planet})"

    if location.lower().endswith(" relay"):
        relay_raw = location[: -len(" relay")].strip()
        relay = RELAY_TRANSLATIONS.get(relay_raw.lower(), relay_raw)
        return f"Реле {relay}"

    for planet, planet_ru in PLANET_TRANSLATIONS.items():
        if location.lower() == planet:
            return planet_ru

    return location


def translate_twitch_message(message: str | None) -> str:
    """Переводит заголовок новости Twitch, если для него есть готовый перевод."""
    if not message:
        return ""
    return TWITCH_DROP_TRANSLATIONS.get(message, message)


__all__ = [
    "BARO_EXTRA_ITEMS",
    "CYCLE_TRANSLATIONS",
    "DUVIRI_STATE_TRANSLATIONS",
    "TWITCH_DROP_TRANSLATIONS",
    "translate_baro_location",
    "translate_item",
    "translate_items",
    "translate_twitch_message",
]
