# Race Watcher — Implementation Plan

Periodically scrape configured race listing sites via GitHub Actions, store all items in a JSON file committed to the repository, and notify a Discord channel whenever a race is added or its registration state changes.

## Target Site Discovery (`sporkrono.fr`)

Inspecting `https://sporkrono.fr/courses/?localisation=68&localisation=67` shows that it is a Next.js app whose HTML shell is prerendered **without** the race cards. The frontend fetches race data client-side from a GraphQL API:

- **Endpoint**: `https://api.sporkrono.fr/graphql` (`POST`, JSON body, no authentication required)
- **Operation**: `FilterRaces` (`races` query)
- **Key arguments**:
  - `department_list: ["68", "67"]`
  - `excludePast: true`
  - `itemsPerPage` & `page` (paginated via `paginationInfo.lastPage`; currently 158 upcoming races across 2 pages at `itemsPerPage: 100`)
  - `order: [{dateStart: "ASC"}, {name: "ASC"}]`
- **Available fields on `races.collection`**:
  - `id`: stable unique ID (e.g., `"/races/01JC2PYZ6MQE5YP8AFRQ1BKVZ7"`)
  - `urlIdSEO`: numeric ID used in Sporkrono URLs (`https://sporkrono.fr/courses/<urlIdSEO>/<slug(name)>`)
  - `name`: race title
  - `dateStart`: ISO 8601 date string
  - `img { url }`: thumbnail URL (nullable)
  - `currentStatus`: enum (`ONLINE`, `UPCOMING`, `WAITING_LIST`, `COMPLETE`, `CLOSED`, or `null`)
  - `inscriptionUrl`: registration URL (nullable)
  - `urlWebsite`: organizer website URL (nullable)
  - `recurrence`, `datesUpdatedAutomatically`: flags for tentative recurring dates

Because the GraphQL endpoint returns structured JSON directly, **no headless browser (Playwright/Selenium) is needed**.

## Proposed Directory Structure

Keep `race-watcher/` as a self-contained Python/`uv` subproject (consistent with `searxng_lite/`):

```text
.github/
  workflows/
    race-watcher.yml          # Scheduled & manual GitHub Actions workflow
race-watcher/
  PLAN.md                     # This plan
  pyproject.toml              # Python dependencies & pytest config (uv)
  sites.json                  # Configured list of sites / filters to monitor
  data/
    races.json                # Persisted race state committed by the workflow
  src/
    race_watcher/
      __init__.py
      models.py               # Normalized RaceItem schema & state enum
      diff.py                 # Added / state-changed detection logic
      discord.py              # Discord webhook embed formatter & batch sender
      main.py                 # CLI entrypoint (--init, --dry-run)
      scrapers/
        __init__.py           # Scraper registry by site type
        base.py               # Scraper protocol / base interface
        sporkrono.py          # Sporkrono GraphQL scraper
  tests/
    test_sporkrono.py
    test_diff.py
    test_discord.py
```

## Configuration (`race-watcher/sites.json`)

Each entry defines a monitored source so additional sites or Sporkrono filter presets can be added without changing core logic:

```json
[
  {
    "id": "sporkrono-67-68",
    "type": "sporkrono",
    "departments": ["68", "67"],
    "exclude_past": true
  }
]
```

## Stored JSON Format (`race-watcher/data/races.json`)

Store a deterministically sorted dictionary keyed by `<site_id>:<race_id>` so git diffs stay clean and minimal. Avoid storing per-run `last_checked` timestamps on unchanged items so commits only happen when races actually change.

```json
{
  "sporkrono-67-68:/races/01JC2PYZ6MQE5YP8AFRQ1BKVZ7": {
    "source": "sporkrono-67-68",
    "title": "LA CYCLO10C",
    "date": "2026-04-01T00:00:00+02:00",
    "thumbnail": "https://api.sporkrono.fr/media/01JCFW7P1Q23KMC6RHYH4M8P1J/1bea40e0d6609c8062c7b2637af7591a",
    "state": "inscription en ligne",
    "website_url": "https://lacyclo10c.com/",
    "sporkrono_url": "https://sporkrono.fr/courses/3900717579/la-cyclo10c",
    "inscription_url": "https://in.sporkrono-inscriptions.fr/la-cyclo-10c-2026"
  }
}
```

### State Normalization (`sporkrono`)

- `ONLINE` → `"inscription en ligne"`
- `UPCOMING` → `"inscription à venir"`
- `null` → `"no register link"`
- *(Other statuses in `RaceInscriptionStatusEnum`: `WAITING_LIST`, `COMPLETE`, `CLOSED` — see open decisions below.)*

## Diffing & Discord Notification Flow

1. **Scrape**: Run all enabled scrapers in `sites.json` and collect normalized items.
2. **Bootstrap check**: If `data/races.json` does not exist (or `--init` is passed), write the initial snapshot and exit without spamming Discord with all existing races.
3. **Diff against previous `data/races.json`**:
   - **Added**: key not present previously → emit `"added"` event.
   - **State changed**: key present and `new.state != old.state` → emit `"state_changed"` event with `(old.state, new.state)`.
   - **Removed** (e.g., past races dropped by `excludePast: true`): remove from `races.json` silently without notifying.
4. **Notify Discord**:
   - Read webhook URL from `DISCORD_WEBHOOK_URL` environment variable (stored in GitHub Actions Secrets).
   - Format rich embeds containing: title, formatted date, state / state transition, clickable URL, and `thumbnail.url` when present.
   - Batch embeds up to Discord's limit of 10 embeds per webhook message, handling HTTP `429` (`Retry-After`) if multiple batches are sent.
5. **Persist atomically**:
   - Write `data/races.json` **only after** all Discord notifications succeed. If Discord delivery fails, exit non-zero without updating `races.json` so the next workflow run retries the notifications.

## GitHub Actions Workflow (`.github/workflows/race-watcher.yml`)

- **Triggers**:
  - `schedule`: e.g. `cron: "0 */6 * * *"` (UTC)
  - `workflow_dispatch`: manual run with optional `dry_run` and `init` boolean inputs
- **Permissions**: `contents: write`
- **Steps**:
  1. `actions/checkout@v4`
  2. Install `uv` and sync Python environment (`uv sync --project race-watcher`)
  3. Run `uv run --project race-watcher race-watcher` with `DISCORD_WEBHOOK_URL: ${{ secrets.DISCORD_WEBHOOK_URL }}`
  4. Check `git status --porcelain race-watcher/data/races.json`; if modified, commit with `[skip ci]` and push to `main`.

## Testing Plan

- Unit tests (`pytest`) with mocked HTTP responses (no live network required):
  - `test_sporkrono.py`: pagination across multiple pages, slug generation, status mapping, nullable thumbnail/URL handling.
  - `test_diff.py`: initial bootstrap (no notifications), newly added item, state transition, unchanged item, disappeared past item.
  - `test_discord.py`: embed payload structure, batching >10 embeds, failure propagation before state save.

## Open Decisions Before Implementation

1. **Additional Sporkrono statuses**: Should `WAITING_LIST` (*Liste d'attente*), `COMPLETE` (*Complet*), and `CLOSED` (*Inscriptions closes*) be kept as distinct states or collapsed into `"no register link"`?
2. **Website URL field**: Some races have `urlWebsite: null` (or have `inscriptionUrl` when `currentStatus` is `null`). Should we store `website_url`, `sporkrono_url`, and `inscription_url` separately, or fall back to `sporkrono_url` inside `website_url`?
3. **Polling frequency**: Preferred cron schedule (e.g., every 6 hours, twice daily, or once daily)?
4. **Other sites**: Any other race calendars to support upfront so `sites.json` reflects their requirements?
