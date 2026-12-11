"""Run one pinned PyRakBR client as an independent child process."""
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from collections import deque
from threading import Lock
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile
from transport_diagnostics import TutorialTransportDiagnostics
from levelup import LevelUpWalker
from tutorial import (WALK_TASKS, normalize, npc_answer, walk_target,
                      slava_map_target, slava_interaction_ready, kiosk_marker)

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".bbot"
REVISION = "2aa048da0219124e1c0c5b4cbb81805c45e28338"
ENGINE = DATA / ("PyRakBR-" + REVISION)


def prepare_engine():
    if (ENGINE / "bot.py").is_file():
        return ENGINE
    DATA.mkdir(mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=DATA) as directory:
        temp = Path(directory)
        archive = temp / "source.zip"
        url = f"https://codeload.github.com/Sahiro01/PyRakBR-fork/zip/{REVISION}"
        with urlopen(url, timeout=30) as response:
            archive.write_bytes(response.read(8 * 1024 * 1024 + 1))
        if archive.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("Unexpected archive size")
        source = temp / "source"
        with ZipFile(archive) as z:
            for entry in z.infolist():
                parts = PurePosixPath(entry.filename).parts[1:]
                if entry.is_dir() or not parts or ".." in parts:
                    continue
                if parts[0] not in {"core", "logic", "samp", "bot.py", "LICENSE"}:
                    continue
                target = source.joinpath(*parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(z.read(entry))
        if not (source / "bot.py").is_file():
            raise ValueError("PyRakBR source missing")
        source.rename(ENGINE)
    return ENGINE


def profile_path(ip, port, nick):
    return DATA / "profiles" / f"{ip}_{port}_{nick}" / "account.json"


def random_nick(ip, port, used):
    names = ("Alex", "Mark", "Daniel", "Roman", "Max", "Ivan", "Anton", "Artem", "Leon", "David")
    while True:
        surname = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(8)).capitalize()
        nick = f"{secrets.choice(names)}_{surname}"
        if nick.casefold() not in used and not profile_path(ip, port, nick).exists():
            return nick


def read_account(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_account(path, data):
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def bounded_put(mapping, key, value, limit):
    """Keep event-derived dictionaries bounded so long sessions cannot grow RAM forever."""
    if key not in mapping and len(mapping) >= limit:
        mapping.pop(next(iter(mapping)))
    mapping[key] = value


STATS_REFRESH = 1800.0   # Level UP: как часто перечитывать /mm → «Статистика» (секунды)


def parse_stats(text):
    """«Ключ: значение» из диалога статистики → словарь (цвета {RRGGBB} убраны)."""
    fields = {}
    for line in str(text or "").splitlines():
        line = re.sub(r"\{[0-9A-Fa-f]{6,8}\}", "", line).strip()
        key, sep, value = line.partition(":")
        if sep and key.strip() and value.strip() and len(key) <= 60:
            fields[key.strip()] = value.strip()[:200]
    return fields


def get_profile(ip, port, nick, password=None):
    path = profile_path(ip, port, nick)
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if password is not None or not path.exists():
        if password is None:
            password = str(100000 + secrets.randbelow(900000))
        data = read_account(path)
        data.update({"ip": ip, "port": port, "nick": nick, "password": password})
        write_account(path, data)
    return path


def launch(ip, port, nick, mode, password=None, proxy=None, tutorial=False, stats=False, levelup=False, lean=False):
    engine = prepare_engine()
    profile = get_profile(ip, port, nick, password)
    status = profile.with_name("status.json")
    status.unlink(missing_ok=True)
    status.with_name("state.json").unlink(missing_ok=True)
    status.with_name("spawn_request.json").unlink(missing_ok=True)
    status.with_name("control_request.json").unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in {"BOT_TOKEN", "BOT_OWNER_ID", "BOT_PROXY", "_BBOT_WORKER_PROXY"}}
    # Limit glibc heap arenas in each child to avoid multiplying allocator overhead.
    env.setdefault("MALLOC_ARENA_MAX", "2")
    if proxy:
        env["_BBOT_WORKER_PROXY"] = proxy
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(profile), mode, "tutorial" if mode == "auto" and tutorial else "skip"]
        + (["mm"] if stats else []) + (["levelup"] if levelup else []) + (["lean"] if lean else []),
        cwd=engine, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return process, status


def slava_dialog_allows_interaction(dialog):
    """Accept only the observed empty ID-0/style-0 snapshot for this task."""
    if dialog is None:
        return True
    if not isinstance(dialog, dict):
        return False
    if dialog.get("dialog_id") in (None, -1, 65535):
        return True
    return (dialog.get("dialog_id") == 0 and dialog.get("dialog_style") == 0
            and all(isinstance(dialog.get(field), str) and not dialog[field].strip()
                    for field in ("dialog_title", "dialog_info", "dialog_button1", "dialog_button2")))


def slava_interaction_diagnostics(task, character, icons, labels, frozen, stage, attempted, npc_pending):
    """Report readiness from the latest snapshot without changing the action."""
    if normalize(task) != "подойти к дяде славе" or not character:
        return None
    dialog = character.get("dialog") or {}
    dialog_id = dialog.get("dialog_id")
    checks = {
        "npc_pending": not npc_pending,
        "stage": stage in ("waiting_checkpoint", "walk_started"),
        "frozen": frozen is False,
        "sync": character.get("sync") == "onfoot",
        "target": character.get("target") is None,
        "already_attempted": not attempted,
        "dialog_id": slava_dialog_allows_interaction(dialog),
        "npc_distance_or_label": slava_interaction_ready(task, icons, labels, character.get("position")),
    }
    return {
        "stage": stage,
        "attempted": attempted,
        "blocked_by": [key for key, passed in checks.items() if not passed],
        "saved_dialog": {
            "id": dialog_id,
            "style": dialog.get("dialog_style"),
            "has_title": bool(str(dialog.get("dialog_title") or "").strip()),
            "has_text": bool(str(dialog.get("dialog_info") or "").strip()),
            "has_button1": bool(str(dialog.get("dialog_button1") or "").strip()),
            "has_button2": bool(str(dialog.get("dialog_button2") or "").strip()),
            "actual_open": "unknown",
            "blocks_tutorial": not checks["dialog_id"],
        },
    }


def is_tutorial_confirmation(dialog):
    if not isinstance(dialog, dict) or dialog.get("dialog_id") in (None, -1, 65535):
        return False

    def normalize(value):
        return " ".join(re.sub(r"\{[0-9A-Fa-f]{6,8}\}", "", str(value or "")).casefold().split())

    return (
        normalize(dialog.get("dialog_title")) == "прекратить обучение?"
        and normalize(dialog.get("dialog_button1")) == "прекратить"
        and normalize(dialog.get("dialog_button2")) == "вернуться в обучение"
        and "прекратить обучение" in normalize(dialog.get("dialog_info"))
    )


def worker(profile, mode, tutorial=False, stats=False, levelup=False):
    tutorial = mode == "auto" and tutorial
    sys.path.insert(0, str(ENGINE))
    from bot import Bot
    from core import logger
    from logic.json_ui import JsonUIConfig
    from logic.registration import RegistrationConfig
    from logic.events import emitter
    from samp.interfaces import InterfaceID, build_json_packet
    from samp.packets import PacketBuilder
    from samp.parsers import RPC_PARSERS
    from samp.sync import PlayerSyncScheduler

    # Console output is discarded by the parent; keep structured diagnostics instead.
    logger.configure(info=False, debug=False, packet=False, event=False,
                     chat=False, dialog=False, gametext=False)

    class HeadlessBot(Bot):
        def _start_window_title_updater(self):
            pass

    account = json.loads(profile.read_text())
    lean = "lean" in sys.argv[4:]
    proxy = os.environ.pop("_BBOT_WORKER_PROXY", None)
    status = profile.with_name("status.json")
    stopping = False
    request = status.with_name("spawn_request.json")
    control_request = status.with_name("control_request.json")
    # ZBT keeps only the data needed for connection, queue handling and /mm.
    # Normal interactive modes retain their richer diagnostic snapshots.
    events = deque(maxlen=6 if lean else 12)
    # Metadata-only packet trace: never persist payloads, passwords, or auth keys.
    network_trace = deque(maxlen=16)
    lock = Lock()
    spawn_options = None
    spawn_queued = False
    server_position = None
    auth_block = None
    server_queue = False
    server_queue_text = None
    network_failure = None
    last_failure = None
    screen = {}
    buttons = {}
    textdraws = {}
    recent_text = deque(maxlen=6 if lean else 30)
    unknown_ui = deque(maxlen=0 if lean else 15)
    interface_events = deque(maxlen=0 if lean else 20)
    interaction_events = deque(maxlen=0 if lean else 20)
    unknown_rpcs = {}
    tutorial_seen = False
    tutorial_quest_active = False
    tutorial_skip_attempted = False
    tutorial_skip_error = False
    tutorial_confirmation_attempted = False
    tutorial_confirmation_sent = False
    tutorial_task = None
    world_seen = False
    tutorial_walk_attempted = False
    tutorial_interaction_attempted = False
    tutorial_walk_state = "waiting_checkpoint"
    tutorial_last_point = None
    tutorial_npc = None
    tutorial_npc_answered = None
    tutorial_trace = deque(maxlen=0 if lean else 80)
    transport_diagnostics = TutorialTransportDiagnostics()
    npc_keys = set()
    frozen = None
    checkpoint = None
    race_checkpoint = None
    map_icons = {}
    nearby_labels = []
    nearby_pickups = []
    pickup_scan = None
    next_label_scan = 0.0
    inventory = None
    players_view = None
    control_result = None
    character = None
    # Номер аккаунта: /mm -> «Меню игрока» -> «Статистика» -> строка «№ аккаунта: N»
    mm = {"enabled": stats, "ready_at": None, "sent_at": None, "sent": 0, "attempts": 0,
          "stage": None, "select_row": None, "account_id": None, "line": None,
          "stats_text": None, "stats_saved": None, "refresh_at": None}
    mm_command = "/mm"
    walker = LevelUpWalker() if levelup else None
    mm_max_attempts = 6
    mm_retry_after = 10.0
    color_re = re.compile(r"\{[0-9A-Fa-f]{6,8}\}")
    account_re = re.compile(r"аккаунт\w*[^0-9\n]{0,12}?([0-9]{1,12})", re.IGNORECASE)
    mm_trace = deque(maxlen=6 if lean else 30)

    def mm_log(text):
        flat = " ⏎ ".join(color_re.sub("", str(text or "")).split("\n"))
        mm_trace.append(time.strftime("%H:%M:%S", time.gmtime()) + " " + flat[:220])

    def mm_scan(text):
        """Найти «№ аккаунта: N» в сыром тексте (до clean(), чтобы пароль не маскировал число)."""
        if not mm["enabled"] or mm["account_id"] is not None or not text:
            return
        plain = color_re.sub("", str(text))
        found = account_re.search(plain)
        if found:
            mm["account_id"] = int(found.group(1))
            mm["line"] = next((ln.strip()[:200] for ln in plain.splitlines() if found.group(0) in ln), found.group(0))
            mm["stage"] = "done"

    def mm_menu_row(style, info):
        """Индекс строки «Статистика» в списке «Меню игрока» (как её считает движок) или None."""
        rows = str(info or "").replace("\r\n", "\n").split("\n")
        while rows and rows[-1] == "":
            rows.pop()
        if style == 5:
            rows = rows[1:]
        for index, row in enumerate(rows):
            if "статистик" in color_re.sub("", row).casefold():
                return index
        return None

    def clean(value):
        value = str(value or "").replace(account["password"], "[скрыто]")
        if proxy:
            value = value.replace(proxy, "[прокси скрыт]")
        return value[:500 if lean else 1800]

    def set_screen(key, text, choices=()):
        with lock:
            bounded_put(screen, key, clean(text), 16 if lean else 64)
            bounded_put(buttons, key, [clean(choice) for choice in choices if choice][:8 if lean else 30],
                        16 if lean else 64)

    def strings(value, depth=0):
        if depth > 4:
            return []
        if isinstance(value, str):
            return [clean(value)] if value.strip() else []
        if isinstance(value, dict):
            result = []
            for key, item in list(value.items())[:30]:
                if str(key).lower() not in {"password", "pass", "token", "email", "secret", "auth"}:
                    result.extend(strings(item, depth + 1))
            return result[:20]
        if isinstance(value, list):
            return [text for item in value[:20] for text in strings(item, depth + 1)][:20]
        return []

    def looks_like_server_queue(message):
        plain = re.sub(r"\\{[0-9A-Fa-f]{6,8}\\}", "", str(message or "")).casefold()
        markers = (
            "queue", "in queue", "position in queue", "waiting queue",
            "очеред", "в очереди", "место в очереди", "ожидайте своей очереди",
            "сервер заполнен", "server is full", "server full", "please wait",
        )
        return any(marker in plain for marker in markers)

    @emitter.on("onShowChat", sync=True)
    def on_chat(api, message):
        nonlocal server_queue, server_queue_text
        with lock:
            mm_scan(message)
            if looks_like_server_queue(message):
                server_queue = True
                server_queue_text = clean(message)[:300]
                note("Сервер сообщил об очереди: " + server_queue_text)
            elif server_queue and any(token in str(message or "").casefold()
                                      for token in ("добро пожал", "welcome", "успеш", "вы вошли")):
                server_queue = False
                server_queue_text = None
                note("Ожидание очереди завершено")
            if mm["enabled"] and mm["sent"] and mm["account_id"] is None:
                mm_log("ЧАТ " + str(message))
            recent_text.append("Чат: " + clean(message))

    @emitter.on("OnGameText", sync=True)
    def on_game_text(api, style, duration, text):
        if lean:
            return
        with lock:
            recent_text.append("GameText: " + clean(text))

    @emitter.on("onShowDialog", sync=True)
    def on_dialog(api, dialog_id, style, title, info, button1, button2):
        set_screen("Диалог", f"{title or ''}\n{info or ''}", (button1, button2))
        with lock:
            if mm["enabled"] and mm["account_id"] is None:
                mm_log(f"ДИАЛОГ id={dialog_id} style={style} [{title}] {info}")
                mm_scan(f"{title or ''}\n{info or ''}")
                if mm["account_id"] is not None and mm["stats_text"] is None:
                    mm["stats_text"] = color_re.sub("", f"{title or ''}\n{info or ''}")
                if mm["account_id"] is None and mm["sent"] and style in (2, 4, 5):
                    row = mm_menu_row(style, info)
                    if row is not None:
                        mm["select_row"] = row
                        note(f"Меню получено: выбираю «Статистика» (строка {row + 1})")

    @emitter.on("OnShowTextDraw", sync=True)
    def on_textdraw(api, textdraw_id, info):
        if lean:
            return
        with lock:
            bounded_put(textdraws, textdraw_id, (clean(info.get("text")), bool(info.get("selectable"))),
                        64 if lean else 256)

    @emitter.on("OnTextDrawSetString", sync=True)
    def on_textdraw_update(api, textdraw_id, text):
        if lean:
            return
        with lock:
            if textdraw_id in textdraws:
                bounded_put(textdraws, textdraw_id, (clean(text), textdraws[textdraw_id][1]), 256)

    @emitter.on("onHideTextDraw", sync=True)
    def on_textdraw_hide(api, textdraw_id):
        if lean:
            return
        with lock:
            textdraws.pop(textdraw_id, None)

    @emitter.on("onNpcDialog", sync=True)
    def on_npc(api, name, text, model, choices):
        nonlocal tutorial_npc
        if lean:
            return
        labels = [f"{item.get('text') or '(без названия)'} (ID {item.get('key')})"
                  for item in choices if isinstance(item, dict)]
        set_screen("NPC", f"{name}\n{text}", labels)
        with lock:
            npc_keys.clear()
            npc_keys.update(item["key"] for item in choices if isinstance(item, dict) and type(item.get("key")) is int)
            if tutorial:
                tutorial_npc = (name, text, choices)
                tutorial_trace.append(clean("NPC: " + str(name) + " | " + " | ".join(labels))[:400])

    @emitter.on("onDialogNPC", sync=True)
    def on_npc_line(api, duration, text, origin):
        if lean:
            return
        set_screen("Реплика NPC", text)

    @emitter.on("onNotification", sync=True)
    def on_notification(api, text, button, has_button):
        if lean:
            return
        set_screen("Уведомление", text, (button,) if has_button else ())

    @emitter.on("onCallNotification", sync=True)
    def on_call_notification(api, header, text, button, notification_type):
        if lean:
            return
        set_screen("Боковое уведомление", f"{header}\n{text}", (button,))

    @emitter.on("OnFreeze", sync=True)
    def on_freeze(api, value):
        if lean:
            return
        nonlocal frozen
        with lock:
            frozen = bool(value)

    @emitter.on("OnSetCheckpoint", sync=True)
    def on_checkpoint(api, x, y, z, radius):
        if lean:
            return
        nonlocal checkpoint
        with lock:
            checkpoint = [x, y, z, radius]
            if tutorial:
                tutorial_trace.append(f"Checkpoint: {checkpoint}")

    @emitter.on("OnDisableCheckpoint", sync=True)
    def on_checkpoint_off(api):
        if lean:
            return
        nonlocal checkpoint
        with lock:
            checkpoint = None

    @emitter.on("OnSetRaceCheckpoint", sync=True)
    def on_race_checkpoint(api, checkpoint_type, position, next_position, radius):
        if lean:
            return
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = {"type": checkpoint_type, "position": list(position),
                               "next": list(next_position), "radius": radius}
            if tutorial:
                tutorial_trace.append(f"RaceCheckpoint: {race_checkpoint}")

    @emitter.on("OnDisableRaceCheckpoint", sync=True)
    def on_race_checkpoint_off(api):
        if lean:
            return
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = None

    @emitter.on("onSetMapIcon", sync=True)
    def on_map_icon(api, icon_id, xyz, marker_type, style):
        if lean:
            return
        with lock:
            marker = {"position": list(xyz), "type": marker_type, "style": style}
            if tutorial and map_icons.get(icon_id) != marker:
                tutorial_trace.append(f"MapIcon {icon_id}: {marker}")
            bounded_put(map_icons, icon_id, marker, 16 if lean else 128)

    @emitter.on("onRemoveMapIcon", sync=True)
    def on_map_icon_off(api, icon_id):
        if lean:
            return
        with lock:
            map_icons.pop(icon_id, None)

    @emitter.on("OnOpenInventory", sync=True)
    def on_inventory(api, items, skin):
        if lean:
            return
        nonlocal inventory
        with lock:
            inventory = clean(json.dumps(items, ensure_ascii=False))

    @emitter.on("OnCoordMoveEnd", sync=True)
    def on_move_end(api, movement, state):
        if lean:
            return
        with lock:
            note("Движение завершено: " + clean(state))
            if tutorial:
                tutorial_trace.append("Движение завершено: " + clean(state))

    @emitter.on("onQuestTask", sync=True)
    def on_quest(api, text):
        if lean:
            return
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_task
        nonlocal tutorial_walk_attempted, tutorial_walk_state
        set_screen("Задание", text)
        with lock:
            task = clean(text)
            if tutorial and normalize(task) != normalize(tutorial_task):
                tutorial_trace.append("Задание: " + task)
                tutorial_walk_attempted = False
                tutorial_walk_state = "waiting_checkpoint"
            tutorial_task = task
            tutorial_quest_active = " ".join(str(text).casefold().split()) == "подойти к дяде славе"
            if tutorial_quest_active:
                tutorial_seen = True

    def safe_interface_value(value, depth=0):
        if depth > 12:
            return "[ограничение вложенности]"
        if isinstance(value, dict):
            return {
                str(key).replace(account["password"], "[скрыто]"): (
                    "[скрыто]" if str(key).casefold() in
                    {"password", "pass", "token", "email", "secret", "auth", "authorization", "pwd", "p"}
                    else safe_interface_value(item, depth + 1)
                )
                for key, item in list(value.items())[:100]
            }
        if isinstance(value, list):
            return [safe_interface_value(item, depth + 1) for item in value[:100]]
        if isinstance(value, str):
            return value.replace(account["password"], "[скрыто]")[:1800]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if str(value) == account["password"]:
                return "[скрыто]"
        return value

    @emitter.on("onReceiveRPC", sync=True)
    def on_unknown_rpc(api, rpc_id, payload):
        if not tutorial or type(rpc_id) is not int or rpc_id in RPC_PARSERS:
            return
        with lock:
            size = len(payload)
            key = (rpc_id, size)
            if key not in unknown_rpcs:
                if len(unknown_rpcs) >= 30:
                    unknown_rpcs.pop(next(iter(unknown_rpcs)))
                unknown_rpcs[key] = {"id": rpc_id, "bytes": size, "count": 0}
            item = unknown_rpcs[key]
            item["count"] += 1
            item["last"] = time.strftime("%H:%M:%S", time.gmtime())

    @emitter.on("onSendJSON", key=InterfaceID.CINEMATIC, sync=True)
    def on_cinematic_stop_queued(api, interface_id, data):
        if tutorial and data == {"t": 1}:
            transport_diagnostics.mark("cinematic_stop", "queued_at")

    @emitter.on("onReceiveJSON", sync=True)
    def on_ui(api, interface_id, data):
        nonlocal tutorial_quest_active, tutorial_task, tutorial_npc
        nonlocal tutorial_walk_attempted, tutorial_walk_state
        if interface_id == InterfaceID.AUTH or not isinstance(data, dict):
            return
        if tutorial and interface_id == InterfaceID.CINEMATIC:
            transport_diagnostics.cinematic_update({"o": data.get("o"), "c": data.get("c"),
                                                    "ur": clean(data.get("ur"))})
        names = {InterfaceID.NPC_DIALOG: "NPC", InterfaceID.DIALOG_NPC: "Реплика NPC",
                 InterfaceID.NOTIFICATION: "Уведомление", InterfaceID.CALL_NOTIFICATION: "Боковое уведомление",
                 InterfaceID.QUEST_TASK: "Задание", InterfaceID.CINEMATIC: "Катсцена",
                 InterfaceID.DIALOG_MENU: "Диалог", InterfaceID.SHOP_FOOD: "Меню еды",
                 InterfaceID.REWARD: "Награды"}
        if mm["enabled"] and mm["account_id"] is None and mm["sent"]:
            with lock:
                mm_scan(json.dumps(data, ensure_ascii=False))
        if lean:
            return
        with lock:
            if (tutorial and normalize(tutorial_task) == "перекусить в уличном киоске"
                    and interface_id == InterfaceID.SHOP_FOOD and data.get("o") == 1
                    and tutorial_walk_state in ("waiting_checkpoint", "walk_started", "kiosk_pickup_requested")):
                tutorial_walk_attempted = True
                tutorial_walk_state = "kiosk_menu_open"
                tutorial_trace.append("Киоск: получено меню еды")
            if interface_id in (InterfaceID.QUEST_TASK, InterfaceID.CINEMATIC,
                                InterfaceID.DIALOG_MENU, InterfaceID.NPC_DIALOG,
                                InterfaceID.DIALOG_NPC) or (tutorial and interface_id in (InterfaceID.SHOP_FOOD, InterfaceID.REWARD,
                                                                                         InterfaceID.NOTIFICATION, InterfaceID.CALL_NOTIFICATION)):
                payload = json.dumps(safe_interface_value(data), ensure_ascii=False, separators=(",", ":"))
                if len(payload) > 2400:
                    payload = payload[:2400] + " … [сокращено]"
                event = {"id": interface_id, "name": names[interface_id], "json": payload}
                if not interface_events or any(interface_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interface_events.append(event)
            # Preserve structural diagnostics for unrecognized interfaces separately.
            # Do not log arbitrary values: unknown payloads may contain private data.
            if tutorial and tutorial_quest_active and interface_id not in names:
                keys = [clean(key)[:40] for key in list(data)[:30]]
                flags = {key: data[key] for key in ("o", "c", "t")
                         if type(data.get(key)) in (int, bool) and data[key] in range(256)
                         and str(data[key]) != account["password"]}
                summary = {"keys": keys, "flags": flags}
                event = {"id": interface_id, "name": "Неизвестный интерфейс (структура)",
                         "json": json.dumps(summary, ensure_ascii=False, separators=(",", ":"))}
                if not interaction_events or any(interaction_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interaction_events.append(event)
            if data.get("c") == 1 and data.get("o") != 1 and interface_id in names:
                if interface_id == InterfaceID.QUEST_TASK:
                    tutorial_quest_active = False
                    tutorial_task = None
                if interface_id == InterfaceID.NPC_DIALOG:
                    npc_keys.clear()
                    tutorial_npc = None
                screen.pop(names[interface_id], None)
                buttons.pop(names[interface_id], None)
            if interface_id not in names or interface_id in (InterfaceID.CINEMATIC, InterfaceID.DIALOG_MENU):
                values = strings(data)
                if values:
                    unknown_ui.append(f"Интерфейс {interface_id}: " + " | ".join(values)[:1800])

    def note(message):
        events.append(message)

    def record_failure(code, stage, reason):
        nonlocal network_failure, last_failure
        with lock:
            network_failure = code
            last_failure = {"code": code, "stage": clean(stage), "reason": clean(reason)}
            note(f"{code}: {last_failure['stage']} — {last_failure['reason']}")

    @emitter.on("onRequestConnect", sync=True)
    def on_request_connect(api):
        with lock:
            network_trace.append({"direction": "send", "event": "OPEN_CONNECTION_REQUEST",
                                  "time": time.strftime("%H:%M:%S", time.gmtime())})
            note("Отправлен RakNet OPEN_CONNECTION_REQUEST")

    @emitter.on("onOpenConnectionReplyTimeout", sync=True)
    def on_open_connection_timeout(api, attempts, ip, port):
        record_failure("handshake_timeout", "open_connection_reply",
                       f"Нет OPEN_CONNECTION_REPLY после {attempts} попыток к {ip}:{port}; проверьте UDP и порт сервера")

    @emitter.on("onSendPacket", sync=True)
    def on_send_packet(api, packet_id, body):
        with lock:
            network_trace.append({"direction": "send", "packet_id": int(packet_id),
                                  "bytes": len(body) if isinstance(body, (bytes, bytearray)) else None,
                                  "time": time.strftime("%H:%M:%S", time.gmtime())})

    @emitter.on("onReceivePacket", sync=True)
    def on_receive_packet(api, packet_id, payload):
        with lock:
            network_trace.append({"direction": "receive", "packet_id": int(packet_id),
                                  "bytes": len(payload) if isinstance(payload, (bytes, bytearray)) else None,
                                  "time": time.strftime("%H:%M:%S", time.gmtime())})

    @emitter.on("onHandshakeFailed", sync=True)
    def on_handshake_failed(api, stage, reason, ip, port):
        if stage == "transport":
            code = "transport_error"
            if proxy:
                reason = "Ошибка транспорта при подключении через прокси"
        elif stage == "invalid_password":
            code = "connection_rejected"
        elif str(reason).lower().startswith("no "):
            code = "handshake_timeout"
        else:
            code = "connection_failed"
        record_failure(code, stage, reason)

    @emitter.on("onKick", sync=True)
    def on_kick(api, reason_code):
        reasons = {1: "Несовместимая версия", 2: "Ник уже подключён",
                   3: "Несовместимая версия мода", 4: "Нет свободных слотов"}
        record_failure("connection_rejected", "CONNECTION_REJECTED",
                       f"{reason_code}: {reasons.get(reason_code, 'Неизвестный код отказа')}")

    @emitter.on("onServerTimeout", sync=True)
    def on_server_timeout(api, elapsed, timeout):
        record_failure("server_timeout", "receive", f"Нет пакетов {elapsed:.1f} с (лимит {timeout:.1f} с)")

    @emitter.on("onconnect", sync=True)
    def on_connected(api):
        nonlocal network_failure, world_seen
        with lock:
            network_failure = None
            world_seen = False
            note("INIT_GAME получен: сетевое соединение установлено")

    @emitter.on("onReceiveJSON", key=InterfaceID.SPAWN_SELECT, sync=True)
    def on_spawn_menu(api, interface_id, data):
        nonlocal spawn_options
        if not isinstance(data, dict):
            return
        with lock:
            if data.get("c") == 1:
                spawn_options = None
                note("Меню спавна закрыто сервером")
            elif isinstance(data.get("m"), list):
                spawn_options = data["m"]
                note("Получено меню выбора спавна")

    @emitter.on("onSpawn", sync=True)
    def on_spawn(api):
        nonlocal spawn_queued, spawn_options
        with lock:
            spawn_queued = True
            spawn_options = None
            note("Движок отправил RPC_SPAWN и запустил синхронизацию")

    @emitter.on("OnSetPosition", sync=True)
    def on_position(api, x, y, z):
        nonlocal server_position
        with lock:
            server_position = [x, y, z]
            note("Сервер прислал координаты")

    @emitter.on("onRegistrationState", sync=True)
    def on_registration(api, state):
        with lock:
            note("Авторизация: " + str(state))

    @emitter.on("onCinematic", sync=True)
    def on_cinematic(api, name):
        nonlocal tutorial_seen
        with lock:
            if str(name).casefold().startswith("cin_ftue"):
                tutorial_seen = True
            bounded_put(screen, "Катсцена", clean(name) or "(без названия)", 64)
            note("Получена катсцена")

    @emitter.on("disconnect", sync=True)
    def on_disconnect(api):
        nonlocal spawn_options, spawn_queued, server_position, network_failure, last_failure
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_skip_attempted, tutorial_skip_error
        nonlocal tutorial_confirmation_attempted, tutorial_confirmation_sent
        nonlocal tutorial_task, tutorial_walk_attempted, tutorial_walk_state
        nonlocal tutorial_interaction_attempted
        nonlocal tutorial_last_point, tutorial_npc, tutorial_npc_answered
        nonlocal frozen, checkpoint, inventory, character, control_result, players_view
        nonlocal race_checkpoint, nearby_labels, nearby_pickups, pickup_scan, next_label_scan, world_seen
        with lock:
            world_seen = False
            if walker is not None:
                walker.reset()
            frozen = checkpoint = inventory = character = control_result = players_view = None
            race_checkpoint = None
            map_icons.clear()
            nearby_labels = []
            nearby_pickups = []
            pickup_scan = None
            next_label_scan = 0.0
            npc_keys.clear()
            tutorial_seen = False
            tutorial_quest_active = False
            tutorial_skip_attempted = False
            tutorial_skip_error = False
            tutorial_confirmation_attempted = False
            tutorial_confirmation_sent = False
            tutorial_task = None
            tutorial_walk_attempted = False
            tutorial_interaction_attempted = False
            transport_diagnostics.clear()
            tutorial_walk_state = "waiting_checkpoint"
            tutorial_last_point = tutorial_npc = tutorial_npc_answered = None
            if network_failure is None:
                network_failure = "disconnected"
                last_failure = {"code": "disconnected", "stage": "receive",
                                "reason": "Получено уведомление сервера об отключении"}
            spawn_options = None
            spawn_queued = False
            server_position = None
            screen.clear()
            buttons.clear()
            textdraws.clear()
            recent_text.clear()
            unknown_ui.clear()
            note("Соединение закрыто")

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def manual_control_pending():
        if not control_request.exists():
            return False
        try:
            return json.loads(control_request.read_text()).get("action") != "scheduled_chat"
        except (OSError, ValueError, AttributeError):
            return True

    def execute_control(api, auth_state):
        nonlocal control_result, players_view
        if not control_request.exists():
            return
        try:
            job = json.loads(control_request.read_text())
        except (OSError, ValueError):
            return
        finally:
            control_request.unlink(missing_ok=True)
        try:
            if time.time() - job["time"] > 15:
                raise ValueError("Запрос устарел")
            if auth_state not in ("authenticated", "submitted"):
                raise ValueError("Авторизация ещё не завершена")
            action = job["action"]
            value = job.get("value")
            if action in ("chat", "scheduled_chat"):
                if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 240:
                    raise ValueError("Некорректный текст")
                if action == "scheduled_chat":
                    with lock:
                        confirmed = auth_state == "authenticated" or (auth_state == "submitted" and world_seen)
                    if not confirmed or value.lstrip().startswith("/"):
                        raise ValueError("Автотекст недоступен: нужен подтверждённый вход и обычный текст")
                api.sendchat(value)
                result = "Автотекст передан движку" if action == "scheduled_chat" else "Сообщение передано движку"
            elif action == "walk":
                if not isinstance(value, list) or len(value) != 3 or not all(type(v) in (float, int) and math.isfinite(v) for v in value):
                    raise ValueError("Некорректные координаты")
                with lock:
                    blocked = frozen
                if blocked is True:
                    raise ValueError("Сервер заблокировал управление")
                if api.getbotsyncstate() != "onfoot":
                    raise ValueError("Персонаж не пешком")
                movement_id = api.MoveToCoord(*value, mode="walk", stop_on_dialog=True)
                result = f"Движение запущено: ID {movement_id}"
            elif action == "halt":
                result = "Движение остановлено" if api.StopMoveToCoord() else "Нет активного движения"
            elif action == "players":
                names = api.getallplayers()
                nearby = api.getplayers()
                with lock:
                    players_view = clean(f"Известно игроков: {len(names)}. В зоне стрима: {len(nearby)}.\n"
                                         + "\n".join(f"{pid}: {player.name}" for pid, player in list(nearby.items())[:30]))
                result = "Список игроков обновлён"
            elif action == "inventory":
                if not api.open_inventory():
                    raise ValueError("Инвентарь не запрошен")
                result = "Инвентарь запрошен; обновите просмотр"
            elif action == "npc":
                with lock:
                    offered = type(value) is int and value in npc_keys
                if not offered:
                    raise ValueError("NPC не предлагает эту кнопку")
                api.send_npc_dialog_response(value)
                result = "Ответ NPC передан движку"
            elif action == "textdraw":
                with lock:
                    offered = type(value) is int and value in textdraws and textdraws[value][1]
                if not offered:
                    raise ValueError("TextDraw не доступен для выбора")
                api.sendClickTextdraw(value)
                result = "Нажатие передано движку"
            elif action == "dialog":
                dialog = api.GetDialog()
                if not dialog or dialog.get("dialog_id") in (None, -1, 65535) or dialog.get("dialog_id") != job.get("dialog_id") or dialog.get("updated_at") != job.get("dialog_updated"):
                    raise ValueError("Диалог изменился или закрыт")
                style = dialog.get("dialog_style")
                if value == -1:
                    sent = api.SendDialogResponse(r=0, i="")
                elif style in (2, 4, 5) and type(value) is int and value >= 0:
                    sent = api.SendDialogResponse(r=1, l=value)
                elif style == 0 and value == 0:
                    sent = api.SendDialogResponse(r=1, i="")
                else:
                    raise ValueError("Этот тип ответа не поддержан")
                result = "Ответ диалогу передан движку" if sent else "Ответ не отправлен"
            else:
                raise ValueError("Неизвестное действие")
        except Exception as exc:
            result = "Действие не выполнено: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        with lock:
            control_result = clean(result)
            note(control_result)

    def save_and_refresh_stats(api):
        """Записать «Статистику игрока» в account.json и раз в STATS_REFRESH перечитать."""
        now = time.monotonic()
        with lock:
            text = mm["stats_text"] or (mm["line"] if mm["account_id"] is not None else None)
        if text is not None and not mm.get("stats_written"):
            fields = parse_stats(clean(text))
            saved = {"updated_at": time.strftime("%d.%m.%Y %H:%M:%S"), "account_number": mm["account_id"],
                     "fields": fields, "raw": clean(text)}
            try:
                data = read_account(profile)
                data["stats"] = saved
                data["account_number"] = mm["account_id"]
                write_account(profile, data)
                with lock:
                    mm["stats_written"] = True
                    mm["stats_saved"] = {"updated_at": saved["updated_at"], "fields": fields}
                    note("Статистика из /mm записана в account.json")
            except OSError as exc:
                with lock:
                    note("Ошибка записи account.json (" + type(exc).__name__ + ")")
            try:   # закрыть диалог статистики, чтобы он не мешал движению
                dialog = api.GetDialog()
                if dialog and dialog.get("dialog_id") not in (None, -1, 65535):
                    api.SendDialogResponse(r=0, i="")
            except Exception:
                pass
        if mm["stage"] in ("done", "failed") and mm["refresh_at"] is None:
            mm["refresh_at"] = now + STATS_REFRESH
        elif mm["refresh_at"] is not None and now >= mm["refresh_at"]:
            with lock:
                mm.update(stage=None, ready_at=None, sent_at=None, attempts=0, select_row=None,
                          account_id=None, line=None, stats_text=None, stats_written=False,
                          refresh_at=None)
                note("Обновление статистики: повторный запрос /mm")

    last_report = None
    last_state = None
    last_snapshot_at = 0.0
    state_path = status.with_name("state.json")

    def report(state):
        nonlocal last_report, last_state, last_snapshot_at, world_seen
        now = time.monotonic()
        with lock:
            if state in ("authenticated", "submitted") and server_position is not None and tutorial_task:
                world_seen = True
            in_world = state in ("authenticated", "submitted") and world_seen
        summary = (state, in_world)
        changed = summary != last_state
        if changed:
            state_tmp = state_path.with_suffix(".tmp")
            state_tmp.write_text(json.dumps({"state": state, "in_world": in_world}, separators=(",", ":")))
            state_tmp.replace(state_path)
            last_state = summary
        elif now - last_snapshot_at < (10.0 if lean else (5.0 if walker is not None else 3.0)):
            return
        last_snapshot_at = now
        tmp = status.with_suffix(".tmp")
        with lock:
            if lean:
                details = {
                    "state": state, "in_world": in_world, "failure": last_failure,
                    "spawn_options": spawn_options, "stats": mm["stats_saved"],
                    "mm_line": mm["line"], "mm_sent": mm["sent"],
                    "mm_account_id": mm["account_id"], "mm_stage": mm["stage"],
                    "mm_attempts": mm["attempts"], "mm_trace": list(mm_trace),
                    "spawn_queued": spawn_queued, "position": server_position,
                    "server_queue": server_queue, "server_queue_text": server_queue_text,
                    "events": list(events), "network_trace": list(network_trace),
                    "character": {"id": character.get("id")} if isinstance(character, dict) else None,
                    "screen_text": [f"{key}: {value}" for key, value in list(screen.items())[:8] if value]
                                   + list(recent_text),
                    "screen_buttons": [],
                }
            else:
                details = {"state": state, "in_world": in_world, "failure": last_failure, "spawn_options": spawn_options,
                       "tutorial_task": tutorial_task if tutorial else None,
                       "tutorial_trace": list(tutorial_trace) if tutorial else [],
                       "tutorial_transport": transport_diagnostics.snapshot() if tutorial else None,
                       "tutorial_interaction_check": slava_interaction_diagnostics(
                           tutorial_task, character, map_icons, nearby_labels, frozen, tutorial_walk_state,
                           tutorial_interaction_attempted, bool(npc_keys or tutorial_npc)
                       ) if tutorial else None,
                       "tutorial": ((tutorial_walk_state if tutorial_walk_attempted else
                                     "waiting_checkpoint" if normalize(tutorial_task) in WALK_TASKS else
                                     "manual_stage" if tutorial_task else "waiting_quest") if tutorial else
                                    "skip_error" if tutorial_skip_error else
                                    "confirmation_sent" if tutorial_confirmation_sent else
                                    "confirmation_failed" if tutorial_confirmation_attempted else
                                    "skip_attempted" if tutorial_skip_attempted else "waiting_quest")
                                   if mode == "auto" and (tutorial or tutorial_seen) else None,
                       "levelup": walker.snapshot() if walker is not None else None,
                       "stats": mm["stats_saved"],
                       "mm_line": mm["line"], "mm_sent": mm["sent"], "mm_account_id": mm["account_id"],
                       "mm_stage": mm["stage"], "mm_attempts": mm["attempts"], "mm_trace": list(mm_trace),
                       "spawn_queued": spawn_queued, "position": server_position,
                       "server_queue": server_queue, "server_queue_text": server_queue_text,
                       "events": list(events), "network_trace": list(network_trace),
                       "character": character, "frozen": frozen, "checkpoint": checkpoint,
                       "race_checkpoint": race_checkpoint, "map_icons": dict(list(map_icons.items())[:30]),
                       "nearby_labels": nearby_labels, "nearby_pickups": nearby_pickups,
                       "pickup_scan": pickup_scan,
                       "inventory": inventory, "players_view": players_view, "control_result": control_result,
                       "interface_events": list(interface_events),
                       "interaction_events": list(interaction_events),
                       "unknown_rpcs": list(unknown_rpcs.values()),
                       "screen_text": [f"{key}: {value}" for key, value in screen.items() if value]
                           + [f"TextDraw {key}: {value[0]}" for key, value in list(textdraws.items())[:100] if value[0]]
                           + list(recent_text) + list(unknown_ui),
                       "screen_buttons": [f"{key}: {label}" for key, labels in buttons.items() for label in labels]
                           + [f"TextDraw {key}: {value[0] or '(без названия)'}" for key, value in list(textdraws.items())[:100] if value[1]]
                           + [f"Спавн: {item}" for item in (spawn_options or [])[:50] if type(item) is int]}
        payload = json.dumps(details, ensure_ascii=False, separators=(",", ":"))
        if payload == last_report:
            return
        tmp.write_text(payload)
        tmp.replace(status)
        last_report = payload

    bot = None
    try:
        report("connecting")
        try:
            bot = HeadlessBot(
                account["ip"], account["port"], account["nick"],
                sync_scheduler=PlayerSyncScheduler(), fps=20 if (levelup or lean) else 50,
                proxy_address=proxy,
                json_ui=JsonUIConfig(console_output=False),
                registration=RegistrationConfig(
                    enabled=True, auto_login=(mode == "existing"), password=account["password"]
                ),
            )
        except Exception:
            if not proxy:
                raise
            record_failure("transport_error", "proxy", "Не удалось настроить SOCKS5-прокси с UDP")
            report("transport_error")
            return 1
        if tutorial:
            transport_diagnostics.attach(bot.session.protocol, {
                PacketBuilder.rpc_build("picked_up_interact", 18): "interaction",
                build_json_packet(InterfaceID.CINEMATIC, {"t": 1}): "cinematic_stop",
            })
        original_handle = bot.session.registration.handle

        def handle_auth(packet):
            nonlocal auth_block
            if packet.get("interface_id") == InterfaceID.AUTH:
                payload = packet.get("json")
                if isinstance(payload, dict):
                    if mode == "existing" and (
                        (payload.get("o") == 1 and payload.get("r") == 0)
                        or (payload.get("t") == 3 and bot.session.registration.status()["pending"] == "login")
                    ):
                        auth_block = "registration_required"
                        return
                    if mode == "auto" and payload.get("o") == 1 and payload.get("r") == 1:
                        auth_block = "nickname_taken"
                        return
            if auth_block is None:
                original_handle(packet)

        bot.session.registration.handle = handle_auth
        if not bot.api.connect():
            if not (bot.session.is_reconnecting() or bot.session.is_handshake_recovery_pending()):
                report(network_failure or "connection_failed")
                return 1
        while not stopping:
            if auth_block is not None:
                report(auth_block)
                return 1
            if bot.session.is_reconnecting():
                report("connecting")
            elif network_failure is not None:
                report(network_failure)
                return 1
            elif bot.api.is_connected():
                if request.exists():
                    try:
                        spawn_id = json.loads(request.read_text())["id"]
                    finally:
                        request.unlink(missing_ok=True)
                    with lock:
                        offered = spawn_options is not None and any(
                            type(item) is int and item == spawn_id for item in spawn_options
                        )
                    if offered:
                        sent = bot.api.select_spawn(spawn_id)
                        with lock:
                            note(f"Выбор спавна {spawn_id}: " + ("поставлен в очередь" if sent else "не отправлен"))
                    else:
                        with lock:
                            note("Выбор спавна отклонён: ID не подтверждён меню")
                auth_state = bot.session.registration.status()["state"]
                if auth_state in ("authenticated", "submitted") and world_seen:
                    with lock:
                        server_queue = False
                        server_queue_text = None
                if mm["enabled"] and auth_state in ("authenticated", "submitted"):
                    with lock:
                        first_spawn = next((v for v in (spawn_options or []) if type(v) is int), None)
                        pick = first_spawn is not None and not mm.get("spawn_picked") and walker is None
                        if pick:
                            mm["spawn_picked"] = True
                    if pick:
                        try:
                            sent = bot.api.select_spawn(first_spawn)
                            with lock:
                                note(f"Авто-выбор спавна {first_spawn}: " + ("отправлен" if sent else "не отправлен"))
                                mm_log(f"АВТОСПАВН {first_spawn}")
                        except Exception as exc:
                            with lock:
                                note("Ошибка авто-выбора спавна (" + type(exc).__name__ + ")")
                with lock:
                    send_stopq = (mode == "auto" and not tutorial and tutorial_quest_active
                                  and not tutorial_skip_attempted
                                  and auth_state in ("submitted", "authenticated"))
                    if send_stopq:
                        tutorial_skip_attempted = True
                if send_stopq:
                    try:
                        bot.api.sendchat("/stopq")
                        with lock:
                            note("Пролог: команда /stopq передана движку; результат не подтверждён")
                    except Exception as exc:
                        with lock:
                            tutorial_skip_error = True
                            note("Пролог: ошибка отправки /stopq (" + type(exc).__name__ + ")")
                if (mode == "auto" and not tutorial and tutorial_skip_attempted and not tutorial_skip_error
                        and not tutorial_confirmation_attempted
                        and auth_state in ("submitted", "authenticated")):
                    dialog = bot.api.GetDialog()
                    if is_tutorial_confirmation(dialog):
                        tutorial_confirmation_attempted = True
                        try:
                            tutorial_confirmation_sent = bool(bot.api.SendDialogResponse(r=1, i=""))
                            with lock:
                                note("Пролог: подтверждение «Прекратить» передано движку"
                                     if tutorial_confirmation_sent else "Пролог: подтверждение не отправлено")
                        except Exception as exc:
                            with lock:
                                note("Пролог: ошибка подтверждения (" + type(exc).__name__ + ")")
                if tutorial and manual_control_pending():
                    # Manual control takes priority for this stage; no automatic retry.
                    with lock:
                        if tutorial_task:
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "manual_stage"
                            if tutorial_npc is not None:
                                tutorial_npc_answered = (tutorial_npc[0], tutorial_npc[1])
                elif tutorial and auth_state in ("authenticated", "submitted"):
                    with lock:
                        npc = tutorial_npc
                        task = tutorial_task
                        signature = (npc[0], npc[1]) if npc else None
                        key = npc_answer(task, npc[0], npc[2]) if npc else None
                        respond = (key is not None and key in npc_keys and signature != tutorial_npc_answered
                                   and tutorial_walk_state != "manual_stage")
                        if respond:
                            tutorial_npc_answered = signature
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "npc_answered"
                        point = None
                        pickup_id = None
                        kiosk = None
                        if (normalize(task) == "перекусить в уличном киоске"
                                and not npc_keys and not npc
                                and tutorial_walk_state in ("waiting_checkpoint", "walk_started")):
                            kiosk = kiosk_marker(task, map_icons, bot.api.getallpickups())
                        source = "Checkpoint"
                        if not tutorial_walk_attempted and not npc_keys and not npc:
                            position = bot.api.getbotposition()
                            sync = bot.api.getbotsyncstate()
                            point = walk_target(task, checkpoint, position, sync, frozen)
                            if point is None and checkpoint is None:
                                point = slava_map_target(task, map_icons, nearby_labels, position, sync, frozen)
                                source = "MapIcon + 3D label"
                                if kiosk is not None:
                                    point = walk_target(task, kiosk[1], position, sync, frozen)
                                    source = "MapIcon + pickup"
                        if point == tutorial_last_point:
                            point = None
                        interact = (not respond and not npc_keys and not npc
                                    and tutorial_walk_state in ("waiting_checkpoint", "walk_started")
                                    and frozen is False
                                    and bot.api.getbotsyncstate() == "onfoot"
                                    and bot.api.getbottargetposition() is None
                                    and not tutorial_interaction_attempted
                                    and slava_dialog_allows_interaction(bot.api.GetDialog())
                                    and slava_interaction_ready(task, map_icons, nearby_labels, bot.api.getbotposition()))
                        if interact:
                            tutorial_interaction_attempted = True
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "interaction_requested"
                        if (kiosk is not None and not respond and not interact
                                and frozen is False and bot.session.connected
                                and bot.api.getbotsyncstate() == "onfoot"
                                and bot.api.getbottargetposition() is None
                                and slava_dialog_allows_interaction(bot.api.GetDialog())
                                and math.dist(bot.api.getbotposition(), kiosk[2]) <= 0.5):
                            pickup_id = kiosk[0]
                            tutorial_walk_attempted = True
                            tutorial_walk_state = "kiosk_pickup_requested"
                    if respond:
                        try:
                            bot.api.send_npc_dialog_response(key)
                            with lock:
                                tutorial_trace.append("Дядя Слава: «Хорошо» передано движку; ждём новое задание")
                        except Exception as exc:
                            with lock:
                                tutorial_walk_state = "manual_stage"
                                tutorial_trace.append("Ошибка ответа NPC: " + type(exc).__name__)
                    elif interact:
                        try:
                            transport_diagnostics.mark("interaction", "requested_at")
                            transport_diagnostics.mark("interaction", "connected_at_request", bot.session.connected)
                            bot.api.pickup_interact(18)
                            transport_diagnostics.mark("interaction", "api_returned_at")
                            with lock:
                                tutorial_trace.append("Дядя Слава: взаимодействие передано движку; ждём NPC")
                        except Exception as exc:
                            with lock:
                                tutorial_walk_state = "interaction_failed"
                                tutorial_trace.append("Ошибка взаимодействия: " + type(exc).__name__)
                    elif pickup_id is not None:
                        try:
                            bot.api.SendPickup(pickup_id)
                            with lock:
                                tutorial_trace.append(f"Киоск: pickup {pickup_id} передан движку; ждём меню")
                        except Exception as exc:
                            with lock:
                                tutorial_walk_state = "kiosk_pickup_failed"
                                tutorial_trace.append("Ошибка pickup киоска: " + type(exc).__name__)
                    elif point is not None and bot.api.getbottargetposition() is None:
                        with lock:
                            tutorial_walk_attempted = True
                            tutorial_last_point = point
                        try:
                            movement = bot.api.MoveToCoord(*point, mode="walk", stop_on_dialog=True)
                            tutorial_walk_state = "walk_started"
                            with lock:
                                tutorial_trace.append(f"Движение к точке {point} ({source}) запрошено, ID {movement}")
                        except Exception as exc:
                            tutorial_walk_state = "walk_failed"
                            with lock:
                                tutorial_trace.append("Ошибка движения: " + type(exc).__name__)
                execute_control(bot.api, auth_state)
                if walker is not None and auth_state in ("authenticated", "submitted"):
                    with lock:
                        in_world = server_position is not None or spawn_queued
                        options = spawn_options
                        blocked = frozen is True
                    ready = (not blocked and not manual_control_pending()
                             and mm["stage"] not in ("menu_requested", "stats_requested")
                             and bot.api.getbotsyncstate() == "onfoot"
                             and bot.api.getbottargetposition() is None)
                    try:
                        notes = walker.tick(bot.api, in_world, ready, options)
                    except Exception as exc:
                        notes = ["Level UP: ошибка шага (" + type(exc).__name__ + ")"]
                    if notes:
                        with lock:
                            for line in notes:
                                note(line)
                if mm["enabled"] and walker is not None:
                    save_and_refresh_stats(bot.api)
                if mm["enabled"] and mm["stage"] not in ("done", "failed") \
                        and auth_state in ("authenticated", "submitted") \
                        and (walker is None or walker.next_walk is not None):
                    now = time.monotonic()
                    with lock:
                        if mm["account_id"] is not None:
                            mm["stage"] = "done"
                            note(f"№ аккаунта получен: {mm['account_id']}")
                    if mm["stage"] == "done":
                        pass
                    elif mm["ready_at"] is None:
                        mm["ready_at"] = now + 8
                    elif now >= mm["ready_at"]:
                        with lock:
                            row, mm["select_row"] = mm["select_row"], None
                        if row is not None:
                            try:
                                bot.api.SendDialogResponse(r=1, l=row)
                                mm["stage"] = "stats_requested"
                                with lock:
                                    note("Выбрана строка «Статистика»; ждём «№ аккаунта»")
                            except Exception as exc:
                                with lock:
                                    note("Ошибка выбора «Статистика» (" + type(exc).__name__ + ")")
                        elif mm["sent_at"] is None or now - mm["sent_at"] > mm_retry_after:
                            if mm["attempts"] >= mm_max_attempts:
                                mm["stage"] = "failed"
                                with lock:
                                    note("№ аккаунта не получен: исчерпаны попытки")
                            else:
                                try:
                                    bot.api.sendchat(mm_command)
                                    mm["attempts"] += 1
                                    with lock:
                                        mm["sent_at"] = now
                                        mm["sent"] += 1
                                        mm["stage"] = "menu_requested"
                                        note(f"Команда {mm_command} передана движку (попытка {mm['attempts']})")
                                        mm_log(f"ОТПРАВЛЕНО {mm_command} (попытка {mm['attempts']}), спавн-меню: {spawn_options}, позиция: {server_position}")
                                except Exception as exc:
                                    mm["stage"] = "failed"
                                    with lock:
                                        note("Ошибка отправки " + mm_command + " (" + type(exc).__name__ + ")")
                api = bot.api
                dialog = api.GetDialog()
                if lean:
                    character = {"id": api.getbotid()}
                else:
                    character = {
                        "id": api.getbotid(), "position": api.getbotposition(),
                        "target": api.getbottargetposition(), "interior": api.getbotinterior(),
                        "health": api.getbothealth(), "armour": api.getbotarmour(),
                        "money": api.getbotmoney(), "skin": api.getbotskin(),
                        "sync": api.getbotsyncstate(),
                        "dialog": safe_interface_value(dialog) if dialog else None,
                    }
                if tutorial and time.monotonic() >= next_label_scan:
                    next_label_scan = time.monotonic() + 5.0
                    position = character["position"]
                    labels = []
                    try:
                        for label_id, label in api.getall3dtextlabels().items():
                            if label.get("attached_player_id") != 65535 or label.get("attached_vehicle_id") != 65535:
                                continue
                            point = (label["x"], label["y"], label["z"])
                            distance = math.dist(position, point)
                            if distance <= 100:
                                labels.append({"id": label_id, "text": clean(label.get("text"))[:120],
                                               "position": [round(v, 2) for v in point], "distance": round(distance, 1)})
                        labels = sorted(labels, key=lambda item: item["distance"])[:10]
                        with lock:
                            old = {item["id"] for item in nearby_labels}
                            for item in labels:
                                if item["id"] not in old:
                                    tutorial_trace.append(f"3D label {item['id']}: {item['text']} {item['position']}")
                            nearby_labels = labels
                    except (ValueError, TypeError, KeyError, RuntimeError):
                        pass
                    try:
                        pickups = []
                        all_pickups = api.getallpickups()
                        for pickup_id, pickup in all_pickups.items():
                            point = (pickup["x"], pickup["y"], pickup["z"])
                            distance = math.dist(position, point)
                            if distance <= 25:
                                pickups.append({"id": pickup_id, "model": pickup["model_id"],
                                                "type": pickup["spawn_type"],
                                                "position": [round(v, 2) for v in point],
                                                "distance": round(distance, 2)})
                        with lock:
                            pickup_scan = {"state": "ok", "total": len(all_pickups), "within_25m": len(pickups)}
                            nearby_pickups = sorted(pickups, key=lambda item: item["distance"])[:15]
                    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                        with lock:
                            nearby_pickups = []
                            pickup_scan = {"state": "error", "error": type(exc).__name__}
                report(auth_state)
            elif bot.session.is_handshake_recovery_pending():
                report("connecting")
            else:
                report("disconnected")
                return 1
            time.sleep(0.1 if walker is not None and walker.walking else 1)
        report("stopped")
        return 0
    except Exception as exc:
        record_failure("error", "worker", type(exc).__name__)
        report("error")
        return 1
    finally:
        if bot is not None:
            bot.close()


if __name__ == "__main__":
    sys.exit(worker(Path(sys.argv[1]), sys.argv[2], len(sys.argv) > 3 and sys.argv[3] == "tutorial",
                    "mm" in sys.argv[4:], "levelup" in sys.argv[4:]))
