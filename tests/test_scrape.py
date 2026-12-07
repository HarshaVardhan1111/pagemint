from conftest import Response

PAGE = """<!doctype html>
<html><head><title>Guide Title</title></head>
<body>
<header><nav><a href="/home">Home nav link</a> <a href="/about">About nav</a></nav></header>
<div id="cookie-banner">We use cookies to improve things</div>
<main>
  <h1>Getting Started</h1>
  <p>PageMint turns pages into Markdown. Read the <a href="/docs/install">install guide</a>.</p>
  <table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>
  <pre><code class="language-python">print("hello")</code></pre>
  <p>More useful paragraph text so the main region is clearly the biggest block of content here.</p>
</main>
<footer>Copyright footer text</footer>
</body></html>"""


async def test_scrape_markdown_keeps_structure(server, client):
    server.route("/guide", PAGE)
    r = await client.scrape(server.url("/guide"))
    assert "error" not in r, r
    assert r["status_code"] == 200
    assert r["title"] == "Guide Title"
    md = r["content"]
    assert "# Getting Started" in md
    assert "| a | b |" in md
    assert "```python" in md and 'print("hello")' in md
    assert f"({server.url('/docs/install')})" in md
    for junk in ("Home nav link", "Copyright footer", "We use cookies"):
        assert junk not in md
    assert r["rendered_js"] is False
    assert server.url("/docs/install") in r["links"]


async def test_scrape_formats(server, client):
    server.route("/guide", PAGE)
    h = await client.scrape(server.url("/guide"), format="html")
    assert "<table" in h["content"] and "<nav" not in h["content"]
    links = await client.scrape(server.url("/guide"), format="links")
    assert links["content"] == ""
    assert all(u.startswith("http://") for u in links["links"])
    assert server.url("/home") in links["links"]


async def test_scrape_invalid_format(server, client):
    r = await client.scrape(server.url("/x"), format="pdf")
    assert r["error"]["type"] == "invalid_argument"


async def test_scrape_non_html_returns_error(server, client):
    server.route("/file.pdf", Response(b"%PDF-1.4", headers={"Content-Type": "application/pdf"}))
    r = await client.scrape(server.url("/file.pdf"))
    assert r["error"]["type"] == "content_type"
    assert "application/pdf" in r["error"]["message"]


async def test_scrape_404_is_an_error_with_status(server, client):
    server.route("/gone", Response("<html><body><main><p>Page not found here</p></main></body></html>", status=404))
    r = await client.scrape(server.url("/gone"))
    assert r["status_code"] == 404 and r["error"]["type"] == "http_error" and r["error"]["status_code"] == 404
    assert "not found" in r["error"]["message"] and "content" not in r


async def test_scrape_403_access_denied_is_an_error(server, client):
    # Before: an "Access Denied" page came back as normal content with only a warning.
    server.route("/denied", Response("<html><body><h1>Access Denied</h1><p>Reference #18.abc</p></body></html>",
                                     status=403))
    r = await client.scrape(server.url("/denied"))
    assert r["error"]["type"] == "http_error" and "refused access (HTTP 403)" in r["error"]["message"]
    assert "does not try to get around" in r["error"]["message"]


async def test_scrape_json(server, client):
    server.route("/api", Response('{"b": [1, 2], "a": "x"}', headers={"Content-Type": "application/json"}))
    r = await client.scrape(server.url("/api"))
    assert r["content"].startswith("```json\n{\n  \"b\": [") and r["content"].endswith("\n```")
    r = await client.scrape(server.url("/api"), format="html")
    assert r["content"].startswith("{\n  \"b\"")
    server.route("/feed", Response('{"x": 1}', headers={"Content-Type": "application/ld+json"}))
    assert "error" not in await client.scrape(server.url("/feed"))
    server.route("/bad", Response("not json", headers={"Content-Type": "application/json"}))
    assert (await client.scrape(server.url("/bad")))["content"] == "not json"


async def test_decodes_meta_charset(server, client):
    html = '<html><head><meta charset="windows-1252"><title>t</title></head><body><main><p>Un café crème, s\'il vous plaît.</p></main></body></html>'
    server.route("/fr", Response(html.encode("cp1252"), headers={"Content-Type": "text/html"}))
    r = await client.scrape(server.url("/fr"))
    assert "café crème" in r["content"]


async def test_scrape_connection_refused_is_error_not_crash(client):
    r = await client.scrape("http://127.0.0.1:1/")
    assert r["error"]["type"] == "fetch"


async def test_scrape_plain_text(server, client):
    server.route("/notes.txt", Response("just some text", headers={"Content-Type": "text/plain"}))
    r = await client.scrape(server.url("/notes.txt"))
    assert r["content"].strip() == "just some text"


async def test_decodes_cp1252_without_any_charset(server, client):
    html = "<html><body><main><p>Café naïve “quotes”</p></main></body></html>"
    server.route("/x", Response(html.encode("cp1252"), headers={"Content-Type": "text/html"}))
    r = await client.scrape(server.url("/x"))
    assert "Café naïve “quotes”" in r["content"]


async def test_latin1_header_is_treated_as_cp1252(server, client):
    html = "<html><body><main><p>It’s “smart” — yes</p></main></body></html>"
    server.route("/x", Response(html.encode("cp1252"), headers={"Content-Type": "text/html; charset=iso-8859-1"}))
    r = await client.scrape(server.url("/x"))
    assert "It’s “smart” — yes" in r["content"]
