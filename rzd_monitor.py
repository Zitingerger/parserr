import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

import requests

from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ================== НАСТРОЙКИ ==================
FROM_CODE = "2000000"  # Москва
TO_CODE = "2004000"    # Санкт-Петербург
DATES_TO_CHECK = ["30.04.2026", "01.05.2026"]

WINDOW_START = datetime(2026, 4, 30, 18, 40)
ARRIVAL_DAY = datetime(2026, 5, 1).date()
ARRIVAL_BEFORE = datetime(2026, 5, 1, 12, 0)  # "утром" = до 12:00; можно поменять

CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "60"))
SLEEP_ONLY = os.getenv("SLEEP_ONLY", "1") == "1"

BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
TG_PROXY = os.getenv("TG_PROXY", "").strip()  # например: socks5h://127.0.0.1:10808

RZD_URLS = [
    "http://pass.rzd.ru/timetable/public/ru",
    "https://pass.rzd.ru/timetable/public/ru",
    "https://ticket.rzd.ru/timetable/public/ru",
]
RZD_VERIFY_SSL = os.getenv("RZD_VERIFY_SSL", "1") == "1"
SEARCH_PAGE = "https://ticket.rzd.ru/searchresults/v/1/5a323c29340c7441a0a556bb/5a3244bc340c7441a0a556ca/2026-4-30?adult=1"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://ticket.rzd.ru/",
}

SLEEP_CAR_KEYWORDS = (
    "плац", "куп", "св", "люкс", "мяг", "спал", "РИЦ", "rick", "compartment", "sleep"
)
SEAT_CAR_KEYWORDS = ("сид", "общ", "sitting", "seat")


@dataclass(frozen=True)
class Candidate:
    number: str
    brand: str
    dep: datetime
    arr: datetime
    cars_text: str
    total_free: int
    min_price: str

    @property
    def signature(self) -> str:
        return f"{self.number}|{self.dep.isoformat()}|{self.arr.isoformat()}|{self.cars_text}"


def safe_json(text: str) -> dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Иногда сервер может вернуть мусор/обёртку вокруг JSON.
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        return json.loads(text[start:end + 1])


def request_rzd(session: requests.Session, params: dict[str, str]) -> dict[str, Any]:
    last_exc: Exception | None = None

    for url in RZD_URLS:
        try:
            response = session.get(
                url,
                params=params,
                headers=HEADERS,
                timeout=25,
                verify=RZD_VERIFY_SSL,
                allow_redirects=True,
            )
            response.raise_for_status()
            return safe_json(response.text)
        except Exception as exc:
            last_exc = exc

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Не удалось выполнить запрос к РЖД")


def fetch_routes_for_date(session: requests.Session, date_str: str) -> dict[str, Any]:
    first_params = {
        "layer_id": "5827",
        "dir": "0",
        "tfl": "3",
        "checkSeats": "1",
        "code0": FROM_CODE,
        "code1": TO_CODE,
        "dt0": date_str,
        "dt1": date_str,
        "md": "0",
    }

    data = request_rzd(session, first_params)

    rid = data.get("RID") or data.get("rid")
    if not rid:
        return data

    # РЖД часто сначала отдаёт RID, а готовый ответ появляется через 1-3 повторных запроса.
    for _ in range(12):
        time.sleep(1)
        next_data = request_rzd(session, {"layer_id": "5827", "rid": str(rid)})
        result = str(next_data.get("result", "")).upper()
        if result == "OK" or contains_train_like_data(next_data):
            return next_data
        if result in {"FAIL", "ERROR"}:
            return next_data

    return data


def contains_train_like_data(obj: Any) -> bool:
    return any(True for _ in iter_train_dicts(obj))


def iter_train_dicts(obj: Any) -> Iterable[dict[str, Any]]:
    if isinstance(obj, dict):
        keys = {str(k).lower() for k in obj.keys()}
        has_time = bool(keys & {"date0", "time0", "departuredatetime", "localdeparturedate", "departuredate"})
        has_train_id = bool(keys & {"number", "trainnumber", "tnum0", "displaynumber"})
        has_cars = bool(keys & {"cars", "cargroups", "carslist", "places"})
        if has_time and has_train_id and has_cars:
            yield obj
        for value in obj.values():
            yield from iter_train_dicts(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from iter_train_dicts(item)


def get_ci(d: dict[str, Any], *names: str, default: Any = "") -> Any:
    lower_map = {str(k).lower(): v for k, v in d.items()}
    for name in names:
        value = lower_map.get(name.lower())
        if value is not None:
            return value
    return default


def parse_rzd_datetime(train: dict[str, Any], date_key: str, time_key: str, iso_keys: tuple[str, ...]) -> datetime | None:
    for key in iso_keys:
        value = get_ci(train, key, default="")
        if value:
            parsed = parse_datetime_any(str(value))
            if parsed:
                return parsed

    date_value = str(get_ci(train, date_key, default="")).strip()
    time_value = str(get_ci(train, time_key, default="")).strip()
    if not date_value or not time_value:
        return None

    return parse_datetime_any(f"{date_value} {time_value}")


def parse_datetime_any(value: str) -> datetime | None:
    value = value.strip()
    value = value.replace("T", " ")
    value = re.sub(r"\s+", " ", value)
    value = re.sub(r"([+-]\d\d:?\d\d)$", "", value).strip()

    formats = (
        "%d.%m.%Y %H:%M:%S",
        "%d.%m.%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%d.%m.%Y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(value[:19], fmt)
        except ValueError:
            pass
    return None


def normalize_cars(train: dict[str, Any]) -> list[dict[str, Any]]:
    cars = get_ci(train, "cars", "CarGroups", "carGroups", "carsList", "places", default=[])
    if isinstance(cars, dict):
        # Иногда типы вагонов лежат значениями словаря.
        cars = list(cars.values())
    if not isinstance(cars, list):
        return []
    return [car for car in cars if isinstance(car, dict)]


def int_or_zero(value: Any) -> int:
    if value is None:
        return 0
    match = re.search(r"\d+", str(value))
    return int(match.group(0)) if match else 0


def price_to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    text = str(value).replace(" ", "").replace(",", ".")
    match = re.search(r"\d+(?:\.\d+)?", text)
    return float(match.group(0)) if match else None


def car_free_seats(car: dict[str, Any]) -> int:
    return int_or_zero(get_ci(car, "freeSeats", "free", "freePlaces", "placeQuantity", "count", default=0))


def car_type_text(car: dict[str, Any]) -> str:
    return " ".join(
        str(get_ci(car, key, default=""))
        for key in ("typeLoc", "type", "carType", "clsType", "servCls")
        if str(get_ci(car, key, default="")).strip()
    ).strip()


def is_sleep_car(car: dict[str, Any]) -> bool:
    text = car_type_text(car).lower()
    if any(word.lower() in text for word in SEAT_CAR_KEYWORDS):
        return False
    return any(word.lower() in text for word in SLEEP_CAR_KEYWORDS)


def train_to_candidate(train: dict[str, Any]) -> Candidate | None:
    dep = parse_rzd_datetime(
        train,
        "date0",
        "time0",
        ("departureDateTime", "DepartureDateTime", "localDepartureDate", "departureDate"),
    )
    arr = parse_rzd_datetime(
        train,
        "date1",
        "time1",
        ("arrivalDateTime", "ArrivalDateTime", "localArrivalDate", "arrivalDate"),
    )
    if dep is None or arr is None:
        return None

    cars = normalize_cars(train)
    suitable_cars: list[dict[str, Any]] = []
    for car in cars:
        free = car_free_seats(car)
        if free <= 0:
            continue
        if SLEEP_ONLY and not is_sleep_car(car):
            continue
        suitable_cars.append(car)

    if not suitable_cars:
        return None

    if not (dep >= WINDOW_START and arr.date() == ARRIVAL_DAY and arr <= ARRIVAL_BEFORE):
        return None

    prices = [price_to_float(get_ci(car, "tariff", "minPrice", "price", "cost", default="")) for car in suitable_cars]
    prices = [p for p in prices if p is not None]
    min_price = f"от {min(prices):.0f} ₽" if prices else "цена не найдена"

    car_parts = []
    total_free = 0
    for car in suitable_cars:
        free = car_free_seats(car)
        total_free += free
        ctype = car_type_text(car) or "тип не указан"
        tariff = price_to_float(get_ci(car, "tariff", "minPrice", "price", "cost", default=""))
        price_text = f", {tariff:.0f} ₽" if tariff is not None else ""
        car_parts.append(f"{ctype}: {free} мест{price_text}")

    return Candidate(
        number=str(get_ci(train, "number", "trainNumber", "tnum0", "displayNumber", default="?")),
        brand=str(get_ci(train, "brand", "brandName", "firmName", "name", default="")).strip(),
        dep=dep,
        arr=arr,
        cars_text="; ".join(car_parts),
        total_free=total_free,
        min_price=min_price,
    )


def find_candidates(raw: dict[str, Any]) -> list[Candidate]:
    result: dict[str, Candidate] = {}
    for train in iter_train_dicts(raw):
        candidate = train_to_candidate(train)
        if candidate:
            result[candidate.signature] = candidate
    return sorted(result.values(), key=lambda c: (c.dep, c.arr, c.number))


def format_candidate(candidate: Candidate) -> str:
    brand = f" «{candidate.brand}»" if candidate.brand else ""
    return (
        f"🚆 Поезд {candidate.number}{brand}\n"
        f"Отправление: {candidate.dep:%d.%m.%Y %H:%M}\n"
        f"Прибытие: {candidate.arr:%d.%m.%Y %H:%M}\n"
        f"Свободно: {candidate.total_free}\n"
        f"Вагоны: {candidate.cars_text}\n"
        f"Цена: {candidate.min_price}\n"
        f"Страница: {SEARCH_PAGE}"
    )


def send_telegram(text: str) -> bool:
    if not BOT_TOKEN or not CHAT_ID:
        return False

    proxies = None
    if TG_PROXY:
        proxies = {"http": TG_PROXY, "https": TG_PROXY}

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        response = requests.post(
            url,
            data={
                "chat_id": CHAT_ID,
                "text": text,
                "disable_web_page_preview": "true",
            },
            proxies=proxies,
            timeout=25,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        print(f"[TG ERROR] {exc}", file=sys.stderr)
        return False


def local_alarm(text: str) -> None:
    print("\n" + "=" * 80)
    print(text)
    print("=" * 80 + "\n")
    try:
        import winsound
        for _ in range(4):
            winsound.Beep(1300, 350)
            time.sleep(0.1)
    except Exception:
        print("\a", end="", flush=True)


def notify(text: str) -> None:
    sent = send_telegram(text)
    if not sent:
        local_alarm(text)


def check_once(session: requests.Session) -> list[Candidate]:
    all_candidates: dict[str, Candidate] = {}
    for date_str in DATES_TO_CHECK:
        try:
            raw = fetch_routes_for_date(session, date_str)
            for candidate in find_candidates(raw):
                all_candidates[candidate.signature] = candidate
        except Exception as exc:
            print(f"[{datetime.now():%H:%M:%S}] Ошибка проверки {date_str}: {exc}", file=sys.stderr)
    return sorted(all_candidates.values(), key=lambda c: (c.dep, c.arr, c.number))


def main() -> None:
    print("Мониторинг РЖД: Москва → Санкт-Петербург")
    print("Окно: с 30.04.2026 18:40, прибытие 01.05.2026 до 12:00")
    print(f"Интервал: {CHECK_INTERVAL_SECONDS} сек.")
    print(f"Только спальные типы вагонов: {'да' if SLEEP_ONLY else 'нет'}")
    print(f"Telegram: {'включён' if BOT_TOKEN and CHAT_ID else 'не настроен, будет локальный звук'}")
    if TG_PROXY:
        print(f"Telegram proxy: {TG_PROXY}")

    previous_available: set[str] = set()

    with requests.Session() as session:
        # Важно: requests по умолчанию может подхватывать HTTP_PROXY/HTTPS_PROXY
        # из окружения. Для РЖД это выключаем, чтобы запросы шли напрямую.
        # Telegram-прокси задаётся отдельно в send_telegram().
        session.trust_env = False
        session.headers.update({"Connection": "close"})

        while True:
            now = datetime.now()
            candidates = check_once(session)
            current_available = {candidate.signature for candidate in candidates}
            new_candidates = [c for c in candidates if c.signature not in previous_available]

            if candidates:
                print(f"[{now:%Y-%m-%d %H:%M:%S}] Подходящие билеты есть: {len(candidates)}")
            else:
                print(f"[{now:%Y-%m-%d %H:%M:%S}] Пока ничего")

            for candidate in new_candidates:
                notify("Появились подходящие билеты!\n\n" + format_candidate(candidate))

            previous_available = current_available
            time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
