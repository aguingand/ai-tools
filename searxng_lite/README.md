# searxng-lite

A token-efficient web search and page-reading MCP server for local LLMs, backed by a self-hosted [SearXNG](https://github.com/searxng/searxng).

It is built for small context windows: a search costs about 350 tokens instead of about 7,000 for raw SearXNG JSON. A page read returns only the passages relevant to a question, under a hard character cap.

## Tools

| Tool | What it returns | Typical cost |
|------|-----------------|--------------|
| `web_search(query, max_results=5, time_range?, categories?)` | Numbered title / URL / short snippet. Duplicate URLs and copied snippets are removed, with at most 2 results per domain. SearXNG direct answers are included when available. | ~300–400 tokens |
| `read_page(url, question?, max_chars=4000, start=0)` | Main text of a page or PDF. With `question`, it returns the most relevant passages in page order with their section headings. Without `question`, it reads in order with paging. | ≤ ~1,000 tokens |

Every result ends with a budget line such as `[2026-12-06 · searches 2/8 · page reads 1/6]`. When a limit is reached, the tool tells the model to answer with what it has. Counters reset after 10 idle minutes.

### How read_page picks passages

1. Extraction: [trafilatura](https://trafilatura.readthedocs.io/) produces markdown in precision mode. If that yields too little, it falls back to recall mode, then to baseline extraction. PDFs go through pypdf. Footnote markers such as `[12]` are stripped.
2. Chunking: the text is split into ~800-character chunks. Chunks never cross a heading, and each keeps its heading path (`Guide > Memory`).
3. Ranking: BM25 and [bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5) cosine similarity (ONNX on CPU via fastembed, ~130 MB, no GPU) are fused with reciprocal rank fusion. The first chunk gets a small bonus.
4. Selection: chunks are picked greedily under the budget and returned in page order with `[…]` gap markers. If nothing matches, it says so and reads the page from the top.

Pages that fit the budget are returned whole. Downloads are cached in memory (LRU, 30 min), so paging and follow-up questions do not refetch.

## Requirements

- [uv](https://docs.astral.sh/uv/) (Python 3.12 is installed automatically)
- A SearXNG instance with the JSON format enabled (`search.formats: [html, json]` in `settings.yml`), by default at `http://localhost:8888`

## Run

```powershell
uv sync
uv run searxng_lite.py          # stdio MCP server
uv run pytest                   # offline tests
```

The first start downloads the embedding model to `%LOCALAPPDATA%\searxng_lite\models`.

## LM Studio (`~/.lmstudio/mcp.json`)

```json
{
  "mcpServers": {
    "searxng": {
      "command": "uv",
      "args": ["run", "--project", "C:\\Users\\you\\code\\ai-tools\\searxng_lite",
               "C:\\Users\\you\\code\\ai-tools\\searxng_lite\\searxng_lite.py"],
      "env": { "SEARXNG_URL": "http://localhost:8888" }
    }
  }
}
```

Use the full path to `uv.exe` if uv is not on LM Studio's PATH. See [SYSTEM_PROMPT.md](SYSTEM_PROMPT.md) for a system prompt that keeps the model from wasting calls.

## Configuration (environment variables)

| Variable | Default | Meaning |
|----------|---------|---------|
| `SEARXNG_URL` | `http://localhost:8888` | SearXNG base URL |
| `RESULTS_DEFAULT` / `RESULTS_MAX` | 5 / 10 | Results per search |
| `SNIPPET_CHARS` | 180 | Snippet length (cut at a sentence or word boundary) |
| `MAX_PER_DOMAIN` | 2 | Results allowed from one domain |
| `PAGE_CHARS` / `PAGE_CHARS_MAX` | 4000 / 10000 | Default and maximum `read_page` size |
| `MAX_SEARCHES` / `MAX_READS` | 8 / 6 | Per-session call budget |
| `BUDGET_ENFORCE` | 1 | `0` = only report the budget, never refuse |
| `BUDGET_IDLE_RESET_SECONDS` | 600 | Idle time that starts a new session |
| `RANKING` | `hybrid` | `bm25` skips the embedding model (no numpy/onnxruntime load) |
| `EMBED_MODEL` | `BAAI/bge-small-en-v1.5` | Any fastembed text model |
| `CACHE_SIZE` / `CACHE_TTL_SECONDS` | 32 / 1800 | Page cache |
| `USER_AGENT` | `searxng-lite/0.2 (...)` | An honest UA; some sites (e.g. Wikipedia) throttle fake browser UAs |
| `MODELS_DIR` | `%LOCALAPPDATA%\searxng_lite\models` | Embedding model cache |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` | unset | Credentials of an approved Reddit "script" app. When set, `read_page` reads Reddit threads through the official API. Without them, Reddit URLs are refused at once. |
| `REDDIT_USERNAME` | unset | Your Reddit username, sent in the API user agent as Reddit requires |

### Reddit

Reddit blocks automated clients on www.reddit.com, old.reddit.com and `.json`, so threads can only be read through the official API. Since November 2025, new API apps need Reddit's approval under its Responsible Builder Policy:

1. Request Data API access from Reddit, and once approved, create a **script** app at <https://www.reddit.com/prefs/apps>.
2. Store the credentials as user environment variables. They never go in a config file:
   ```powershell
   setx REDDIT_CLIENT_ID "..."
   setx REDDIT_CLIENT_SECRET "..."
   setx REDDIT_USERNAME "your_reddit_name"
   ```
3. Restart LM Studio or opencode so they pick up the new variables.

A thread comes back as the post, then comments ranked by score, with `↳` marking replies. It then goes through the same passage selection as any other page. Links to a subreddit or user page are refused: only `/comments/...` links can be read.
| `FLARESOLVERR_URL` | (empty) | FlareSolverr base URL (e.g. `http://localhost:8191/v1`); when set, pages blocked with 401/403/503 are retried through its headless browser |
| `FLARESOLVERR_TIMEOUT_SECONDS` | 60 | Max time FlareSolverr spends solving a Cloudflare challenge |

## Notes

- Some sites block non-browser clients (HTTP 403). With `FLARESOLVERR_URL` set, those pages are retried through FlareSolverr (run via docker compose in `../searxng`); without it, the tool reports the error in one line and the model moves on to another result. PDFs behind Cloudflare may extract poorly through this path.
- On Windows, native libraries are loaded on the main thread before the server starts serving. Loading DLLs in a background thread while a request opens the Windows certificate store deadlocks.
- Keep stderr quiet. Hugging Face progress bars are disabled, so an MCP client that does not drain stderr cannot block on them.
