"""Offline tests: no network, no embedding model."""
import searxng_lite as sl


# ---------------------------------------------------------------- search helpers

def test_clip_cuts_at_sentence_end():
    text = "First sentence is here. Second sentence is a bit longer and goes past the limit."
    assert sl.clip(text, 40) == "First sentence is here."


def test_clip_cuts_at_word_with_ellipsis():
    out = sl.clip("word " * 50, 30)
    assert out.endswith("…") and len(out) <= 31


def test_clean_url_removes_tracking_and_fragment():
    assert sl.clean_url("https://ex.com/a?utm_source=x&id=3#top") == "https://ex.com/a?id=3"


def test_dedupe_url_domain_and_snippet():
    results = [
        {"url": "https://www.a.com/page/", "title": "A1", "content": "alpha beta gamma delta"},
        {"url": "https://a.com/page?utm_source=x", "title": "A1 dup", "content": "different words here"},
        {"url": "https://a.com/two", "title": "A2", "content": "epsilon zeta eta theta"},
        {"url": "https://a.com/three", "title": "A3", "content": "iota kappa lambda mu"},
        {"url": "https://b.com/x", "title": "B", "content": "alpha beta gamma delta"},
        {"url": "https://c.com/y", "title": "C", "content": "nu xi omicron pi"},
    ]
    out = sl.dedupe(results, n=10, max_per_domain=2)
    titles = [r["title"] for r in out]
    assert titles == ["A1", "A2", "C"]   # URL dup, 3rd a.com, and copied snippet are dropped


def test_dedupe_respects_n():
    results = [{"url": f"https://d{i}.com", "title": str(i), "content": f"unique {i} text"} for i in range(9)]
    assert len(sl.dedupe(results, n=5)) == 5


# ---------------------------------------------------------------- budget

def test_budget_enforces_and_resets_after_idle():
    t = [0.0]
    b = sl.Budget(max_searches=2, max_reads=1, idle_reset=600, enforce=True, clock=lambda: t[0])
    assert b.use("search") and b.use("search")
    assert not b.use("search")
    assert "limit reached" in b.line()
    t[0] = 601.0
    assert b.use("search")          # new session after idle time
    assert "searches 1/2" in b.line()


# ---------------------------------------------------------------- chunking & selection

PAGE = """# Guide

Intro paragraph about the product and what it does for everyone.

## Installation

Download the installer and run it. """ + "Filler sentence about installing things. " * 30 + """

## Memory requirements

The 4-bit model needs about 20 GB of GPU memory. With 16 GB you must offload experts to CPU RAM.

## License

Released under the Apache 2.0 license."""


def test_chunks_keep_heading_path_and_size_limit():
    chunks = sl.chunk_text(PAGE, target=300, hard_max=500)
    assert all(len(c.body) <= 500 for c in chunks)
    mem = [c for c in chunks if "20 GB" in c.body][0]
    assert mem.heading == "Guide > Memory requirements"


def test_select_passages_bm25_finds_answer_in_budget_and_order():
    chunks = sl.chunk_text(PAGE, target=300, hard_max=500)
    text, n, method = sl.select_passages(chunks, "how much GPU memory does the 4-bit model need",
                                         budget=700, similarity=lambda q, d: None)
    assert method == "bm25"
    assert "20 GB" in text
    assert len(text) <= 700 + 100      # headings/markers add a little
    assert text.index("Intro") < text.index("20 GB")   # page order preserved


def test_select_passages_returns_none_when_nothing_matches():
    chunks = sl.chunk_text(PAGE, target=300, hard_max=500)
    assert sl.select_passages(chunks, "zzqx unrelated term", budget=700, similarity=lambda q, d: None) is None


def test_rrf_rewards_agreement():
    fused = sl.rrf([3.0, 2.0, 1.0], [0.1, 0.9, 0.5])
    assert fused.index(max(fused)) == 1   # 2nd in one list, 1st in the other


def test_strip_noise_removes_citation_markers():
    raw = r"Works well in practice.<sup>\[29\]</sup> Also [12] here[citation needed]."
    assert sl.strip_noise(raw) == "Works well in practice. Also  here."


def test_budget_report_only_mode_shows_counts_without_limits():
    b = sl.Budget(max_searches=1, max_reads=1, idle_reset=600, enforce=False, clock=lambda: 0.0)
    assert b.use("search") and b.use("search")      # never refuses
    assert "searches 2 ·" in b.line() and "limit" not in b.line() and "/1" not in b.line()


def test_budget_refusal_says_not_a_quota_and_do_not_retry():
    msg = sl.BUDGET_REFUSAL
    assert "not a SearXNG" in msg and "Do not call" in msg


def test_reddit_thread_links_are_readable_other_pages_are_not():
    assert sl.unreadable_reason("https://www.reddit.com/r/LocalLLaMA/comments/abc/x/") is None
    assert sl.unreadable_reason("https://old.reddit.com/r/x/comments/1/y/") is None
    assert sl.unreadable_reason("https://www.reddit.com/r/x/")          # subreddit page: refused
    assert sl.unreadable_reason("https://notreddit.com/x") is None
    before = sl.BUDGET.used["read"]
    out = sl.read_page("https://www.reddit.com/r/x/")
    assert out.startswith("Cannot read this page") and sl.BUDGET.used["read"] == before


def test_format_reddit_thread_nests_promotes_and_notes_truncation():
    post = {"id": "abc", "title": "Qwen4 is fast", "subreddit": "LocalLLaMA", "score": "42",
            "num_comments": "7", "selftext": "Getting 60 tok/s.", "is_self": "True",
            "created_utc": "1765000000.0"}
    comments = [
        {"id": "c1", "parent_id": "t3_abc", "author": "a", "score": "10", "body": "Same here"},
        {"id": "c2", "parent_id": "t1_c1", "author": "b", "score": "2", "body": "On a 5080?"},
        {"id": "c3", "parent_id": "t1_c1", "author": "c", "score": "9", "body": "[deleted]"},
        {"id": "c4", "parent_id": "t1_c3", "author": "d", "score": "1", "body": "which 5080?"},
        {"id": "c5", "parent_id": "t1_missing", "author": "e", "score": "0", "body": "orphan"},
    ]
    title, when, text = sl.format_reddit_thread(post, comments)
    assert title == "Qwen4 is fast" and when
    assert "r/LocalLLaMA · 42 points · 7 comments (top 5 shown)" in text
    assert "Getting 60 tok/s." in text
    # top level sorted by score: c1 (10) before the orphan c5 (0); replies nested under their parent
    assert text.index("u/a (10 points): Same here") < text.index("u/e (0 points): orphan")
    assert "↳ u/b (2 points): On a 5080?" in text
    # deleted comment dropped, its reply promoted to the same depth as its siblings
    assert "[deleted]" not in text and "↳ u/d (1 points): which 5080?" in text


def test_format_reddit_thread_link_post():
    post = {"id": "abc", "title": "T", "subreddit": "x", "score": 1, "num_comments": 0,
            "selftext": "", "is_self": False, "url": "https://ex.com/a", "created_utc": ""}
    title, when, text = sl.format_reddit_thread(post, [])
    assert title == "T" and when == ""
    assert "Link: https://ex.com/a" in text


def test_read_page_reads_reddit_threads_through_pullpush(monkeypatch):
    def fake(path, params):
        if path.endswith("submission/"):
            return [{"id": "abc", "title": "Qwen4 is fast", "subreddit": "LocalLLaMA", "score": "42",
                     "num_comments": "1", "selftext": "Getting 60 tok/s.", "is_self": "True",
                     "created_utc": "1765000000.0"}]
        assert params["link_id"] == "abc" and params["size"] == 100
        return [{"id": "c1", "parent_id": "t3_abc", "author": "a", "score": "3", "body": "Same here"}]

    monkeypatch.setattr(sl, "_pullpush_get", fake)
    out = sl.read_page("https://www.reddit.com/r/x/comments/abc/y/")
    assert "# Qwen4 is fast" in out and "u/a (3 points): Same here" in out
