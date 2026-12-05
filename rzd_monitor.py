import argparse
import os
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().with_name(".env"))

FROM_CODE = "2058001"  # Калининград-Южный
TO_CODE = "2000000"  # Москва
RZD_URL = "https://ticket.rzd.ru"
SEARCH_URL = f"{RZD_URL}/searchresults/v/1/5a13bc60340c745ca1e85669/5a323c29340c7441a0a556bb"
KALININGRAD = timezone(timedelta(hours=2))
MOSCOW = timezone(timedelta(hours=3))
TARGETS = {
    ("030Ч", datetime(2027, 1, 10, 12, 55, tzinfo=KALININGRAD)),
    ("148Ч", datetime(2027, 1, 10, 20, 35, tzinfo=KALININGRAD)),
    ("030Ч", datetime(2027, 1, 11, 12, 55, tzinfo=KALININGRAD)),
}

CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "60"))
SLEEP_ONLY = os.getenv("SLEEP_ONLY", "0") == "1"
SLEEP_CARS = {"ReservedSeat", "Compartment", "Luxury", "Soft"}
BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
TG_PROXY = os.getenv("TG_PROXY", "").strip()
RZD_PROXY = os.getenv("RZD_PROXY", "").strip()

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
    "Origin": RZD_URL,
    "Referer": f"{RZD_URL}/",
}
SPECIAL_PLACES = "StandardPlacesAndForDisabledPersons"
RESTRICTED_PLACE = re.compile(r"инвалид|маломобиль|колясоч|disabled|wheelchair", re.I)
PLACE_NUMBER = re.compile(r"([0-9]+)(?:[СC])?", re.I)


def response_list(response: requests.Response, key: str) -> list[dict[str, Any]]:
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        payload = payload["data"]
    rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"В ответе РЖД отсутствует список {key}")
    return rows


def fetch_trains(session: requests.Session, day: str) -> list[dict[str, Any]]:
    response = session.get(
        f"{RZD_URL}/api/v1/railway-service/prices/train-pricing",
        params={
            "origin": FROM_CODE,
            "destination": TO_CODE,
            "departureDate": f"{day}T00:00:00",
            "adultPassengersQuantity": 1,
            "childrenPassengersQuantity": 0,
            "getTrainsFromSchedule": "true",
            "carGrouping": "DontGroup",
            "specialPlacesDemand": SPECIAL_PLACES,
            "carIssuingType": "Passenger",
            "getByLocalTime": "true",
            "hasPlacesForLargeFamily": "false",
            "service_provider": "B2B_RZD",
        },
        timeout=15,
    )
    return response_list(response, "Trains")


def fetch_cars(session: requests.Session, train: dict[str, Any]) -> list[dict[str, Any]]:
    response = session.post(
        f"{RZD_URL}/apib2b/p/Railway/V1/Search/CarPricing",
        params={"service_provider": "B2B_RZD", "isBonusPurchase": "false"},
        json={
            "OriginCode": train["OriginStationCode"],
            "DestinationCode": train["DestinationStationCode"],
            "TrainNumber": train["TrainNumber"],
            "DepartureDate": train["LocalDepartureDateTime"],
            "Provider": train["Provider"],
            "SpecialPlacesDemand": SPECIAL_PLACES,
            "CarIssuingType": "Passenger",
            "OnlyFpkBranded": False,
            "HasPlacesForLargeFamily": False,
        },
        timeout=15,
    )
    return response_list(response, "Cars")


def train_target(train: dict[str, Any]) -> tuple[str, datetime] | None:
    number = str(train.get("DisplayTrainNumber") or train.get("TrainNumber", "")).strip().upper()
    if number not in {"030Ч", "148Ч"}:
        return None
    dep = datetime.fromisoformat(train["LocalDepartureDateTime"])
    dep = dep.astimezone(KALININGRAD) if dep.tzinfo else dep.replace(tzinfo=KALININGRAD)
    return number, dep.replace(second=0, microsecond=0)


def ordinary_places(car: dict[str, Any]) -> list[str]:
    if car.get("PlaceReservationType") != "Usual" or car.get("IsSaleForbidden") is not False:
        return []
    if car.get("ArePlacesForBusinessTravelBooking") or car.get("CarType") == "Baggage":
        return []
    if SLEEP_ONLY and car.get("CarType") not in SLEEP_CARS:
        return []

    place_description = " ".join(
        str(car.get(key) or "")
        for key in ("CarPlaceType", "CarPlaceName", "CarPlaceNameRu", "CarPlaceNameEn", "ServiceClassNameRu")
    )
    if RESTRICTED_PLACE.search(place_description):
        return []

    price = car.get("MinPrice")
    if type(price) not in (int, float) or not price > 0 or not car.get("CarNumber"):
        return []

    # Номера без суффикса и места в смешанных купе доступны независимо от пола пассажира.
    places = []
    for value in str(car.get("FreePlaces") or "").split(","):
        match = PLACE_NUMBER.fullmatch(value.strip())
        if match and int(match[1]) > 0:
            places.append(match[1])
    return places


def available_cars(
    session: requests.Session, trains: list[dict[str, Any]], target: tuple[str, datetime]
) -> dict[tuple[str, str], tuple[str, float]]:
    seats = {}
    for train in trains:
        if train_target(train) != target or train.get("IsSaleForbidden"):
            continue
        if not any(
            group.get("TotalPlaceQuantity", 0) > 0 and not group.get("IsSaleForbidden")
            for group in train.get("CarGroups") or []
        ):
            continue
        for car in fetch_cars(session, train):
            for place in ordinary_places(car):
                key = (car["CarNumber"], place)
                price = car["MinPrice"]
                if key not in seats or price < seats[key][1]:
                    seats[key] = (car.get("CarTypeName") or car.get("CarType") or "", price)
    return seats


def format_alert(target: tuple[str, datetime], seats: dict[tuple[str, str], tuple[str, float]]) -> str:
    number, dep = target
    by_car = defaultdict(list)
    for (car, place), (car_type, price) in seats.items():
        by_car[(car, car_type, price)].append(place)
    examples = []
    for (car, car_type, price), places in sorted(by_car.items(), key=lambda row: row[0][2])[:5]:
        place_text = ", ".join(sorted(places, key=int)[:8])
        examples.append(f"Вагон {car} ({car_type}), места {place_text}, тариф вагона от {price:.0f} ₽")
    moscow_dep = dep.astimezone(MOSCOW)
    return "\n".join([
        f"🚆 Калининград-Южный → Москва, поезд {number}",
        f"{dep:%d.%m.%Y}, {dep:%H:%M} по Калининграду / {moscow_dep:%H:%M} МСК",
        f"Свободных обычных мест по данным РЖД: {len(seats)}",
        *examples,
        f"Купить: {SEARCH_URL}/{dep.date()}?adult=1",
    ])


def send_telegram(text: str) -> bool:
    proxies = {"http": TG_PROXY, "https": TG_PROXY} if TG_PROXY else None
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            data={"chat_id": CHAT_ID, "text": text, "disable_web_page_preview": "true"},
            proxies=proxies,
            timeout=15,
        )
        if response.ok and response.json().get("ok") is True:
            return True
        print(f"Telegram: сообщение не доставлено (HTTP {response.status_code}).", file=sys.stderr)
    except (requests.RequestException, ValueError) as exc:
        # Исключение requests может содержать URL с секретным токеном.
        print(f"Telegram: {type(exc).__name__}.", file=sys.stderr)
    return False


def local_alarm(text: str) -> None:
    print(f"\n{text}\n", flush=True)
    if sys.platform == "win32":
        import winsound

        try:
            winsound.Beep(1300, 750)
            return
        except RuntimeError:
            pass
    print("\a", end="", flush=True)


def check_once(
    session: requests.Session,
    targets: list[tuple[str, datetime]],
    alerted: set[tuple[str, datetime]],
    local_alerted: set[tuple[str, datetime]],
    dry_run: bool = False,
) -> bool:
    telegram_enabled = bool(BOT_TOKEN and CHAT_ID)
    dates = defaultdict(list)
    for target in targets:
        dates[target[1].date().isoformat()].append(target)

    success = True
    for day, day_targets in dates.items():
        try:
            trains = fetch_trains(session, day)
        except (requests.RequestException, ValueError) as exc:
            print(f"{day}: ошибка запроса поездов: {exc}", file=sys.stderr, flush=True)
            success = False
            continue

        for target in day_targets:
            label = f"{target[1]:%d.%m %H:%M} по Калининграду, {target[0]}"
            try:
                seats = available_cars(session, trains, target)
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                print(f"{label}: ошибка проверки вагонов: {exc}", file=sys.stderr, flush=True)
                success = False
                continue

            print(f"[{datetime.now(KALININGRAD):%d.%m %H:%M:%S}] {label}: обычных мест {len(seats)}", flush=True)
            if dry_run and seats:
                print(format_alert(target, seats), flush=True)
            elif not seats:
                alerted.discard(target)
                local_alerted.discard(target)
            elif target not in alerted:
                message = format_alert(target, seats)
                if telegram_enabled and send_telegram(message):
                    alerted.add(target)
                else:
                    if target not in local_alerted:
                        local_alarm(message)
                        local_alerted.add(target)
                    if not telegram_enabled:
                        alerted.add(target)
    return success


def main() -> int:
    parser = argparse.ArgumentParser(description="Мониторинг обычных мест Калининград-Южный → Москва.")
    parser.add_argument("--once", action="store_true", help="проверить один раз и вывести результат в консоль")
    args = parser.parse_args()
    if CHECK_INTERVAL_SECONDS < 1:
        parser.error("CHECK_INTERVAL_SECONDS должен быть больше нуля")
    if bool(BOT_TOKEN) != bool(CHAT_ID) and not args.once:
        parser.error("Для уведомлений Telegram нужны обе переменные TG_BOT_TOKEN и TG_CHAT_ID")

    alerted = set()
    local_alerted = set()
    mode = "одна проверка" if args.once else f"проверка каждые {CHECK_INTERVAL_SECONDS} сек."
    channel = "консоль" if args.once else "Telegram" if BOT_TOKEN else "локальный звук"
    print(f"Калининград-Южный → Москва, {mode}, оповещения: {channel}", flush=True)

    with requests.Session() as session:
        session.trust_env = False
        session.headers.update(HEADERS)
        if RZD_PROXY:
            session.proxies.update({"http": RZD_PROXY, "https": RZD_PROXY})

        while True:
            now = datetime.now(KALININGRAD)
            active = sorted((target for target in TARGETS if target[1] > now), key=lambda target: target[1])
            if not active:
                print("Все отслеживаемые рейсы уже отправились.", flush=True)
                return 0
            started = time.monotonic()
            success = check_once(session, active, alerted, local_alerted, dry_run=args.once)
            if args.once:
                return 0 if success else 1
            time.sleep(max(0, CHECK_INTERVAL_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    sys.stderr.reconfigure(errors="backslashreplace")
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
