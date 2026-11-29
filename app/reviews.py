"""Хранилище отзывов: pending на модерацию + published после одобрения.

Файлы, как и у заявок: переживают падение Telegram и перезапуск контейнера.
"""
import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(os.getenv("REVIEWS_DIR", "/app/reviews"))
PENDING_DIR = BASE_DIR / "pending"
PUBLISHED_FILE = BASE_DIR / "published.json"


def ensure_dirs() -> None:
    PENDING_DIR.mkdir(parents=True, exist_ok=True)


def _write_atomic(path: Path, data: Any) -> None:
    ensure_dirs()
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def enqueue(review: dict[str, Any]) -> str:
    ensure_dirs()
    review_id = uuid.uuid4().hex[:8]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    name = f"{stamp}_{review_id}.json"
    record = {
        "id": review_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "attempts": 0,
        "next_retry_at": 0,
        "message_id": None,
        "review": review,
    }
    _write_atomic(PENDING_DIR / name, record)
    return name


def list_pending() -> list[tuple[str, dict[str, Any]]]:
    ensure_dirs()
    items: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(PENDING_DIR.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                items.append((path.name, json.load(fh)))
        except (OSError, json.JSONDecodeError) as error:
            print(f"reviews: не читается {path.name}: {error!r}")
    return items


def find_pending(review_id: str) -> Optional[tuple[str, dict[str, Any]]]:
    for name, record in list_pending():
        if record.get("id") == review_id:
            return name, record
    return None


def due_pending(now: Optional[float] = None) -> list[tuple[str, dict[str, Any]]]:
    now = now if now is not None else time.time()
    return [(n, r) for n, r in list_pending() if float(r.get("next_retry_at") or 0) <= now]


def register_failure(name: str, error: str) -> None:
    path = PENDING_DIR / name
    if not path.exists():
        return
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    record["attempts"] = int(record.get("attempts") or 0) + 1
    record["next_retry_at"] = time.time() + min(30 * record["attempts"], 900)
    record["last_error"] = error[:400]
    _write_atomic(path, record)


def mark_sent(name: str, message_id: Optional[int]) -> None:
    path = PENDING_DIR / name
    if not path.exists():
        return
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    record["message_id"] = message_id
    record["next_retry_at"] = 0
    _write_atomic(path, record)


def read_published() -> list[dict[str, Any]]:
    if not PUBLISHED_FILE.exists():
        return []
    try:
        return json.loads(PUBLISHED_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def publish(review_id: str) -> Optional[dict[str, Any]]:
    """Перенести отзыв из pending в опубликованные."""
    found = find_pending(review_id)
    if not found:
        return None
    name, record = found
    review = dict(record.get("review") or {})
    review["id"] = review_id
    review["published_at"] = datetime.now(timezone.utc).isoformat()

    published = read_published()
    published.insert(0, review)
    _write_atomic(PUBLISHED_FILE, published)
    (PENDING_DIR / name).unlink(missing_ok=True)
    return review


def reject(review_id: str) -> bool:
    found = find_pending(review_id)
    if not found:
        return False
    (PENDING_DIR / found[0]).unlink(missing_ok=True)
    return True


def stats() -> dict[str, Any]:
    pending = list_pending()
    published = read_published()
    return {"pending": len(pending), "published": len(published)}


def seed_published(reviews: list[dict[str, Any]]) -> int:
    """Разовый перенос готовых отзывов (идемпотентно по тексту)."""
    published = read_published()
    known = {r.get("text") for r in published}
    added = 0
    for item in reviews:
        if item.get("text") in known:
            continue
        published.append(item)
        added += 1
    if added:
        _write_atomic(PUBLISHED_FILE, published)
    return added


def find_pending_by_name(name: str) -> Optional[tuple[str, dict[str, Any]]]:
    """Найти запись по имени файла (после enqueue)."""
    path = PENDING_DIR / name
    if not path.exists():
        return None
    try:
        return name, json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
