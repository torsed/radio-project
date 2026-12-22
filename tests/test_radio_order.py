"""Проверка порядка DJ-пульта без запуска веб-сервера."""
import json
import unittest

from staging import radio_order


def track(name, uid=None, **extra):
    item = {"id": name, "state": "pending", **extra}
    if uid is None:
        item["origin"] = "pult"
    else:
        item["requester_uid"] = uid
    return item


def play(state):
    radio_order.arrange(state)
    item = next(x for x in state["items"] if x["state"] == "pending")
    radio_order.record_play(state, item)
    item["state"] = "done"
    return item["id"]


class QueueOrder(unittest.TestCase):
    def test_manual_first_then_dj_then_round_robin_100(self):
        items = [track(f"{name}{i}", uid) for name,uid in (("A",1),("B",2))
                 for i in range(25)]
        dj = [f"DJ{i}" for i in range(50)]
        state = {"items": items + [track(name) for name in dj]}
        for _ in dj:
            self.assertTrue(radio_order.move(state, "A0", "up")["ok"])
        expected = ["A0", *dj, "B0"] + [f"{name}{i}" for i in range(1,25)
                                         for name in ("A","B")]
        for name in expected:
            state = json.loads(json.dumps(state))
            self.assertEqual(play(state), name)
        self.assertTrue(all(x["state"] == "done" for x in state["items"]))

    def test_move_over_dj_and_resume_chat_after_reload(self):
        state = {"items": [track("A1", 1), track("A2", 1), track("B1", 2),
                           track("B2", 2), track("DJ1"), track("DJ2")]}
        for _ in range(2):
            self.assertTrue(radio_order.move(state, "A1", "up")["ok"])
        state = json.loads(json.dumps(state))
        self.assertEqual([play(state) for _ in range(6)],
                         ["A1", "DJ1", "DJ2", "B1", "A2", "B2"])

    def test_down_ignores_active_and_survives_new_arrival(self):
        state = {"items": [track("A1", 1), track("active", state="playing"),
                           track("A2", 1), track("B", 2)]}
        self.assertFalse(radio_order.move(state, "active", "down")["ok"])
        self.assertTrue(radio_order.move(state, "A1", "down")["ok"])
        state["items"].append(track("DJ"))
        self.assertEqual([play(state) for _ in range(4)], ["B", "A1", "DJ", "A2"])
        self.assertEqual(state["items"][1]["id"], "active")

    def test_late_arrivals_do_not_reset_the_ring(self):
        state = {"items": [track("A", 1), track("A2", 1), track("B", 2)]}
        self.assertEqual(play(state), "A")
        state["items"].append(track("C", 3))
        self.assertEqual(play(state), "B")
        state["items"].append(track("D", 4))
        self.assertEqual([play(state) for _ in range(3)], ["C", "A2", "D"])

    def test_legacy_rows_and_equal_timestamps(self):
        state = {"items": [track("late", 1, created="2"), track("early", 1, created="1"),
                           track("other", 2, created="1")]}
        self.assertEqual([play(state) for _ in range(3)], ["early", "other", "late"])
        self.assertEqual(radio_order.listener({"request_id": "r1234567890123_42_0abc"}), "42")
