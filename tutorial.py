"""Conservative tutorial decisions based on observed quest and NPC text."""
import math
import re


def normalize(text):
    return " ".join(re.sub(r"\{[0-9a-fA-F]{6,8}\}", "", str(text or "")).casefold().replace('"', "'").replace("«", "'").replace("»", "'").split())


SLAVA_TASKS = {"подойти к дяде славе", "вернуться к дяде славе"}
WALK_TASKS = SLAVA_TASKS | {
    "перекусить в уличном киоске",
    "подойти к парковке автомобилей",
    "войти в магазин '24/7'",
    "выйти из магазина '24/7'",
    "войти в шахту",
    "переодеться в рабочую форму",
    "уволиться с работы и сдать форму",
    "выйти из шахты",
}


def npc_answer(task, name, choices):
    if normalize(task) not in SLAVA_TASKS or normalize(name) != "дядя слава | обучение":
        return None
    if not isinstance(choices, (list, tuple)) or len(choices) != 1:
        return None
    button = choices[0]
    if isinstance(button, dict) and normalize(button.get("text")) == "хорошо" and type(button.get("key")) is int and button["key"] >= 0:
        return button["key"]
    return None


def walk_target(task, checkpoint, position, sync_state, frozen):
    if normalize(task) not in WALK_TASKS or sync_state != "onfoot" or frozen is True:
        return None
    if not isinstance(checkpoint, (tuple, list)) or len(checkpoint) < 3 or not isinstance(position, (tuple, list)) or len(position) != 3:
        return None
    point = tuple(checkpoint[:3])
    if not all(type(v) in (float, int) and math.isfinite(v) for v in (*position, *point)):
        return None
    distance = math.dist(position, point)
    if not 1.0 < distance <= 40 or abs(position[2] - point[2]) > 4:
        return None
    return point


def slava_marker(icons, labels):
    """Find a unique server marker corroborated by the named NPC's 3D label."""
    matches = [label["position"] for label in labels
               if normalize(label["text"]) == "дядя слава подойдите для взаимодействия"]
    if len(matches) != 1:
        return None
    candidates = []
    for marker in icons.values():
        if marker.get("type") != 85 or marker.get("style") != 0:
            continue
        point = marker.get("position")
        if not isinstance(point, (tuple, list)) or len(point) != 3:
            continue
        if not all(type(v) in (float, int) and math.isfinite(v) for v in point):
            continue
        if math.dist(point, matches[0]) <= 4:
            candidates.append(point)
    if len(candidates) != 1:
        return None
    return candidates[0], matches[0]


def slava_map_target(task, icons, labels, position, sync_state, frozen):
    if normalize(task) not in SLAVA_TASKS:
        return None
    match = slava_marker(icons, labels)
    if match is None:
        return None
    marker, label = match
    # Test the marker itself on the first approach; preserve the return route.
    target = marker if normalize(task) == "подойти к дяде славе" else (label[0], label[1], marker[2])
    return walk_target(task, target, position, sync_state, frozen)


def slava_interaction_ready(task, icons, labels, position):
    """Conservative local readiness check, not a server interaction radius."""
    if normalize(task) != "подойти к дяде славе":
        return False
    match = slava_marker(icons, labels)
    if match is None:
        return False
    point = match[0]
    if not isinstance(position, (tuple, list)) or len(position) != 3:
        return False
    if not all(type(v) in (float, int) and math.isfinite(v) for v in position):
        return False
    return math.dist(position, point) <= 1.0


def kiosk_marker(task, icons, pickups):
    """Match the observed kiosk marker with a unique live pickup."""
    if normalize(task) != "перекусить в уличном киоске":
        return None
    matches = []
    for marker in icons.values():
        if marker.get("type") != 85 or marker.get("style") != 0:
            continue
        point = marker.get("position")
        if not isinstance(point, (tuple, list)) or len(point) != 3:
            continue
        if not all(type(v) in (float, int) and math.isfinite(v) for v in point):
            continue
        for pickup_id, pickup in pickups.items():
            if type(pickup_id) is not int or pickup_id < 0:
                continue
            if pickup.get("model_id") != 19132 or pickup.get("spawn_type") != 23:
                continue
            location = tuple(pickup.get(axis) for axis in ("x", "y", "z"))
            if not all(type(v) in (float, int) and math.isfinite(v) for v in location):
                continue
            if math.dist(point, location) <= 0.05:
                matches.append((pickup_id, tuple(point), location))
    return matches[0] if len(matches) == 1 else None
