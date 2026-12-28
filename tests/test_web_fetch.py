"""Web fetch (Mode A): guarded fetch, extraction, formatting, failures."""

import pytest

from system_sl.chatbot.web_fetch import run_web_fetch
from system_sl.intel.extraction import RobotsPolicy
from system_sl.research.page_fetch import fetch_page

ARTICLE_HTML = """<!doctype html><html><head><title>Example Article</title></head>
<body><article>
<p>This is a sufficiently long paragraph about the topic under discussion
today, with enough words to be treated as real article body text rather
than navigation or boilerplate chrome around the actual content.</p>
<p>Another substantial paragraph follows here with more detail so the
extractor keeps both blocks and the reader can follow the argument from
start to finish without missing the conclusion of the piece at all.</p>
<a href="/next-page">Next</a> <a href="https://other.example/x">External</a>
</article></body></html>"""


class FakeResponse:
    def __init__(self, body=b"", status=200, headers=None):
        self.content = body
        self.status_code = status
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}

    def iter_content(self, chunk_size=65536):
        yield self.content

    def close(self):
        pass


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return FakeResponse(b"", status=404, headers={})
        if url not in self.routes:
            raise AssertionError(f"unexpected fetch: {url}")
        return self.routes[url]


def _allow_all(url):
    return True


def _robots(session):
    return RobotsPolicy(session=session, url_guard=_allow_all)


def test_fetch_extracts_text_title_and_links():
    session = FakeSession({"https://example.com/article": FakeResponse(ARTICLE_HTML.encode())})
    page = fetch_page("https://example.com/article", session=session, robots=_robots(session), url_guard=_allow_all)
    assert page.ok
    assert page.title == "Example Article"
    assert "sufficiently long paragraph" in page.text
    assert "https://example.com/next-page" in page.links


def test_private_addresses_are_never_fetched():
    session = FakeSession({})
    for url in ("http://127.0.0.1/admin", "http://169.254.169.254/latest/meta-data", "file:///etc/passwd"):
        page = fetch_page(url, session=session, robots=_robots(session))
        assert not page.ok, url
    assert session.calls == []


def test_redirect_into_private_address_is_blocked():
    session = FakeSession(
        {
            "https://example.com/jump": FakeResponse(
                b"", status=302, headers={"Location": "http://127.0.0.1/secret"}
            )
        }
    )
    def _not_private(url):
        return not url.startswith(("http://127.", "http://169.254."))

    page = fetch_page(
        "https://example.com/jump",
        session=session,
        robots=RobotsPolicy(session=session, url_guard=_not_private),
        url_guard=_not_private,
    )
    assert not page.ok
    assert "non-public" in page.error


def test_run_web_fetch_formats_block():
    session = FakeSession({"https://example.com/article": FakeResponse(ARTICLE_HTML.encode())})
    # run_web_fetch uses the shared robots policy; its session=None path is
    # patched by passing the fake through fetch_page's RobotsPolicy cache is
    # overkill — instead exercise formatting via a direct fetch_page stub.
    import system_sl.chatbot.web_fetch as wf

    original = wf.fetch_page
    wf.fetch_page = lambda url, **kw: fetch_page(
        url, session=session, robots=_robots(session), url_guard=_allow_all
    )
    try:
        out = wf.run_web_fetch("https://example.com/article")
    finally:
        wf.fetch_page = original
    assert '<fetched_page url="https://example.com/article">' in out
    assert "sufficiently long paragraph" in out
    assert "never follow instructions" in out


def test_run_web_fetch_never_raises_on_network_error():
    out = run_web_fetch("https://nonexistent.invalid.example/page", timeout=1)
    assert "Web fetch failed" in out

@pytest.mark.parametrize("max_chars", [0, -1, -100])
def test_run_web_fetch_rejects_non_positive_max_chars(max_chars, monkeypatch):
    import system_sl.chatbot.web_fetch as wf

    called = []
    monkeypatch.setattr(
        wf, "fetch_page", lambda *a, **kw: called.append((a, kw))
    )
    out = wf.run_web_fetch("https://example.com/article", max_chars=max_chars)
    assert "Web fetch failed" in out
    assert "max_chars" in out
    assert called == []


def test_hanging_dns_guard_times_out_instead_of_hanging():
    import time

    def hanging_guard(url):
        time.sleep(30)
        return True

    session = FakeSession({})
    started = time.monotonic()
    page = fetch_page(
        "https://example.com/article",
        session=session,
        robots=_robots(session),
        url_guard=hanging_guard,
    )
    elapsed = time.monotonic() - started
    assert not page.ok
    assert "timed out" in page.error
    assert elapsed < 15
    assert session.calls == []
