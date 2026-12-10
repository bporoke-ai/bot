"""JSON-реестр зарегистрированных аккаунтов: Nick_Surname + пароль + № аккаунта."""
import json
import os
import threading
from pathlib import Path

PATH = Path(__file__).resolve().parent / ".bbot" / "accounts.json"
_lock = threading.Lock()


def _read():
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _write(records):
    PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
    tmp.replace(PATH)


def add(nick, password, account_id, ip, port, state, created_at, mm_line=None, id_source=None, player_id=None, mm_debug=None):
    """Добавить запись (или обновить, если такой ник на этом сервере уже есть)."""
    # "id" и "account_number" — «№ аккаунта» из /mm → Статистика; "player_id" — игровой ID слота.
    record = {"nick": nick, "password": password, "id": account_id, "account_number": account_id,
              "server": f"{ip}:{port}", "state": state, "created_at": created_at,
              "mm_first_line": mm_line, "id_source": id_source, "player_id": player_id}
    if account_id is None and mm_debug:
        record["mm_debug"] = mm_debug  # что бот видел после /mm — для диагностики
    with _lock:
        records = _read()
        for index, item in enumerate(records):
            if item.get("nick") == nick and item.get("server") == record["server"]:
                records[index] = record
                break
        else:
            records.append(record)
        _write(records)
    return len(records)


def count():
    with _lock:
        return len(_read())
