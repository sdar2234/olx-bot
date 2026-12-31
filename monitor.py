"""Мониторинг объявлений OLX Украина с уведомлениями в Telegram.

Один запуск = один проход по всем запросам из config.yaml.

    python monitor.py            обычный запуск
    python monitor.py --dry-run  показать сообщения в консоли, ничего не отправлять и не сохранять
    python monitor.py --pages 25 прочитать больше страниц, чем указано в max_pages
"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import random
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urljoin
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.yaml"
SEEN_FILE = BASE_DIR / "seen_ads.json"

OLX_URL = "https://www.olx.ua"
KYIV = ZoneInfo("Europe/Kyiv")
CURRENCY = "UAH"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
}
TIMEOUT = (10, 25)  # соединение, чтение
ATTEMPTS = 3
MAX_WAIT = 60  # дольше этого Retry-After не ждём: следующий запуск и так скоро

log = logging.getLogger("olx")


class ConfigError(Exception):
    """Ошибка настройки: без вмешательства пользователя работать нельзя."""


class FetchError(Exception):
    """Страницу не удалось получить или разобрать."""


class Blocked(FetchError):
    """OLX ответил 403/429 на все попытки."""


@dataclass
class Ad:
    id: str
    url: str
    title: str
    price: int | None  # None: цена не указана или не в гривне
    city: str
    published: str
    description: str | None  # None: в выдаче описания не было
    sort_key: str = ""
    for_parts: bool = False  # продавец отметил на OLX «На запчастини / не працює»


# ---------------------------------------------------------------- настройки


def load_config() -> dict:
    try:
        config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8-sig")) or {}
    except FileNotFoundError:
        raise ConfigError("Не найден config.yaml") from None
    except yaml.YAMLError as error:
        raise ConfigError(f"Ошибка в config.yaml: {error}") from None

    queries = config.get("queries")
    if not queries:
        raise ConfigError("В config.yaml нет ни одного запроса (queries)")
    for query in queries:
        missing = {"text", "min_price", "max_price"} - set(query)
        if missing:
            raise ConfigError(f"В запросе {query} не хватает: {', '.join(sorted(missing))}")
    return config


def load_seen() -> dict[str, dict]:
    if not SEEN_FILE.exists():
        return {}
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8-sig") or "{}")
    except json.JSONDecodeError as error:
        # Не начинаем с пустой базы: иначе все старые объявления придут заново.
        raise ConfigError(f"seen_ads.json повреждён ({error}). Исправьте его или замените на {{}}") from None


def save_seen(seen: dict[str, dict]) -> None:
    temp = SEEN_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(seen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    temp.replace(SEEN_FILE)


# ---------------------------------------------------------------- загрузка и разбор OLX


def fetch(session: requests.Session, url: str, params: dict | None = None) -> str:
    """Скачать страницу; при сетевых сбоях, 403, 429 и 5xx повторить с паузой."""
    problem, blocked = "", False
    for attempt in range(1, ATTEMPTS + 1):
        wait = 5 * attempt
        try:
            response = session.get(url, params=params, timeout=TIMEOUT)
        except requests.RequestException as error:
            problem, blocked = type(error).__name__, False
        else:
            status = response.status_code
            if status == 200:
                response.encoding = "utf-8"
                return response.text
            problem, blocked = f"HTTP {status}", status in (403, 429)
            if not blocked and status < 500:
                raise FetchError(problem)
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.isdigit():
                wait = min(int(retry_after), MAX_WAIT)
        if attempt < ATTEMPTS:
            log.warning("  %s, попытка %d из %d, пауза %d с", problem, attempt, ATTEMPTS, wait)
            time.sleep(wait)
    raise (Blocked if blocked else FetchError)(problem)


def to_text(markup: str) -> str:
    return BeautifulSoup(markup, "html.parser").get_text(" ", strip=True)


def format_time(value: str) -> str:
    return datetime.fromisoformat(value).astimezone(KYIV).strftime("%d.%m.%Y %H:%M")


def parse_state(page: str) -> tuple[list[Ad], bool]:
    """Основной способ: JSON, встроенный в страницу. В нём есть описание и точное время."""
    start = page.index('"', page.index("window.__PRERENDERED_STATE__"))
    literal, _ = json.JSONDecoder().raw_decode(page, start)
    listing = json.loads(literal)["listing"]["listing"]

    ads = []
    for item in listing["ads"]:
        price = (item.get("price") or {}).get("regularPrice") or {}
        location = item.get("location") or {}
        details = {param["key"]: param.get("normalizedValue") for param in item.get("params") or []}
        published = format_time(item["createdTime"])
        refreshed = format_time(item.get("lastRefreshTime") or item["createdTime"])
        if refreshed[:10] != published[:10]:
            published += f" (обновлено {refreshed})"
        ads.append(
            Ad(
                id=str(item["id"]),
                url=item["url"].split("?")[0],
                title=item["title"].strip(),
                price=int(price["value"]) if price.get("currencyCode") == CURRENCY else None,
                city=", ".join(filter(None, [location.get("cityName"), location.get("districtName")])).strip(),
                published=published,
                description=to_text(item.get("description") or ""),
                sort_key=item.get("lastRefreshTime") or item["createdTime"],
                for_parts=details.get("condition_grade") == "for_parts",
            )
        )
    return ads, listing["pageNumber"] + 1 < listing["totalPages"]


def parse_cards(page: str) -> tuple[list[Ad], bool]:
    """Запасной способ: HTML-карточки, если встроенный JSON исчез или изменился."""
    soup = BeautifulSoup(page, "html.parser")
    grid = soup.select_one('[data-testid="listing-grid"]')
    if grid is None:
        raise FetchError("не найден список объявлений: вероятно, OLX изменил разметку")

    ads = []
    for card in grid.select('[data-cy="l-card"]'):
        link = card.select_one('[data-testid="card-title-link"]') or card.select_one("a[href]")
        price_tag = card.select_one('[data-testid="ad-price"]')
        place_tag = card.select_one('[data-testid="location-date"]')
        if not (link and card.get("id")):
            continue
        for style in card.select("style"):
            style.decompose()
        price = re.match(r"\s*(\d[\d\s]*)(?:[.,]\d+)?\s*грн", price_tag.get_text() if price_tag else "")
        city, _, published = (place_tag.get_text() if place_tag else "").rpartition(" - ")
        # В карточках время указано по UTC, а не по Киеву.
        today = re.search(r"(?:Сьогодні|Сегодня)\D*(\d{1,2}):(\d{2})", published)
        if today:
            moment = datetime.now(timezone.utc).replace(hour=int(today[1]), minute=int(today[2]))
            published = moment.astimezone(KYIV).strftime("%d.%m.%Y %H:%M")
        ads.append(
            Ad(
                id=card["id"],
                url=urljoin(OLX_URL, link["href"]).split("?")[0],
                title=(link.get("aria-label") or link.get_text()).strip(),
                price=int(re.sub(r"\s", "", price[1])) if price else None,
                city=city.strip(),
                published=published,
                description=None,
            )
        )
    # Есть ли в списке страниц ссылка после текущей.
    next_link = soup.select_one('[data-testid="pagination-wrapper"] li:has([aria-current="page"]) ~ li a[href]')
    return ads, next_link is not None


def parse_page(page: str) -> tuple[list[Ad], bool]:
    try:
        return parse_state(page)
    except (KeyError, TypeError, ValueError) as error:
        log.warning("  встроенный JSON не разобран (%s), читаю HTML-карточки", type(error).__name__)
        return parse_cards(page)


def search(session: requests.Session, query: dict, config: dict) -> list[Ad]:
    category = (config.get("category") or "list").strip("/")
    url = f"{OLX_URL}/uk/{category}/q-{quote(query['text'])}/"
    params = {
        "currency": CURRENCY,
        "search[order]": "created_at:desc",
        "search[filter_float_price:from]": query["min_price"],
        "search[filter_float_price:to]": query["max_price"],
    }
    ads: list[Ad] = []
    for number in range(1, int(config.get("max_pages", 3)) + 1):
        try:
            page = fetch(session, url, params if number == 1 else {**params, "page": number})
            found, has_next = parse_page(page)
        except FetchError as error:
            if number == 1 or isinstance(error, Blocked):
                raise
            log.warning("  страница %d пропущена: %s", number, error)
            break
        ads += found
        pause()
        if not has_next:
            break
    return ads


def pause() -> None:
    time.sleep(random.uniform(1.0, 2.0))


# ---------------------------------------------------------------- фильтры


def stop_words_pattern(words: list[str]) -> re.Pattern | None:
    """Стоп-слово ищется с начала слова: «плата» не сработает на «оплата»,
    но «дисплей» поймает и «дисплея», и «дисплейный»."""
    phrases = [r"\s+".join(map(re.escape, str(word).split())) for word in words or [] if str(word).strip()]
    return re.compile(rf"(?<!\w)(?:{'|'.join(phrases)})", re.IGNORECASE) if phrases else None


# «iCloud чистий» и «не заблокований» пишут о хороших телефонах. Такие фразы вырезаем
# до проверки стоп-слов, иначе вместе с заблокированными пропадут и они.
CLOUD = r"(?:[iі]|а[йиц])?[\s-]?(?:cloud|кла[уy]д|клоуд)\w*"
UNLINKED = r"чист\w*|відв\W?яз\w*|отвяз\w*|вий(?:шо|шл|ду|де)\w*|выш[елi]\w*|выйд[уе]\w*"
MISSING = r"(?:нема\w*|нет)\b(?!\s+(?:доступ|можлив|возможн|парол|дан))"
GOOD_PHRASES = re.compile(
    "|".join(
        [
            rf"(?<!\w)(?<!не )(?:{UNLINKED}|{MISSING}|без|н[иі]як\w*|не (?:на|в))\s+"
            rf"(?:(?:з|із|зі|від|из|с|со|от|до|на|в|у|мого|свого|прив\W?язк\w*|привязк\w*|н[иі]як\w*)\s+){{0,2}}{CLOUD}",
            rf"{CLOUD}[\s:,–—-]*(?:(?!(?:не|на|є|есть|стоїть|стоит|чуж\w*|\w*блок\w*|lock\w*)\b)\w+[\s:,–—-]+){{0,2}}?"
            rf"(?:{UNLINKED}|{MISSING}|відсутн\w*|отсутств\w*|вільн\w*|свободн\w*|не прив\W?яз\w*|не заблок\w*|(?:ok|ок|free|clean)\b)",
            r"(?<!\w)(?:не|без|нема\w*|нет|н[иі]як\w*)\s+(?:(?:є|був|был[аои]?|н[иі]як\w*|жодн\w*|будь-як\w*|всяк\w*)\s+)?"
            r"(?:заблок|блокув|блокир|парол|bypass|байпас)\w*",
        ]
    ),
    re.IGNORECASE,
)
# То же для заголовка: «акб 84%» и «+ чохол» это телефон, а не аккумулятор и не чехол.
GOOD_TITLE_PHRASES = re.compile(
    r"(?:ак+[аоу]м\w*|акб|батаре\w*)\W*\d+\s*%"
    r"|\d+\s*%\W*(?:ак+[аоу]м\w*|акб|батаре\w*)"
    r"|\+\s*(?:ч[оеі]х|заряд|кабел|навушник|наушник|скл|стекл|короб)\w*",
    re.IGNORECASE,
)

# Заголовок «Айфон 14 про макс», а в описании «Продаються чохли до айфону…». Смотрим только начало
# описания, пока в нём не назван сам телефон: «Продам телефон, дисплей цілий» сюда не попадает.
PHONE = r"тел[еі]ф|смарт|айф|[iі]\s?ph|galaxy|sams|самс|one\s?plus|мобіл|мобил|апарат|аппарат"
ACCESSORY = (
    r"(?:ч[оеі]х[оеі]?л|кабел|корпус|кр[иы]шк|камер|диспле|[еэ]кран|модул|скл[оа]|стекл|ак+[аоу]м|батаре|шлейф|"
    r"плат[аиуы]|коробк|муляж|макет|зарядн|зарядк|навушник|наушник|стилус|бампер|запчаст)"
)
ACCESSORY_AD = re.compile(
    rf"^\W*(?:прода\w+|пропону\w+|предлага\w+|шукає\w+|ищете)\s+(?:(?!{PHONE})[\w'’-]+\s+){{0,3}}{ACCESSORY}"
    rf"|^\W*(?:(?!{PHONE})[\w'’-]+\s+){{0,2}}{ACCESSORY}\w*\s+(?:(?!{PHONE})[\w'’-]+\s+){{0,3}}(?:для|до|на|от|від)\s+(?:{PHONE})",
    re.IGNORECASE,
)

# Как продавцы пишут те же слова кириллицей.
WORD_VARIANTS = {
    "ultra": "ultra|ультра",
    "pro": "pro|про",
    "max": "max|макс",
    "plus": r"plus|плюс|\+",
    "mini": "mini|мини|міні",
    "lite": "lite|лайт",
    "flip": "flip|фл[иі]п",
    "fold": "fold|фолд",
    "nord": "nord|норд",
    "note": "note?|но[ую]?т",
    "se": r"(?<![^\W\d_])[sс][eе](?![^\W\d_])",
    "air": r"(?<!\w)air(?!\w)",
    "ace": r"(?<!\w)ace(?!\w)",
    "open": r"(?<!\w)open(?!\w)",
    "z": r"(?<!\w)z",
}
LOOKALIKES = {"a": "aа", "c": "cс", "e": "eе", "m": "mм", "s": "sс", "x": "xх"}

BRANDS = {
    "iphone": r"[iі]\s?ph?[oо]ne|[aа][йи]\s?ф[oо]н\w*",
    "samsung": r"s[aeu]ms[au]n?g|самс[уa]нг|galaxy",
    "oneplus": r"one\s?(?:plus|\+)|(?<!\d)1\s?\+|[ву]ан\s?пл[аюэ]с",
}
OTHER_BRANDS = (
    r"xiaomi|redmi|poco|сяоми|редми|huawei|honor|хуавей|хонор|motorola|moto|oppo|vivo|realme|nokia|нокіа|нокиа|"
    r"meizu|lenovo|леново|tecno|infinix|pixel|sony|htc|lg|zte|nothing|blackview|doogee|oukitel|ulefone"
)
# После этих слов число означает не модель, а память, заряд или количество.
UNITS = r"\s*(?:gb|гб|g\b|гиг|гіг|%|шт|міс|мес|mp|мп)"
MEMORY = r"\d{1,2}\s*/\s*(?:16|32|64|128|256|512)\b"


def expand(token: str) -> str:
    """«12-19» → «12|13|…|19», «A01-A09» → «01|02|…|09»: все числа диапазона для регулярки."""
    first, _, last = token.partition("-")
    first, last = (re.sub(r"\D", "", part) for part in (first, last or first))
    return "|".join(str(number).zfill(len(first)) for number in range(int(first), int(last) + 1))


def title_patterns(model: str) -> list[re.Pattern]:
    """Что обязано быть в заголовке, чтобы это была нужная модель: «12», «S20 Ultra», «A11-A19».

    Если в названии нет цифр и это не известное слово, заголовок не проверяется.
    """
    tokens = model.lower().split()
    if len(tokens) > 1 and tokens[0] in BRANDS:
        tokens = tokens[1:]
    if not re.search(r"\d", model) and not any(token in WORD_VARIANTS for token in tokens):
        return []

    patterns = []
    for token in tokens:
        letters = re.match(r"[a-z]*", token)[0]
        if re.fullmatch(r"\d+(-\d+)?", token):
            # Не считаются: «A12», «iOS 12.5», «12 ГБ».
            pattern = rf"(?<![\d.])(?<!\b[^\W\d_])(?<!ios )(?:{expand(token)})(?!\d|\.\d|{UNITS}|[eе]\b)"
        elif re.fullmatch(r"[a-z]+\d+(-[a-z]+\d+)?", token):
            name = WORD_VARIANTS.get(letters) or "".join(f"[{LOOKALIKES.get(char, char)}]" for char in letters)
            # Для A, M и F принимаем и заводской код: SM-A125F это A12 (а SM-A510F это A5 2016 года).
            code = r"|[5-8][a-z]{0,2}\b" if letters in ("a", "m", "f") else ""
            pattern = rf"(?:(?<!\w)|(?<=sm)|(?<=sm-))(?:{name})[\s(-]*(?:{expand(token)})(?:(?!\d){code})"
        else:
            pattern = WORD_VARIANTS.get(token, re.escape(token))
        patterns.append(re.compile(pattern, re.IGNORECASE))
    return patterns


def matches_model(title: str, query: dict) -> bool:
    """Есть ли в заголовке одна из моделей запроса (models) или модель из его текста."""
    models = query.get("models")
    if not models:
        return all(pattern.search(title) for pattern in title_patterns(query["text"]))

    brand = BRANDS.get(query["text"].lower(), re.escape(query["text"]))
    if re.search(rf"\b(?:{OTHER_BRANDS})\b", title, re.IGNORECASE) and not re.search(brand, title, re.IGNORECASE):
        return False
    # «OnePlus 5 8/128», «Айфон 6s 16», «iPhone XR як 13 pro»: сразу после бренда стоит старая
    # модель, поэтому следующее число считаем моделью только в перечислении («8/11 pro/12 pro»).
    named = re.search(rf"(?:{brand})\W*(\d+|x[rs]?\b|х[рс]?\b|se\b)", title, re.IGNORECASE)
    if not named:
        title = re.sub(MEMORY, " ", title)  # «OnePlus Nord 8/128»: 8 здесь не модель
    for model in map(str, models):
        if re.fullmatch(r"\d+(-\d+)?", model) and named:
            number = rf"(?:{expand(model)})(?!\d|\.\d|{UNITS}|[eе]\b)"  # 16e это отдельная бюджетная модель
            if re.match(number, title[named.start(1):], re.IGNORECASE):
                return True
            # Но «2/16» это память, а не модель.
            if re.search(rf"(?<!\b[1-4])[/,+]\s*{number}(?!/\d)", title[named.start(1):], re.IGNORECASE):
                return True
        elif all(pattern.search(title) for pattern in title_patterns(model)):
            return True
    return False


def filter_ads(session: requests.Session, ads: list[Ad], query: dict, config: dict) -> list[Ad]:
    stop_words = stop_words_pattern([*(config.get("stop_words") or []), *(query.get("stop_words") or [])])
    title_stop_words = stop_words_pattern(config.get("title_stop_words"))
    match_title = config.get("match_title", True)
    check_description = config.get("check_description", True)
    skip_for_parts = config.get("skip_for_parts", True)

    accepted = []
    reasons = ["цена", "другая модель", "отметка «на запчасти»", "стоп-слово в заголовке", "стоп-слово в описании",
               "в описании аксессуар"]
    rejected = dict.fromkeys(reasons, 0)
    for ad in ads:
        title = GOOD_TITLE_PHRASES.sub(" ", GOOD_PHRASES.sub(" ", ad.title))
        if ad.price is None or not query["min_price"] <= ad.price <= query["max_price"]:
            rejected["цена"] += 1
        elif match_title and not matches_model(ad.title, query):
            rejected["другая модель"] += 1
        elif skip_for_parts and ad.for_parts:
            rejected["отметка «на запчасти»"] += 1
        elif any(words and words.search(title) for words in (stop_words, title_stop_words)):
            rejected["стоп-слово в заголовке"] += 1
        elif stop_words and check_description and stop_words.search(GOOD_PHRASES.sub(" ", get_description(session, ad))):
            rejected["стоп-слово в описании"] += 1
        elif check_description and ACCESSORY_AD.search(get_description(session, ad)):
            rejected["в описании аксессуар"] += 1
        else:
            accepted.append(ad)

    details = ", ".join(f"{reason}: {count}" for reason, count in rejected.items() if count)
    log.info("  получено %d, подошло %d%s", len(ads), len(accepted), f" (отсеяно: {details})" if details else "")
    return accepted


def get_description(session: requests.Session, ad: Ad) -> str:
    """Описание обычно есть уже в выдаче; если нет, открываем страницу объявления."""
    if ad.description is None:
        try:
            tag = BeautifulSoup(fetch(session, ad.url), "html.parser").select_one('[data-cy="ad_description"]')
            ad.description = tag.get_text(" ", strip=True) if tag else ""
            pause()
        except FetchError as error:
            log.warning("  описание %s недоступно: %s", ad.url, error)
            ad.description = ""
    return ad.description


# ---------------------------------------------------------------- Telegram


def format_price(price: int) -> str:
    return f"{price:,}".replace(",", " ") + " грн"


def escape(text: str) -> str:
    return html.escape(text, quote=False)


def format_message(ad: Ad, old_price: int | None = None) -> str:
    title = f"<b>{escape(ad.title)}</b>"
    price = f"💰 {format_price(ad.price)}"
    if old_price:
        percent = round((old_price - ad.price) * 100 / old_price)
        title = f"📉 <b>СНИЖЕНИЕ ЦЕНЫ −{percent}%</b>\n{title}"
        price += f" (было {format_price(old_price)})"
    return "\n".join(
        [
            title,
            price,
            f"📍 {escape(ad.city or 'город не указан')}",
            f"🕒 {escape(ad.published or 'дата не указана')}",
            f"🔗 {escape(ad.url)}",
        ]
    )


def send_telegram(token: str, chat_id: str, text: str) -> bool:
    """True: доставлено. False: временный сбой, объявление попробуем в следующий запуск."""
    for attempt in range(1, ATTEMPTS + 1):
        wait = 3 * attempt
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
                timeout=TIMEOUT,
            )
            answer = response.json()
        except (requests.RequestException, ValueError) as error:
            # Текст исключения не выводим: в нём есть URL с токеном.
            log.warning("Telegram: %s, попытка %d из %d", type(error).__name__, attempt, ATTEMPTS)
        else:
            if answer.get("ok"):
                return True
            code, reason = answer.get("error_code"), answer.get("description", "")
            if code in (401, 403, 404) or "chat not found" in reason:
                raise ConfigError(f"Telegram отклонил запрос: {code} {reason}. Проверьте TELEGRAM_TOKEN и CHAT_ID")
            log.warning("Telegram: %s %s, попытка %d из %d", code, reason, attempt, ATTEMPTS)
            if code == 400:
                return False
            wait = min((answer.get("parameters") or {}).get("retry_after", wait), MAX_WAIT)
        if attempt < ATTEMPTS:
            time.sleep(wait)
    return False


# ---------------------------------------------------------------- один проход


def scan(session: requests.Session, config: dict) -> tuple[list[Ad], list[str]]:
    """Все подходящие объявления (без повторов между запросами) и список проблем."""
    found: dict[str, Ad] = {}
    problems = []
    for query in config["queries"]:
        log.info("Запрос «%s», %s–%s грн", query["text"], query["min_price"], query["max_price"])
        try:
            for ad in filter_ads(session, search(session, query, config), query, config):
                found.setdefault(ad.id, ad)
        except Blocked as error:
            problems.append(f"OLX ограничил доступ ({error}) на запросе «{query['text']}», проход остановлен")
            break
        except FetchError as error:
            problems.append(f"Запрос «{query['text']}» пропущен: {error}")
    return sorted(found.values(), key=lambda ad: ad.sort_key), problems


def is_price_drop(old: int, new: int, percent: float) -> bool:
    return (old - new) * 100 >= old * percent


def process(ads: list[Ad], seen: dict[str, dict], config: dict, send, save) -> tuple[int, int, int]:
    """Отправить новые объявления и снижения цены. Базу сохраняем после каждой отправки."""
    drop_percent = float(config.get("price_drop_percent", 10))
    new = drops = failed = 0
    for ad in ads:
        saved = seen.get(ad.id)
        old_price = saved["price"] if saved else None
        if saved and ad.price > old_price:
            saved["price"] = ad.price
            save(seen)
            continue
        # При снижении меньше порога цену в базе не трогаем: несколько мелких
        # снижений подряд в сумме тоже должны дать уведомление.
        if saved and (ad.price == old_price or not is_price_drop(old_price, ad.price, drop_percent)):
            continue

        if not send(format_message(ad, old_price)):
            failed += 1
            continue
        seen[ad.id] = {
            "id": ad.id,
            "url": ad.url,
            "title": ad.title,
            "price": ad.price,
            "published": ad.published,
            "notified_at": datetime.now(KYIV).isoformat(timespec="seconds"),
        }
        save(seen)
        new += not saved
        drops += bool(saved)
    return new, drops, failed


def report_problem(text: str) -> None:
    log.warning(text)
    if os.getenv("GITHUB_ACTIONS"):
        print(f"::warning::{text}", flush=True)  # видно на странице запуска в GitHub


def run(dry_run: bool, pages: int | None = None) -> None:
    load_dotenv(BASE_DIR / ".env", encoding="utf-8-sig")
    config = load_config()
    if pages:
        config["max_pages"] = pages
    seen = load_seen()

    if dry_run:
        def save(_: dict) -> None:
            pass

        def send(text: str) -> bool:
            print(f"\n{text}", flush=True)
            return True
    else:
        save = save_seen
        token = os.getenv("TELEGRAM_TOKEN", "").strip()
        chat_id = os.getenv("CHAT_ID", "").strip()
        if not token or not chat_id:
            raise ConfigError("Не заданы TELEGRAM_TOKEN и CHAT_ID (секреты GitHub или файл .env)")

        def send(text: str) -> bool:
            delivered = send_telegram(token, chat_id, text)
            time.sleep(1.1)  # лимит Telegram: около одного сообщения в секунду на чат
            return delivered

    with requests.Session() as session:
        session.headers.update(HEADERS)
        ads, problems = scan(session, config)

    new, drops, failed = process(ads, seen, config, send, save)
    if failed:
        problems.append(f"Не доставлено сообщений: {failed}, повторю в следующий запуск")
    for problem in problems:
        report_problem(problem)
    log.info("Готово: новых %d, снижений цены %d, всего в базе %d", new, drops, len(seen))


def main() -> int:
    parser = argparse.ArgumentParser(description="Мониторинг объявлений OLX Украина")
    parser.add_argument("--dry-run", action="store_true", help="ничего не отправлять и не сохранять")
    parser.add_argument("--pages", type=int, help="сколько страниц читать на запрос вместо max_pages")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)
    try:
        run(args.dry_run, args.pages)
    except ConfigError as error:
        log.error("ОШИБКА: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
