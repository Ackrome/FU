"""Сбор плейлиста страны из API потоков TVIVU без скачивания файлов кнопки .m3u."""

import base64
import binascii
import json
import math
import re
import sys
import time
from collections import Counter
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from tqdm import tqdm

from hls_check import HlsTemporaryError, check_hls
from playlist_progress import PlaylistProgress
from playlist_ui import choose_action, choose_countries


BASE_URL = "https://tvivu.com"
OUTPUT_DIR = Path(__file__).resolve().parent / "channels_nolinkm3u8"
TIMEOUT = (10, 30)  # Подключение и ожидание ответа, секунды.
CACHE_TTL = 24 * 60 * 60
REQUEST_DELAY = 1.0  # Минимальная пауза между HTTP-запросами, включая повторы.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
OUTPUT_DIR.mkdir(exist_ok=True, parents=True)


class ServerPause(Exception):
    """Сайт просит приостановить запросы; seconds задаёт срок ожидания."""

    def __init__(self, seconds):
        self.seconds = seconds
        self.can_resume = False
        super().__init__(f"Сайт просит подождать {seconds} сек.")


class PacedHTTPAdapter(HTTPAdapter):
    """Одна очередь запросов с паузой, в том числе для редиректов и повторов."""

    def __init__(self):
        # Скрытые повторы urllib3 обошли бы нашу паузу.
        super().__init__(max_retries=0)
        self.next_request_at = 0.0
        self.retries = 0

    def send(self, request, **kwargs):
        attempts = 3 if request.method == "GET" else 1
        for attempt in range(attempts):
            if attempt:
                self.retries += 1
            delay = self.next_request_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            try:
                response = super().send(request, **kwargs)
            except (requests.ConnectionError, requests.Timeout):
                if attempt == attempts - 1:
                    raise
                continue
            finally:
                self.next_request_at = time.monotonic() + REQUEST_DELAY
            if response.status_code not in {500, 502, 504} or attempt == attempts - 1:
                return response
            response.close()


def wait_for_retry(retry_at):
    """Показать обратный отсчёт; Ctrl+C прерывает ожидание без новых запросов."""
    remaining = max(0, math.ceil(retry_at - time.time()))
    if not remaining:
        return
    print("После паузы сбор продолжится автоматически. Ctrl+C для выхода.", flush=True)
    with tqdm(total=remaining, desc="Пауза сайта", unit="с",
              bar_format="{desc}: {bar} осталось {postfix}") as progress:
        previous = remaining
        while True:
            remaining = max(0, math.ceil(retry_at - time.time()))
            progress.update(max(0, previous - remaining))
            previous = remaining
            hours, rest = divmod(remaining, 3600)
            minutes, seconds = divmod(rest, 60)
            progress.set_postfix_str(f"{hours:02}:{minutes:02}:{seconds:02}")
            if remaining == 0:
                break
            time.sleep(min(1.0, max(0, retry_at - time.time())))
    print("Пауза завершена, продолжаю сбор.", flush=True)


def save_cooldown(seconds):
    """Сохранить серверную паузу до начала ожидания, в том числе на случай Ctrl+C."""
    path = OUTPUT_DIR / ".tvivu_retry_at"
    retry_at = time.time() + seconds
    if path.exists():
        previous = float(path.read_text(encoding="utf-8"))
        if not math.isfinite(previous):
            raise ValueError("Некорректное время окончания паузы сайта.")
        retry_at = max(retry_at, previous)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(str(retry_at), encoding="utf-8")
    temporary.replace(path)


def wait_for_cooldown():
    """Выдержать сохранённую паузу до любого следующего запроса к сайту."""
    path = OUTPUT_DIR / ".tvivu_retry_at"
    if path.exists():
        retry_at = float(path.read_text(encoding="utf-8"))
        if not math.isfinite(retry_at):
            raise ValueError("Некорректное время окончания паузы сайта.")
        wait_for_retry(retry_at)
        path.unlink(missing_ok=True)


def check_response(response):
    """Не скрывать длительный Retry-After внутри автоматических повторов."""
    if response.status_code == 429 or (
        response.status_code == 503 and response.headers.get("Retry-After")
    ):
        retry_after = response.headers.get("Retry-After", "60")
        try:
            seconds = max(1, int(retry_after))
        except ValueError:
            try:
                seconds = max(1, int(parsedate_to_datetime(retry_after).timestamp() - time.time()) + 1)
            except (ValueError, TypeError, OverflowError):
                seconds = 60
        raise ServerPause(seconds)
    response.raise_for_status()


def create_session():
    """Настроить HTTP-клиент и два повтора временно неудачных запросов."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Referer": BASE_URL + "/",
        "Accept-Language": "en-US,en;q=0.9",
    })
    adapter = PacedHTTPAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def get_html(session, url):
    """Загрузить HTML; HTTP-ошибки передаются вызывающей функции."""
    response = session.get(url, timeout=TIMEOUT)
    check_response(response)
    return BeautifulSoup(response.text, "html.parser")


def get_countries(session):
    """Прочитать названия и ссылки на страны из каталога сайта."""
    soup = get_html(session, BASE_URL + "/countries")
    countries = {}
    for link in soup.select('a[href]'):
        url = urljoin(BASE_URL, link["href"])
        path = urlsplit(url).path
        if urlsplit(url).netloc != urlsplit(BASE_URL).netloc:
            continue
        if not re.fullmatch(r"/(?:tv-by-country|countries)/[^/]+/?", path):
            continue
        name_tag = link.select_one("span.font-medium")
        if name_tag:
            countries[name_tag.get_text(" ", strip=True)] = url
    if not countries:
        raise ValueError("Не найден список стран: возможно, изменилась разметка сайта.")
    return countries


def country_catalog(session):
    """Использовать локальный каталог в течение суток и при недоступности сайта."""
    path = OUTPUT_DIR / ".countries.json"
    cached = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data and all(
                isinstance(name, str) and isinstance(url, str)
                and re.fullmatch(r"https://tvivu\.com/(?:countries|tv-by-country)/[^/?#]+/?", url)
                for name, url in data.items()
            ):
                cached = data
                if 0 <= time.time() - path.stat().st_mtime < CACHE_TTL:
                    return cached
        except (ValueError, OSError):
            pass
    if cached and (OUTPUT_DIR / ".tvivu_retry_at").exists():
        return cached
    wait_for_cooldown()
    try:
        print("Загружаю список стран с TVIVU...", flush=True)
        countries = get_countries(session)
    except (requests.RequestException, ValueError):
        if not cached:
            raise
        print("Сайт недоступен. Использую последний сохранённый каталог.")
        return cached
    write_json(path, countries)
    return countries


def get_channels(session, country_url):
    """Обойти страницы страны с прогрессом и убрать повторяющиеся каналы."""
    channels = {}
    visited = set()
    url = country_url
    reported_total = None
    with tqdm(desc="Список каналов", unit="кан.", postfix={"страниц": 0}) as progress:
        while url:
            if url in visited:
                raise ValueError("Пагинация зациклилась: сбор страны не завершён.")
            visited.add(url)
            soup = get_html(session, url)
            # Число каналов опубликовано в JSON-LD самой страницы.
            # Оно нужно только для шкалы, а не для определения конца обхода.
            if reported_total is None:
                for script in soup.select('script[type="application/ld+json"]'):
                    try:
                        data = json.loads(script.get_text())
                    except ValueError:
                        continue
                    if isinstance(data, dict) and data.get("@type") == "CollectionPage":
                        count = data.get("numberOfItems")
                        entity = data.get("mainEntity")
                        if isinstance(entity, dict):
                            count = entity.get("numberOfItems", count)
                        if type(count) is int and count > 0:
                            reported_total = count
                            progress.total = count
                            break
            found_before = len(channels)
            page_channels = 0
            for link in soup.select('a[href^="/watch/"]'):
                match = re.fullmatch(r"/watch/([^/]+)/?", urlsplit(link["href"]).path)
                if match is None:
                    continue
                slug = match.group(1)
                name_tag = link.select_one('[data-notranslate="true"], span.font-medium')
                name = name_tag.get_text(" ", strip=True) if name_tag else slug
                channels.setdefault(slug, name)
                page_channels += 1
            if not page_channels:
                raise ValueError(f"На странице {url} не найдены каналы.")
            if reported_total is not None and len(channels) > reported_total:
                progress.total = None  # Счётчик сайта успел устареть.
            progress.set_postfix(страниц=len(visited), refresh=False)
            progress.update(len(channels) - found_before)
            progress.refresh()
            next_link = soup.select_one('a[aria-label="Next page"]')
            if next_link is None or "pointer-events-none" in next_link.get("class", []):
                break
            next_url = urljoin(url, next_link.get("href", ""))
            if (urlsplit(next_url).netloc != urlsplit(country_url).netloc
                    or urlsplit(next_url).path.rstrip("/") != urlsplit(country_url).path.rstrip("/")):
                raise ValueError("Неожиданная ссылка на следующую страницу страны.")
            url = next_url
        progress.total = len(channels)
        progress.refresh()
    return channels


def decode_stream_url(value):
    """Декодировать URL вида ~base64url и проверить адрес для строки плейлиста."""
    if not isinstance(value, str) or not value:
        raise ValueError("У потока нет строкового URL.")
    if value.startswith("~"):
        raw = value[1:]
        try:
            value = base64.b64decode(raw + "=" * (-len(raw) % 4),
                                     altchars=b"-_", validate=True).decode("utf-8")
        except (binascii.Error, UnicodeError, ValueError) as error:
            raise ValueError("Некорректный закодированный URL потока.") from error
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("URL потока содержит пробелы или управляющие символы.")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Ожидается абсолютный HTTP(S)-адрес потока.")
    return value


def get_stream_sources(session, slug, fallback_name=None):
    """Вернуть уникальные HLS-источники и доступные метаданные канала."""
    response = session.get(f"{BASE_URL}/api/channels/{quote(slug, safe='')}/streams",
                           timeout=TIMEOUT)
    check_response(response)
    data = response.json()
    if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("streams"), list):
        raise ValueError("API потоков вернул неожиданный формат ответа.")
    if data.get("geoBlocked") is True:
        return []
    streams = data["streams"]
    if any(not isinstance(stream, dict) for stream in streams):
        raise ValueError("API потоков вернул некорректный список источников.")
    candidates = [stream for stream in streams
                  if str(stream.get("streamType", "")).lower() == "hls"
                  and stream.get("neverOk") is not True]
    candidates.sort(key=lambda stream: bool(stream.get("box")))
    name = data.get("name")
    if not isinstance(name, str) or not name.strip():
        name = fallback_name or slug
    metadata = {}
    for field, attr in (("tvgId", "tvg-id"), ("countryCode", "tvg-country"),
                        ("language", "tvg-language")):
        if isinstance(data.get(field), str) and data[field].strip():
            metadata[attr] = data[field]
    logo = data.get("logoUrl") or data.get("logo")
    glyph = data.get("glyph")
    if isinstance(logo, str) and logo.startswith(("https://", "http://", "/")):
        metadata["tvg-logo"] = urljoin(BASE_URL, logo)
    elif isinstance(glyph, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", glyph):
        metadata["tvg-logo"] = f"{BASE_URL}/g/{glyph}"
    sources = {}
    invalid_url = None
    for stream in candidates:
        try:
            url = decode_stream_url(stream.get("url"))
        except ValueError as error:
            invalid_url = error
            continue
        sources[url] = {"name": name, "url": url, **metadata}
    if not sources and invalid_url is not None:
        raise invalid_url
    return list(sources.values())


def expired(url):
    """Истёк ли явно указанный срок ссылки в секундах Unix."""
    for value in parse_qs(urlsplit(url).query).get("exp", []):
        if re.fullmatch(r"[0-9]{1,10}", value) and int(value) <= time.time():
            return True
    return False


def first_available(sources, tried, on_check):
    """Проверить кандидатов по очереди. Временная ошибка оставляет канал для повтора."""
    temporary = None
    for entry in sources:
        url = entry["url"]
        if url in tried or expired(url):
            continue
        on_check(entry["name"], len(tried))
        tried.add(url)
        try:
            if check_hls(url):
                return entry
        except HlsTemporaryError as error:
            temporary = error
    if temporary:
        raise temporary
    return None


def get_stream_entry(session, slug, fallback_name=None):
    """Вернуть первый источник, для которого удалось получить манифест HLS."""
    sources = get_stream_sources(session, slug, fallback_name)
    return first_available(sources, set(), lambda name, index: None)


def get_stream_url(session, slug):
    """Получить только URL выбранного HLS-потока, если он доступен."""
    entry = get_stream_entry(session, slug)
    return entry["url"] if entry else None


def country_filename(country):
    """Сформировать безопасное имя файла из названия страны на сайте."""
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", country).rstrip(" .")
    if not filename:
        raise ValueError("Пустое имя файла страны.")
    return filename


def progress_path(country):
    return OUTPUT_DIR / f".{country_filename(country)}.streams.progress.json"


def load_progress(country):
    """Прочитать результаты незавершённого сбора, если они есть."""
    path = progress_path(country)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        valid = (
            isinstance(data, dict) and data.get("version") == 1
            and data.get("source") == "tvivu-streams"
            and data.get("country") == country
            and isinstance(data.get("channels"), dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in data["channels"].items())
            and isinstance(data.get("processed"), list)
            and all(isinstance(x, str) and x in data["channels"] for x in data["processed"])
            and len(data["processed"]) == len(set(data["processed"]))
            and isinstance(data.get("entries"), dict)
            and isinstance(data.get("pending", {}), dict)
            and all(slug in data["channels"] and slug not in data["processed"]
                    for slug in data.get("pending", {}))
            and isinstance(data.get("no_hls", {}), dict)
            and all(slug in data["processed"] and slug not in data["entries"]
                    and isinstance(stamp, (int, float)) and math.isfinite(stamp)
                    for slug, stamp in data.get("no_hls", {}).items())
            and all(slug in data["processed"] for slug in data["entries"])
            and isinstance(data.get("retry_at", 0), (int, float))
            and math.isfinite(data.get("retry_at", 0))
            and isinstance(data.get("catalog_at", 0), (int, float))
            and math.isfinite(data.get("catalog_at", 0))
            and data.get("mode", "new") in ("new", "update")
            and type(data.get("unavailable", 0)) is int
            and 0 <= data.get("unavailable", 0) <= len(data["processed"]) - len(data["entries"])
        )
        if not valid:
            raise ValueError("неверный формат")
        for entry in (*data["entries"].values(), *data.get("pending", {}).values()):
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ValueError("неверная запись канала")
            decode_stream_url(entry.get("url"))
            checked_at = entry.get("checked_at", 0)
            if not isinstance(checked_at, (int, float)) or not math.isfinite(checked_at):
                raise ValueError("неверное время проверки")
    except (ValueError, TypeError, OverflowError) as error:
        raise ValueError(f"Повреждён {path.name} ({error}). Выберите «Собрать заново».") from error
    return data


def write_json(path, data):
    """Заменить JSON только после записи целого документа."""
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def save_progress(country, data):
    write_json(progress_path(country), data)


def playlist_path(country, partial=False):
    suffix = ".partial.m3u8" if partial else ".m3u8"
    return OUTPUT_DIR / (country_filename(country) + suffix)


def read_saved(country):
    """Прочитать файл сборщика, включая старые записи без идентификатора."""
    path = playlist_path(country)
    if not path.exists():
        return []
    records = []
    info = None
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            if info:
                raise ValueError(f"В {path.name} у канала отсутствует URL.")
            info = line
        elif line and not line.startswith("#"):
            if not info:
                raise ValueError(f"В {path.name} у адреса отсутствует EXTINF.")
            header = re.match(r'^(?:[^",]|"[^"]*")*,', info)
            if not header:
                raise ValueError(f"Неполная строка EXTINF в {path.name}.")
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', header.group()))
            title = info[header.end():].strip()
            records.append({**attrs, "name": title, "url": decode_stream_url(line)})
            info = None
    if info:
        raise ValueError(f"В {path.name} у последнего канала отсутствует URL.")
    if not records:
        raise ValueError(f"{path.name} не содержит записей каналов.")
    return records


def match_saved(records, channels):
    """Сопоставить записи по slug, старые записи — только по уникальному названию."""
    names = Counter(name.casefold() for name in channels.values())
    old_names = Counter(item["name"].casefold() for item in records)
    by_name = {name.casefold(): slug for slug, name in channels.items() if names[name.casefold()] == 1}
    matched = {}
    for item in records:
        slug = item.get("tvivu-slug")
        key = item["name"].casefold()
        if not slug and old_names[key] == 1:
            slug = by_name.get(key)
        if slug in channels:
            matched[slug] = item
    return matched


def save_playlist(country, entries, output_dir=None, *, partial=False):
    """Записать плейлист в UTF-8 и сделать TXT-копию завершённого результата."""
    if not entries:
        raise ValueError("Плейлист пуст. Существующий файл не изменён.")
    directory = OUTPUT_DIR if output_dir is None else Path(output_dir)
    path = directory / playlist_path(country, partial).name
    blocks = []
    for item in entries:
        if not isinstance(item, dict):
            item = {"name": item[0], "url": item[1]}
        title = " ".join(item["name"].split())
        attrs = {"group-title": country, "tvg-name": title}
        for key in ("tvivu-slug", "tvg-id", "tvg-logo", "tvg-country", "tvg-language"):
            if isinstance(item.get(key), str) and item[key]:
                attrs[key] = item[key]
        fields = []
        for key, value in attrs.items():
            value = " ".join(value.split()).replace('"', "'")
            fields.append(f'{key}="{value}"')
        url = decode_stream_url(item["url"])
        blocks.append(f'#EXTINF:-1 {" ".join(fields)},{title}\n{url}')
    content = ("#EXTM3U\n" + "\n\n".join(blocks) + "\n").encode("utf-8")
    targets = [path] if partial else [path, path.with_suffix(".txt")]
    for target in targets:
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(target)
    return path


def check_saved(country):
    """Проверить все записи готового файла, не меняя плейлист и прогресс."""
    records = read_saved(country)
    if not records:
        print(f"{country} — готового плейлиста нет.")
        return False
    problems = []
    working = unavailable = errors = 0
    with PlaylistProgress(country, len(records), check_only=True) as panel:
        def show(name, stage):
            done = working + unavailable + errors
            panel.show(name, stage, fetched=done, checked=done, working=working,
                       unavailable=unavailable, skipped=0, errors=errors, retries=0)

        for record in records:
            name = record["name"]
            panel.set_country_code(record.get("tvg-country", ""))
            show(name, "Проверка HLS")
            try:
                if not expired(record["url"]) and check_hls(record["url"]):
                    working += 1
                    stage = "Доступен"
                else:
                    unavailable += 1
                    stage = "Недоступен"
                    problems.append(f"{name} — ссылка устарела или манифест недоступен.")
            except HlsTemporaryError as error:
                errors += 1
                stage = "Ошибка"
                problems.append(f"{name} — {error}.")
            show(name, stage)
        show("", "Проверка завершена. Файл не изменён.")
    for problem in problems:
        print(problem)
    return not problems


def recent_skips(country):
    """Вернуть время последнего подтверждённого отсутствия HLS по каналам."""
    path = OUTPUT_DIR / f".{country_filename(country)}.no_hls.json"
    try:
        stamps = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(stamps, dict):
            return {slug: stamp for slug, stamp in stamps.items()
                    if isinstance(stamp, (int, float)) and 0 <= time.time() - stamp < CACHE_TTL}
    except (OSError, ValueError, OverflowError):
        pass
    return {}


def requeue_stale(state):
    """Оставить устаревшие записи в контрольной точке до повторной проверки."""
    entries = state["entries"]
    now = time.time()
    skips = state.get("no_hls", {})
    stale = {slug for slug, stamp in skips.items() if not 0 <= now - stamp < CACHE_TTL}
    stale.update(slug for slug, entry in entries.items()
                 if not entry.get("checked_at") or not 0 <= now - entry["checked_at"] < CACHE_TTL
                 or expired(entry["url"]))
    if stale:
        pending = state.setdefault("pending", {})
        for slug in stale:
            if slug in entries:
                pending[slug] = entries.pop(slug)
            else:
                skips.pop(slug)
        state["processed"] = [s for s in state["processed"] if s not in stale]
    return len(stale)


def collect_channels(session, state, saved):
    """Проверить каналы по порядку, запрашивая API только при необходимости."""
    country = state["country"]
    channels = state["channels"]
    entries = state["entries"]
    processed = set(state["processed"])
    pending = state.setdefault("pending", {})
    saved.update(pending)
    unavailable = state.get("unavailable", 0)
    skipped = len(processed) - len(entries) - unavailable
    errors = retries = 0
    adapter = session.get_adapter(BASE_URL) if isinstance(session, requests.Session) else None
    initial_retries = getattr(adapter, "retries", 0)

    def show(name, stage, checking=False):
        done = len(state["processed"]) + errors
        repeats = retries + getattr(adapter, "retries", 0) - initial_retries
        panel.show(name, stage, fetched=done + int(checking), checked=done, working=len(entries),
                   unavailable=unavailable, skipped=skipped, errors=errors, retries=repeats)

    def on_check(title, attempt):
        nonlocal retries
        if attempt:
            retries += 1
        show(title, "Проверка HLS", checking=True)

    def candidates(slug, name, tried):
        # Если сохранённый адрес работает, до запроса к API дело не дойдёт.
        if slug in saved:
            show(name, "Сохранённый URL")
            yield saved[slug]
        show(name, "Обновление URL" if tried else "Получение URL", checking=bool(tried))
        try:
            sources = get_stream_sources(session, slug, name)
            if sources and all(expired(item["url"]) for item in sources):
                raise HlsTemporaryError("У всех ссылок из API истёк срок действия.")
            yield from sources
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code not in {404, 410}:
                raise

    with PlaylistProgress(country, len(channels)) as panel:
        for record in entries.values():
            if record.get("tvg-country"):
                panel.set_country_code(record["tvg-country"])
                break
        show("", "Начинаю проверку")
        for slug, name in channels.items():
            if slug in processed:
                continue
            tried = set()
            try:
                entry = first_available(candidates(slug, name, tried), tried, on_check)
            except ServerPause:
                show("", "Пауза по запросу сайта")
                raise
            except (requests.RequestException, ValueError, HlsTemporaryError) as error:
                errors += 1
                show(name, "Ошибка")
                print(f"{name} — {error}")
                continue
            if entry:
                entries[slug] = {**entry, "tvivu-slug": slug, "checked_at": time.time()}
                panel.set_country_code(entry.get("tvg-country", ""))
                stage = "Доступен"
            elif tried:
                unavailable += 1
                state["unavailable"] = unavailable
                stage = "Недоступен"
            else:
                skipped += 1
                state.setdefault("no_hls", {})[slug] = time.time()
                stage = "Пропущен"
            pending.pop(slug, None)
            state["processed"].append(slug)
            save_progress(country, state)
            show(name, stage)
        show("", "Остались ошибки" if errors else "Обход завершён")


def export_country(session, country, country_url, restart=False, *, mode="resume"):
    """Собрать, продолжить или обновить плейлист. Готовый файл заменяется последним."""
    if restart:
        mode = "new"
    try:
        state = load_progress(country)
    except ValueError:
        if mode != "new":
            raise
        state = None
    if state and state.get("retry_at", 0) > time.time():
        raise ServerPause(math.ceil(state["retry_at"] - time.time()))
    resume = state if mode == "resume" else None
    if resume:
        resume.setdefault("catalog_at", progress_path(country).stat().st_mtime)
    fresh = not resume or time.time() - resume["catalog_at"] >= CACHE_TTL
    if fresh:
        print(f"\n{country} — собираю список каналов...", flush=True)
        if resume:
            mode = resume.get("mode", "new")
        state = {
            "version": 1, "source": "tvivu-streams", "country": country,
            "mode": "update" if mode == "update" else "new",
            "channels": get_channels(session, country_url),
            "catalog_at": time.time(),
            "processed": [], "entries": {}, "retry_at": 0,
        }
    channels = state["channels"]
    saved = match_saved(read_saved(country), channels) if state.get("mode") == "update" else {}
    if fresh:
        if resume:
            previous = {**resume.get("pending", {}), **resume["entries"]}
            state["pending"] = {s: previous[s] for s in channels if s in previous}
        if mode == "update":
            skips = recent_skips(country)
            state["no_hls"] = {s: skips[s] for s in channels if s in skips
                               and s not in saved and s not in state.get("pending", {})}
            state["processed"] = list(state["no_hls"])
        save_progress(country, state)
        playlist_path(country, partial=True).unlink(missing_ok=True)

    def write_result(partial):
        entries = state["entries"]
        ordered = [entries[s] for s in channels if s in entries and (not partial or not expired(entries[s]["url"]))]
        if ordered:
            path = save_playlist(country, ordered, partial=partial)
            label = "Промежуточный плейлист" if partial else "Готовый плейлист"
            print(f"{label} — {path} ({len(ordered)} кан.)")
            if not partial:
                print(f"Текстовая копия — {path.with_suffix('.txt')}")
        elif partial:
            playlist_path(country, partial=True).unlink(missing_ok=True)

    requeue_stale(state)
    try:
        collect_channels(session, state, saved)
        # Подписанная ссылка могла истечь за время обхода большой страны.
        if len(state["processed"]) == len(channels) and requeue_stale(state):
            save_progress(country, state)
            print("Повторно проверяю каналы, данные которых устарели во время сбора.")
            collect_channels(session, state, saved)
    except ServerPause as error:
        save_cooldown(error.seconds)
        state["retry_at"] = time.time() + error.seconds
        save_progress(country, state)
        error.can_resume = True
        write_result(partial=True)
        raise
    except KeyboardInterrupt:
        write_result(partial=True)
        raise
    if requeue_stale(state):
        save_progress(country, state)
    if len(state["processed"]) != len(channels):
        write_result(partial=True)
        print(f"{country} — сбор не завершён. Выберите «Продолжить предыдущий сбор».")
        return False
    write_json(OUTPUT_DIR / f".{country_filename(country)}.no_hls.json", state.get("no_hls", {}))
    write_result(partial=False)
    progress_path(country).unlink(missing_ok=True)
    playlist_path(country, partial=True).unlink(missing_ok=True)
    if not state["entries"]:
        print(f"{country} — доступных HLS-потоков нет. Готовый плейлист не изменён.")
        return False
    return True


def run_country(session, country, url, mode):
    """После паузы повторить текущую операцию с последней контрольной точки."""
    if mode == "check":
        return check_saved(country)
    while True:
        wait_for_cooldown()
        try:
            return export_country(session, country, url, mode=mode)
        except ServerPause as error:
            if error.can_resume:
                mode = "resume"
            else:
                save_cooldown(error.seconds)
            print(f"{country} — {error}", flush=True)


def main():
    """Показать два меню и выполнить выбранное действие для стран по очереди."""
    with create_session() as session:
        try:
            while True:
                try:
                    countries = country_catalog(session)
                    break
                except ServerPause as error:
                    save_cooldown(error.seconds)
                    print(error, flush=True)
            selected = []
            while True:
                selected = choose_countries(countries, initial=selected)
                if not selected:
                    return 0
                resumable = {name for name in selected if progress_path(name).exists()}
                saved = {name for name in selected if playlist_path(name).exists()}
                mode = choose_action(selected, resumable, saved)
                if not mode:
                    return 0
                if mode != "back":
                    break
        except (requests.RequestException, ValueError, OSError) as error:
            print(f"Ошибка загрузки каталога — {error}", file=sys.stderr)
            return 1

        failed = False
        for country in selected:
            if mode == "check" and country not in saved:
                continue
            try:
                if not run_country(session, country, countries[country], mode):
                    failed = True
            except (requests.RequestException, ValueError, OSError) as error:
                print(f"{country} — {error}", file=sys.stderr)
                failed = True
        return int(failed)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nОстановлено. Для возобновления выберите «Продолжить предыдущий сбор».")
        raise SystemExit(130)
