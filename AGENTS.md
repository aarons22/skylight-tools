# Skylight Tools

Three components for interacting with the Skylight Calendar API.

| Component | What it is |
|---|---|
| `openapi.yaml` | OpenAPI 3.0.3 spec — source of truth for the unofficial Skylight API |
| `skylight/` | Go CLI — resource-grouped commands with table + JSON output |
| `skylight_mcp/` | Python FastMCP server — exposes Skylight data as MCP tools |

---

## Go CLI (`skylight/`)

### Structure

- `cmd/` — Cobra subcommands, one file per operation (e.g. `lists_listItems.go`)
- `internal/client/client.go` — HTTP client, auth, config/YAML storage, token and frame ID resolution
- `internal/output/output.go` — table and JSON output formatting, JSON:API flattening
- `main.go` — entry point

### Auth & Config

Token saved to `~/.config/skylight/config.yaml` after `skylight account login`. All commands resolve token via `client.ResolveToken()` (env `SKYLIGHT_TOKEN` → config file). Frame ID resolves via `client.ResolveFrameID()` (flag → env `SKYLIGHT_FRAME_ID` → config file).

---

## OpenAPI → Go CLI Workflow

`openapi.yaml` is the source of truth. The `cmd/*.go` files are generated from it using [commandspec](https://github.com/theaiteam-dev/commandspec). **Do not edit `cmd/` files directly** — changes will be overwritten on the next regeneration.

When `openapi.yaml` changes:
1. Run commandspec to regenerate `skylight/cmd/`
2. Reapply the customizations below

### Customizations to Preserve

These files are hand-written and must be restored after any commandspec regeneration:

| File | What to preserve |
|---|---|
| `internal/client/client.go` | Entire file — Config/YAML storage, `Login`, `ResolveToken`, `ResolveFrameID` |
| `internal/output/output.go` | Entire file — table/JSON output, JSON:API flattening |
| `cmd/root.go` | Persistent flags: `--json`, `--no-color`, `--base-url`, `--frame-id`, `--config` |
| `cmd/account_login.go` | YAML token + frame-id save logic |

---

## Python MCP (`skylight_mcp/`)

### Structure

- `client.py` — `SkylightClient`: API calls, auth, frame resolution, name-to-ID resolvers with caching; module-level `login()` / `refresh()`
- `server.py` — local server: `@mcp.tool()` definitions, thin wrappers, one per operation
- `config.py` — `Settings` dataclass, TOML config, env var overrides
- `cli.py` — `skylight-mcp` CLI: setup, run, install/uninstall LaunchAgent
- `remote.py` — hosted server (FastMCP Cloud / Horizon, entrypoint `skylight_remote.py:mcp`): task-shaped tools, per-user Skylight sign-in
- `oauth.py` — `SkylightOAuthProvider`: stateless OAuth server whose login page signs in to Skylight; Skylight tokens are sealed inside the MCP tokens
- `tasks.py` — task-shaped operations used by `remote.py` (names instead of IDs, compact results)

### Architecture

Two-layer pattern:
1. **Client** (`SkylightClient`): handles API calls, auth, frame resolution, name-to-ID resolvers with caching
2. **Server** (`server.py`): thin `@mcp.tool()` wrappers that instantiate a fresh `_client()` per call

### Auth Flow

`email/password` → web login (`/auth/session`) → `/oauth/authorize` with PKCE → `POST /oauth/token` → `Authorization: Bearer <access_token>`. Access tokens last 24h; refresh tokens rotate (each refresh revokes the one used). See `API_REFERENCE.md`.

### Hosted server

Deployed on Prefect Horizon (FastMCP Cloud) as `skylight-mcp`: entrypoint `skylight_remote.py:mcp`, dependencies `pyproject.toml`, auth mode **passthrough**, secrets `SKYLIGHT_MCP_SECRET` and `SKYLIGHT_MCP_BASE_URL`. Run `python -m pytest tests` before deploying.

### Key Conventions

- `frame_id` is always the last parameter and optional — auto-resolved via `resolve_frame_id()`
- Resolver pattern: `resolve_X_id(frame_id, id, name)` for name-to-ID lookups with caching
- Response parsing handles both `{data: [...]}` and raw list responses
- Client methods return raw API response dicts

### Config

- Config file: `~/Library/Application Support/skylight-mcp/config.toml`
- Env var overrides: `SKYLIGHT_EMAIL`, `SKYLIGHT_PASSWORD`, `SKYLIGHT_FRAME_ID`, `SKYLIGHT_PORT`
- Token cache: `~/Library/Application Support/skylight-mcp/.skylight_token.json`

---

## API Reference

See `API_REFERENCE.md` for endpoint details and request/response examples.

---

# Validation

End-to-end validation procedures. Run the relevant section after making changes.

---

## Go CLI

After changes to `skylight/`, verify the binary builds and authenticates:

```bash
cd skylight && go build -o skylight . && echo "build ok"
```

Smoke test (requires `~/.config/skylight/config.yaml` with a saved token):

```bash
./skylight frames listFrames
./skylight lists listLists
```

If no config exists, authenticate first:

```bash
./skylight account login --email "$SKYLIGHT_EMAIL" --password "$SKYLIGHT_PASSWORD"
```

---

## OpenAPI → commandspec Regeneration

After editing `openapi.yaml` and running commandspec to regenerate `skylight/cmd/`:

1. Verify the following files still contain their hand-written customizations (see Customizations to Preserve above):
   - `skylight/internal/client/client.go`
   - `skylight/internal/output/output.go`
   - `skylight/cmd/root.go` (persistent flags)
   - `skylight/cmd/account_login.go` (YAML token save)

2. Rebuild and run the CLI smoke test above.

---

## Python MCP Server

After changes to `skylight_mcp/`, run a client smoke test:

```bash
python - <<'PY'
from skylight_mcp.client import SkylightClient
from skylight_mcp.config import get_settings, token_cache_path

settings = get_settings()
client = SkylightClient(
    email=settings.skylight_email,
    password=settings.skylight_password,
    token_cache_path=token_cache_path(),
    default_frame_id=settings.skylight_frame_id,
)
frames = client.get_frames()
print("frames:", frames)
print("count:", len(frames) if isinstance(frames, list) else "n/a")
PY
```

Then verify the server starts:

```bash
skylight-mcp run
```

**Notes:**
- `SKYLIGHT_EMAIL` and `SKYLIGHT_PASSWORD` may be available as env vars or in a local `.env` file.
- If DNS resolution fails for `api.ourskylight.com`, the client should fall back to `app.ourskylight.com`.
- If auth fails, verify the login payload (flat `email`/`password`) and JSON:API response parsing.
