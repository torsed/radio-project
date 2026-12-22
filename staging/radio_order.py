"""Общий порядок ожидающих треков для DJ-пульта и насоса. Без ввода-вывода."""
from collections import OrderedDict, deque
import re


def listener(item):
    if item.get("origin") == "pult":
        return None
    uid = str(item.get("requester_uid") or "").strip()
    if not uid:
        # Номера старых заявок чата содержали UID. Старые файлы без
        # номера сохраняют свой порядок в отдельной общей группе.
        match = re.fullmatch(r"r\d{13}_(\d+)_[a-fA-F0-9]+", str(item.get("request_id")))
        uid = match[1] if match else ""
    return uid.lstrip("0") or "unknown"


def record_play(state, item):
    """Тратим ход один раз, только после PLAY или START/END."""
    uid = listener(item)
    if uid is None or item.get("turn_counted"):
        return False
    item["turn_counted"] = True
    state["last_listener"] = uid
    return True


def arrange(state):
    """Переставляет только pending в переданном снимке, сохраняя ручные места."""
    items = state["items"]
    slots = [i for i, x in enumerate(items) if x.get("state") == "pending"]
    # При первом чтении старого файла сохраняем прежний порядок по created.
    if "listener_turns" not in state:
        legacy = sorted((items[i] for i in slots), key=lambda x: x.get("created") or "\uffff")
        for i, item in zip(slots, legacy):
            items[i] = item
    booth = deque()
    groups = {}
    for i in slots:
        item = items[i]
        if item.get("manual_position"):
            continue
        uid = listener(item)
        if uid is None:
            booth.append(item)
        else:
            groups.setdefault(uid, deque()).append(item)

    turns = OrderedDict.fromkeys(u for u in state.get("listener_turns", ()) if u in groups)
    for uid in groups:
        turns.setdefault(uid, None)
    last = state.get("last_listener")
    if last in turns:
        turns.move_to_end(last)
    state["listener_turns"] = list(turns)
    # Отдельная копия для прогноза. Просмотр очереди не расходует ходы.
    ready = turns.copy()
    for i in slots:
        if items[i].get("manual_position"):
            uid = listener(items[i])
            if uid in ready:
                ready.move_to_end(uid)
        elif booth:
            items[i] = booth.popleft()
        else:
            uid, _ = ready.popitem(last=False)
            items[i] = groups[uid].popleft()
            if groups[uid]:
                ready[uid] = None


def move(state, item_id, direction):
    """Кнопки пульта работают с тем же порядком, который видит слушатель."""
    arrange(state)
    items = state["items"]
    slots = [i for i, x in enumerate(items) if x.get("state") == "pending"]
    pos = next((n for n, i in enumerate(slots) if items[i]["id"] == item_id), None)
    if pos is None:
        return {"ok": False, "err": "можно перемещать только ожидающие заявки"}
    if direction not in ("up", "down"):
        return {"ok": False, "err": "направление up или down"}
    target = pos + (1 if direction == "down" else -1)
    if not 0 <= target < len(slots):
        return {"ok": False, "err": "уже крайняя среди ожидающих"}
    a, b = slots[pos], slots[target]
    items[a], items[b] = items[b], items[a]
    # Зафиксировать обе стороны обмена, иначе следующая заявка того же
    # автора может тут же занять освобождённое место.
    items[a]["manual_position"] = items[b]["manual_position"] = True
    return {"ok": True}
