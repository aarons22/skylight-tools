# Skylight

Tools for interacting with the [Skylight Calendar](https://www.ourskylight.com).

| | What it is |
|---|---|
| [`openapi.yaml`](./openapi.yaml) | OpenAPI 3.0.3 spec — machine-readable definition of the unofficial Skylight API |
| [`skylight/`](./skylight/) | Go CLI — resource-grouped commands with table + JSON output and shell completions |
| [`skylight_mcp/`](./skylight_mcp/) | Python FastMCP server — exposes Skylight data as MCP tools for AI agents |

---

## CLI

### Install

**Build from source** (requires Go 1.21+):

```bash
git clone https://github.com/aarons22/skylight-tools
cd skylight-tools/skylight
go build -o skylight .
mv skylight /usr/local/bin/
```

**go install** (requires `~/go/bin` on your PATH):

```bash
go install github.com/aarons22/skylight-tools/skylight@latest
```

If `skylight` isn't found after install, add Go's bin directory to your PATH:

```bash
echo 'export PATH="$PATH:$(go env GOPATH)/bin"' >> ~/.zshrc && source ~/.zshrc
```

### Authenticate

```bash
skylight account login --email you@example.com --password yourpassword
```

The token is saved automatically to `~/.config/skylight/config.yaml` (mode 0600). All subsequent commands read it from there — no manual copy-paste required.

The token is also accepted via the `SKYLIGHT_TOKEN` environment variable. The frame ID can be set via `SKYLIGHT_FRAME_ID` or saved during login with `--save-frame-id <frameId>`.

### Commands

```
skylight account login                                             # authenticate and save token

skylight frames listFrames                                         # list all Skylight frames

skylight lists listLists                                           # all lists for a frame
skylight lists listItems --list-id <id>                            # items in a list
skylight lists createItem --list-id <id> --name "Milk"             # add a list item
skylight lists updateItem --list-id <id> --item-id <id>            # update a list item
skylight lists deleteItems --list-id <id> --ids "id1,id2"          # bulk delete items

skylight categories listCategories                                 # family member profiles

skylight reward-points get                                         # point balances per profile

skylight task-box listItems                                        # task bank
skylight task-box createItem --summary "Clean room"                # add a task
skylight task-box updateItem --item-id <id>                        # update a task
skylight task-box deleteItem --item-id <id>                        # delete a task

skylight chores listChores                                         # scheduled chores
skylight chores createChore --summary "..." --start 2026-03-29 --category-ids <id>
skylight chores updateChore --chore-id <id>                        # update a chore
skylight chores completeChore --chore-id <id>                      # mark complete
skylight chores deleteChore --chore-id <id>                        # delete a chore

skylight meals listCategories                                      # Breakfast/Lunch/Dinner/Snack
skylight meals listRecipes                                         # meal recipe bank
skylight meals getRecipe --recipe-id <id>                          # single recipe
skylight meals createRecipe --category-id <id> --summary "..."     # add a recipe
skylight meals listSittings --date-min 2026-03-01 --date-max 2026-03-31
skylight meals createSitting --category-id <id> --date 2026-03-01  # schedule a meal
skylight meals deleteSitting --sitting-id <id> --date 2026-03-01   # remove a sitting
```

### Output & global flags

```bash
# Raw JSON (pipe-friendly)
skylight frames listFrames --json | jq '.[].id'

# Specify frame ID (or set SKYLIGHT_FRAME_ID)
skylight lists listLists --frame-id <frameId>

# Disable colour
skylight frames listFrames --no-color

# Shell completions (bash, zsh, or fish)
skylight completion bash >> ~/.bashrc
```

---

## MCP Server

FastMCP server that exposes Skylight data as tools for AI agents (Claude, Cursor, etc.).

### Quick Install (macOS)

```bash
curl -sSL https://raw.githubusercontent.com/aarons22/skylight-tools/main/install.sh | bash
```

Then run:

```bash
skylight-mcp setup
skylight-mcp install
```

If `skylight-mcp` isn't on your PATH, use:

```bash
$HOME/.local/bin/skylight-mcp --help
```

### CLI Commands

| Command | Description |
|---------|-------------|
| `skylight-mcp setup` | Interactive credential and port setup |
| `skylight-mcp run` | Run the MCP server in the foreground |
| `skylight-mcp stdio` | Run the MCP server over stdio for local MCP clients such as Codex |
| `skylight-mcp install` | Install as a macOS LaunchAgent (background service) |
| `skylight-mcp uninstall` | Remove the LaunchAgent |
| `skylight-mcp status` | Check LaunchAgent status |
| `skylight-mcp logs` | View server logs |

### Available Tools

| Tool | Description |
|------|-------------|
| `get_user` | Signed-in user's profile |
| `get_frames` | List all Skylight frames |
| `get_frame(frame_id?)` | One frame's details (timezone, features) |
| `get_devices(frame_id?)` | Physical devices on a frame |
| `get_source_calendars(frame_id?)` | Calendars connected to a frame |
| `get_calendar_events(date_min, date_max, timezone?, frame_id?)` | Calendar events in a date range (inclusive) |
| `get_lists(frame_id?)` | List grocery/shopping lists |
| `get_list_items(list_id \| list_name, frame_id?)` | List items in a list |
| `create_list_item(name, list_id \| list_name, checked?, section?)` | Add an item to a list |
| `update_list_item(item_id, list_id \| list_name, name?, checked?, section?)` | Rename, check/uncheck or move a list item |
| `delete_list_items(ids, list_id \| list_name, frame_id?)` | Bulk delete list items |
| `get_categories(frame_id?)` | List family member profile categories |
| `get_reward_points(frame_id?)` | Get reward point balances per profile |
| `get_rewards(frame_id?)` | Reward catalog |
| `get_task_box_items(frame_id?)` | List task bank items |
| `create_task_box_item(summary, ...)` | Add a task bank item |
| `update_task_box_item(item_id, ...)` | Update a task bank item |
| `delete_task_box_item(item_id, frame_id?)` | Delete a task bank item |
| `get_chores(frame_id?, after?, before?, ...)` | List scheduled chores |
| `create_chore(summary, start, category_ids \| profile_name, ...)` | Create chores |
| `update_chore(chore_id, ...)` | Update a chore |
| `complete_chore(chore_id, frame_id?)` | Mark a chore complete |
| `delete_chore(chore_id, apply_to?, frame_id?)` | Delete a chore (`apply_to` one/all for repeating chores) |
| `get_meal_categories(frame_id?)` | List meal categories (Breakfast/Lunch/Dinner/Snack) |
| `get_meal_recipes(frame_id?)` | List meal recipes |
| `get_meal_recipe(recipe_id, frame_id?)` | Get a single meal recipe |
| `create_meal_recipe(summary, meal_type \| meal_category_id, ...)` | Add a meal recipe |
| `update_meal_recipe(recipe_id, summary, ...)` | Update a meal recipe |
| `delete_meal_recipe(recipe_id, frame_id?)` | Delete a meal recipe |
| `add_recipe_to_grocery_list(recipe_id, frame_id?)` | Add a recipe's ingredients to the grocery list |
| `get_meal_sittings(date_min, date_max, frame_id?)` | List meal sittings in a date range (inclusive) |
| `create_meal_sitting(date_value, meal_type \| meal_category_id, ...)` | Schedule a meal |
| `update_meal_sitting(sitting_id, date_value, ...)` | Change a scheduled meal on one date |
| `delete_meal_sitting(sitting_id, date_value, frame_id?)` | Remove a meal sitting on one date |

### Remote server (claude.ai connector)

`skylight_remote.py:mcp` (which loads `skylight_mcp/remote.py`) is a hosted variant for FastMCP Cloud / Prefect Horizon that you add in claude.ai as a custom connector. Each person signs in with their own Skylight account. Its tools are task-shaped: they take family member, list and meal-type names instead of IDs, default to today in the household's timezone, and return compact, readable results.

| Tool | What it does |
|------|--------------|
| `get_household(frame?)` | Calendar name, timezone, today's date there, family members with point balances, lists, meal types. Also a connection check |
| `get_calendar(start_date?, days?, family_member?)` | Calendar events day by day, in local time |
| `list_lists()` | Lists and their kind; the default grocery list is marked |
| `get_list(list_name?, include_completed?)` | What's on a list, grouped by section |
| `add_list_items(items, list_name?, section?)` | Add several items; skips ones already on the list and unchecks checked-off duplicates |
| `check_off_list_items(names, list_name?, checked?)` | Check items off by name, or put them back |
| `remove_list_items(names?, list_name?, completed_only?)` | Delete items, or clear everything checked off |
| `get_chores(start_date?, days?, family_member?, include_overdue?, include_completed?)` | Chores and routines day by day |
| `add_chore(summary, family_members, start_date?, time?, repeat?, repeat_until?, points?, emoji?, routine?)` | Create a chore; `repeat` takes `daily`, `weekdays`, `mon, wed`, or an RRULE |
| `update_chore(chore_id, ...)` | Rename, reassign, reschedule or change points |
| `complete_chore(chore_id, completed?)` | Mark done (awards points) or undo |
| `delete_chore(chore_id, whole_series?)` | Delete one occurrence or a whole repeating series |
| `get_rewards(family_member?)` | Point balances and the reward catalog |
| `list_task_box()` / `add_task_box_item` / `update_task_box_item` / `delete_task_box_item` | The task box (unscheduled chores) |
| `get_meal_plan(start_date?, days?)` | Planned meals day by day |
| `find_meal_recipes(query?, ingredients?, meal_type?, limit?)` | Search the recipe bank by name, recipe text or meal type |
| `get_meal_recipe(recipe_id)` | A recipe's full text |
| `add_meal_recipe(name, meal_type, description?)` | Save a recipe to the recipe bank |
| `plan_meal(date, meal_type, recipe_id? \| name?, note?, add_to_grocery_list?)` | Put a saved recipe or a free-text meal on the plan |
| `remove_planned_meal(sitting_id, date)` | Take a meal off the plan for one day |
| `add_recipe_to_grocery_list(recipe_id)` | Add a recipe's ingredients to the grocery list |

Accounts with more than one Skylight calendar pass `frame` (the calendar's name) to every tool.

**Nothing about your household is stored.** Every tool reads Skylight live; there's no index. The only server-side state is an in-memory, 10-minute cache of each account's frame list.

**Your Skylight password is not stored.** On connect, the server signs in to Skylight once (its OAuth + PKCE web login), keeps the resulting tokens and discards the password. The Skylight tokens travel sealed (encrypted and authenticated with `SKYLIGHT_MCP_SECRET`) inside the OAuth tokens held by the MCP client; the server keeps no copy. Skylight access tokens last 24 hours and its refresh tokens rotate on every use, so the MCP access token expires a few minutes before the Skylight token it carries, and refreshing it refreshes the Skylight token. Rotating `SKYLIGHT_MCP_SECRET` revokes every connection.

Sign-in attempts are rate limited (per IP, per email, and overall), so the login page can't be used to test stolen Skylight passwords in bulk. Skylight accounts that require an extra sign-in step (such as email verification codes) can't connect.

#### Use the hosted instance

In claude.ai: Settings → Connectors → Add custom connector, set the URL to **`https://skylight-mcp.fastmcp.app/mcp`**, name it something like "Unofficial Skylight MCP", then Connect and sign in with your Skylight account. Before you do, understand what you're trusting:
- **Your password passes through my server.** It's sent once to Skylight to get a token and is never stored or logged by this code. You're trusting that the deployed server runs this repository's code. If that isn't acceptable, host your own (below).
- **The hosting platform logs MCP requests.** FastMCP Cloud / Horizon keeps request and response logs for tool calls, so as the operator I can see the results of the tools you run. The sign-in page itself isn't an MCP request.
- **Best effort, unofficial.** This isn't affiliated with or endorsed by Skylight. It uses Skylight's undocumented API, which can change or break at any time.
- **Disconnecting.** Remove the connector in claude.ai; claude.ai discards its copy of your tokens. Changing your Skylight password also ends the connection.

#### Host your own

| Variable | Value |
|----------|-------|
| `SKYLIGHT_MCP_SECRET` | At least 32 random characters, e.g. `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `SKYLIGHT_MCP_BASE_URL` | The server's public URL, e.g. `https://skylight-mcp.fastmcp.app` |

Deploy on FastMCP Cloud / Horizon:
1. Create a hosted server from this repo, entrypoint `skylight_remote.py:mcp`, dependencies `pyproject.toml`.
2. Set the auth mode to **passthrough**. The server runs its own OAuth, so the gateway sign-in must not sit in front of it.
3. Add the secrets above and deploy.
4. In claude.ai: Settings → Connectors → Add custom connector → `https://<server>.fastmcp.app/mcp`, then Connect and sign in with Skylight.

Run it locally:

```bash
SKYLIGHT_MCP_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(48))") \
SKYLIGHT_MCP_BASE_URL=http://localhost:8000 \
fastmcp run skylight_remote.py:mcp --transport http --port 8000
```

### Config & Logs

- Config: `~/Library/Application Support/skylight-mcp/config.toml`
- Token cache: `~/Library/Application Support/skylight-mcp/.skylight_token.json`
- Stdout log: `~/Library/Logs/skylight-mcp.out.log`
- Stderr log: `~/Library/Logs/skylight-mcp.err.log`

### Notes

- With one frame on the account, `frame_id` is resolved automatically; otherwise save a default with `skylight account login --save-frame-id <id>` or set `SKYLIGHT_FRAME_ID`
- The Skylight API is unofficial and undocumented; see [`API_REFERENCE.md`](./API_REFERENCE.md) for details
- Individual list item deletion is broken in the API; bulk destroy is used automatically
- Tokens are cached on disk and refreshed automatically when they expire or on 401

---

## OpenAPI Spec

`openapi.yaml` is the authoritative machine-readable definition of the Skylight API. It covers authentication, frames, lists, categories, reward points, task box, chores, and meal planning.

Use it with any OpenAPI-compatible tooling — code generators, HTTP clients, or documentation renderers.

---

## Development

### Updating the OpenAPI spec

`openapi.yaml` is the source of truth. When it changes, regenerate the Go CLI using [commandspec](https://github.com/theaiteam-dev/commandspec), then reapply the hand-written customizations listed in `CLAUDE.md`. Do not edit `skylight/cmd/` files directly.

The Python MCP (`skylight_mcp/`) is edited directly — it is not generated.

### Validating changes

See `AGENTS.md` for the E2E validation sequence for each component.
