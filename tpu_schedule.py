import base64
import datetime as dt
import http.client
import http.cookiejar
import json
import logging
import os
import re
import sqlite3
import ssl
import sys
import time
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

GROUP = "8К64"
ROOT = "https://ro-rasp.tpu.ru"
CACHE = Path(__file__).parent / "db" / "tpu_schedule.sqlite"
REFRESH_INTERVAL = 24 * 60 * 60
TIMEOUT = 5
LOG = logging.getLogger(__name__)


def monday(day):
    return day - dt.timedelta(days=day.weekday())


def academic_week(day):
    year = day.year
    start = monday(dt.date(year, 9, 1))
    if day < start:
        year -= 1
        start = monday(dt.date(year, 9, 1))
    return year, (day - start).days // 7 + 1


def week_url(day):
    year, week = academic_week(day)
    return f"{ROOT}/gruppa_45259/{year}/{week}/view.html"


def _client():
    context = ssl.create_default_context()
    if sys.platform == "darwin" and not any(
        os.getenv(k) for k in ("SSL_CERT_FILE", "SSL_CERT_DIR")
    ):
        try:
            import truststore
        except ImportError:
            pass
        else:
            context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )


def _read(client, request):
    with client.open(request, timeout=TIMEOUT) as response:
        body = response.read(2_000_001)
        if len(body) > 2_000_000 or not response.geturl().startswith(ROOT + "/"):
            raise ValueError("Неожиданный ответ ТПУ")
        return body.decode("utf-8")


def _subject_names(client, url, page, table):
    fields = table.select("[data-encrypt]")
    if not fields:
        return
    meta = {tag.get("name"): tag.get("content") for tag in page.select("meta[content]")}
    data = urllib.parse.urlencode({"content": meta["encrypt"], "token": "token"})
    request = urllib.request.Request(
        ROOT + "/data/encrypt/decrypt.html",
        data=data.encode(),
        headers={
            "X-Requested-With": "XMLHttpRequest",
            "Referer": url,
            "X-CSRF-Token": meta["csrf-token"],
        },
    )
    key = json.loads(_read(client, request))["content"]
    if not isinstance(key, str) or not key:
        raise ValueError("Не получены названия дисциплин")

    def decode(value):
        raw = base64.b64decode(value, validate=True).decode()
        text = "".join(chr(ord(c) ^ ord(key[i % len(key)])) for i, c in enumerate(raw))
        text = " ".join(text.split())
        if not text.isprintable() or not any(c.isalpha() for c in text):
            raise ValueError("Нечитаемое название дисциплины")
        return text

    for field in fields:
        field.string = decode(field["data-encrypt"])
        if field.get("data-title"):
            field["title"] = decode(field["data-title"])


def _lessons(cell, slot, start, end):
    parts = [[]]
    for node in cell.find_all(recursive=False):
        if node.name == "hr":
            parts.append([])
        else:
            parts[-1].append(node)
    previous = None
    for part in parts:
        if not part:
            continue
        kind = next((b for node in part if (b := node.find("b"))), None)
        if kind:
            label = next(
                (
                    tag
                    for node in part
                    for tag in node.select("[data-encrypt], span[title], a[href^='/event/']")
                ),
                None,
            )
            if label:
                name = label.get("title") or label.get_text(" ", strip=True)
                short = label.get_text(" ", strip=True)
            else:
                name = short = part[0].get_text(" ", strip=True).split("(")[0].strip()
            if not name or name == "-":
                raise ValueError("В ячейке нет названия предмета")
            previous = dict(
                slot=slot,
                start=start,
                end=end,
                name=name,
                short=short,
                type=kind.get_text(strip=True),
            )
        links = [a for node in part for a in node.select("a[href]")]

        def link(prefix):
            return next(
                (a.get_text(" ", strip=True) for a in links if a["href"].startswith(prefix)), None
            )

        teacher = link("/user_")
        if not previous or (not kind and not teacher):
            raise ValueError("Неизвестный формат занятия")
        text = " ".join(node.get_text(" ", strip=True) for node in part)
        subgroup = re.search(r"(?:подгруппа|п/г)\s*№?\s*([1-3])\b", text, re.I)
        yield dict(
            previous,
            teacher=teacher,
            building=link("/sooruzhenie_"),
            room=link("/pomeschenie_"),
            subgroup=int(subgroup[1]) if subgroup else None,
        )
    if not any(parts) and cell.get_text(strip=True):
        raise ValueError("Неизвестный формат ячейки")


def parse_week(html, first, client=None):
    from bs4 import BeautifulSoup

    page = BeautifulSoup(html, "html.parser")
    table = page.select_one("#raspisanie-table table")
    if (
        not page.title
        or not re.search(rf"группы\s+{GROUP}\b", page.title.get_text(), re.I)
        or not table
    ):
        raise ValueError("Страница другой группы или нет расписания")
    heads = table.select("thead th")[1:]
    if len(heads) not in (6, 7):
        raise ValueError("Неполная неделя")
    days = [{"lessons": [], "holiday": False} for _ in range(7)]
    for i, header in enumerate(heads):
        day = first + dt.timedelta(days=i)
        date = re.match(r"\d{2}\.\d{2}\.\d+", header.get_text(strip=True))
        if not date or date[0] not in (day.strftime("%d.%m.%y"), day.strftime("%d.%m.%Y")):
            raise ValueError("Даты ТПУ не совпали с запрошенной неделей")
    rows = table.select("tbody tr")
    if not rows:
        raise ValueError("Пустая таблица ТПУ")
    _subject_names(client, week_url(first), page, table)
    skip = [0] * len(heads)
    for slot, row in enumerate(rows, 1):
        cells = row.find_all("td", recursive=False)
        if not cells:
            raise ValueError("Нет строки расписания")
        times = re.findall(r"\d{2}:\d{2}", cells[0].get("title", ""))
        if len(times) != 2 or not dt.time.fromisoformat(times[0]) < dt.time.fromisoformat(times[1]):
            raise ValueError("Неизвестное время пары")
        columns = [i for i in range(len(heads)) if skip[i] < slot]
        if len(cells) != len(columns) + 1:
            raise ValueError("Неполная строка расписания")
        for i, cell in zip(columns, cells[1:]):
            span = int(cell.get("rowspan", 1))
            if not 1 <= span <= len(rows) - slot + 1:
                raise ValueError("Некорректная высота ячейки")
            skip[i] = slot + span - 1
            if "free-day" in cell.get("class", []):
                days[i]["holiday"] = "праздничн" in cell.get_text().lower()
            elif "cell" in cell.get("class", []) and span == 1:
                days[i]["lessons"].extend(_lessons(cell, slot, *times))
            else:
                raise ValueError("Неизвестная ячейка расписания")
    return days


def fetch_week(first):
    client = _client()
    return parse_week(_read(client, week_url(first)), first, client)


def _cached_week(first):
    key = week_url(first)
    with closing(sqlite3.connect(CACHE, timeout=2 * TIMEOUT + 2)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS weeks (url TEXT PRIMARY KEY, attempted REAL, "
            "updated REAL, data TEXT)"
        )
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT attempted, updated, data FROM weeks WHERE url=?", (key,)
        ).fetchone()
        attempted, updated, data = row or (None, None, None)
        now = time.time()
        if attempted is None or now - attempted >= REFRESH_INTERVAL:
            attempted = now
            try:
                data = json.dumps(fetch_week(first), ensure_ascii=False)
                updated = now
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                KeyError,
                TypeError,
                ImportError,
            ) as exc:
                LOG.warning("Не удалось обновить %s (%s)", key, type(exc).__name__)
            db.execute(
                "INSERT OR REPLACE INTO weeks VALUES (?, ?, ?, ?)", (key, attempted, updated, data)
            )
        return json.loads(data) if data else None, updated != attempted


class ScheduleQuery:
    def __init__(self):
        self.weeks = {}
        self.used = False
        self.missing = 0
        self.stale = False
        self.notices = {}

    def record(self, data, stale, guest):
        self.used = True
        if guest:
            self.notices[f"Расписание группы {GROUP}."] = None
        if data is None or stale:
            self.stale = True
            if data is None:
                self.missing += 1
                self.notices["Расписание ТПУ недоступно. Показываю местное расписание, возможны изменения."] = None
            else:
                self.notices["Не удалось обновить расписание ТПУ. Показываю сохранённую копию этой недели."] = None

    def annotate(self, result):
        if self.used and isinstance(result, dict):
            result["schedule_fresh"] = not self.stale and "error" not in result
            if self.notices:
                result["schedule_notice"] = " ".join(self.notices)


_active = ContextVar("tpu_schedule_query", default=None)


@contextmanager
def query():
    current = _active.get()
    if current is not None:
        yield current
        return
    current = ScheduleQuery()
    token = _active.set(current)
    try:
        yield current
    finally:
        _active.reset(token)


def schedule_for(day):
    try:
        with query() as current:
            first = monday(day)
            if first not in current.weeks:
                current.weeks[first] = _cached_week(first)
            days, stale = current.weeks[first]
        if days is not None:
            result = days[day.weekday()]
            if isinstance(result, dict) and isinstance(result.get("lessons"), list):
                return result, stale
    except (sqlite3.Error, ValueError, IndexError, TypeError, KeyError, OverflowError) as exc:
        LOG.warning("Ошибка кэша расписания ТПУ (%s)", type(exc).__name__)
    return None, True
