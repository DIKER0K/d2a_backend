"""Файловая очередь заявок D2A.

Заявка сохраняется на диск до попытки отправки, поэтому не теряется,
если недоступен Telegram (а он недоступен вместе с VPN-прокси).

Схема:
  orders/pending/<timestamp>_<id>.json — ждёт отправки
  orders/sent/<timestamp>_<id>.json    — отправлено (архив)

Перемещение файла из pending в sent и есть смена статуса.
Запись атомарная (tmp + os.replace), поэтому недописанных заявок не бывает.
"""

import json
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

BASE_DIR = Path(os.getenv("ORDERS_DIR", "/app/orders"))
PENDING_DIR = BASE_DIR / "pending"
SENT_DIR = BASE_DIR / "sent"

# Паузы между попытками: 30с, 1м, 2м, 5м, 15м, 30м, дальше раз в час.
BACKOFF_SECONDS = [30, 60, 120, 300, 900, 1800, 3600]


def ensure_dirs() -> None:
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    SENT_DIR.mkdir(parents=True, exist_ok=True)


def _write_atomic(path: Path, data: dict[str, Any]) -> None:
    ensure_dirs()
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def enqueue(payload: dict[str, Any]) -> str:
    """Сохранить заявку и вернуть имя файла."""
    ensure_dirs()
    order_id = uuid.uuid4().hex[:8]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    name = f"{stamp}_{order_id}.json"
    record = {
        "id": order_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "attempts": 0,
        "next_retry_at": 0,
        "last_error": None,
        "payload": payload,
    }
    _write_atomic(PENDING_DIR / name, record)
    return name


def is_queued(name: str) -> bool:
    return (PENDING_DIR / name).exists()


def list_pending() -> list[tuple[str, dict[str, Any]]]:
    """Заявки в порядке поступления (имя начинается с timestamp)."""
    ensure_dirs()
    items: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(PENDING_DIR.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                items.append((path.name, json.load(fh)))
        except (OSError, json.JSONDecodeError) as error:
            print(f"order_queue: не читается {path.name}: {error!r}")
    return items


def due_pending(now: Optional[float] = None) -> list[tuple[str, dict[str, Any]]]:
    now = now if now is not None else time.time()
    return [(n, r) for n, r in list_pending() if float(r.get("next_retry_at") or 0) <= now]


def mark_sent(name: str, message_id: Optional[int] = None) -> None:
    src = PENDING_DIR / name
    if not src.exists():
        return
    if message_id:
        # запоминаем id сообщения: пригодится, чтобы удалить тестовое
        try:
            with open(src, encoding="utf-8") as fh:
                record = json.load(fh)
            record["message_id"] = message_id
            record["chat_id"] = record.get("chat_id")
            _write_atomic(src, record)
        except (OSError, json.JSONDecodeError):
            pass
    dst = SENT_DIR / name
    os.replace(src, dst)


def register_failure(name: str, record: dict[str, Any], error: str) -> None:
    """Отметить неудачную попытку, не теряя саму заявку."""
    path = PENDING_DIR / name
    stored: dict[str, Any] = dict(record or {})
    if path.exists():
        try:
            with open(path, encoding="utf-8") as fh:
                stored = json.load(fh)
        except (OSError, json.JSONDecodeError):
            pass

    attempts = int(stored.get("attempts") or 0) + 1
    pause = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
    stored["attempts"] = attempts
    stored["next_retry_at"] = time.time() + pause
    stored["last_error"] = error[:500]
    _write_atomic(path, stored)


def stats() -> dict[str, Any]:
    ensure_dirs()
    pending = list_pending()
    sent_total = len(list(SENT_DIR.glob("*.json"))) if SENT_DIR.exists() else 0
    now = time.time()
    oldest_minutes = None
    if pending:
        created = []
        for _, rec in pending:
            try:
                created.append(
                    datetime.fromisoformat(rec["created_at"]).timestamp()
                )
            except (KeyError, ValueError):
                continue
        if created:
            oldest_minutes = round((now - min(created)) / 60, 1)
    last_error = None
    for _, rec in reversed(pending):
        if rec.get("last_error"):
            last_error = rec["last_error"]
            break
    return {
        "pending": len(pending),
        "sent_total": sent_total,
        "oldest_pending_minutes": oldest_minutes,
        "last_error": last_error,
    }

def read_record(name: str) -> dict[str, Any]:
    """Прочитать запись по имени файла (для номера заявки в ответе)."""
    path = PENDING_DIR / name
    for candidate in (path, SENT_DIR / name):
        if candidate.exists():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
    return {}
