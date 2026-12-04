import unittest
from datetime import date

from skylight_mcp import tasks as T

FRAME = {"id": "1", "type": "approved_viewer_frame", "attributes": {"name": "Home", "apps": ["calendar"], "timezone": "America/New_York"}}


def cat(cid, label, profile=True):
    return {"id": cid, "type": "category_detail", "attributes": {"label": label, "linked_to_profile": profile}}


class FakeClient:
    default_frame_id = None

    def __init__(self):
        self.items = [
            {"id": "a", "attributes": {"label": "Milk", "status": "pending", "position": 1}},
            {"id": "b", "attributes": {"label": "Eggs", "status": "completed", "position": 2}},
        ]
        self.calls = []

    def get_frames(self):
        return [FRAME]

    def get_categories(self, frame_id):
        return [cat("10", "Griffin"), cat("11", "Althea"), cat("12", "Color only", False)]

    def get_lists(self, frame_id):
        return [
            {"id": "L1", "attributes": {"label": "Grocery List", "default_grocery_list": True}},
            {"id": "L2", "attributes": {"label": "Costco"}},
        ]

    def get_list_items(self, frame_id, list_id, list_name):
        return list(self.items)

    def create_list_item(self, frame_id, list_id, list_name, name, checked=False, section=None):
        self.calls.append(("create", list_id, name))

    def update_list_item(self, frame_id, list_id, list_name, item_id, name, checked, section=None):
        self.calls.append(("update", item_id, checked))

    def get_calendar_events(self, frame_id, start, end, tz):
        return {
            "data": [
                {"id": "e1", "attributes": {"summary": "Trip", "all_day": True, "starts_at": "2026-12-05T00:00:00.000-05:00", "ends_at": "2026-12-07T00:00:00.000-05:00"}, "relationships": {"category": {"data": {"id": "11"}}}},
                {"id": "e2", "attributes": {"summary": "Dentist", "starts_at": "2026-12-04T14:00:00.000Z", "ends_at": "2026-12-04T15:00:00.000Z"}, "relationships": {"category": {"data": {"id": "10"}}}},
            ]
        }


class TaskTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.h = T.Household(self.client)

    def test_frame_resolution_and_names(self):
        self.assertEqual(self.h.frame_id, "1")
        self.assertEqual(self.h.profile("grif")["id"], "10")
        self.assertEqual([_["id"] for _ in self.h.profiles()], ["10", "11"])
        with self.assertRaises(T.NotFoundError) as ctx:
            self.h.profile("nobody")
        self.assertIn("Griffin", str(ctx.exception))
        self.assertEqual(self.h.resolve_list(None)["id"], "L1")
        self.assertEqual(self.h.resolve_list("cost")["id"], "L2")

    def test_multiple_frames_need_a_name(self):
        other = {"id": "2", "attributes": {"name": "Cabin", "apps": ["calendar"]}}
        with self.assertRaises(T.NotFoundError):
            T.Household(self.client, frames=[FRAME, other])
        self.assertEqual(T.Household(self.client, "cabin", frames=[FRAME, other]).frame_id, "2")

    def test_add_list_items_skips_pending_and_unchecks_completed(self):
        result = T.add_list_items(self.h, ["milk", "Eggs", "Bread", "bread"])
        self.assertEqual(result["already_on_list"], ["milk"])
        self.assertEqual(result["unchecked_existing"], ["Eggs"])
        self.assertEqual(result["added"], ["Bread"])
        self.assertIn(("update", "b", False), self.client.calls)
        self.assertIn(("create", "L1", "Bread"), self.client.calls)

    def test_check_off(self):
        result = T.check_off_list_items(self.h, ["MILK", "eggs", "nope"])
        self.assertEqual(result["checked_off"], ["MILK"])
        self.assertEqual(result["already_checked"], ["eggs"])
        self.assertEqual(result["not_found"], ["nope"])

    def test_calendar_local_times_and_multi_day_all_day(self):
        cal = T.get_calendar(self.h, "2026-12-04", 4)
        days = {d["date"]: d["events"] for d in cal["days"]}
        self.assertEqual(days["2026-12-04"], [{"title": "Dentist", "time": "09:00–10:00", "family_member": "Griffin"}])
        self.assertEqual([e["title"] for e in days["2026-12-05"]], ["Trip"])
        self.assertEqual([e["title"] for e in days["2026-12-06"]], ["Trip"])
        self.assertEqual(days["2026-12-07"], [])
        only = T.get_calendar(self.h, "2026-12-04", 4, family_member="althea")
        self.assertEqual(only["days"][0]["events"], [])

    def test_rrule_and_time(self):
        self.assertEqual(T._rrule("daily"), "RRULE:FREQ=DAILY;INTERVAL=1")
        self.assertEqual(T._rrule("mon, wed, fri"), "RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,WE,FR")
        self.assertEqual(T._rrule("weekly on sat"), "RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=SA")
        self.assertEqual(T._rrule("FREQ=MONTHLY"), "RRULE:FREQ=MONTHLY")
        with self.assertRaises(ValueError):
            T._rrule("whenever")
        self.assertEqual(T._time("5:30pm"), "17:30")
        self.assertEqual(T._time("12:05 am"), "00:05")
        self.assertEqual(T._time("07:00"), "07:00")

    def test_bad_dates(self):
        with self.assertRaises(ValueError):
            T.get_calendar(self.h, "12/04/2026")
        with self.assertRaises(ValueError):
            T.get_calendar(self.h, None, 40)

    def test_frame_cache_expires(self):
        now = [0.0]
        cache = T.FrameCache(ttl=10, max_entries=2, clock=lambda: now[0])
        cache.put("a", [1])
        self.assertEqual(cache.get("a"), [1])
        now[0] = 11
        self.assertIsNone(cache.get("a"))
        cache.put("a", [1]); cache.put("b", [2]); cache.put("c", [3])
        self.assertIsNone(cache.get("a"))


if __name__ == "__main__":
    unittest.main()
