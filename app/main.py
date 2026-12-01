from typing import Optional, Literal
import asyncio
import math
import time
from datetime import datetime, timezone
import httpx
from app import order_queue, reviews as reviews_store
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings
import re


class Settings(BaseSettings):
    telegram_bot_token: str
    telegram_chat_id: str
    test_chat_id: str = ""
    telegram_webhook_secret: str = ""
    frontend_origin: str = "http://localhost:5173"
    ors_api_key: str

    class Config:
        env_file = ".env"
        extra = "ignore"


settings = Settings()

app = FastAPI(
    title="D2A Transfer API",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class OrderRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    phone: str = Field(..., min_length=5, max_length=40)

    from_address: Optional[str] = Field(default=None, max_length=200)
    to_address: Optional[str] = Field(default=None, max_length=200)
    time: Optional[str] = Field(default=None, max_length=80)
    date: Optional[str] = Field(default=None, max_length=80)
    passengers: Optional[str] = Field(default=None, max_length=80)
    comment: Optional[str] = Field(default=None, max_length=500)

    distance_km: Optional[float] = None
    special_zone_km: Optional[float] = None
    normal_zone_km: Optional[float] = None
    special_rate: Optional[int] = None
    normal_rate: Optional[int] = None
    rounded_price: Optional[int] = None
    calculation_note: Optional[str] = Field(default=None, max_length=500)


class ApiResponse(BaseModel):
    ok: bool
    message: str
    order_id: Optional[str] = None


### Cost Calculator

SPECIAL_RATE = 90
NORMAL_RATE = 32

# Упрощённые прямоугольные зоны.
# Формат: min_lon, min_lat, max_lon, max_lat
SPECIAL_ZONES = [
    {
        "name": "ДНР",
        "bbox": (36.75, 46.65, 39.40, 48.55),
    },
    {
        "name": "ЛНР",
        "bbox": (37.75, 47.70, 40.25, 50.20),
    },
    {
        "name": "Запорожская область",
        "bbox": (34.00, 46.00, 37.40, 48.30),
    },
    {
        "name": "Херсонская область",
        "bbox": (31.50, 45.70, 35.80, 47.60),
    },
    {
        "name": "Крым",
        "bbox": (32.20, 44.20, 36.80, 46.40),
    },
]

CITY_COORDS = {
    "луганск": (39.3078, 48.5740),
    "luhansk": (39.3078, 48.5740),
    "lugansk": (39.3078, 48.5740),
    "лнр": (39.3078, 48.5740),
    "донецк": (37.8028, 48.0159),
    "donetsk": (37.8028, 48.0159),
    "днр": (37.8028, 48.0159),
    "ростов-на-дону": (39.7203, 47.2225),
    "ростов на дону": (39.7203, 47.2225),
    "rostov-on-don": (39.7203, 47.2225),
    "rostov on don": (39.7203, 47.2225),
    "мариуполь": (37.5494, 47.0971),
    "мелитополь": (35.3587, 46.8489),
    "бердянск": (36.7981, 46.7557),
    "симферополь": (34.1024, 44.9521),
    "севастополь": (33.5224, 44.6167),
    "крым": (34.1024, 44.9521),
}


class RouteCalculateRequest(BaseModel):
    from_address: str = Field(..., min_length=2, max_length=200)
    to_address: str = Field(..., min_length=2, max_length=200)


class RouteCalculateResponse(BaseModel):
    ok: bool
    from_address: str
    to_address: str
    distance_km: float
    special_zone_km: float
    normal_zone_km: float
    special_rate: int
    normal_rate: int
    price: int
    rounded_price: int
    currency: Literal["RUB"] = "RUB"
    zones_note: str


def haversine_km(point_a: tuple[float, float], point_b: tuple[float, float]) -> float:
    lon1, lat1 = point_a
    lon2, lat2 = point_b

    radius = 6371.0

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2
    )

    return 2 * radius * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def get_midpoint(
    point_a: tuple[float, float],
    point_b: tuple[float, float],
) -> tuple[float, float]:
    lon1, lat1 = point_a
    lon2, lat2 = point_b
    return ((lon1 + lon2) / 2, (lat1 + lat2) / 2)


def point_in_bbox(
    point: tuple[float, float], bbox: tuple[float, float, float, float]
) -> bool:
    lon, lat = point
    min_lon, min_lat, max_lon, max_lat = bbox
    return min_lon <= lon <= max_lon and min_lat <= lat <= max_lat


def is_special_zone(point: tuple[float, float]) -> bool:
    return any(point_in_bbox(point, zone["bbox"]) for zone in SPECIAL_ZONES)


def round_price_to_100(price: float) -> int:
    return int(round(price / 100) * 100)


_route_cache: dict[str, tuple[float, "RouteCalculateResponse"]] = {}
ROUTE_CACHE_TTL = 3600


def _route_cache_key(from_addr: str, to_addr: str) -> str:
    return f"{from_addr.strip().lower()}|{to_addr.strip().lower()}"


def _address_variants(address: str) -> list[str]:
    """Варианты запроса к геокодеру: как есть и без сокращений (г., обл., район)."""
    cleaned = re.sub(
        r"\b(г\.?|гор\.?|город|обл\.?|область|р-н|район|п\.?|пос\.?|посёлок|поселок|"
        r"с\.?|село|д\.?|деревня|ул\.?|улица|д\.?\s*\d+)\b",
        " ",
        address,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,")
    variants = [address.strip()]
    if cleaned and cleaned.lower() != address.strip().lower():
        variants.append(cleaned)
    return variants


def _expected_region(address: str) -> str | None:
    """Маркер региона из адреса: 'Тамбовская обл.' -> 'тамбовск'.

    Нужен, чтобы не принять одноимённый населённый пункт из другого региона.
    """
    match = re.search(
        r"([А-Яа-яЁё-]{3,})\s+(обл\.?|область|край|республик\w*|АО|автономн\w+\s+округ)",
        address,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    stem = match.group(1).lower()
    return stem[:6] if len(stem) >= 6 else stem


async def _pelias_geocode(address: str) -> tuple[float, float] | None:
    """Pelias: только уверенные совпадения. Fallback-ответы («Staraya» в Красноярске
    вместо «Старая Русса») отбрасываем — из-за них считались маршруты на 4700 км."""
    url = "https://api.heigit.org/pelias/v1/search"
    params = {"api_key": settings.ors_api_key, "text": address, "size": 1}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError:
        return None
    if response.status_code >= 400:
        return None
    features = (response.json() or {}).get("features") or []
    if not features:
        return None
    feature = features[0]
    props = feature.get("properties") or {}
    confidence = float(props.get("confidence") or 0)
    if props.get("match_type") == "fallback" or confidence < 0.8:
        print(f"GEOCODE pelias: {address!r} -> отброшен ({props.get('name')}, {props.get('region')}, conf={confidence})")
        return None
    lon, lat = feature["geometry"]["coordinates"][:2]
    return lon, lat


async def _nominatim_geocode(address: str, expected_region: str | None = None) -> tuple[float, float] | None:
    """Nominatim (OSM): лучше находит русские города с районами и областями.

    Если в адресе назван регион — принимаем только совпадение из этого региона.
    """
    url = "https://nominatim.openstreetmap.org/search"
    params = {
        "q": address,
        "format": "jsonv2",
        "limit": 5,
        "countrycodes": "ru",
        "addressdetails": 1,
    }
    headers = {"User-Agent": "D2A-TRANSFER/1.0 (d2a-transfer.ru)"}
    try:
        async with httpx.AsyncClient(timeout=15, headers=headers) as client:
            response = await client.get(url, params=params)
    except httpx.HTTPError:
        return None
    if response.status_code >= 400:
        return None
    data = response.json() or []
    # приоритет населённым пунктам, а не аэродромам и зданиям с тем же именем
    preference = {
        "city": 0,
        "town": 0,
        "village": 1,
        "administrative": 1,
        "municipality": 2,
        "locality": 2,
        "hamlet": 2,
        "suburb": 3,
    }
    candidates = []
    for item in data:
        display = (item.get("display_name") or "").lower()
        if expected_region and expected_region not in display:
            print(f"GEOCODE nominatim: {address!r} -> отброшен ({display[:60]})")
            continue
        candidates.append(item)
    if not candidates:
        return None
    best = min(candidates, key=lambda it: preference.get(it.get("type", ""), 9))
    return float(best["lon"]), float(best["lat"])


async def geocode_address(address: str) -> tuple[float, float]:
    """Адрес → координаты (lon, lat).

    Если в адресе указан регион — идём в Nominatim (он сверяет регион по названию),
    иначе сначала Pelias с проверкой уверенности, потом Nominatim.
    """
    region = _expected_region(address)

    for query in _address_variants(address):
        if region is None:
            coords = await _pelias_geocode(query)
            if coords:
                return coords
        coords = await _nominatim_geocode(query, region)
        if coords:
            print(f"GEOCODE nominatim: {address!r} -> {coords}")
            return coords

    raise HTTPException(
        status_code=404,
        detail=(
            f"Не удалось точно определить адрес: {address}. "
            "Проверьте написание или оставьте заявку — рассчитаем вручную."
        ),
    )


async def get_route_geometry(
    from_coords: tuple[float, float],
    to_coords: tuple[float, float],
) -> tuple[list[tuple[float, float]], float]:
    url = "https://api.heigit.org/openrouteservice/v2/directions/driving-car/geojson"

    headers = {
        "Authorization": settings.ors_api_key,
        "Content-Type": "application/json",
    }

    payload = {
        "coordinates": [
            [from_coords[0], from_coords[1]],
            [to_coords[0], to_coords[1]],
        ],
        "instructions": False,
        "geometry_simplify": False,
    }

    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, headers=headers, json=payload)
        data = response.json()

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail="Не удалось построить маршрут между указанными городами. Оставьте заявку — мы рассчитаем стоимость вручную.",
        )

    features = data.get("features", [])

    if not features:
        raise HTTPException(
            status_code=404,
            detail="Маршрут между указанными городами не найден. Оставьте заявку — мы рассчитаем стоимость вручную.",
        )

    feature = features[0]

    coordinates = feature["geometry"]["coordinates"]

    # Это дорожное расстояние, которое отдал ORS, в метрах
    distance_meters = feature["properties"]["summary"]["distance"]
    distance_km = distance_meters / 1000

    return [(point[0], point[1]) for point in coordinates], distance_km


def calculate_route_price(
    coordinates: list[tuple[float, float]],
    official_distance_km: float,
) -> tuple[float, float, float, int, int]:
    raw_special_km = 0.0
    raw_normal_km = 0.0

    for index in range(len(coordinates) - 1):
        point_a = coordinates[index]
        point_b = coordinates[index + 1]

        segment_km = haversine_km(point_a, point_b)
        midpoint = get_midpoint(point_a, point_b)

        if is_special_zone(midpoint):
            raw_special_km += segment_km
        else:
            raw_normal_km += segment_km

    raw_total_km = raw_special_km + raw_normal_km

    if raw_total_km <= 0:
        special_km = 0.0
        normal_km = official_distance_km
    else:
        # Масштабируем доли зон до реальной дорожной длины маршрута
        special_ratio = raw_special_km / raw_total_km
        normal_ratio = raw_normal_km / raw_total_km

        special_km = official_distance_km * special_ratio
        normal_km = official_distance_km * normal_ratio

    price = special_km * SPECIAL_RATE + normal_km * NORMAL_RATE
    rounded_price = round_price_to_100(price)

    return official_distance_km, special_km, normal_km, int(price), rounded_price


### Telegram
def value_or_empty(value: Optional[str]) -> str:
    if value and value.strip():
        return value.strip()
    return "Не указано"


def format_phone_for_telegram(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)

    if not digits:
        return value_or_empty(phone)

    # Если пользователь ввёл 79173735370
    if digits.startswith("7") and len(digits) == 11:
        return f"+{digits}"

    # Если пользователь ввёл 89173735370
    if digits.startswith("8") and len(digits) == 11:
        return f"+7{digits[1:]}"

    # Если пользователь ввёл 9173735370
    if len(digits) == 10:
        return f"+7{digits}"

    # Для любых других международных номеров
    return f"+{digits}"


def build_calculation_message(order: OrderRequest) -> str:
    if order.rounded_price is None:
        return "💰 Расчёт стоимости: не выполнен"

    return f"""
💰 Расчёт стоимости:
📏 Расчётное расстояние: {order.distance_km} км
🟢 Новые территории: {order.special_zone_km} км × {order.special_rate} ₽
⚪ Остальная РФ: {order.normal_zone_km} км × {order.normal_rate} ₽
💵 Предварительная стоимость: от {order.rounded_price} ₽

ℹ️ {value_or_empty(order.calculation_note)}
""".strip()


def build_telegram_message(order: OrderRequest) -> str:
    calculation_message = build_calculation_message(order)

    return f"""
🚕 Новая заявка D2A-TRANSFER

👤 Имя: {order.name}
📞 Телефон: {format_phone_for_telegram(order.phone)}

📍 Адрес подачи: {value_or_empty(order.from_address)}
🏁 Адрес назначения: {value_or_empty(order.to_address)}

🕒 Время подачи: {value_or_empty(order.time)}
📅 День поездки: {value_or_empty(order.date)}

👥 Количество пассажиров: {value_or_empty(order.passengers)}
🧳 Дополнительно: {value_or_empty(order.comment)}

{calculation_message}
""".strip()


@app.get("/health")
async def health() -> ApiResponse:
    return ApiResponse(ok=True, message="Backend is running")


@app.post("/api/calculate-route", response_model=RouteCalculateResponse)
async def calculate_route(payload: RouteCalculateRequest) -> RouteCalculateResponse:
    cache_key = _route_cache_key(payload.from_address, payload.to_address)
    cached = _route_cache.get(cache_key)
    if cached:
        cached_at, cached_response = cached
        if time.time() - cached_at < ROUTE_CACHE_TTL:
            return cached_response
        del _route_cache[cache_key]

    from_coords = await geocode_address(payload.from_address)
    to_coords = await geocode_address(payload.to_address)

    coordinates, official_distance_km = await get_route_geometry(
        from_coords,
        to_coords,
    )

    distance_km, special_km, normal_km, price, rounded_price = calculate_route_price(
        coordinates,
        official_distance_km,
    )

    response = RouteCalculateResponse(
        ok=True,
        from_address=payload.from_address,
        to_address=payload.to_address,
        distance_km=round(distance_km, 1),
        special_zone_km=round(special_km, 1),
        normal_zone_km=round(normal_km, 1),
        special_rate=SPECIAL_RATE,
        normal_rate=NORMAL_RATE,
        price=price,
        rounded_price=rounded_price,
        zones_note="Расчёт предварительный. Зоны ДНР, ЛНР, Запорожской области, Херсонской области и Крыма определяются упрощённо по региональным координатам. Маршрут на Яндекс.Картах может отличаться, поэтому итоговая стоимость уточняется оператором.",
    )

    _route_cache[cache_key] = (time.time(), response)
    return response


TEST_CHAT_OVERRIDE = order_queue.BASE_DIR / ".test_chat_id"


def chat_id_for(payload: dict) -> str:
    """Тестовые заявки уходят в отдельный чат, боевые — владельцу."""
    if not payload.get("test"):
        return settings.telegram_chat_id
    # Telegram мог мигрировать группу в супергруппу и сменить id — берём актуальный.
    try:
        override = TEST_CHAT_OVERRIDE.read_text(encoding="utf-8").strip()
        if override:
            return override
    except OSError:
        pass
    return settings.test_chat_id or settings.telegram_chat_id


async def send_order_to_telegram(payload: dict) -> tuple[bool, str, Optional[int]]:
    """Отправить текст заявки в Telegram. Возвращает (успех, описание ошибки)."""
    telegram_url = (
        f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    )
    body = {
        "chat_id": chat_id_for(payload),
        "text": payload.get("text", ""),
    }

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(telegram_url, json=body)
            data = response.json()
    except Exception as error:  # сеть, прокси, таймаут, битый JSON
        return False, repr(error), None

    if not data.get("ok"):
        migrated = (data.get("parameters") or {}).get("migrate_to_chat_id")
        if migrated:
            # Чат стал супергруппой: запоминаем новый id и сразу повторяем.
            try:
                TEST_CHAT_OVERRIDE.parent.mkdir(parents=True, exist_ok=True)
                TEST_CHAT_OVERRIDE.write_text(str(migrated), encoding="utf-8")
            except OSError as error:
                print("order: не удалось сохранить новый chat_id:", repr(error))
            body["chat_id"] = migrated
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    response = await client.post(telegram_url, json=body)
                    data = response.json()
            except Exception as error:
                return False, repr(error)
            if data.get("ok"):
                return True, "", (data.get("result") or {}).get("message_id")
        return False, str(data)[:300], None

    return True, "", (data.get("result") or {}).get("message_id")


async def process_pending_orders() -> None:
    """Дослать заявки, которым подошло время попытки."""
    for name, record in order_queue.due_pending():
        ok, error, message_id = await send_order_to_telegram(record.get("payload", {}))
        if ok:
            order_queue.mark_sent(name, message_id)
            print(f"order {name}: дослано после {record.get('attempts', 0)} попыток")
        else:
            order_queue.register_failure(name, record, error)
            print(f"order {name}: попытка не удалась — {error[:160]}")


async def process_pending_reviews() -> None:
    """Дослать отзывы, которые не ушли в Telegram."""
    for name, record in reviews_store.due_pending():
        if record.get("message_id"):
            continue
        review = dict(record.get("review") or {})
        review["id"] = record.get("id")
        payload = {"id": record.get("id"), "text": build_review_message(review)}
        ok, error, message_id = await send_review_to_telegram(payload)
        if ok:
            reviews_store.mark_sent(name, message_id)
            print(f"review {record.get('id')}: дослан на модерацию")
        else:
            reviews_store.register_failure(name, error)
            print(f"review {record.get('id')}: попытка не удалась — {error[:120]}")


async def retry_worker() -> None:
    while True:
        try:
            await process_pending_orders()
        except Exception as error:
            print("order worker:", repr(error))
        try:
            await process_pending_reviews()
        except Exception as error:
            print("review worker:", repr(error))
        await asyncio.sleep(30)


@app.on_event("startup")
async def start_order_worker() -> None:
    order_queue.ensure_dirs()
    reviews_store.ensure_dirs()
    asyncio.create_task(retry_worker())
    print("order worker: запущен, каталог", order_queue.BASE_DIR)




class ReviewRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=60)
    city_from: str = Field("", max_length=80)
    city_to: str = Field("", max_length=80)
    city: str = Field("", max_length=160)
    rating: int = Field(5, ge=1, le=5)
    text: str = Field(..., min_length=40, max_length=1000)
    agreement: bool = True
    website: str = ""  # honeypot: у людей пустое


REVIEW_RATE_LIMIT = {}
REVIEW_RATE_WINDOW = 3600
REVIEW_RATE_MAX = 3


def review_rate_ok(ip: str) -> bool:
    now = time.time()
    hits = [t for t in REVIEW_RATE_LIMIT.get(ip, []) if now - t < REVIEW_RATE_WINDOW]
    if len(hits) >= REVIEW_RATE_MAX:
        REVIEW_RATE_LIMIT[ip] = hits
        return False
    hits.append(now)
    REVIEW_RATE_LIMIT[ip] = hits
    return True


def stars(rating: int) -> str:
    rating = max(1, min(5, int(rating)))
    return "★" * rating + "☆" * (5 - rating)


def build_review_message(review: dict) -> str:
    lines = [
        "📝 Новый отзыв на сайте",
        "",
        f"👤 {review.get('name', '')}",
    ]
    if review.get("city_from") or review.get("city_to"):
        lines.append(f"📍 Откуда: {review.get('city_from') or '—'} → Куда: {review.get('city_to') or '—'}")
    elif review.get("city"):
        lines.append(f"📍 {review['city']}")
    lines += [
        f"{stars(review.get('rating', 5))}",
        "",
        review.get("text", ""),
        "",
        f"id: {review.get('id', '')}",
    ]
    return "\n".join(lines)


@app.post("/api/order", response_model=ApiResponse)
async def create_order(order: OrderRequest, test: bool = False) -> ApiResponse:
    # Сначала на диск — заявка не может потеряться, даже если связи нет.
    payload = {
        "channel": "telegram",
        "test": bool(test),
        "text": build_telegram_message(order),
        "order": order.model_dump(),
    }
    name = order_queue.enqueue(payload)

    ok, error, message_id = await send_order_to_telegram(payload)

    if ok:
        order_queue.mark_sent(name, message_id)
        print(f"order {name}: отправлено сразу")
    else:
        order_queue.register_failure(name, {"attempts": 0}, error)
        print(f"order {name}: сохранено в очередь — {error[:160]}")

    # Клиенту всегда одинаково: проблемы с доставкой его не касаются.
    order_id = order_queue.read_record(name).get("id")
    return ApiResponse(ok=True, message="Заявка принята", order_id=order_id)


async def send_review_to_telegram(payload: dict) -> tuple[bool, str, Optional[int]]:
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    body = {
        "chat_id": chat_id_for({"test": False}),
        "text": payload.get("text", ""),
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "✅ Опубликовать", "callback_data": f"pub:{payload.get('id', '')}"},
                {"text": "❌ Отклонить", "callback_data": f"rej:{payload.get('id', '')}"},
            ]]
        },
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(url, json=body)
            data = response.json()
    except Exception as error:
        return False, repr(error), None

    if not data.get("ok"):
        return False, str(data)[:300], None
    return True, "", (data.get("result") or {}).get("message_id")


@app.post("/api/review", response_model=ApiResponse)
async def create_review(review: ReviewRequest, request: Request) -> ApiResponse:
    if review.website:
        # honeypot: бот заполнил скрытое поле — тихо принимаем и не пересылаем
        return ApiResponse(ok=True, message="Спасибо, отзыв отправлен на проверку")

    ip = (request.client.host if request.client else "unknown")
    if not review_rate_ok(ip):
        raise HTTPException(status_code=429, detail="Слишком много отзывов, попробуйте позже")

    record = {
        "name": review.name.strip(),
        "city_from": review.city_from.strip(),
        "city_to": review.city_to.strip(),
        "city": f"{review.city_from.strip()} — {review.city_to.strip()}".strip(" —"),
        "rating": review.rating,
        "text": review.text.strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    name = reviews_store.enqueue(record)
    found = reviews_store.find_pending_by_name(name)
    payload = {}
    if found:
        _, stored = found
        payload = {"id": stored.get("id"), "text": build_review_message({**record, "id": stored.get("id")})}

    ok, error, message_id = await send_review_to_telegram(payload)
    if ok:
        reviews_store.mark_sent(name, message_id)
        print(f"review {payload.get('id')}: отправлен на модерацию")
    else:
        reviews_store.register_failure(name, error)
        print(f"review: не отправлен — {error[:160]}")

    return ApiResponse(ok=True, message="Спасибо, отзыв отправлен на проверку")


@app.get("/api/reviews")
async def list_reviews(limit: int = 12) -> dict:
    items = reviews_store.read_published()[:limit]
    public = [
        {
            "id": r.get("id"),
            "name": r.get("name", ""),
            "city": r.get("city", ""),
            "city_from": r.get("city_from", ""),
            "city_to": r.get("city_to", ""),
            "rating": r.get("rating", 5),
            "text": r.get("text", ""),
            "created_at": r.get("published_at") or r.get("created_at", ""),
        }
        for r in items
    ]
    return {"count": len(public), "reviews": public}


@app.post("/api/telegram/webhook")
async def telegram_webhook(request: Request, secret: str = "") -> dict:
    if settings.telegram_webhook_secret and secret != settings.telegram_webhook_secret:
        raise HTTPException(status_code=403, detail="Forbidden")

    try:
        update = await request.json()
    except Exception:
        return {"ok": True}

    callback = update.get("callback_query")
    if not callback:
        return {"ok": True}

    message = callback.get("message") or {}
    chat_id = str((message.get("chat") or {}).get("id", ""))
    allowed = {str(settings.telegram_chat_id), str(settings.test_chat_id)}
    if chat_id not in allowed:
        return {"ok": True}

    data = str(callback.get("data", ""))
    if ":" not in data:
        return {"ok": True}
    action, review_id = data.split(":", 1)

    text = ""
    if action == "pub":
        published = reviews_store.publish(review_id)
        text = "✅ Отзыв опубликован на сайте" if published else "⚠️ Отзыв не найден в очереди"
    elif action == "rej":
        rejected = reviews_store.reject(review_id)
        text = "❌ Отзыв отклонён" if rejected else "⚠️ Отзыв не найден в очереди"
    else:
        return {"ok": True}

    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/"
    payload = {"chat_id": chat_id, "message_id": message.get("message_id"),
               "text": (message.get("text") or "") + "\n\n" + text}
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(url + "editMessageText", json={**payload, "reply_markup": {"inline_keyboard": []}})
            await client.post(url + "answerCallbackQuery", json={"callback_query_id": callback.get("id"), "text": text})
    except Exception as error:
        print("webhook: не удалось обновить сообщение:", repr(error))

    return {"ok": True}


@app.get("/api/orders/stats")
async def orders_stats() -> dict:
    return order_queue.stats()
