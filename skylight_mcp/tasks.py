"""Task-shaped Skylight operations for the hosted MCP server.

Each function does one thing a person asks for ("what's on the calendar this
week", "add milk to the grocery list", "give Griffin a chore on Saturday") and
hides Skylight's JSON:API plumbing: frame IDs, category IDs, list IDs, meal
category IDs and exclusive date ranges. Frames, lists, family members and meal
types are referred to by name and results are compact.

Everything is read live from Skylight on each call; nothing is indexed or stored.
Functions take a ``SkylightClient`` so they can be tested with a fake client.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .client import SkylightClient

MAX_DAYS = 31
DEFAULT_RECIPE_LIMIT = 25
MAX_RECIPE_LIMIT = 100


class NotFoundError(ValueError):
    """A name didn't match anything; the message lists what does exist."""


# --- Generic helpers ---


def _attrs(resource: dict) -> dict:
    return resource.get("attributes") or {}


def _rel_id(resource: dict, name: str) -> str | None:
    data = ((resource.get("relationships") or {}).get(name) or {}).get("data")
    if isinstance(data, dict) and data.get("id") is not None:
        return str(data["id"])
    return None


def _clean(view: dict[str, Any]) -> dict[str, Any]:
    """Drop empty values so results stay short."""
    return {k: v for k, v in view.items() if v not in (None, "", [], {}, False) or k in ("checked",)}


def pick_by_name(
    items: Iterable[Any], name: str, label: Callable[[Any], str], kind: str
) -> Any:
    """Pick one item by name: exact (case-insensitive) match first, then a unique partial match."""
    items = list(items)
    wanted = name.strip().casefold()
    exact = [i for i in items if label(i).casefold() == wanted]
    if len(exact) == 1:
        return exact[0]
    partial = [i for i in items if wanted in label(i).casefold()]
    if len(partial) == 1:
        return partial[0]
    if len(exact) + len(partial) > 1:
        matches = ", ".join(sorted({label(i) for i in (exact or partial)}))
        raise NotFoundError(f"'{name}' matches more than one {kind}: {matches}.")
    available = ", ".join(sorted({label(i) for i in items})) or "none"
    raise NotFoundError(f"No {kind} named '{name}'. Available: {available}.")


def _parse_date(value: str | None, default: date, field: str = "date") -> date:
    if value is None or not str(value).strip():
        return default
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError as exc:
        raise ValueError(f"{field} must be YYYY-MM-DD, got '{value}'.") from exc


def _check_days(days: int) -> int:
    if days < 1 or days > MAX_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_DAYS}.")
    return days


# --- Household context ---


class FrameCache:
    """Small in-memory cache of each account's frame list, keyed by an opaque account key.

    Saves one Skylight call per tool call. Entries expire after ``ttl`` seconds.
    """

    def __init__(self, ttl: float = 600, max_entries: int = 1000, clock: Callable[[], float] | None = None) -> None:
        import time

        self._ttl = ttl
        self._max = max_entries
        self._clock = clock or time.monotonic
        self._entries: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()

    def get(self, key: str) -> list[dict] | None:
        entry = self._entries.get(key)
        if entry is None or entry[0] < self._clock():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def put(self, key: str, frames: list[dict]) -> None:
        self._entries[key] = (self._clock() + self._ttl, frames)
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)


class Household:
    """One Skylight frame (a household calendar), resolved by name, with lazy lookups."""

    def __init__(
        self,
        client: SkylightClient,
        frame: str | None = None,
        *,
        frames: list[dict] | None = None,
    ) -> None:
        self.client = client
        frames = frames if frames is not None else client.get_frames()
        self.frame = _resolve_frame(frames, frame)
        self.frame_id = str(self.frame["id"])
        client.default_frame_id = self.frame_id
        self._categories: list[dict] | None = None
        self._lists: list[dict] | None = None
        self._meal_categories: list[dict] | None = None

    @property
    def name(self) -> str:
        return str(_attrs(self.frame).get("name") or self.frame_id)

    @property
    def timezone(self) -> str | None:
        return _attrs(self.frame).get("timezone") or None

    def today(self) -> date:
        tz = self.timezone
        if tz:
            try:
                return datetime.now(ZoneInfo(tz)).date()
            except ZoneInfoNotFoundError:
                pass
        return datetime.utcnow().date()

    # Family members ("categories" in the API)

    def categories(self) -> list[dict]:
        if self._categories is None:
            self._categories = self.client.get_categories(self.frame_id)
        return self._categories

    def profiles(self) -> list[dict]:
        """Categories that are family member profiles (not color-only calendar categories)."""
        return [c for c in self.categories() if _attrs(c).get("linked_to_profile")] or self.categories()

    def category_name(self, category_id: str | None) -> str | None:
        if category_id is None:
            return None
        for c in self.categories():
            if str(c.get("id")) == str(category_id):
                return _attrs(c).get("label")
        return None

    def profile(self, name: str) -> dict:
        return pick_by_name(self.profiles(), name, lambda c: str(_attrs(c).get("label") or ""), "family member")

    # Lists

    def lists(self) -> list[dict]:
        if self._lists is None:
            self._lists = self.client.get_lists(self.frame_id)
        return self._lists

    def resolve_list(self, name: str | None) -> dict:
        lists = self.lists()
        if not lists:
            raise NotFoundError("This Skylight calendar has no lists.")
        if name is None or not name.strip():
            default = next((l for l in lists if _attrs(l).get("default_grocery_list")), None)
            return default or lists[0]
        return pick_by_name(lists, name, lambda l: str(_attrs(l).get("label") or ""), "list")

    # Meal categories (Breakfast, Lunch, Dinner, Snack)

    def meal_categories(self) -> list[dict]:
        if self._meal_categories is None:
            self._meal_categories = [
                m for m in self.client.get_meal_categories(self.frame_id) if m.get("type") == "meal_category"
            ]
        return self._meal_categories

    def meal_category(self, name: str) -> dict:
        return pick_by_name(self.meal_categories(), name, lambda m: str(_attrs(m).get("label") or ""), "meal type")

    def meal_category_name(self, category_id: str | None) -> str | None:
        for m in self.meal_categories():
            if str(m.get("id")) == str(category_id):
                return _attrs(m).get("label")
        return None


def _resolve_frame(frames: list[dict], name: str | None) -> dict:
    if not frames:
        raise NotFoundError("This Skylight account has no frames.")
    calendars = [f for f in frames if "calendar" in (_attrs(f).get("apps") or [])] or frames
    if name and name.strip():
        by_id = [f for f in frames if str(f.get("id")) == name.strip()]
        if by_id:
            return by_id[0]
        return pick_by_name(frames, name, lambda f: str(_attrs(f).get("name") or f.get("id")), "frame")
    if len(calendars) == 1:
        return calendars[0]
    names = ", ".join(sorted(str(_attrs(f).get("name") or f.get("id")) for f in calendars))
    raise NotFoundError(f"This account has more than one Skylight calendar; pass frame with one of: {names}.")


# --- Overview ---


def get_household(h: Household, all_frames: list[dict] | None = None) -> dict[str, Any]:
    """Frame name, timezone, family members with point balances, lists and meal types."""
    points = {str(p.get("category_id")): p for p in h.client.get_reward_points(h.frame_id) if isinstance(p, dict)}
    members = []
    for c in h.profiles():
        a = _attrs(c)
        bal = points.get(str(c.get("id")), {})
        members.append(
            _clean(
                {
                    "name": a.get("label"),
                    "on_chore_chart": bool(a.get("selected_for_chore_chart")),
                    "points": bal.get("current_point_balance"),
                }
            )
        )
    lists = [
        _clean({"name": _attrs(l).get("label"), "kind": _attrs(l).get("kind"), "default": bool(_attrs(l).get("default_grocery_list"))})
        for l in h.lists()
    ]
    features = (_attrs(h.frame).get("feature_bundle") or {})
    enabled = sorted(k for k, v in features.items() if isinstance(v, dict) and v.get("enabled"))
    result: dict[str, Any] = {
        "frame": h.name,
        "timezone": h.timezone,
        "today": h.today().isoformat(),
        "family_members": members,
        "lists": lists,
        "meal_types": [_attrs(m).get("label") for m in h.meal_categories() if _attrs(m).get("enabled", True)],
        "features": enabled,
    }
    if all_frames and len(all_frames) > 1:
        result["other_frames"] = [
            _attrs(f).get("name") for f in all_frames if str(f.get("id")) != h.frame_id
        ]
    return _clean(result)


# --- Calendar ---


def _local(dt_str: str | None, tz: ZoneInfo | None) -> datetime | None:
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(tz) if (tz and dt.tzinfo) else dt


def get_calendar(
    h: Household, start_date: str | None = None, days: int = 7, family_member: str | None = None
) -> dict[str, Any]:
    """Calendar events day by day (empty days included), in the frame's timezone."""
    _check_days(days)
    start = _parse_date(start_date, h.today(), "start_date")
    end = start + timedelta(days=days - 1)
    member_id = str(h.profile(family_member)["id"]) if family_member else None
    tz: ZoneInfo | None = None
    if h.timezone:
        try:
            tz = ZoneInfo(h.timezone)
        except ZoneInfoNotFoundError:
            tz = None
    result = h.client.get_calendar_events(h.frame_id, start, end, h.timezone)
    events = result.get("data", []) if isinstance(result, dict) else []
    by_day: dict[str, list[dict]] = {(start + timedelta(days=i)).isoformat(): [] for i in range(days)}
    for e in events:
        a = _attrs(e)
        category = _rel_id(e, "category")
        if member_id and category != member_id:
            continue
        starts, ends = _local(a.get("starts_at"), tz), _local(a.get("ends_at"), tz)
        if starts is None:
            continue
        view = {
            "title": a.get("summary") or "(no title)",
            "time": "all day" if a.get("all_day") else (
                starts.strftime("%H:%M") + (f"–{ends.strftime('%H:%M')}" if ends else "")
            ),
            "family_member": h.category_name(category),
            "location": a.get("location"),
            "description": (a.get("description") or "")[:500] or None,
            "recurring": bool(a.get("recurring")),
        }
        # Multi-day and all-day events appear on every day they cover in the range.
        last = ends - timedelta(seconds=1) if (ends and ends > starts) else starts
        if a.get("all_day") and ends and ends.date() > starts.date():
            last_day = ends.date() - timedelta(days=1)
        else:
            last_day = last.date()
        day = starts.date()
        while day <= last_day:
            key = day.isoformat()
            if key in by_day:
                by_day[key].append(_clean(dict(view)))
            day += timedelta(days=1)
    for key in by_day:
        by_day[key].sort(key=lambda v: ("" if v["time"] == "all day" else v["time"]))
    return {
        "timezone": h.timezone,
        "days": [{"date": d, "weekday": date.fromisoformat(d).strftime("%A"), "events": ev} for d, ev in by_day.items()],
    }


# --- Lists ---


def list_lists(h: Household) -> list[dict]:
    return [
        _clean(
            {
                "name": _attrs(l).get("label"),
                "kind": _attrs(l).get("kind"),
                "default": bool(_attrs(l).get("default_grocery_list")),
            }
        )
        for l in h.lists()
    ]


def _item_name(item: dict) -> str:
    return str(_attrs(item).get("label") or _attrs(item).get("name") or "")


def _is_done(item: dict) -> bool:
    a = _attrs(item)
    return a.get("status") == "completed" or bool(a.get("checked"))


def get_list(h: Household, list_name: str | None = None, include_completed: bool = False) -> dict[str, Any]:
    """Items on one list, grouped by section, pending items only by default."""
    lst = h.resolve_list(list_name)
    items = h.client.get_list_items(h.frame_id, str(lst["id"]), None)
    items.sort(key=lambda i: (_attrs(i).get("position") or 0))
    sections: dict[str, list[dict]] = {}
    done = 0
    for item in items:
        if _is_done(item):
            done += 1
            if not include_completed:
                continue
        section = _attrs(item).get("section") or ""
        view = {"name": _item_name(item)}
        if _is_done(item):
            view["checked"] = True
        sections.setdefault(section, []).append(view)
    result: dict[str, Any] = {
        "list": _attrs(lst).get("label"),
        "pending": sum(1 for i in items if not _is_done(i)),
    }
    if not include_completed and done:
        result["completed_hidden"] = done
    if list(sections) == [""] or not sections:
        result["items"] = sections.get("", [])
    else:
        result["sections"] = [
            {"section": name or "No section", "items": entries} for name, entries in sections.items()
        ]
    return result


def add_list_items(
    h: Household, names: list[str], list_name: str | None = None, section: str | None = None
) -> dict[str, Any]:
    """Add several items; items already pending on the list are skipped, not duplicated."""
    lst = h.resolve_list(list_name)
    list_id = str(lst["id"])
    existing = h.client.get_list_items(h.frame_id, list_id, None)
    pending = {_item_name(i).casefold(): i for i in existing if not _is_done(i)}
    completed = {_item_name(i).casefold(): i for i in existing if _is_done(i)}
    added, restored, skipped = [], [], []
    seen: set[str] = set()
    for raw in names:
        name = (raw or "").strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        if key in pending:
            skipped.append(name)
            continue
        if key in completed:
            # Put a checked-off item back rather than creating a duplicate.
            h.client.update_list_item(h.frame_id, list_id, None, str(completed[key]["id"]), None, False)
            restored.append(name)
            continue
        h.client.create_list_item(h.frame_id, list_id, None, name, False, section)
        added.append(name)
    return _clean(
        {
            "list": _attrs(lst).get("label"),
            "added": added,
            "unchecked_existing": restored,
            "already_on_list": skipped,
        }
    )


def _match_items(items: list[dict], names: list[str]) -> tuple[dict[str, list[dict]], list[str]]:
    by_name: dict[str, list[dict]] = {}
    for item in items:
        by_name.setdefault(_item_name(item).casefold(), []).append(item)
    matched: dict[str, list[dict]] = {}
    not_found = []
    for name in names:
        key = (name or "").strip().casefold()
        if key in by_name:
            matched[name] = by_name[key]
        else:
            not_found.append(name)
    return matched, not_found


def check_off_list_items(
    h: Household, names: list[str], list_name: str | None = None, checked: bool = True
) -> dict[str, Any]:
    """Check items off (or uncheck them) by exact name, case-insensitive."""
    lst = h.resolve_list(list_name)
    list_id = str(lst["id"])
    items = h.client.get_list_items(h.frame_id, list_id, None)
    matched, not_found = _match_items(items, names)
    changed, unchanged = [], []
    for name, found in matched.items():
        targets = [i for i in found if _is_done(i) != checked]
        if not targets:
            unchanged.append(name)
            continue
        for item in targets:
            h.client.update_list_item(h.frame_id, list_id, None, str(item["id"]), None, checked)
        changed.append(name)
    key = "checked_off" if checked else "unchecked"
    return _clean(
        {
            "list": _attrs(lst).get("label"),
            key: changed,
            "already_" + ("checked" if checked else "unchecked"): unchanged,
            "not_found": not_found,
        }
    )


def remove_list_items(
    h: Household, names: list[str] | None = None, list_name: str | None = None, completed_only: bool = False
) -> dict[str, Any]:
    """Delete items by name, or every checked-off item with completed_only."""
    lst = h.resolve_list(list_name)
    list_id = str(lst["id"])
    items = h.client.get_list_items(h.frame_id, list_id, None)
    not_found: list[str] = []
    if completed_only and not names:
        targets = [i for i in items if _is_done(i)]
    else:
        if not names:
            raise ValueError("Pass item names to remove, or completed_only=true to clear checked-off items.")
        matched, not_found = _match_items(items, names)
        targets = [i for found in matched.values() for i in found if (not completed_only or _is_done(i))]
    if targets:
        h.client.delete_list_items(h.frame_id, list_id, None, [str(i["id"]) for i in targets])
    return _clean(
        {
            "list": _attrs(lst).get("label"),
            "removed": sorted({_item_name(i) for i in targets}),
            "not_found": not_found,
        }
    )


# --- Chores ---


def _chore_view(h: Household, chore: dict) -> dict[str, Any]:
    a = _attrs(chore)
    return _clean(
        {
            "chore_id": str(chore.get("id")),
            "summary": a.get("summary"),
            "emoji": a.get("emoji_icon"),
            "family_member": h.category_name(_rel_id(chore, "category")),
            "date": a.get("start"),
            "time": a.get("start_time"),
            "status": a.get("status"),
            "points": a.get("reward_points"),
            "routine": bool(a.get("routine")),
            "recurring": bool(a.get("recurring")),
            "up_for_grabs": bool(a.get("up_for_grabs")),
        }
    )


def get_chores(
    h: Household,
    start_date: str | None = None,
    days: int = 1,
    family_member: str | None = None,
    include_overdue: bool = False,
    include_completed: bool = True,
) -> dict[str, Any]:
    """Chores and routines day by day, grouped by family member."""
    _check_days(days)
    start = _parse_date(start_date, h.today(), "start_date")
    end = start + timedelta(days=days - 1)
    result = h.client.get_chores(
        h.frame_id,
        after=start.isoformat(),
        before=end.isoformat(),
        include_late=True if include_overdue else None,
        filter_profile=None,
    )
    chores = result.get("data", []) if isinstance(result, dict) else []
    member_id = str(h.profile(family_member)["id"]) if family_member else None
    out: dict[str, list[dict]] = {}
    overdue: list[dict] = []
    for chore in chores:
        if member_id and _rel_id(chore, "category") != member_id:
            continue
        view = _chore_view(h, chore)
        if not include_completed and view.get("status") == "complete":
            continue
        day = view.get("date") or ""
        if day < start.isoformat():
            if view.get("status") != "complete":
                overdue.append(view)
            continue
        out.setdefault(day, []).append(view)
    days_out = []
    for i in range(days):
        d = (start + timedelta(days=i)).isoformat()
        entries = sorted(out.get(d, []), key=lambda v: (v.get("family_member") or "", v.get("time") or "", v.get("summary") or ""))
        for e in entries:
            e.pop("date", None)
        days_out.append({"date": d, "weekday": date.fromisoformat(d).strftime("%A"), "chores": entries})
    response: dict[str, Any] = {"days": days_out}
    if include_overdue:
        response["overdue"] = overdue
    return response


def _rrule(repeat: str | None) -> str | None:
    """Accept an RRULE or a few plain words: daily, weekdays, weekly, weekly on sat,sun, monthly."""
    if not repeat or not repeat.strip():
        return None
    text = repeat.strip()
    if text.upper().startswith("RRULE:"):
        return text
    if text.upper().startswith("FREQ="):
        return "RRULE:" + text
    words = text.casefold()
    days = {"mon": "MO", "tue": "TU", "wed": "WE", "thu": "TH", "fri": "FR", "sat": "SA", "sun": "SU"}
    if words == "daily" or words == "every day":
        return "RRULE:FREQ=DAILY;INTERVAL=1"
    if words in ("weekdays", "every weekday"):
        return "RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=MO,TU,WE,TH,FR"
    if words in ("weekends", "every weekend"):
        return "RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=SA,SU"
    if words == "monthly":
        return "RRULE:FREQ=MONTHLY;INTERVAL=1"
    if words.startswith("weekly") or words.startswith("every week"):
        found = [code for key, code in days.items() if re.search(rf"\b{key}", words)]
        return "RRULE:FREQ=WEEKLY;INTERVAL=1" + (f";BYDAY={','.join(found)}" if found else "")
    found = [code for key, code in days.items() if re.search(rf"\b{key}", words)]
    if found:
        return f"RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY={','.join(found)}"
    raise ValueError(
        "repeat must be an RRULE (e.g. 'RRULE:FREQ=WEEKLY;BYDAY=SA') or one of: daily, weekdays, weekends, "
        "weekly, monthly, or day names like 'mon, wed, fri'."
    )


def _time(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*([ap]\.?m\.?)?\s*", value, re.I)
    if not m:
        raise ValueError(f"time must look like 17:30 or 5:30pm, got '{value}'.")
    hour, minute = int(m.group(1)), int(m.group(2))
    if m.group(3):
        hour = hour % 12 + (12 if m.group(3).lower().startswith("p") else 0)
    if hour > 23 or minute > 59:
        raise ValueError(f"Invalid time '{value}'.")
    return f"{hour:02d}:{minute:02d}"


def add_chore(
    h: Household,
    summary: str,
    family_members: list[str],
    start_date: str | None = None,
    time: str | None = None,
    repeat: str | None = None,
    repeat_until: str | None = None,
    points: int | None = None,
    emoji: str | None = None,
    routine: bool = False,
) -> dict[str, Any]:
    """Create a chore (or routine) for one or more family members."""
    if not summary or not summary.strip():
        raise ValueError("summary is required.")
    if not family_members:
        raise ValueError("Name at least one family member.")
    category_ids = [str(h.profile(name)["id"]) for name in family_members]
    start = _parse_date(start_date, h.today(), "start_date")
    until = _parse_date(repeat_until, start, "repeat_until").isoformat() if repeat_until else None
    created = h.client.create_chore(
        h.frame_id,
        summary=summary.strip(),
        start=start.isoformat(),
        routine=routine,
        start_time=_time(time),
        recurrence_set=_rrule(repeat),
        emoji_icon=emoji,
        recurring_until=until,
        reward_points=points,
        category_ids=category_ids,
    )
    data = created.get("data", []) if isinstance(created, dict) else []
    data = data if isinstance(data, list) else [data]
    return {"created": [_chore_view(h, c) for c in data]}


def update_chore(
    h: Household,
    chore_id: str,
    summary: str | None = None,
    family_member: str | None = None,
    date_: str | None = None,
    time: str | None = None,
    repeat: str | None = None,
    points: int | None = None,
    emoji: str | None = None,
    up_for_grabs: bool | None = None,
) -> dict[str, Any]:
    """Change a chore. For a repeating chore, changing one occurrence splits the series:
    that occurrence and all later ones become a new series with the change."""
    category_id = str(h.profile(family_member)["id"]) if family_member else None
    result = h.client.update_chore(
        h.frame_id,
        chore_id=chore_id,
        summary=summary,
        emoji_icon=emoji,
        reward_points=points,
        start=_parse_date(date_, h.today(), "date").isoformat() if date_ else None,
        start_time=_time(time),
        recurrence_set=_rrule(repeat),
        category_id=category_id,
        up_for_grabs=up_for_grabs,
    )
    data = result.get("data") if isinstance(result, dict) else None
    return {"updated": _chore_view(h, data)} if isinstance(data, dict) else {"updated": chore_id}


def complete_chore(h: Household, chore_id: str, completed: bool = True) -> dict[str, Any]:
    """Mark a chore complete (awarding its points), or back to pending."""
    result = h.client._request(
        "PUT",
        f"/frames/{h.frame_id}/chores/{chore_id}",
        {"status": "complete" if completed else "pending"},
    )
    data = result.get("data") if isinstance(result, dict) else None
    return {"chore": _chore_view(h, data)} if isinstance(data, dict) else {"chore": chore_id}


def delete_chore(h: Household, chore_id: str, whole_series: bool = False) -> dict[str, Any]:
    h.client.delete_chore(h.frame_id, chore_id, "all" if whole_series else "one")
    return {"deleted": chore_id, "scope": "whole series (if repeating)" if whole_series else "this occurrence"}


# --- Rewards ---


def get_rewards(h: Household, family_member: str | None = None) -> dict[str, Any]:
    """Point balances per family member and the reward catalog."""
    points = h.client.get_reward_points(h.frame_id)
    member_id = str(h.profile(family_member)["id"]) if family_member else None
    balances = []
    for p in points if isinstance(points, list) else []:
        cid = str(p.get("category_id"))
        if member_id and cid != member_id:
            continue
        name = h.category_name(cid)
        if not name:
            continue
        balances.append(
            {"family_member": name, "points": p.get("current_point_balance", 0), "lifetime_points": p.get("lifetime_points_earned", 0)}
        )
    rewards = []
    for r in h.client.get_rewards(h.frame_id):
        a = _attrs(r)
        owner = _rel_id(r, "category")
        if member_id and owner and owner != member_id:
            continue
        rewards.append(
            _clean(
                {
                    "name": a.get("name"),
                    "emoji": a.get("emoji_icon"),
                    "points": a.get("point_value"),
                    "family_member": h.category_name(owner),
                    "description": a.get("description"),
                    "redeemed_at": a.get("redeemed_at"),
                }
            )
        )
    return {"balances": balances, "rewards": rewards}


# --- Task box (unscheduled chores) ---


def _task_view(item: dict) -> dict[str, Any]:
    a = _attrs(item)
    return _clean(
        {
            "task_id": str(item.get("id")),
            "summary": a.get("summary"),
            "emoji": a.get("emoji_icon"),
            "points": a.get("reward_points"),
            "routine": bool(a.get("routine")),
        }
    )


def list_task_box(h: Household) -> list[dict]:
    return [_task_view(i) for i in h.client.get_task_box_items(h.frame_id)]


def add_task_box_item(
    h: Household, summary: str, emoji: str | None = None, points: int | None = None, routine: bool = False
) -> dict[str, Any]:
    result = h.client.create_task_box_item(h.frame_id, summary, emoji, routine, points)
    data = result.get("data") if isinstance(result, dict) else None
    return {"created": _task_view(data) if isinstance(data, dict) else summary}


def update_task_box_item(
    h: Household,
    task_id: str,
    summary: str | None = None,
    emoji: str | None = None,
    points: int | None = None,
    routine: bool | None = None,
) -> dict[str, Any]:
    result = h.client.update_task_box_item(h.frame_id, task_id, summary, emoji, routine, points)
    data = result.get("data") if isinstance(result, dict) else None
    return {"updated": _task_view(data) if isinstance(data, dict) else task_id}


def delete_task_box_item(h: Household, task_id: str) -> dict[str, Any]:
    h.client.delete_task_box_item(h.frame_id, task_id)
    return {"deleted": task_id}


# --- Meals ---


def get_meal_plan(h: Household, start_date: str | None = None, days: int = 7) -> dict[str, Any]:
    """Planned meals day by day (empty days included), in meal-type order."""
    _check_days(days)
    start = _parse_date(start_date, h.today(), "start_date")
    end = start + timedelta(days=days - 1)
    result = h.client.get_meal_sittings(h.frame_id, start, end)
    sittings = result.get("data", []) if isinstance(result, dict) else []
    order = {str(m.get("id")): (_attrs(m).get("position") or 0) for m in h.meal_categories()}
    by_day: dict[str, list[tuple[int, dict]]] = {(start + timedelta(days=i)).isoformat(): [] for i in range(days)}
    for s in sittings:
        a = _attrs(s)
        cat = _rel_id(s, "meal_category")
        view = _clean(
            {
                "meal": h.meal_category_name(cat),
                "name": a.get("summary"),
                "recipe_id": _rel_id(s, "meal_recipe"),
                "sitting_id": str(s.get("id")),
                "note": a.get("note"),
                "recurring": bool(a.get("recurring")),
            }
        )
        for day in a.get("instances") or []:
            if day in by_day:
                by_day[day].append((order.get(cat or "", 99), view))
    return {
        "days": [
            {
                "date": d,
                "weekday": date.fromisoformat(d).strftime("%A"),
                "meals": [v for _, v in sorted(entries, key=lambda e: e[0])],
            }
            for d, entries in by_day.items()
        ]
    }


def _recipes(h: Household) -> list[dict]:
    result = h.client.get_meal_recipes(h.frame_id)
    return result.get("data", []) if isinstance(result, dict) else (result if isinstance(result, list) else [])


def find_meal_recipes(
    h: Household,
    query: str | None = None,
    ingredients: list[str] | None = None,
    meal_type: str | None = None,
    limit: int = DEFAULT_RECIPE_LIMIT,
) -> dict[str, Any]:
    """Search the meal recipe bank by name words, text in the recipe, and meal type."""
    limit = max(1, min(int(limit), MAX_RECIPE_LIMIT))
    words = [w for w in re.split(r"\s+", (query or "").casefold()) if w]
    needles = [w.casefold().strip() for w in (ingredients or []) if w and w.strip()]
    cat_id = str(h.meal_category(meal_type)["id"]) if meal_type else None
    matches = []
    recipes = _recipes(h)
    for r in recipes:
        a = _attrs(r)
        name = str(a.get("summary") or "")
        if words and not all(w in name.casefold() for w in words):
            continue
        if needles:
            body = str(a.get("description") or "").casefold()
            if not all(n in body for n in needles):
                continue
        rcat = _rel_id(r, "meal_category")
        if cat_id and rcat != cat_id:
            continue
        matches.append(
            _clean({"recipe_id": str(r.get("id")), "name": name, "meal_type": h.meal_category_name(rcat)})
        )
    matches.sort(key=lambda m: m["name"].casefold())
    result: dict[str, Any] = {"total_recipes": len(recipes), "matches": len(matches), "recipes": matches[:limit]}
    if len(matches) > limit:
        result["note"] = f"Showing {limit} of {len(matches)} matches; narrow the search or raise limit."
    return result


def get_meal_recipe(h: Household, recipe_id: str) -> dict[str, Any]:
    result = h.client.get_meal_recipe(h.frame_id, recipe_id)
    r = result.get("data") if isinstance(result, dict) else None
    if not isinstance(r, dict):
        raise NotFoundError(f"No meal recipe with id {recipe_id}.")
    a = _attrs(r)
    return _clean(
        {
            "recipe_id": str(r.get("id")),
            "name": a.get("summary"),
            "meal_type": h.meal_category_name(_rel_id(r, "meal_category")),
            "description": a.get("description"),
            "source": a.get("source"),
            "image_url": a.get("image_url"),
        }
    )


def add_meal_recipe(h: Household, name: str, meal_type: str, description: str | None = None) -> dict[str, Any]:
    cat = h.meal_category(meal_type)
    result = h.client.create_meal_recipe(h.frame_id, name, description, str(cat["id"]), None)
    r = result.get("data") if isinstance(result, dict) else {}
    return {"created": _clean({"recipe_id": str((r or {}).get("id")), "name": name, "meal_type": _attrs(cat).get("label")})}


def plan_meal(
    h: Household,
    date_: str,
    meal_type: str,
    recipe_id: str | None = None,
    name: str | None = None,
    note: str | None = None,
    add_to_grocery_list: bool = False,
) -> dict[str, Any]:
    """Put a meal on the plan: a recipe from the recipe bank, or a free-text meal name."""
    if not recipe_id and not (name and name.strip()):
        raise ValueError("Pass recipe_id (from find_meal_recipes) or a meal name.")
    day = _parse_date(date_, h.today(), "date")
    cat = h.meal_category(meal_type)
    result = h.client.create_meal_sitting(
        h.frame_id,
        day,
        str(cat["id"]),
        None,
        recipe_id,
        None if recipe_id else name.strip(),  # type: ignore[union-attr]
        note,
        None,
        add_to_grocery_list,
    )
    data = result.get("data") if isinstance(result, dict) else None
    sitting = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
    return {
        "planned": _clean(
            {
                "date": day.isoformat(),
                "meal": _attrs(cat).get("label"),
                "name": _attrs(sitting).get("summary") or name,
                "recipe_id": recipe_id,
                "sitting_id": str(sitting.get("id")) if sitting.get("id") else None,
                "added_to_grocery_list": add_to_grocery_list,
            }
        )
    }


def remove_planned_meal(h: Household, sitting_id: str, date_: str) -> dict[str, Any]:
    day = _parse_date(date_, h.today(), "date")
    h.client.delete_meal_sitting(h.frame_id, sitting_id, day)
    return {"removed": sitting_id, "date": day.isoformat()}


def add_recipe_to_grocery_list(h: Household, recipe_id: str) -> dict[str, Any]:
    h.client.add_recipe_to_grocery_list(h.frame_id, recipe_id)
    return {"added_recipe_to_grocery_list": recipe_id}
