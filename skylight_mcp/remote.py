"""Remote (hosted) Skylight MCP server for FastMCP Cloud / claude.ai connectors.

Hosted entrypoint: ``skylight_remote.py:mcp`` (repo root), which imports this module.

No Skylight credentials live on the server. Each user signs in through the OAuth
login page served by ``SkylightOAuthProvider``; their Skylight token travels inside
the sealed access token and is recovered per request. Every tool reads Skylight
live: nothing is indexed or stored, apart from a short in-memory cache of each
account's frame list.

Required environment:
- ``SKYLIGHT_MCP_SECRET``: at least 32 random characters, used to seal OAuth tokens.
- ``SKYLIGHT_MCP_BASE_URL``: this server's public URL, e.g. https://skylight-mcp.fastmcp.app
"""

from __future__ import annotations

import logging
import os
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import Field

from . import tasks
from .client import SkylightAPIError, SkylightClient
from .icon import server_icons
from .oauth import ACCOUNT_CLAIM, SKYLIGHT_TOKEN_CLAIM, SkylightOAuthProvider

logging.getLogger("skylight_mcp").setLevel(logging.INFO)

auth = SkylightOAuthProvider(
    base_url=os.environ.get("SKYLIGHT_MCP_BASE_URL", "http://localhost:8000"),
    secret=os.environ["SKYLIGHT_MCP_SECRET"],
)

mcp = FastMCP(
    "Unofficial Skylight MCP",
    auth=auth,
    icons=server_icons(),
    instructions=(
        "Unofficial connector for the Skylight Calendar (family calendar, chores, lists, rewards and"
        " meal planning). It is not made, endorsed or supported by Skylight, and it uses Skylight's"
        " undocumented API, which may change or break. Every tool reads the user's Skylight account"
        " live; the server stores nothing about their household."
        " Start with get_household to learn the family members, lists and today's date in the"
        " household's timezone. Refer to family members, lists and meal types by name."
        " If the account has more than one Skylight calendar, pass frame on every call."
    ),
)

frame_cache = tasks.FrameCache()

READ_ONLY = {"readOnlyHint": True, "openWorldHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}

Frame = Annotated[
    str | None,
    Field(description="Skylight calendar (frame) name. Only needed when the account has more than one."),
]
Member = Annotated[str | None, Field(description="Family member name, e.g. 'Griffin'.")]
ListName = Annotated[
    str | None,
    Field(description="List name (case-insensitive, partial names work). Omit for the default grocery list."),
]


def _claims() -> dict[str, Any]:
    access_token = get_access_token()
    claims = (access_token.claims or {}) if access_token else {}
    if not claims.get(SKYLIGHT_TOKEN_CLAIM):
        raise ToolError("Not signed in to Skylight; reconnect the Skylight connector.")
    return claims


def _household(frame: str | None = None) -> tasks.Household:
    claims = _claims()
    client = SkylightClient(access_token=claims[SKYLIGHT_TOKEN_CLAIM])
    account = str(claims.get(ACCOUNT_CLAIM) or "")
    frames = frame_cache.get(account) if account else None
    if frames is None:
        frames = client.get_frames()
        if account:
            frame_cache.put(account, frames)
    return tasks.Household(client, frame, frames=frames)


def _run(fn, *args, **kwargs):
    """Call a task, turning expected failures into readable tool errors."""
    try:
        return fn(*args, **kwargs)
    except tasks.NotFoundError as exc:
        raise ToolError(str(exc)) from exc
    except SkylightAPIError as exc:
        raise ToolError(str(exc)) from exc
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


# --- Overview & calendar ---


@mcp.tool(annotations=READ_ONLY)
def get_household(frame: Frame = None) -> dict:
    """Overview of the Skylight household: calendar name, timezone, today's date there,
    family members (with reward point balances and whether they're on the chore chart),
    lists, meal types and enabled features. Call this first to learn the names other
    tools accept. Also a connection check.
    """
    def go():
        h = _household(frame)
        return tasks.get_household(h, frame_cache.get(str(_claims().get(ACCOUNT_CLAIM) or "")))

    return _run(go)


@mcp.tool(annotations=READ_ONLY)
def get_calendar(
    start_date: Annotated[str | None, Field(description="First day, YYYY-MM-DD. Defaults to today in the household's timezone.")] = None,
    days: Annotated[int, Field(ge=1, le=31, description="Number of days to show (1-31).")] = 7,
    family_member: Member = None,
    frame: Frame = None,
) -> dict:
    """Calendar events day by day (empty days included), with times in the household's
    timezone. Each event shows its family member (calendar profile), location and
    description when set. Filter to one person with family_member.
    """
    return _run(lambda: tasks.get_calendar(_household(frame), start_date, days, family_member))


# --- Lists ---


@mcp.tool(annotations=READ_ONLY)
def list_lists(frame: Frame = None) -> list[dict]:
    """All lists (grocery, to-do, ...) with their kind; the default grocery list is marked."""
    return _run(lambda: tasks.list_lists(_household(frame)))


@mcp.tool(annotations=READ_ONLY)
def get_list(
    list_name: ListName = None,
    include_completed: Annotated[bool, Field(description="Also show checked-off items.")] = False,
    frame: Frame = None,
) -> dict:
    """What's on a list, grouped by section. Pending items only unless include_completed."""
    return _run(lambda: tasks.get_list(_household(frame), list_name, include_completed))


@mcp.tool(annotations=WRITE)
def add_list_items(
    items: Annotated[list[str], Field(description="Item names, e.g. ['Milk', 'Eggs'].")],
    list_name: ListName = None,
    section: Annotated[str | None, Field(description="Optional section to put the new items in.")] = None,
    frame: Frame = None,
) -> dict:
    """Add one or more items to a list in one step. Items already pending on the list are
    skipped; checked-off items with the same name are unchecked instead of duplicated.
    """
    return _run(lambda: tasks.add_list_items(_household(frame), items, list_name, section))


@mcp.tool(annotations=WRITE)
def check_off_list_items(
    names: Annotated[list[str], Field(description="Exact item names (case-insensitive).")],
    list_name: ListName = None,
    checked: Annotated[bool, Field(description="True to check off, False to put back.")] = True,
    frame: Frame = None,
) -> dict:
    """Check items off a list by name, or uncheck them with checked=false. Unmatched names
    come back in not_found; call get_list to see exact names.
    """
    return _run(lambda: tasks.check_off_list_items(_household(frame), names, list_name, checked))


@mcp.tool(annotations=DESTRUCTIVE)
def remove_list_items(
    names: Annotated[list[str] | None, Field(description="Exact item names to delete (case-insensitive).")] = None,
    list_name: ListName = None,
    completed_only: Annotated[bool, Field(description="With no names: delete every checked-off item. With names: only delete those that are checked off.")] = False,
    frame: Frame = None,
) -> dict:
    """Permanently delete items from a list. Prefer check_off_list_items unless the user
    wants items gone; use completed_only=true to clear checked-off items.
    """
    return _run(lambda: tasks.remove_list_items(_household(frame), names, list_name, completed_only))


# --- Chores ---


@mcp.tool(annotations=READ_ONLY)
def get_chores(
    start_date: Annotated[str | None, Field(description="First day, YYYY-MM-DD. Defaults to today in the household's timezone.")] = None,
    days: Annotated[int, Field(ge=1, le=31, description="Number of days (1-31).")] = 1,
    family_member: Member = None,
    include_overdue: Annotated[bool, Field(description="Also list unfinished chores from before start_date.")] = False,
    include_completed: Annotated[bool, Field(description="Include chores already done.")] = True,
    frame: Frame = None,
) -> dict:
    """Chores and routines day by day, with who they're for, status (pending/complete),
    points and time. chore_id values are what complete_chore, update_chore and
    delete_chore take; a recurring chore's id names one day, e.g. '82756232-2026-12-05'.
    """
    return _run(
        lambda: tasks.get_chores(_household(frame), start_date, days, family_member, include_overdue, include_completed)
    )


@mcp.tool(annotations=WRITE)
def add_chore(
    summary: Annotated[str, Field(description="What to do, e.g. 'Feed the cat'.")],
    family_members: Annotated[list[str], Field(description="Who it's for; one chore is created per person.")],
    start_date: Annotated[str | None, Field(description="YYYY-MM-DD; defaults to today.")] = None,
    time: Annotated[str | None, Field(description="Optional time, e.g. '17:30' or '5:30pm'.")] = None,
    repeat: Annotated[str | None, Field(description="Optional: 'daily', 'weekdays', 'weekends', 'weekly', 'monthly', day names like 'mon, wed, fri', or an RRULE.")] = None,
    repeat_until: Annotated[str | None, Field(description="Last date for a repeating chore, YYYY-MM-DD.")] = None,
    points: Annotated[int | None, Field(ge=0, description="Reward points for completing it.")] = None,
    emoji: Annotated[str | None, Field(description="Optional emoji icon, e.g. '🧹'.")] = None,
    routine: Annotated[bool, Field(description="Make it a routine instead of a chore.")] = False,
    frame: Frame = None,
) -> dict:
    """Create a chore (or routine) for one or more family members, optionally repeating."""
    return _run(
        lambda: tasks.add_chore(
            _household(frame), summary, family_members, start_date, time, repeat, repeat_until, points, emoji, routine
        )
    )


@mcp.tool(annotations=WRITE)
def update_chore(
    chore_id: Annotated[str, Field(description="chore_id from get_chores.")],
    summary: str | None = None,
    family_member: Member = None,
    date: Annotated[str | None, Field(description="Move to this date, YYYY-MM-DD.")] = None,
    time: Annotated[str | None, Field(description="New time, e.g. '17:30'.")] = None,
    repeat: Annotated[str | None, Field(description="New repeat rule (same forms as add_chore).")] = None,
    points: Annotated[int | None, Field(ge=0)] = None,
    emoji: str | None = None,
    up_for_grabs: Annotated[bool | None, Field(description="Let anyone claim it.")] = None,
    frame: Frame = None,
) -> dict:
    """Change a chore: rename, reassign, reschedule, or change points. Only the fields
    given change. For a repeating chore, Skylight applies the change to this occurrence
    and every later one (they become a new series with a new chore_id).
    """
    return _run(
        lambda: tasks.update_chore(
            _household(frame), chore_id, summary, family_member, date, time, repeat, points, emoji, up_for_grabs
        )
    )


@mcp.tool(annotations=WRITE)
def complete_chore(
    chore_id: Annotated[str, Field(description="chore_id from get_chores.")],
    completed: Annotated[bool, Field(description="False marks it pending again.")] = True,
    frame: Frame = None,
) -> dict:
    """Mark a chore done (its points are awarded), or undo that with completed=false."""
    return _run(lambda: tasks.complete_chore(_household(frame), chore_id, completed))


@mcp.tool(annotations=DESTRUCTIVE)
def delete_chore(
    chore_id: Annotated[str, Field(description="chore_id from get_chores.")],
    whole_series: Annotated[bool, Field(description="For a repeating chore: delete every occurrence, not just this day.")] = False,
    frame: Frame = None,
) -> dict:
    """Delete a chore. For a repeating chore this removes one occurrence unless
    whole_series; whole_series on an occurrence ends the series there.
    """
    return _run(lambda: tasks.delete_chore(_household(frame), chore_id, whole_series))


# --- Rewards & task box ---


@mcp.tool(annotations=READ_ONLY)
def get_rewards(family_member: Member = None, frame: Frame = None) -> dict:
    """Reward point balances per family member and the reward catalog (point costs)."""
    return _run(lambda: tasks.get_rewards(_household(frame), family_member))


@mcp.tool(annotations=READ_ONLY)
def list_task_box(frame: Frame = None) -> list[dict]:
    """The task box: unscheduled chore ideas that can be dragged onto the chore chart."""
    return _run(lambda: tasks.list_task_box(_household(frame)))


@mcp.tool(annotations=WRITE)
def add_task_box_item(
    summary: str,
    emoji: str | None = None,
    points: Annotated[int | None, Field(ge=0)] = None,
    routine: bool = False,
    frame: Frame = None,
) -> dict:
    """Add an unscheduled task to the task box."""
    return _run(lambda: tasks.add_task_box_item(_household(frame), summary, emoji, points, routine))


@mcp.tool(annotations=WRITE)
def update_task_box_item(
    task_id: Annotated[str, Field(description="task_id from list_task_box.")],
    summary: str | None = None,
    emoji: str | None = None,
    points: Annotated[int | None, Field(ge=0)] = None,
    routine: bool | None = None,
    frame: Frame = None,
) -> dict:
    """Change a task box item. Only the fields given change."""
    return _run(lambda: tasks.update_task_box_item(_household(frame), task_id, summary, emoji, points, routine))


@mcp.tool(annotations=DESTRUCTIVE)
def delete_task_box_item(
    task_id: Annotated[str, Field(description="task_id from list_task_box.")], frame: Frame = None
) -> dict:
    """Delete a task box item."""
    return _run(lambda: tasks.delete_task_box_item(_household(frame), task_id))


# --- Meals ---


@mcp.tool(annotations=READ_ONLY)
def get_meal_plan(
    start_date: Annotated[str | None, Field(description="First day, YYYY-MM-DD. Defaults to today in the household's timezone.")] = None,
    days: Annotated[int, Field(ge=1, le=31, description="Number of days (1-31).")] = 7,
    frame: Frame = None,
) -> dict:
    """Planned meals day by day (empty days included), in breakfast/lunch/dinner/snack
    order. Meals from the recipe bank include a recipe_id for get_meal_recipe; each
    entry has a sitting_id for remove_planned_meal.
    """
    return _run(lambda: tasks.get_meal_plan(_household(frame), start_date, days))


@mcp.tool(annotations=READ_ONLY)
def find_meal_recipes(
    query: Annotated[str | None, Field(description="Words that must all appear in the recipe name.")] = None,
    ingredients: Annotated[list[str] | None, Field(description="Words that must all appear in the recipe text, e.g. ['chicken', 'lemon'].")] = None,
    meal_type: Annotated[str | None, Field(description="Breakfast, Lunch, Dinner or Snack.")] = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 25,
    frame: Frame = None,
) -> dict:
    """Search the household's meal recipe bank. Returns recipe_id, name and meal type;
    pass a recipe_id to get_meal_recipe for the full text or to plan_meal.
    """
    return _run(lambda: tasks.find_meal_recipes(_household(frame), query, ingredients, meal_type, limit))


@mcp.tool(annotations=READ_ONLY)
def get_meal_recipe(
    recipe_id: Annotated[str, Field(description="recipe_id from find_meal_recipes or get_meal_plan.")],
    frame: Frame = None,
) -> dict:
    """Read a meal recipe: name, meal type, and its full text (ingredients, directions, source)."""
    return _run(lambda: tasks.get_meal_recipe(_household(frame), recipe_id))


@mcp.tool(annotations=WRITE)
def add_meal_recipe(
    name: str,
    meal_type: Annotated[str, Field(description="Breakfast, Lunch, Dinner or Snack.")],
    description: Annotated[str | None, Field(description="Recipe text: ingredients, directions, notes.")] = None,
    frame: Frame = None,
) -> dict:
    """Save a new recipe to the meal recipe bank."""
    return _run(lambda: tasks.add_meal_recipe(_household(frame), name, meal_type, description))


@mcp.tool(annotations=WRITE)
def plan_meal(
    date: Annotated[str, Field(description="YYYY-MM-DD.")],
    meal_type: Annotated[str, Field(description="Breakfast, Lunch, Dinner or Snack.")],
    recipe_id: Annotated[str | None, Field(description="A recipe from find_meal_recipes.")] = None,
    name: Annotated[str | None, Field(description="Free-text meal when not using a saved recipe, e.g. 'Pizza night'.")] = None,
    note: str | None = None,
    add_to_grocery_list: Annotated[bool, Field(description="Also add the recipe's ingredients to the grocery list.")] = False,
    frame: Frame = None,
) -> dict:
    """Put a meal on the meal plan, from the recipe bank (recipe_id) or as free text (name)."""
    return _run(
        lambda: tasks.plan_meal(_household(frame), date, meal_type, recipe_id, name, note, add_to_grocery_list)
    )


@mcp.tool(annotations=DESTRUCTIVE)
def remove_planned_meal(
    sitting_id: Annotated[str, Field(description="sitting_id from get_meal_plan.")],
    date: Annotated[str, Field(description="The day to remove it from, YYYY-MM-DD.")],
    frame: Frame = None,
) -> dict:
    """Take a meal off the plan for one day. The recipe stays in the recipe bank."""
    return _run(lambda: tasks.remove_planned_meal(_household(frame), sitting_id, date))


@mcp.tool(annotations=WRITE)
def add_recipe_to_grocery_list(
    recipe_id: Annotated[str, Field(description="recipe_id from find_meal_recipes or get_meal_plan.")],
    frame: Frame = None,
) -> dict:
    """Add a meal recipe's ingredients to the household's grocery list."""
    return _run(lambda: tasks.add_recipe_to_grocery_list(_household(frame), recipe_id))


if __name__ == "__main__":
    mcp.run(transport="http", host="127.0.0.1", port=8000)
