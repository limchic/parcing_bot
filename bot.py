import argparse
import asyncio
import html
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from defusedxml.ElementTree import fromstring
from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright
from pypdf import PdfReader

PORTAL = "https://regulation.gov.ru/projects/?type=Grid"
MOSCOW = ZoneInfo("Europe/Moscow")
MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
PROJECT_ID = re.compile(r"\b\d{2}/\d{2}/\d{2}-\d{2}/\d{5,}\b")
CARD_PATH = re.compile(r"/projects?/\d+(?:/|$)|/publicview(?:/|$)|/npa/\d+", re.I)
MINISTRY = re.compile(
    r"\b(?:минтранс\w*|минэкономразвити\w*|минфин\w*)(?:\s+россии)?\b|"
    r"министерств\w*\s+(?:транспорт\w*|экономическ\w*\s+развити\w*|финанс\w*)"
    r"\s+(?:российской федерации|россии)\b", re.I,
)
MINTRANS = re.compile(r"\bминтранс\w*(?:\s+россии)?\b", re.I)
TOPIC = re.compile(
    r"\b(?:железнодорож\w*|ж\.?\s*/\s*д\.?|транспорт\w*|автомобил\w*|"
    r"дорожн\w*|автодорог\w*|техосмотр\w*|автотранспорт\w*|"
    r"транспортн\w*\s+безопасн\w*|авиац\w*|воздушн\w*\s+перевоз\w*|"
    r"морск\w*|речн\w*|судоход\w*|судостро\w*|порт\w*|логист\w*|"
    r"грузоперевоз\w*|перевоз\w*|"
    r"пассажирск\w*\s+(?:\w+\s+){0,2}перевоз\w*|"
    r"перевоз\w*\s+(?:\w+\s+){0,2}пассажир\w*|"
    r"подведомственн\w*\s+(?:\w+\s+){0,2}(?:организац|учрежден|предприят)\w*)\b|"
    r"\bОКВЭД(?:\s*2)?\s*[:№-]?\s*(?:49|50|51|52)(?:\.\d{1,2}){0,2}\b|"
    r"\b(?:08\.11\.2007.{0,12}259|10\.01\.2003.{0,12}(?:17|18)|"
    r"09\.02\.2007.{0,12}16)[\s‑–-]*ФЗ\b", re.I,
)
ATTACHMENT = re.compile(r"\.(?:docx?|pdf|rtf|txt)(?:$|[?#\s])|download|скачать", re.I)
DOCUMENT_LINK_LABEL = re.compile(
    r"текст(?:а| проекта)?|пояснительн(?:ая|ой) записка|аннотац|"
    r"описание проекта|заключение|материал(?:ы|а)?|скачать|файл|документ",
    re.I,
)
DOCUMENT_LINK_URL = re.compile(
    r"/(?:files?|documents?|attachments?|downloads?)(?:/|$)|"
    r"[?&](?:file|document|attachment|download)=",
    re.I,
)
DOCUMENT_FILE = re.compile(r"\.(?:docx?|pdf|rtf|txt)(?:$|[?#\s])", re.I)
PRIMARY_DOCUMENT = re.compile(
    r"текст\s+(?:проекта|нпа|нормативного\s+правового\s+акта)|"
    r"проект\s+(?:приказа|постановления|решения|нормативного|акта)|"
    r"проект\s+нормативного\s+правового\s+акта|"
    r"(?:^|[\s_()])(?:приказ|постановлени|решени)[а-яё]*[\s_(.]",
    re.I,
)
AUXILIARY_DOCUMENT = re.compile(
    r"пояснительн|аннотац|уведомлен|информаци(?:я|онн)|заключени|обоснован|"
    r"отчет|результат|порядок\s+размещени|общественн(?:ое|ых)\s+обсужден",
    re.I,
)
SUMMARY_HEADING = re.compile(
    r"краткое содержание(?: проекта)?|аннотация|суть проекта|описание проекта|"
    r"обоснование необходимости|цели и задачи|предмет регулирования",
    re.I,
)
ATTACHMENT_LIMIT = 25 * 1024 * 1024


@dataclass
class Project:
    id: str
    title: str
    url: str
    published: str
    developer: str = ""
    keywords: str = ""
    initiator: str = ""
    status: str = ""
    deadline: str = ""
    summary: str = ""


@dataclass
class LLMResult:
    related: bool
    summary: str
    reason: str


def clean(value):
    return " ".join(value.split())


def portal_date(value):
    for pattern, fmt in ((r"\b\d{2}\.\d{2}\.\d{4}\b", "%d.%m.%Y"),
                         (r"\b\d{4}-\d{2}-\d{2}\b", "%Y-%m-%d")):
        if match := re.search(pattern, value):
            return datetime.strptime(match[0], fmt).date()
    if match := re.search(r"(\d{1,2})\s+(" + "|".join(MONTHS) + r")\s+(\d{4})", value.lower()):
        return date(int(match[3]), MONTHS.index(match[2]) + 1, int(match[1]))
    return None


def same_origin(base, href):
    result = urljoin(base, href)
    target, origin = urlsplit(result), urlsplit(base)
    if target.scheme == origin.scheme and target.netloc == origin.netloc:
        return result
    return None


def column_index(node, fallback):
    """Return a zero-based grid column index when the portal exposes one."""
    if node.has_attr("aria-colindex"):
        try:
            return max(0, int(node["aria-colindex"]) - 1)
        except ValueError:
            pass
    for attribute in ("data-column-index", "data-colindex"):
        if node.has_attr(attribute):
            try:
                return max(0, int(node[attribute]))
            except ValueError:
                pass
    return fallback


def grid_values(nodes):
    values = [clean(node.get_text(" ", strip=True)) for node in nodes]
    indexed = {column_index(node, index): value for index, (node, value) in enumerate(zip(nodes, values))}
    return values, indexed


def parse_listing(markup, base):
    soup = BeautifulSoup(markup, "html.parser")
    candidates = []
    for table in soup.select("table, [role=grid], [role=table]"):
        header_nodes = table.select("th, [role=columnheader]")
        headers, _ = grid_values(header_nodes)
        headers = [header.lower() for header in headers]
        published_column = next((i for i, label in enumerate(headers)
                                 if label.startswith("дата публ")), None)
        if published_column is not None:
            published_column = column_index(header_nodes[published_column], published_column)
        if published_column is None:
            continue
        developer_column = next((i for i, label in enumerate(headers)
                                 if label.startswith(("орган гос", "разработчик"))), None)
        if developer_column is not None:
            developer_column = column_index(header_nodes[developer_column], developer_column)
        keywords_column = next((i for i, label in enumerate(headers)
                                if label.startswith("ключевые слова")), None)
        if keywords_column is not None:
            keywords_column = column_index(header_nodes[keywords_column], keywords_column)
        projects = []
        for row in table.select("tr, [role=row]"):
            cells = row.select("td, [role=gridcell], [role=cell]")
            if not cells:
                continue
            values, indexed_values = grid_values(cells)
            value_at = lambda column: indexed_values.get(
                column, values[column] if column is not None and column < len(values) else "")
            identifier = PROJECT_ID.search(" ".join(values))
            if not identifier:
                if len(cells) == 1 and re.search(r"нет данных|ничего не найдено|проектов нет",
                                                  values[0], re.I):
                    continue
                logging.warning("Строка списка без ID проекта пропущена")
                continue
            if not value_at(published_column):
                logging.warning("Строка проекта %s пропущена: нет колонки даты публикации",
                                identifier[0])
                continue
            published = portal_date(value_at(published_column))
            links = [(same_origin(base, link["href"]), clean(link.get_text(" ", strip=True)))
                     for link in row.select("a[href]")]
            link = next(((url, title) for url, title in links
                         if url and title and CARD_PATH.search(urlsplit(url).path)), None)
            if link is None:
                link = next(((url, title) for url, title in links
                             if url and title == values[0] and url != base), None)
            if not published or not link:
                logging.warning("Строка проекта %s пропущена: не найдена дата публикации или карточка",
                                identifier[0])
                continue
            projects.append(Project(identifier[0], link[1], link[0], published.isoformat(),
                                    value_at(developer_column), value_at(keywords_column)))
        if projects:
            candidates.append(projects)
    if candidates:
        # На портале встречаются скрытые дубли таблицы и виртуализированные строки.
        # Берём вариант с наибольшим числом реально разобранных проектов.
        return max(candidates, key=len)
    raise ValueError("На портале не найдена таблица с датой публикации")


LABELS = {
    "developer": r"разработчик(?: проекта)?|орган государственной власти",
    "initiator": r"инициатор(?: проекта)?",
    "keywords": r"ключевые слова?|ключевое слово",
    "status": r"(?:текущий )?статус(?: проекта)?|текущий этап|этап разработки",
    "deadline": r"(?:планируемая )?дата окончания (?:общественного |публичного )?обсуждения|"
                r"(?:срок|окончание) (?:общественного |публичного )?обсуждения|"
                r"публичное обсуждение до",
    "summary": r"краткое содержание(?: проекта)?|аннотация|суть проекта|описание проекта",
}


def field(soup, lines, expression):
    for node in soup.find_all(string=re.compile(rf"^\s*(?:{expression})\s*:?\s*$", re.I)):
        parent = node.parent
        for label in (parent, parent.parent):
            if label is None or not re.fullmatch(rf"(?:{expression})\s*:?",
                                                 clean(label.get_text(" ")), re.I):
                continue
            sibling = label.find_next_sibling()
            if sibling is not None and sibling.name not in ("script", "style"):
                value = clean(sibling.get_text(" "))
                if value:
                    return value
    match = re.search(rf"^\s*(?:{expression})\s*:\s*([^\n]+)", lines, re.I | re.M)
    return clean(match[1]) if match else ""


def current_history_status(lines):
    start = next((index for index, line in enumerate(lines)
                  if re.search(r"история движения проекта|текущие этапы", line, re.I)), None)
    if start is None:
        return ""
    for index in range(start + 1, len(lines)):
        if not re.fullmatch(r"этап", lines[index], re.I):
            continue
        for candidate in lines[index + 1:]:
            if re.fullmatch(r"(?:этап|исполнитель|дата(?: последнего изменения)?)", candidate, re.I):
                continue
            if candidate:
                return candidate
    return ""


def short_summary(text, limit=700):
    text = clean(text)
    if not text:
        return ""
    sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    result = " ".join(sentences[:2]) if sentences else text
    return result[:limit].rstrip() + ("…" if len(result) > limit else "")


def summary_section(lines):
    stop = re.compile(
        r"история движения проекта|текущие этапы|ключевые слова?|разработчик|"
        r"инициатор|текущий статус|документы|общественное обсуждение",
        re.I,
    )
    for index, line in enumerate(lines):
        if not SUMMARY_HEADING.fullmatch(clean(line)):
            continue
        content = []
        for candidate in lines[index + 1:index + 16]:
            candidate = clean(candidate)
            if not candidate or stop.fullmatch(candidate):
                break
            content.append(candidate)
        if content:
            return short_summary(" ".join(content))
    return ""


def keyword_items(value):
    return [item for item in (clean(part).lstrip("•·▪- ")
                              for part in re.split(r"[•·▪;|]+", value or "")) if item]


def is_primary_document(label, url=""):
    """Prefer the actual draft over explanatory and portal-service files."""
    value = f"{label} {url}"
    return bool(PRIMARY_DOCUMENT.search(value)) and not bool(AUXILIARY_DOCUMENT.search(value))


def enrich(project, markup):
    soup = BeautifulSoup(markup, "html.parser")
    # Диалог «Информация по этапу» обычно добавляется рядом с main, а не внутрь
    # него. Берём весь body, иначе ссылка на текст проекта теряется.
    body = soup.body or soup
    for node in body.select("script, style, nav, footer, header"):
        node.decompose()
    lines = body.get_text("\n", strip=True)
    if project.id not in lines and clean(project.title).casefold() not in clean(lines).casefold():
        raise ValueError(f"Карточка не содержит ID или название {project.id}")
    for key, expression in LABELS.items():
        value = field(body, lines, expression).strip()
        if value not in ("", "-", "—", "Не указано"):
            if key == "deadline":
                value = portal_date(value)
                if value:
                    project.deadline = value.isoformat()
            else:
                setattr(project, key, value)
    if history_status := current_history_status(body.get_text("\n", strip=True).splitlines()):
        project.status = history_status
    if not project.deadline:
        period = re.search(
            r"(?:период|срок)\s+(?:общественного |публичного )?обсуждения"
            r"[\s\S]{0,130}?\b(?:по|до)\s+([^\n]+)", lines, re.I)
        if period and (end := portal_date(period[1])):
            project.deadline = end.isoformat()
    attachments = {}
    for link in body.select("a[href], [role=link][href], [data-href], [data-url]"):
        href = link.get("href") or link.get("data-href") or link.get("data-url")
        label = clean(link.get_text(" ", strip=True)) or link.get("title", "")
        url = same_origin(project.url, href)
        if (url and href and not href.startswith("#") and
                url.rstrip("/") != project.url.rstrip("/") and (
                    link.has_attr("download") or
                    ATTACHMENT.search(f"{href} {label}") or
                    DOCUMENT_LINK_LABEL.search(label) or
                    DOCUMENT_LINK_URL.search(href))):
            attachments[url] = label
    for value in (project.developer, project.initiator):
        if value:
            lines = re.sub(re.escape(value), "", lines, flags=re.I)
    return MINISTRY.sub("", lines), attachments


def evidence(text):
    text = clean(text)
    match = TOPIC.search(text)
    if match is None:
        return None
    left = max(0, match.start() - 55)
    right = min(len(text), match.end() + 85)
    return ("…" if left else "") + text[left:right].strip() + ("…" if right < len(text) else "")


def regulation_reason(project, card_text):
    """Return a selection reason when either the developer or topic matches."""
    developer = MINISTRY.search(project.developer or "")
    topic = evidence(" ".join((project.title, project.keywords))) or evidence(card_text)
    if developer and topic:
        return f"разработчик: {clean(project.developer)}; {topic}"
    if developer:
        return f"разработчик: {clean(project.developer)}"
    return topic


def extract_document(data, filename):
    filename = filename.lower()
    if data.startswith(b"%PDF"):
        # Точка чтения PDF: извлекаем текст каждой страницы, а не отправляем
        # бинарный файл в LLM.
        return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
    if data.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            document = archive.getinfo("word/document.xml")
            if document.file_size > ATTACHMENT_LIMIT:
                raise ValueError("Документ превышает допустимый размер")
            root = fromstring(archive.read(document))
            namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            return "\n".join("".join(node.text or "" for node in para.iter(namespace + "t"))
                             for para in root.iter(namespace + "p"))
    if data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        with tempfile.NamedTemporaryFile(suffix=".doc") as document:
            document.write(data)
            document.flush()
            result = subprocess.run(["antiword", "-m", "UTF-8.txt", document.name],
                                    capture_output=True, timeout=30, check=True)
            return result.stdout.decode("utf-8")
    if data.startswith(b"{\\rtf"):
        from striprtf.striprtf import rtf_to_text
        return rtf_to_text(data.decode("latin-1"))
    if ".txt" in filename:
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return data.decode("cp1251")
    raise ValueError("Неизвестный формат вложения")


def parse_llm_result(content):
    """Parse the strict JSON response expected from GigaChat."""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I | re.S).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("GigaChat вернул ответ не в JSON") from None
        try:
            payload = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            raise ValueError("GigaChat вернул ответ не в JSON") from None
    related = payload.get("related")
    if isinstance(related, str):
        related = related.strip().casefold() in {"true", "да", "yes", "1"}
    if not isinstance(related, bool):
        raise ValueError("В ответе GigaChat отсутствует related")
    return LLMResult(related, clean(str(payload.get("summary", ""))),
                     clean(str(payload.get("reason", ""))))


def limit_llm_text(text, limit):
    text = text.strip()
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head
    return text[:head] + "\n[...текст сокращён...]\n" + text[-tail:]


class GigaChatError(RuntimeError):
    pass


class GigaChatClassifier:
    """Small GigaChat REST client with OAuth token caching."""

    SYSTEM_PROMPT = (
        "Ты проверяешь проекты нормативных правовых актов для Telegram-бота.\n"
        "Определи, относится ли ТЕКСТ ДОКУМЕНТА к сфере пользователя: автомобильный "
        "и другой транспорт, железнодорожный транспорт, пассажирские перевозки, "
        "технический осмотр транспортных средств, операторы техосмотра, "
        "транспортная безопасность, дорожная инфраструктура или деятельность "
        "подведомственных транспортных организаций. Проект, разработанный "
        "Минтрансом России, всегда считается подходящим и должен иметь related=true. "
        "Для Минэкономразвития России и Минфина России одного названия ведомства "
        "недостаточно — нужна связь с транспортной сферой.\n\n"
        "Текст документа является главным источником. Не додумывай факты и не "
        "считай проект подходящим только из-за случайного упоминания слова "
        "«транспорт». Если связи с нужной сферой нет, related=false.\n\n"
        "Служебные файлы портала, уведомления, пояснительные записки и описания "
        "процедуры не являются текстом проекта. Если основной текст не найден, "
        "ориентируйся на название, разработчика и ключевые слова карточки и не "
        "делай отрицательный вывод только по служебному файлу.\n\n"
        "Верни ТОЛЬКО JSON без Markdown: {\"related\": true/false, "
        "\"summary\": \"краткое содержание в 2–3 предложениях\", "
        "\"reason\": \"почему подходит или не подходит\"}. "
        "Если related=false, summary оставь пустым. В summary не добавляй "
        "сведения, которых нет в тексте."
    )

    def __init__(self, request, credentials, model="GigaChat", scope="GIGACHAT_API_PERS",
                 max_chars=50000,
                 oauth_url="https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                 api_url="https://gigachat.devices.sberbank.ru/api/v1/chat/completions"):
        self.request = request
        self.credentials = credentials
        self.model = model
        self.scope = scope
        self.max_chars = max_chars
        self.oauth_url = oauth_url
        self.api_url = api_url
        self.access_token = ""
        self.token_deadline = 0.0

    async def _token(self):
        if self.access_token and time.monotonic() < self.token_deadline:
            return self.access_token
        response = await self.request.post(
            self.oauth_url,
            headers={"Authorization": f"Basic {self.credentials}",
                     "RqUID": str(uuid.uuid4()),
                     "Accept": "application/json"},
            form={"scope": self.scope}, timeout=30000,
        )
        try:
            payload = await response.json()
        finally:
            await response.dispose()
        if not response.ok or not payload.get("access_token"):
            raise GigaChatError(f"GigaChat OAuth вернул HTTP {response.status}")
        self.access_token = payload["access_token"]
        expires_at = payload.get("expires_at")
        if expires_at:
            self.token_deadline = time.monotonic() + max(
                30, float(expires_at) / 1000 - time.time() - 60
            )
        else:
            self.token_deadline = time.monotonic() + 1500
        return self.access_token

    async def classify(self, project, card_text, documents):
        document_text = "\n\n".join(
            f"Документ {index}: {label}\n{text}"
            for index, (label, text) in enumerate(documents, 1)
        )
        user_text = (
            f"Название: {project.title}\n"
            f"Разработчик: {project.developer}\n"
            f"Ключевые слова портала: {project.keywords}\n"
            f"Текст карточки:\n{limit_llm_text(card_text, 12000)}\n\n"
            f"Текст документов:\n{limit_llm_text(document_text, self.max_chars)}"
        )
        response = await self.request.post(
            self.api_url,
            headers={"Authorization": f"Bearer {await self._token()}",
                     "Accept": "application/json"},
            data={"model": self.model,
                  "messages": [{"role": "system", "content": self.SYSTEM_PROMPT},
                               {"role": "user", "content": user_text}],
                  "temperature": 0.1, "max_tokens": 350},
            timeout=120000,
        )
        try:
            payload = await response.json()
        finally:
            await response.dispose()
        if not response.ok:
            raise GigaChatError(f"GigaChat вернул HTTP {response.status}")
        try:
            content = payload["choices"][0]["message"]["content"]
            return parse_llm_result(content)
        except (KeyError, IndexError, TypeError, ValueError) as error:
            raise GigaChatError(f"Некорректный ответ GigaChat: {error}") from error


def message(project, reason=""):
    def esc(value, limit=300):
        return html.escape(value[:limit] + ("…" if len(value) > limit else ""))
    def display_date(value):
        return date.fromisoformat(value).strftime("%d.%m.%Y")

    lines = [f"⚡ <b>{esc(project.title, 700)}</b>", "",
             f"ID проекта: {esc(project.id)}",
             f"Разработчик: {esc(project.developer or 'не указан на портале')}"]
    if project.initiator:
        lines.append(f"Инициатор: {esc(project.initiator)}")
    lines.extend(["", "🔑 <b>Ключевые слова:</b>"] +
                 ([f"• {esc(item, 240)}" for item in keyword_items(project.keywords)] or
                  ["не указаны на портале"]))
    lines.extend(["", f"Дата публикации: {display_date(project.published)}",
                  f"Текущий статус: {esc(project.status or 'не указан на портале')}"])
    if project.deadline:
        lines.append(f"Окончание обсуждения: {display_date(project.deadline)}")
    if project.summary:
        lines.extend(["", "📝 <b>Краткое содержание:</b>", esc(project.summary, 1400)])
    lines.extend(["", f'<a href="{html.escape(project.url, quote=True)}">Карточка проекта</a>'])
    return "\n".join(lines)


class Portal:
    NEXT = (
        '[rel=next], [aria-label*="Следующ" i], [title*="Следующ" i], '
        '[aria-label*="next" i], [title*="next page" i], [title="Next" i], '
        '.pagination .next, .pager .next, .k-pager-next, .dx-next-button, '
        '.mud-pagination-next-button, .ant-pagination-next, .p-paginator-next'
    )

    def __init__(self, context, url, max_pages=20, debug_id="", only_project="",
                 browser=None, browser_factory=None, classifier=None):
        self.context = context
        self.browser = browser
        self.browser_factory = browser_factory
        self.classifier = classifier
        self.url = url
        self.max_pages = max(1, max_pages)
        self.only_project = only_project
        self.debug_id = only_project or debug_id
        self.debug_seen = False
        self.list_page = None
        self.card_page = None

    async def listing(self):
        markup = await self.list_page.content()
        return parse_listing(markup, self.list_page.url)

    async def recreate_context(self, browser=None):
        """Release the large listing page before processing project cards.

        The regulation portal can leave a Chromium page/context unusable after
        a long pagination run.  A fresh context is cheap here because the
        portal is public and prevents one closed listing page from breaking all
        subsequent card checks.
        """
        if browser is not None:
            self.browser = browser
        old_context = self.context
        try:
            await old_context.close()
        except Exception:
            pass
        self.list_page = None
        self.card_page = None

        for attempt in range(2):
            if self.browser is None or not self.browser.is_connected():
                if self.browser_factory is None:
                    raise RuntimeError("Браузер закрыт и его нельзя перезапустить")
                self.browser = await self.browser_factory()
            try:
                self.context = await self.browser.new_context()
                return
            except Exception:
                if attempt:
                    raise
                try:
                    await self.browser.close()
                except Exception:
                    pass
                self.browser = None

    async def new_card_page(self):
        """Create a card page, rebuilding the browser if Chromium died."""
        if self.card_page is not None and not self.card_page.is_closed():
            return self.card_page
        try:
            self.card_page = await self.context.new_page()
        except Exception as error:
            if "closed" not in str(error).casefold():
                raise
            logging.warning("Браузерный контекст закрыт, перезапускаю браузер")
            await self.recreate_context()
            self.card_page = await self.context.new_page()
        return self.card_page

    async def ensure_keywords_column(self):
        """Enable the portal's keyword column in the bot's own browser context."""
        markup = await self.list_page.content()
        soup = BeautifulSoup(markup, "html.parser")
        headers = [clean(node.get_text(" ", strip=True)).casefold()
                   for node in soup.select("th, [role=columnheader]")]
        if any(header.startswith("ключевые слова") for header in headers):
            return
        settings = self.list_page.get_by_role("button", name=re.compile(r"настройки", re.I)).first
        if not await settings.count():
            settings = self.list_page.get_by_text("Настройки", exact=True).first
        if not await settings.count():
            logging.warning("Не удалось открыть настройки таблицы для колонки ключевых слов")
            return
        await settings.click()
        option = self.list_page.get_by_text("Ключевые слова", exact=True).last
        if not await option.count():
            logging.warning("В настройках таблицы не найдена колонка ключевых слов")
            return
        selected = await option.evaluate(
            """e => {
                let node = e;
                for (let i = 0; node && i < 5; i++, node = node.parentElement) {
                    const cls = String(node.className || '');
                    if (node.getAttribute('aria-selected') === 'true' ||
                        node.getAttribute('data-selected') === 'true' ||
                        /(?:selected|active|checked)/i.test(cls)) return true;
                }
                return false;
            }"""
        )
        if not selected:
            try:
                await option.click(timeout=10000)
            except PlaywrightTimeout:
                logging.warning("Не удалось выбрать колонку ключевых слов; продолжаю без неё")
                return
        apply = self.list_page.get_by_role("button", name=re.compile(r"применить", re.I)).first
        if await apply.count():
            try:
                await apply.click(timeout=10000)
            except PlaywrightTimeout:
                try:
                    await apply.click(force=True, timeout=5000)
                except PlaywrightTimeout:
                    logging.warning("Не удалось применить колонку ключевых слов; продолжаю обход")
                    return
        else:
            logging.warning("В настройках таблицы не найдена кнопка применения")
            return
        for _ in range(15):
            markup = await self.list_page.content()
            soup = BeautifulSoup(markup, "html.parser")
            headers = [clean(node.get_text(" ", strip=True)).casefold()
                       for node in soup.select("th, [role=columnheader]")]
            if any(header.startswith("ключевые слова") for header in headers):
                return
            await asyncio.sleep(1)
        logging.warning("Колонка ключевых слов не появилась после применения настроек")

    async def wait_listing(self, previous=None):
        for _ in range(45):
            try:
                projects = await self.listing()
                signature = tuple(project.id for project in projects)
                if signature != previous:
                    return projects
            except (ValueError, IndexError) as error:
                last_error = str(error)
            else:
                last_error = "Список проектов не изменился после перехода"
            await asyncio.sleep(1)
        raise RuntimeError(last_error)

    async def next_page(self):
        button = self.list_page.locator(self.NEXT).filter(visible=True).first
        if not await button.count():
            button = self.list_page.get_by_role("button", name=re.compile(
                r"^(?:далее|следующая(?: страница)?|вперёд)$", re.I
            )).filter(visible=True).first
        if not await button.count():
            current = self.list_page.locator(
                '[aria-current=page], .pagination .active, .pager .active'
            ).filter(visible=True).first
            if await current.count():
                number = clean(await current.inner_text())
                if number.isdecimal():
                    pagination = self.list_page.locator(
                        '.pagination, .pager, nav[aria-label*="страниц" i], '
                        'nav[aria-label*="pagination" i]'
                    )
                    button = pagination.get_by_text(str(int(number) + 1), exact=True).filter(
                        visible=True).first
                    if not await button.count():
                        return False
            if not await button.count():
                raise RuntimeError("Не удалось определить элемент пагинации портала")
        disabled = await button.evaluate(
            "e => !!e.closest('[disabled], [aria-disabled=true], .disabled, .k-disabled, .ant-pagination-disabled')"
        )
        if disabled:
            return False
        await button.click()
        return True

    async def scan(self, since):
        if self.list_page is None or self.list_page.is_closed():
            self.list_page = await self.context.new_page()
        response = None
        last_error = None
        for attempt in range(3):
            try:
                response = await self.list_page.goto(
                    self.url, wait_until="domcontentloaded", timeout=60_000
                )
                break
            except PlaywrightTimeout as error:
                last_error = error
                logging.warning(
                    "Список regulation.gov.ru: таймаут загрузки, попытка %d/3",
                    attempt + 1,
                )
                if attempt < 2:
                    await asyncio.sleep(5 * (attempt + 1))
        else:
            raise RuntimeError(
                "Список regulation.gov.ru не загрузился за 3 попытки"
            ) from last_error
        if response is None or not response.ok:
            raise RuntimeError(f"Список проектов недоступен (HTTP {response.status if response else '?'})")
        projects = await self.wait_listing()
        await self.ensure_keywords_column()
        projects = await self.listing()
        previous_date = date.max
        seen_pages = set()
        safe_cutoff = True
        warned_order = False
        page_count = 0
        while projects:
            page_count += 1
            signature = tuple(project.id for project in projects)
            if signature in seen_pages:
                raise RuntimeError("Портал повторил уже просмотренную страницу")
            seen_pages.add(signature)
            dates = [date.fromisoformat(project.published) for project in projects]
            page_ordered = dates == sorted(dates, reverse=True) and dates[0] <= previous_date
            if not page_ordered:
                safe_cutoff = False
                if not warned_order:
                    logging.warning("Порядок списка regulation.gov.ru нарушен; включён полный обход страниц")
                    warned_order = True
            projects = sorted(projects, key=lambda project: project.published, reverse=True)
            for project in projects:
                if self.debug_id and project.id == self.debug_id:
                    self.debug_seen = True
                    logging.warning("DEBUG проект найден в списке: %s (%s), developer=%r keywords=%r",
                                    project.id, project.url, project.developer, project.keywords)
                published = date.fromisoformat(project.published)
                if self.only_project:
                    if project.id == self.only_project and published >= since:
                        yield project
                    if project.id == self.only_project:
                        return
                    continue
                if published >= since:
                    yield project
            if page_count >= self.max_pages:
                logging.warning("Достигнут лимит страниц regulation.gov.ru: %d", self.max_pages)
                if self.debug_id and not self.debug_seen:
                    logging.warning("DEBUG проект %s не найден в просмотренных страницах", self.debug_id)
                return
            # При подтверждённой сортировке можно остановиться на старой странице.
            # Если портал нарушил порядок, нужно пройти все страницы: последняя
            # строка текущей страницы больше не доказывает, что новых записей нет.
            if (safe_cutoff and dates[-1] < since) or not await self.next_page():
                return
            previous_date = dates[-1]
            projects = await self.wait_listing(signature)

    async def reveal_stage_information(self, project, debug=False):
        """Open the current stage's information panel when project documents are hidden there."""
        def document_links(markup):
            soup = BeautifulSoup(markup, "html.parser")
            body = soup.body or soup
            for node in body.select("script, style, nav, footer, header"):
                node.decompose()
            links = []
            for node in body.select("a[href], [role=link][href], [data-href], [data-url]"):
                href = node.get("href") or node.get("data-href") or node.get("data-url") or ""
                label = clean(node.get_text(" ", strip=True)) or node.get("title", "")
                url = same_origin(project.url, href)
                if url and (DOCUMENT_FILE.search(f"{href} {label}") or
                            DOCUMENT_LINK_LABEL.search(label) or DOCUMENT_LINK_URL.search(href)):
                    links.append((url, label))
            return links

        links = document_links(await self.card_page.content())
        primary_links = [(url, label) for url, label in links
                         if is_primary_document(label, url)]
        if debug:
            logging.warning("DEBUG ссылки на документы до открытия этапа: %d, основных: %d",
                            len(links), len(primary_links))
        if primary_links:
            return
        stage_info = self.card_page.get_by_text(
            re.compile(r"^\s*Информация\s+по\s+этапу\s*$", re.I)
        ).filter(visible=True).last
        if not await stage_info.count():
            if debug:
                logging.warning("DEBUG кнопка информации по этапу не найдена")
            return
        try:
            await stage_info.click()
        except Exception as error:
            try:
                await stage_info.click(force=True)
            except Exception:
                logging.warning("Не удалось открыть информацию по этапу: %s", type(error).__name__)
                return
        for _ in range(15):
            links = document_links(await self.card_page.content())
            primary_links = [(url, label) for url, label in links
                             if is_primary_document(label, url)]
            if primary_links:
                if debug:
                    logging.warning("DEBUG ссылки на документы после открытия этапа: %d, основных: %d",
                                    len(links), len(primary_links))
                return
            await asyncio.sleep(1)
        logging.warning("В информации по этапу не найдена ссылка на текст проекта")

    async def match(self, project):
        await self.new_card_page()
        debug = self.debug_id and project.id == self.debug_id
        last_error = None
        for attempt in range(5):
            if self.card_page is None or self.card_page.is_closed():
                await self.new_card_page()
            try:
                response = await self.card_page.goto(project.url, wait_until="domcontentloaded")
            except Exception as error:
                if "closed" not in str(error).casefold() or attempt >= 4:
                    raise
                self.card_page = None
                logging.warning("Карточка %s: закрыта вкладка, повторная загрузка", project.id)
                await self.recreate_context()
                await asyncio.sleep(min(10, 3 * (attempt + 1)))
                continue
            if response is None or not response.ok:
                raise RuntimeError(f"Карточка недоступна (HTTP {response.status if response else '?'})")
            if debug:
                logging.warning("DEBUG открыта карточка %s: попытка %d", project.id, attempt + 1)
            # Портал иногда отдаёт неполную динамическую страницу с первого раза.
            await self.card_page.locator("body").wait_for(state="attached", timeout=10000)
            try:
                await self.card_page.wait_for_load_state("networkidle", timeout=8000)
            except PlaywrightTimeout:
                pass
            try:
                await self.card_page.wait_for_function(
                    """([identifier, title]) => {
                        const text = document.body?.innerText || '';
                        return text.includes(identifier) || text.includes(title);
                    }""",
                    arg=[project.id, project.title], timeout=15000,
                )
            except PlaywrightTimeout:
                pass
            try:
                await self.reveal_stage_information(project, debug)
                card_text, attachments = enrich(project, await self.card_page.content())
                break
            except ValueError as error:
                last_error = error
                if attempt >= 4:
                    raise
                logging.warning("Карточка %s: повторная загрузка (%s)", project.id, error)
                await asyncio.sleep(min(10, 3 * (attempt + 1)))
        else:
            raise last_error
        if debug:
            logging.warning("DEBUG поля %s: title=%r developer=%r keywords=%r summary=%r attachments=%d",
                            project.id, project.title, project.developer, project.keywords,
                            project.summary, len(attachments))
        reason = regulation_reason(project, card_text)
        failed = 0
        document_texts = []
        llm_documents = []
        fallback_documents = []
        for url, label in attachments.items():
            try:
                response = await self.context.request.get(url, timeout=30000)
                try:
                    length = int(response.headers.get("content-length", "0"))
                    if not response.ok or length > ATTACHMENT_LIMIT:
                        raise ValueError("Вложение недоступно или слишком велико")
                    data = await response.body()
                    if len(data) > ATTACHMENT_LIMIT:
                        raise ValueError("Вложение слишком велико")
                    document = await asyncio.to_thread(extract_document, data, url + " " + label)
                    if not document.strip():
                        raise ValueError("В документе нет текстового слоя")
                    document_texts.append((label or url, document))
                    if is_primary_document(label, url):
                        llm_documents.append((label or url, document))
                    elif not AUXILIARY_DOCUMENT.search(f"{label} {url}"):
                        fallback_documents.append((label or url, document))
                    if not reason and (document_reason := evidence(document)):
                        reason = document_reason
                finally:
                    await response.dispose()
            except Exception as error:
                failed += 1
                logging.warning("Вложение проекта %s: %s", project.id, type(error).__name__)
        if reason and self.classifier is not None:
            sources = llm_documents or fallback_documents or [("карточка проекта", card_text)]
            logging.info("LLM документы %s: %s", project.id,
                         ", ".join(label for label, _ in sources))
            result = await self.classifier.classify(project, card_text, sources)
            logging.info("LLM проект %s: related=%s reason=%s",
                         project.id, result.related, result.reason or "нет причины")
            mintrans_project = bool(MINTRANS.search(project.developer or ""))
            if not result.related and not mintrans_project:
                return None
            if mintrans_project and not result.related:
                logging.warning("LLM не согласился, но проект %s оставлен: разработчик Минтранс России",
                                project.id)
            project.summary = result.summary
            return result.reason or reason
        if reason:
            if debug:
                logging.warning("DEBUG проект %s совпал: %s", project.id, reason)
            return reason
        if failed:
            raise RuntimeError(f"Не проверено вложений: {failed}")
        if debug:
            logging.warning("DEBUG проект %s исключён: нет совпадения разработчика или ключевого слова",
                            project.id)
        return None


class Store:
    def __init__(self, path, first_date):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL,
                message TEXT, next_attempt TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0
            )""")
            self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            self.db.execute("INSERT OR IGNORE INTO meta VALUES ('first_date', ?)", (first_date.isoformat(),))

    def since(self, today, overlap):
        settings = dict(self.db.execute("SELECT key, value FROM meta").fetchall())
        start = date.fromisoformat(settings["first_date"])
        last = date.fromisoformat(settings.get("last_scan", start.isoformat()))
        return max(start, min(today, last) - timedelta(days=overlap))

    def scanned(self, today):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('last_scan', ?)", (today.isoformat(),))

    def add(self, project):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO projects (id, project, status) VALUES (?, ?, 'new')",
                            (project.id, json.dumps(asdict(project), ensure_ascii=False)))

    def requeue_excluded(self, identifier=""):
        query = "UPDATE projects SET status='new', message=NULL, next_attempt='', attempts=0 WHERE status='excluded'"
        params = ()
        if identifier and identifier != "*":
            query += " AND id=?"
            params = (identifier,)
        with self.db:
            self.db.execute(query, params)

    def pending(self, status):
        now = datetime.now(MOSCOW).isoformat()
        debug_id = os.getenv("DEBUG_PROJECT_ID", "").strip()
        if debug_id:
            return self.db.execute(
                "SELECT * FROM projects WHERE status = ? AND next_attempt <= ? "
                "ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, rowid",
                (status, now, debug_id),
            ).fetchall()
        return self.db.execute("SELECT * FROM projects WHERE status = ? AND next_attempt <= ? ORDER BY rowid",
                               (status, now)).fetchall()

    def finish(self, identifier, status, body=None):
        with self.db:
            self.db.execute("UPDATE projects SET status=?, message=?, next_attempt='', attempts=0 WHERE id=?",
                            (status, body, identifier))

    def retry(self, row, seconds=0):
        delay = max(seconds, min(3600, 60 * 2 ** min(row["attempts"], 6)))
        with self.db:
            self.db.execute("UPDATE projects SET next_attempt=?, attempts=attempts+1 WHERE id=?",
                            ((datetime.now(MOSCOW) + timedelta(seconds=delay)).isoformat(), row["id"]))


class TelegramError(RuntimeError):
    def __init__(self, description, retry_after=0):
        super().__init__(description)
        self.retry_after = retry_after


async def send(request, token, chat, body, *, preview=False):
    try:
        response = await request.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat, "text": body, "parse_mode": "HTML",
                  "link_preview_options": {"is_disabled": not preview}},
            max_redirects=0, timeout=30000,
        )
    except Exception:
        raise TelegramError("Ошибка соединения с Telegram") from None
    try:
        try:
            payload = await response.json()
        except Exception:
            payload = {}
        if not (response.ok and payload.get("ok") is True):
            raise TelegramError(f"Telegram вернул HTTP {response.status}",
                                payload.get("parameters", {}).get("retry_after", 0))
    finally:
        await response.dispose()


async def cycle(portal, store, lookback, sender, rescan_excluded=None, browser=None):
    today = datetime.now(MOSCOW).date()
    failures = 0
    try:
        async for project in portal.scan(store.since(today, lookback)):
            store.add(project)
        store.scanned(today)
    except Exception as error:
        failures += 1
        logging.warning("Ошибка просмотра списка: %s", error)
    if browser is not None:
        try:
            await portal.recreate_context(browser)
        except Exception as error:
            failures += 1
            logging.warning("Не удалось подготовить браузер для карточек: %s", error)
    if rescan_excluded is not None:
        store.requeue_excluded(rescan_excluded)
    for row in store.pending("new"):
        project = Project(**json.loads(row["project"]))
        try:
            reason = await portal.match(project)
            if reason:
                store.finish(project.id, "ready", message(project, reason))
            else:
                store.finish(project.id, "excluded")
        except Exception as error:
            failures += 1
            logging.warning("Карточка %s: %s", project.id, error)
            store.retry(row)
    for row in store.pending("ready"):
        try:
            await sender(row["message"])
            store.finish(row["id"], "sent")
            logging.info("Обработан проект %s", row["id"])
        except TelegramError as error:
            failures += 1
            logging.warning("Отправка %s: %s", row["id"], error)
            store.retry(row, error.retry_after)
            break
    return failures


async def run(args):
    import yaml
    config_path = Path(os.getenv("CONFIG_PATH", Path(__file__).with_name("config.yaml")))
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    config = config or {}
    env = lambda name, section, default="": os.getenv(name, config.get(section, {}).get(name, default))
    token = env("TELEGRAM_BOT_TOKEN", "telegram").strip()
    chat = env("TELEGRAM_CHAT_ID", "telegram").strip()
    admin_chat = env("TELEGRAM_ADMIN_CHAT_ID", "telegram").strip()
    if not args.dry_run and (not re.fullmatch(r"\d+:[\w-]+", token) or not chat):
        raise SystemExit("Задайте TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.")
    interval = int(env("POLL_INTERVAL_SECONDS", "runtime", "300"))
    if interval < 30 or args.days < 1:
        raise SystemExit("Интервал должен быть от 30 секунд, --days от 1.")
    if args.dry_run:
        path = ":memory:"
    else:
        path = Path(env("DATABASE_PATH", "paths", "data/bot.sqlite3"))
        path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(path, datetime.now(MOSCOW).date() - timedelta(days=args.days - 1))
    try:
        async with async_playwright() as playwright:
            async def launch_browser():
                return await playwright.chromium.launch(
                    executable_path=os.getenv("CHROMIUM_EXECUTABLE") or None,
                    args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
                )
            browser = await launch_browser()
            context = await browser.new_context()
            telegram_request = await playwright.request.new_context()
            gigachat_request = await playwright.request.new_context(ignore_https_errors=True)
            max_pages = int(env("REGULATION_MAX_PAGES", "sources", "20"))
            debug_id = env("DEBUG_PROJECT_ID", "debug").strip()
            credentials = env("GIGACHAT_CREDENTIALS", "gigachat").strip()
            enabled_value = env("GIGACHAT_ENABLED", "gigachat", "1" if credentials else "0")
            llm_enabled = enabled_value.casefold() in {"1", "true", "yes", "да"}
            classifier = None
            if llm_enabled:
                if not credentials:
                    raise SystemExit("Задайте GIGACHAT_CREDENTIALS или отключите GIGACHAT_ENABLED.")
                classifier = GigaChatClassifier(
                    gigachat_request, credentials,
                    model=env("GIGACHAT_MODEL", "gigachat", "GigaChat"),
                    scope=env("GIGACHAT_SCOPE", "gigachat", "GIGACHAT_API_PERS"),
                    max_chars=int(env("GIGACHAT_MAX_CHARS", "gigachat", "50000")),
                    oauth_url=env("GIGACHAT_OAUTH_URL", "gigachat",
                                  "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"),
                    api_url=env("GIGACHAT_API_URL", "gigachat",
                                "https://gigachat.devices.sberbank.ru/api/v1/chat/completions"),
                )
                logging.info("GigaChat-фильтр включён, модель: %s", classifier.model)
            portal = Portal(context, env("REGULATION_LIST_URL", "sources") or PORTAL,
                            max_pages, debug_id, args.only_project,
                            browser, launch_browser, classifier)
            async def sender(body):
                if args.dry_run:
                    print(body, flush=True)
                else:
                    await send(telegram_request, token, chat, body)
                    await asyncio.sleep(1.1)
            async def alert(failures):
                if admin_chat and not args.dry_run:
                    await send(telegram_request, token, admin_chat,
                               f"⚠️ Ошибки проверки regulation.gov.ru: {failures}")
            try:
                while True:
                    failures = await cycle(portal, store, max(2, args.days), sender,
                                           args.rescan_excluded, browser)
                    logging.info("Проверка завершена. Ошибок: %d", failures)
                    if failures:
                        await alert(failures)
                    if args.once or args.dry_run:
                        return int(bool(failures))
                    await asyncio.sleep(interval)
            finally:
                await telegram_request.dispose()
                await gigachat_request.dispose()
                if portal.browser is not None:
                    await portal.browser.close()
    finally:
        store.db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Мониторинг проектов regulation.gov.ru")
    parser.add_argument("--once", action="store_true", help="выполнить одну проверку")
    parser.add_argument("--dry-run", action="store_true", help="вывести сообщения без отправки и записи в БД")
    parser.add_argument("--days", type=int, default=1, help="глубина первой проверки в календарных днях")
    parser.add_argument("--only-project", metavar="ID",
                        help="обработать и отправить только указанный ID проекта")
    parser.add_argument("--rescan-excluded", metavar="ID", nargs="?", const="*",
                        help="повторно проверить исключённые проекты; можно указать один ID")
    log_path = Path(os.getenv("LOG_PATH", "data/bot.log"))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler(log_path, encoding="utf-8")])
    raise SystemExit(asyncio.run(run(parser.parse_args())))

