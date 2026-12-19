"""searxng-lite: token-efficient web search + page reading MCP server for local LLMs.

Tools
- web_search: SearXNG results trimmed to title / URL / short snippet, deduplicated
  (same URL, max N per domain, near-identical snippets).
- read_page: main-text extraction (trafilatura, with fallbacks and PDF support).
  Given a question, returns only the most relevant passages (hybrid BM25 +
  bge-small embedding ranking fused with RRF), in page order, under a hard cap.

Every result ends with a budget line ("searches 2/8 · page reads 1/6") so the
model knows how much it has used; limits are enforced server-side and reset
after a few idle minutes (the server cannot see when a chat ends).

Configuration is via environment variables (see README.md).
"""
from __future__ import annotations

import io
import json
import math
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import date
from typing import Callable

# Keep stderr quiet: an MCP client that does not drain stderr can block on progress bars.
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("TQDM_DISABLE", "1")
warnings.filterwarnings("ignore", module="huggingface_hub")
warnings.filterwarnings("ignore", module="fastembed")

import trafilatura  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

# One TLS context, built at startup: loading Windows store certs per request is slow and
# must not race with DLL loads in other threads.
SSL_CONTEXT = ssl.create_default_context()


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


SEARXNG_URL = os.environ.get("SEARXNG_URL", "http://localhost:8888").rstrip("/")
RESULTS_DEFAULT = _env_int("RESULTS_DEFAULT", 5)
RESULTS_MAX = _env_int("RESULTS_MAX", 10)
SNIPPET_CHARS = _env_int("SNIPPET_CHARS", 180)
MAX_PER_DOMAIN = _env_int("MAX_PER_DOMAIN", 2)
PAGE_CHARS = _env_int("PAGE_CHARS", 4000)
PAGE_CHARS_MAX = _env_int("PAGE_CHARS_MAX", 10000)
MAX_SEARCHES = _env_int("MAX_SEARCHES", 8)
MAX_READS = _env_int("MAX_READS", 6)
BUDGET_ENFORCE = os.environ.get("BUDGET_ENFORCE", "1") != "0"
BUDGET_IDLE_RESET = _env_int("BUDGET_IDLE_RESET_SECONDS", 600)
RANKING = os.environ.get("RANKING", "hybrid").lower()          # "hybrid" or "bm25"
EMBED_MODEL = os.environ.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
CACHE_SIZE = _env_int("CACHE_SIZE", 32)
CACHE_TTL = _env_int("CACHE_TTL_SECONDS", 1800)
MAX_DOWNLOAD = 8 * 1024 * 1024
# Honest, identifiable user agent (Wikipedia and others ask automated tools for this).
USER_AGENT = os.environ.get("USER_AGENT", "searxng-lite/0.2 (personal local research tool; python-urllib)")
MODELS_DIR = os.environ.get(
    "MODELS_DIR",
    os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/.cache"), "searxng_lite", "models"),
)
# Optional FlareSolverr (headless browser) for Cloudflare-protected pages, e.g. http://localhost:8191/v1
FLARESOLVERR_URL = os.environ.get("FLARESOLVERR_URL", "").rstrip("/")
FS_TIMEOUT_MS = _env_int("FLARESOLVERR_TIMEOUT_SECONDS", 60) * 1000

mcp = FastMCP("searxng-lite")


def _log(msg: str) -> None:
    print(f"[searxng-lite] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- budget

BUDGET_REFUSAL = ("Tool budget used up: this is a limit of this tool, not a SearXNG, quota or network error. "
                  "Do not call web_search or read_page again, and do not fetch pages another way: "
                  "answer now with what you have, and say what you could not verify.")


def budget_refusal() -> str:
    return f"{BUDGET_REFUSAL} {BUDGET.line()}"


class Budget:
    """Per-session call counters. A 'session' ends after BUDGET_IDLE_RESET idle seconds."""

    def __init__(self, max_searches: int, max_reads: int, idle_reset: float, enforce: bool,
                 clock: Callable[[], float] = time.monotonic):
        self.max = {"search": max_searches, "read": max_reads}
        self.idle_reset, self.enforce, self.clock = idle_reset, enforce, clock
        self.used = {"search": 0, "read": 0}
        self.last = clock()
        self.lock = threading.Lock()

    def use(self, kind: str) -> bool:
        """Count one call of `kind`; return False if the limit is already reached."""
        with self.lock:
            now = self.clock()
            if now - self.last > self.idle_reset:
                self.used = {"search": 0, "read": 0}
            self.last = now
            if self.enforce and self.used[kind] >= self.max[kind]:
                return False
            self.used[kind] += 1
            return True

    def line(self) -> str:
        s, r = self.used["search"], self.used["read"]
        if not self.enforce:                       # report-only mode: counts, no limits
            return f"[{date.today().isoformat()} · searches {s} · page reads {r}]"
        text = f"[{date.today().isoformat()} · searches {s}/{self.max['search']} · page reads {r}/{self.max['read']}"
        if s >= self.max["search"] or r >= self.max["read"]:
            text += " · limit reached: answer now with what you have"
        return text + "]"


BUDGET = Budget(MAX_SEARCHES, MAX_READS, BUDGET_IDLE_RESET, BUDGET_ENFORCE)


# --------------------------------------------------------------------------- search

_TRACKING = re.compile(r"^(utm_|fbclid$|gclid$|mc_|ref$|ref_src$|igshid$)")


_REDDIT_POST_RE = re.compile(r"/comments/([a-z0-9]+)", re.I)


def _is_reddit(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").removeprefix("www.")
    return host == "reddit.com" or host.endswith(".reddit.com")


def unreadable_reason(url: str) -> str | None:
    if _is_reddit(url):
        # Threads are read through the PullPush archive; subreddit/user pages have no route.
        if not _REDDIT_POST_RE.search(urllib.parse.urlsplit(url).path):
            return "Reddit blocks automated clients; only thread links (/comments/<id>) can be read"
    return None


def clean_url(url: str) -> str:
    """Drop fragments and tracking parameters."""
    p = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not _TRACKING.match(k)]
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, urllib.parse.urlencode(q), ""))


def url_key(url: str) -> str:
    """Normalised key used to detect duplicate URLs."""
    p = urllib.parse.urlsplit(clean_url(url))
    host = p.netloc.lower().removeprefix("www.")
    return f"{host}{p.path.rstrip('/')}?{p.query}"


def domain(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc.lower().removeprefix("www.")


def clip(text: str, limit: int) -> str:
    """Collapse whitespace and cut at a sentence end (or word) within `limit` chars."""
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if end >= limit * 0.5:
        return cut[: end + 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit * 0.5 else cut).rstrip(",;:") + "…"


def _word_set(s: str) -> set[str]:
    return set(re.findall(r"\w+", s.lower()))


def dedupe(results: list[dict], n: int, max_per_domain: int = MAX_PER_DOMAIN,
           snippet_chars: int = SNIPPET_CHARS) -> list[dict]:
    """Keep the first `n` results that are not duplicates (URL, domain quota, near-identical snippet)."""
    seen_urls: set[str] = set()
    per_domain: Counter[str] = Counter()
    snippets: list[set[str]] = []
    out = []
    for r in results:
        url = r.get("url") or ""
        if not url.startswith(("http://", "https://")):
            continue
        key, dom = url_key(url), domain(url)
        if key in seen_urls or per_domain[dom] >= max_per_domain:
            continue
        snip = clip(r.get("content") or "", snippet_chars)
        words = _word_set(snip)
        if words and any(len(words & s) / max(1, len(words | s)) > 0.8 for s in snippets):
            continue
        seen_urls.add(key)
        per_domain[dom] += 1
        snippets.append(words)
        out.append({"title": " ".join((r.get("title") or "").split()), "url": clean_url(url),
                    "snippet": snip, "date": str(r.get("publishedDate") or "")[:10]})
        if len(out) >= n:
            break
    return out


@mcp.tool()
def web_search(query: str, max_results: int = RESULTS_DEFAULT, time_range: str | None = None,
               categories: str | None = None) -> str:
    """Search the web. Returns a short numbered list: title, URL, snippet.
    Snippets often already contain the answer; only read pages when you need detail.

    Args:
        query: Short, specific search terms.
        max_results: Number of results (1-10, default 5).
        time_range: Optional recency filter: "day", "week", "month" or "year".
        categories: Optional SearXNG category: "general", "news", "it", "science".
    """
    if not BUDGET.use("search"):
        return budget_refusal()
    n = max(1, min(int(max_results), RESULTS_MAX))
    params = {"q": query, "format": "json"}
    if time_range in ("day", "week", "month", "year"):
        params["time_range"] = time_range
    if categories:
        params["categories"] = categories
    try:
        with urllib.request.urlopen(f"{SEARXNG_URL}/search?{urllib.parse.urlencode(params)}", timeout=30, context=SSL_CONTEXT) as resp:
            data = json.load(resp)
    except Exception as e:  # noqa: BLE001
        return f"Search failed: {e}. {BUDGET.line()}"

    results = dedupe(data.get("results", []), n)
    if not results:
        return f'No results for "{query}". {BUDGET.line()}'
    lines = []
    answers = [a for a in data.get("answers", []) if isinstance(a, str)]
    if answers:
        lines.append("Direct answer: " + clip(answers[0], 300))
    for i, r in enumerate(results, 1):
        head = f"{i}. {r['title']}" + (f" ({r['date']})" if r["date"] else "")
        lines.append(f"{head}\n   {r['url']}\n   {r['snippet']}")
    lines.append(BUDGET.line())
    return "\n".join(lines)


# --------------------------------------------------------------------------- extraction

_CACHE: "OrderedDict[str, tuple[float, str, str, str]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()


def _flaresolverr_get(url: str) -> tuple[bytes, str, str]:
    """Fetch a Cloudflare-protected page through FlareSolverr's headless browser.

    Returns the same (raw, content-type, charset) shape as _download; the solved HTML
    comes back in solution.response, so downstream extraction is unchanged.
    """
    payload = json.dumps({"cmd": "request.get", "url": url, "maxTimeout": FS_TIMEOUT_MS}).encode()
    req = urllib.request.Request(FLARESOLVERR_URL, data=payload,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=FS_TIMEOUT_MS / 1000 + 15, context=SSL_CONTEXT) as resp:
        out = json.loads(resp.read())
    sol = out.get("solution") or {}
    if sol.get("status", 200) >= 400:
        raise RuntimeError(f"FlareSolverr: HTTP {sol.get('status')} ({out.get('message', '')})")
    ctype = (sol.get("headers", {}).get("content-type") or "text/html").lower()
    return sol["response"][:MAX_DOWNLOAD].encode("utf-8"), ctype, "utf-8"


def _download(url: str) -> tuple[bytes, str, str]:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.8"})
        with urllib.request.urlopen(req, timeout=25, context=SSL_CONTEXT) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            raw = resp.read(MAX_DOWNLOAD)
            charset = resp.headers.get_content_charset() or "utf-8"
        return raw, ctype, charset
    except urllib.error.HTTPError as e:
        if FLARESOLVERR_URL and e.code in (401, 403, 503):
            _log(f"{url} blocked ({e.code}), retrying via FlareSolverr")
            return _flaresolverr_get(url)
        raise


def _pdf_text(raw: bytes) -> str:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(raw))
    pages = [(p.extract_text() or "").strip() for p in reader.pages[:60]]
    return "\n\n".join(p for p in pages if p)


_CITE_RE = re.compile(r"<sup>.*?</sup>|\\?\[(?:\d+|citation needed|edit)\\?\]", re.I)


def strip_noise(text: str) -> str:
    """Drop footnote markers like <sup>[29]</sup>, [12], [citation needed]: pure token cost."""
    text = _CITE_RE.sub("", text)
    return re.sub(r"[ \t]+\n", "\n", text).strip()


def extract_html(html: str, url: str) -> tuple[str, str, str]:
    """Return (title, date, markdown text) with fallbacks for thin extractions."""
    common = dict(url=url, output_format="markdown", include_comments=False, include_tables=True, include_links=False)
    text = trafilatura.extract(html, favor_precision=True, **common) or ""
    if len(text) < 200:
        recall = trafilatura.extract(html, favor_recall=True, **common) or ""
        if len(recall) > len(text):
            text = recall
    if len(text) < 200:
        try:
            _, base, _ = trafilatura.baseline(html)
            if base and len(base) > len(text):
                text = base
        except Exception:  # noqa: BLE001
            pass
    meta = trafilatura.extract_metadata(html, default_url=url)
    title = (meta.title or "").strip() if meta else ""
    when = (meta.date or "") if meta else ""
    return title, when, strip_noise(text)


# --------------------------------------------------------------------------- reddit (PullPush archive)

_PULLPUSH = "https://api.pullpush.io"


def _pullpush_get(path: str, params: dict) -> list[dict]:
    """Query the PullPush archive of Reddit. Community-run and slow at times, so retry once."""
    url = f"{_PULLPUSH}{path}?{urllib.parse.urlencode(params)}"
    for attempt in (1, 2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30, context=SSL_CONTEXT) as resp:
                return json.load(resp).get("data", [])
        except Exception as e:  # noqa: BLE001 - flaky host: one retry before giving up
            if attempt == 2:
                raise
            _log(f"PullPush {path} failed ({e}), retrying")


def _as_int(value) -> int:
    """PullPush returns numbers as strings ('90'); tolerate real ints too."""
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def format_reddit_thread(post: dict, comments: list[dict]) -> tuple[str, str, str]:
    """Turn a PullPush submission and its flat comment list into (title, date, markdown).

    Comments are rebuilt into reply trees from parent_id ("t3_<post>" for top-level, "t1_<id>"
    for replies), each level sorted by score. Deleted comments are skipped but their replies
    are promoted; orphans whose ancestor is missing appear at the top level.
    """
    pid = str(post.get("id") or "")
    points, total = _as_int(post.get("score")), _as_int(post.get("num_comments"))
    header = f"r/{post.get('subreddit', '')} · {points} points · {total} comments"
    if len(comments) < total:
        header += f" (top {len(comments)} shown)"
    when = date.fromtimestamp(_as_int(post.get("created_utc"))).isoformat() if post.get("created_utc") else ""
    lines = [header]
    if post.get("selftext"):
        lines.append(str(post["selftext"]).strip())
    elif str(post.get("is_self")).lower() not in ("true", "1") and post.get("url"):
        lines.append(f"Link: {post['url']}")
    lines.append("## Comments")

    kids: dict[str, list[dict]] = {}
    known = {str(c.get("id")) for c in comments} | {pid}
    for c in comments:
        parent = str(c.get("parent_id") or "")
        if not parent.startswith(("t1_", "t3_")) or parent[3:] not in known:
            parent = f"t3_{pid}"                      # unknown ancestor: show at the top level
        kids.setdefault(parent, []).append(c)

    def walk(parent_key: str, depth: int) -> None:
        for c in sorted(kids.get(parent_key, []), key=lambda x: _as_int(x.get("score")), reverse=True):
            body = " ".join((c.get("body") or "").split())
            if body not in ("", "[deleted]", "[removed]"):
                lines.append(f"{'↳ ' * depth}u/{c.get('author', '?')} ({_as_int(c.get('score'))} points): {body}")
                walk(f"t1_{c.get('id')}", depth + 1)
            else:                                     # keep the replies, drop the comment itself
                walk(f"t1_{c.get('id')}", depth)

    walk(f"t3_{pid}", 0)
    return str(post.get("title") or ""), when, "\n\n".join(lines)


def reddit_thread(url: str) -> tuple[str, str, str]:
    m = _REDDIT_POST_RE.search(urllib.parse.urlsplit(url).path)
    if not m:
        raise ValueError("only Reddit thread links (/comments/...) can be read")
    pid = m.group(1)
    posts = _pullpush_get("/reddit/search/submission/", {"ids": pid})
    if not posts:
        raise ValueError(f"thread {pid} is not in the PullPush archive (it may be too new)")
    comments = _pullpush_get("/reddit/search/comment/", {"link_id": pid, "size": 100})
    return format_reddit_thread(posts[0], comments)


def get_page(url: str) -> tuple[str, str, str]:
    """Download + extract a page, with an LRU cache (re-reading with a new question is free)."""
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(url)
        if hit and now - hit[0] < CACHE_TTL:
            _CACHE.move_to_end(url)
            return hit[1], hit[2], hit[3]
    if _is_reddit(url):
        title, when, text = reddit_thread(url)
        raw, ctype = b"", "reddit"
    else:
        raw, ctype, charset = _download(url)
    if ctype == "reddit":
        pass                                          # already formatted above; cached like any page
    elif "pdf" in ctype or raw[:5] == b"%PDF-":
        title, when, text = "", "", _pdf_text(raw)
    elif ctype and not any(t in ctype for t in ("html", "xml", "text")):
        raise ValueError(f"unsupported content type: {ctype}")
    else:
        title, when, text = extract_html(raw.decode(charset, errors="replace"), url)
    with _CACHE_LOCK:
        _CACHE[url] = (now, title, when, text)
        _CACHE.move_to_end(url)
        while len(_CACHE) > CACHE_SIZE:
            _CACHE.popitem(last=False)
    return title, when, text


# --------------------------------------------------------------------------- chunking

@dataclass
class Chunk:
    heading: str   # heading path, e.g. "Architecture > Routing"
    body: str


_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


def chunk_text(text: str, target: int = 800, hard_max: int = 1200) -> list[Chunk]:
    """Split markdown into ~`target`-char chunks that never cross a heading and never exceed `hard_max`."""
    chunks: list[Chunk] = []
    stack: list[tuple[int, str]] = []
    cur: list[str] = []

    def path() -> str:
        return " > ".join(t for _, t in stack)

    def flush() -> None:
        if cur:
            chunks.append(Chunk(path(), "\n\n".join(cur)))
            cur.clear()

    def add(par: str) -> None:
        size = sum(len(p) + 2 for p in cur)
        if cur and size + len(par) > target:
            flush()
        cur.append(par)

    for block in re.split(r"\n\s*\n", text):
        block = block.strip()
        if not block:
            continue
        lines = block.split("\n")
        m = _HEADING.match(lines[0])
        if m:
            flush()
            level = len(m.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, m.group(2).strip("*_ ")))
            block = "\n".join(lines[1:]).strip()
            if not block:
                continue
        if len(block) <= hard_max:
            add(block)
            continue
        piece = ""
        for sent in re.split(r"(?<=[.!?])\s+|\n", block):
            while len(sent) > hard_max:
                if piece:
                    add(piece.strip())
                    piece = ""
                add(sent[:hard_max])
                sent = sent[hard_max:]
            if piece and len(piece) + len(sent) + 1 > target:
                add(piece.strip())
                piece = ""
            piece += sent + " "
        if piece.strip():
            add(piece.strip())
    flush()
    return chunks


# --------------------------------------------------------------------------- ranking

_STOPWORDS = set("""a an and are as at be been but by can could did do does for from had has have how i if in
into is it its of on or our so than that the their them then there these they this those to was were what when
where which who why will with would you your about after all also any before between both each more most no not
only other over same some such very""".split())
_WORD = re.compile(r"[\w][\w.\-]*\w|\w", re.UNICODE)


def tokens(s: str) -> list[str]:
    return [w for w in (m.lower() for m in _WORD.findall(s)) if w not in _STOPWORDS]


def bm25(docs: list[str], query: str, k1: float = 1.5, b: float = 0.75) -> list[float]:
    q = list(dict.fromkeys(tokens(query)))
    toks = [tokens(d) for d in docs]
    n = len(toks)
    avgdl = (sum(map(len, toks)) / n) if n else 1.0
    df = Counter(t for d in toks for t in set(d))
    scores = []
    for d in toks:
        tf = Counter(d)
        s = 0.0
        for t in q:
            if t in tf:
                idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
                s += idf * tf[t] * (k1 + 1) / (tf[t] + k1 * (1 - b + b * len(d) / (avgdl or 1)))
        scores.append(s)
    return scores


_EMBEDDER = None
_EMBED_LOCK = threading.Lock()
_EMBED_ERROR: str | None = None


def _get_embedder():
    global _EMBEDDER, _EMBED_ERROR
    if RANKING != "hybrid" or _EMBED_ERROR:
        return None
    with _EMBED_LOCK:
        if _EMBEDDER is None and not _EMBED_ERROR:
            try:
                from fastembed import TextEmbedding
                os.makedirs(MODELS_DIR, exist_ok=True)
                _EMBEDDER = TextEmbedding(EMBED_MODEL, cache_dir=MODELS_DIR)
                _log(f"embedding model ready: {EMBED_MODEL}")
            except Exception as e:  # noqa: BLE001
                _EMBED_ERROR = str(e)
                _log(f"embedding disabled, using BM25 only: {e}")
    return _EMBEDDER


def embed_similarity(query: str, docs: list[str]) -> list[float] | None:
    """Cosine similarity of each doc to the query, or None if embeddings are unavailable."""
    model = _get_embedder()
    if model is None or not docs:
        return None
    import numpy as np
    prefix = "Represent this sentence for searching relevant passages: " if "bge" in EMBED_MODEL.lower() else ""
    q = np.asarray(list(model.embed([prefix + query]))[0])
    d = np.asarray(list(model.embed(docs, batch_size=32)))
    q /= np.linalg.norm(q) or 1.0
    d /= np.linalg.norm(d, axis=1, keepdims=True).clip(min=1e-9)
    return (d @ q).tolist()


def rrf(*score_lists: list[float], k: int = 60) -> list[float]:
    """Reciprocal rank fusion of several score lists (higher score = better)."""
    fused = [0.0] * len(score_lists[0])
    for scores in score_lists:
        for rank, i in enumerate(sorted(range(len(scores)), key=lambda j: scores[j], reverse=True)):
            fused[i] += 1.0 / (k + rank + 1)
    return fused


def select_passages(chunks: list[Chunk], question: str, budget: int,
                    similarity: Callable[[str, list[str]], list[float] | None] = embed_similarity
                    ) -> tuple[str, int, str] | None:
    """Pick the most relevant chunks within `budget` chars and return (text, count, method) in page order.

    Returns None when nothing on the page plausibly matches the question.
    """
    if not chunks:
        return None
    docs = [f"{c.heading}\n{c.body}" if c.heading else c.body for c in chunks]
    lex = bm25(docs, question)
    sem = similarity(question, docs)
    if sem is not None:
        if not any(lex) and max(sem) < 0.6:
            return None
        fused, method = rrf(lex, sem), "hybrid"
    else:
        if not any(lex):
            return None
        fused, method = lex, "bm25"
    fused[0] += max(fused) * 0.15          # the lead paragraph usually summarises the page

    chosen, used = [], 0
    for i in sorted(range(len(chunks)), key=lambda j: fused[j], reverse=True):
        cost = len(chunks[i].body) + len(chunks[i].heading) + 8
        if used + cost > budget:
            continue
        chosen.append(i)
        used += cost
    if not chosen:
        return None
    chosen.sort()
    out, prev, last_heading = [], -1, None
    for i in chosen:
        if prev != -1 and i != prev + 1:
            out.append("[…]")
        if chunks[i].heading and chunks[i].heading != last_heading:
            out.append(f"## {chunks[i].heading}")
            last_heading = chunks[i].heading
        out.append(chunks[i].body)
        prev = i
    return "\n\n".join(out), len(chosen), method


# --------------------------------------------------------------------------- read_page tool

@mcp.tool()
def read_page(url: str, question: str | None = None, max_chars: int = PAGE_CHARS, start: int = 0) -> str:
    """Read a web page's main text (no menus or ads). Pass `question` to get only
    the passages that answer it, which is much cheaper than reading the whole page.

    Args:
        url: Page URL (http/https). PDFs are supported.
        question: What you want to find on this page. Strongly recommended.
        max_chars: Size of the returned text (default 4000, max 10000).
        start: Offset to continue reading in page order (only without question).
    """
    if not url.startswith(("http://", "https://")):
        return "Invalid URL: must start with http:// or https://"
    if reason := unreadable_reason(url):            # answer instantly, without spending a page read
        return (f"Cannot read this page: {reason}. Use the search snippet for it, or read another source. "
                f"{BUDGET.line()}")
    if not BUDGET.use("read"):
        return budget_refusal()
    max_chars = max(500, min(int(max_chars), PAGE_CHARS_MAX))
    start = max(0, int(start))
    try:
        title, when, text = get_page(url)
    except Exception as e:  # noqa: BLE001
        return f"Could not read page: {e}. {BUDGET.line()}"
    if not text:
        return f"No readable text on this page (it may need JavaScript or a login). {BUDGET.line()}"

    total = len(text)
    header = (f"# {title}" if title else f"# {url}") + (f" ({when})" if when else "") + f"\n{url}\n\n"

    if question and question.strip() and start == 0:
        if total <= max_chars:
            return f"{header}{text}\n\n[Whole page, {total} chars.] {BUDGET.line()}"
        chunks = chunk_text(text)
        picked = select_passages(chunks, question, max_chars)
        if picked:
            body, n, method = picked
            return (f"{header}{body}\n\n[{n} of {len(chunks)} passages most relevant to the question "
                    f"({len(body)} of {total} chars, {method}). For the page in order, call read_page "
                    f"without question.] {BUDGET.line()}")
        note = "[No passage clearly matches the question; showing the start of the page.]\n\n"
    else:
        note = ""

    chunk = text[start:start + max_chars]
    if not chunk:
        return f"Nothing left to read: the page has {total} chars. {BUDGET.line()}"
    end = start + len(chunk)
    tail = (f"[Chars {start}-{end} of {total}. More: read_page with start={end}.]" if end < total
            else f"[End of page, {total} chars.]")
    return f"{header}{note}{chunk}\n\n{tail} {BUDGET.line()}"


def main() -> None:
    if RANKING == "hybrid":
        # Load native libraries (numpy, onnxruntime) on the main thread before serving. Loading
        # DLLs in a background thread while a request opens the Windows certificate store can
        # deadlock on the OS loader lock. Only the model load itself runs in the background.
        try:
            import numpy  # noqa: F401
            import fastembed  # noqa: F401
        except Exception as e:  # noqa: BLE001
            _log(f"fastembed unavailable: {e}")
        threading.Thread(target=_get_embedder, daemon=True).start()
    mcp.run()


if __name__ == "__main__":
    main()
