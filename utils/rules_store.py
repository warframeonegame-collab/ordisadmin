"""Правила клана: чтение данных и подготовка текста для Discord.

Общий модуль для бота и админ-панели. Админка после сохранения правил
ставит в очередь команду ``SYNC_RULES_COMMAND``, а бот по ней обновляет
сообщение с правилами в канале и отправляет анонс изменений.

Данные лежат в JSON-файлах каталога ``config.DATA_DIR`` — там же, где их
сохраняет админ-панель, поэтому бот и сайт всегда видят одно и то же.
"""

import json
import os
import re
from html.parser import HTMLParser

import config

# Служебная команда в очереди pending_commands: обновить сообщение с правилами
SYNC_RULES_COMMAND = "__sync_rules__"

# Маркер в footer сообщения с правилами — по нему бот находит своё сообщение
RULES_INFO_MARKER = "ARASAKA_RULES_INFO"

DEFAULT_INACTIVITY = {
    'outside': 'Отсутствует',
    'first': '30 дней',
    'second': '20 дней',
    'third': '14 дней',
}

DEFAULT_LEGEND_NAMES = [
    'Вестник Лотос.',
    'Наблюдатель.',
    'Высшие Тэнно.',
    'Хранитель Додзё',
    'Рекрутер',
    'Архитектор Додзё',
    'Вестник Орокин',
    'Посвященный Тэнно',
    'Отреченный.',
]

# Подписи к легенде (индексы совпадают с rules.html)
LEGEND_LABELS = [
    'Основатель',
    'Со-основатель',
    'Гл. рекрутер',
    'Гл. строитель',
    'Рекрутер',
    'Строитель',
    'Активный участник',
    'Новичок клана',
    'Штрафной ранг',
]


def _read_json(filename, default):
    """Читает JSON из DATA_DIR, при ошибке возвращает default."""
    path = os.path.join(config.DATA_DIR, filename)
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return default


def load_rules_data():
    """Возвращает все данные страницы правил одним словарём."""
    sections = _read_json('rules_sections.json', [])
    if not isinstance(sections, list):
        sections = []

    hierarchy = _read_json('hierarchy.json', {'tiers': []})
    if not isinstance(hierarchy, dict):
        hierarchy = {'tiers': []}

    legend = _read_json('rules_legend_names.json', [])
    if not isinstance(legend, list):
        legend = []

    inactivity = _read_json('rules_inactivity.json', {})
    if not isinstance(inactivity, dict):
        inactivity = {}

    return {
        'sections': sections,
        'hierarchy': hierarchy,
        'legend_names': legend,
        'inactivity': {**DEFAULT_INACTIVITY, **inactivity},
    }


class _HTMLToMarkdown(HTMLParser):
    """Простой конвертер HTML из Quill-редактора в Markdown Discord."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._lists = []
        self._href = None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ('p', 'div'):
            if self.parts and not self.parts[-1].endswith('\n'):
                self.parts.append('\n\n')
        elif tag == 'br':
            self.parts.append('\n')
        elif tag in ('strong', 'b'):
            self.parts.append('**')
        elif tag in ('em', 'i'):
            self.parts.append('*')
        elif tag == 'u':
            self.parts.append('__')
        elif tag in ('s', 'strike', 'del'):
            self.parts.append('~~')
        elif tag in ('h1', 'h2', 'h3', 'h4'):
            self.parts.append('\n\n**')
        elif tag == 'blockquote':
            self.parts.append('\n\n')
        elif tag in ('ul', 'ol'):
            self._lists.append({'ordered': tag == 'ol', 'n': 0})
            if self.parts and not self.parts[-1].endswith('\n'):
                self.parts.append('\n')
        elif tag == 'li':
            if self._lists:
                cur = self._lists[-1]
                cur['n'] += 1
                prefix = '%d. ' % cur['n'] if cur['ordered'] else '• '
            else:
                prefix = '• '
            self.parts.append('\n' + prefix)
        elif tag == 'a':
            self._href = dict(attrs).get('href')
            self.parts.append('[')
        elif tag == 'code':
            self.parts.append('`')

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ('p', 'div'):
            self.parts.append('\n\n')
        elif tag in ('strong', 'b'):
            self.parts.append('**')
        elif tag in ('em', 'i'):
            self.parts.append('*')
        elif tag == 'u':
            self.parts.append('__')
        elif tag in ('s', 'strike', 'del'):
            self.parts.append('~~')
        elif tag in ('h1', 'h2', 'h3', 'h4'):
            self.parts.append('**\n\n')
        elif tag == 'blockquote':
            self.parts.append('\n\n')
        elif tag in ('ul', 'ol'):
            if self._lists:
                self._lists.pop()
            self.parts.append('\n')
        elif tag == 'li':
            self.parts.append('\n')
        elif tag == 'a':
            href = self._href
            self._href = None
            self.parts.append('](%s)' % href if href else ']')
        elif tag == 'code':
            self.parts.append('`')

    def handle_data(self, data):
        self.parts.append(data)


def html_to_markdown(html_text):
    """Преобразует HTML раздела правил в Markdown и нормализует пробелы."""
    if not html_text:
        return ''
    parser = _HTMLToMarkdown()
    try:
        parser.feed(html_text)
        parser.close()
        text = ''.join(parser.parts)
    except Exception:
        # Совсем битый HTML — хотя бы убираем теги
        text = re.sub(r'<[^>]+>', ' ', html_text)

    text = text.replace('\r\n', '\n').replace('\r', '\n').replace('\u00a0', ' ')
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in text.split('\n')]
    text = '\n'.join(lines)
    # Убираем пробелы, попавшие внутрь **жирного** текста в начале/конце строки
    text = re.sub(r'^\*\*[ \t]+', '**', text, flags=re.MULTILINE)
    text = re.sub(r'[ \t]+\*\*$', '**', text, flags=re.MULTILINE)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def split_text(text, limit):
    """Делит текст на части не длиннее limit символов по границам строк."""
    if len(text) <= limit:
        return [text]

    chunks = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut = window.rfind('\n\n')
        if cut < limit // 2:
            cut = window.rfind('\n')
        if cut < limit // 2:
            cut = window.rfind('. ')
        if cut < limit // 2:
            cut = limit
        piece = rest[:cut].rstrip()
        rest = rest[cut:].lstrip('\n ')
        if piece:
            chunks.append(piece)
    if rest:
        chunks.append(rest)
    return chunks


def hierarchy_text(data):
    """Текстовая строка по каждому тиру иерархии."""
    tiers = (data.get('hierarchy') or {}).get('tiers') or []
    lines = []
    for tier in tiers:
        name = str(tier.get('name') or '').strip() or 'Tier'
        roles = []
        for role in tier.get('roles') or []:
            if isinstance(role, dict):
                value = role.get('name') or role.get('subtitle') or ''
            else:
                value = str(role)
            value = value.strip()
            if value:
                roles.append(value)
        if roles:
            lines.append('**%s**\n%s' % (name, ' • '.join(roles)))
        else:
            lines.append('**%s**' % name)
    return '\n'.join(lines)


def legend_text(data):
    """Строки легенды «название роли — подпись»."""
    names = data.get('legend_names') or []
    lines = []
    for idx, label in enumerate(LEGEND_LABELS):
        if idx >= len(names):
            break
        name = str(names[idx] or '').strip()
        if not name:
            continue
        lines.append('**%s** — %s' % (label, name))
    return '\n'.join(lines)


def inactivity_text(data):
    """Строки со сроками неактивности."""
    values = data.get('inactivity') or DEFAULT_INACTIVITY
    labels = [
        ('outside', 'Outside Tier'),
        ('first', 'First Tier'),
        ('second', 'Second Tier'),
        ('third', 'Third Tier'),
    ]
    lines = []
    for key, label in labels:
        value = str(values.get(key) or '').strip()
        if value:
            lines.append('**%s**: %s' % (label, value))
    return '\n'.join(lines)
