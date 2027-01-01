"""Explicit comparison of the immutable 002 frontend with simulated I/O."""
import io
import json
import shutil
import subprocess
import zipfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect

from verify.e2e.workbench_sample.fixture import ASSETS, DETAIL, DIFF, OUTPUT, PROJECTS, TARGET

HERE = Path(__file__).resolve().parent
BASELINE = "81350e2491d376c3f7127ea4f2b38020eec942f2"
SIZES = [(1440, 900), (1020, 660)]
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".ico": "image/x-icon"}
VERSION = "v0.10.0-2027-01-01"


def serve(route, archive):
    url = urlsplit(route.request.url)
    path = url.path
    assert url.hostname == "p1.invalid" and route.request.method == "GET", url
    if path == "/" or path.startswith("/static/"):
        name = "index.html" if path == "/" else path[8:]
        return route.fulfill(body=archive.read("spec_hub_web/" + name), content_type=TYPES[Path(name).suffix])
    if path == "/api/specs":
        q = parse_qs(url.query).get("q", [""])[0]
        return route.fulfill(json=[dict(a, snippet=a["title"]) for a in ASSETS if q in a["title"]])
    return route.fulfill(json={
        "/api/health": dict(version_display=VERSION, platform="win32"),
        "/api/projects": PROJECTS, "/api/intake/orders": {},
        "/api/specs/" + TARGET["slug"]: DETAIL,
    }[path])


def capture(browser, archive, out, width, height, variant):
    folder = out / f"{width}x{height}" / variant
    folder.mkdir(parents=True)
    page = browser.new_page(viewport=dict(width=width, height=height), device_scale_factor=1)
    page.set_default_timeout(4000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", lambda route: serve(route, archive))
    page.route_web_socket("**/ws/terminal/**", lambda socket: socket.send(OUTPUT))
    page.goto("https://p1.invalid/")
    page.wait_for_selector(".spec-card")
    if variant == "B":
        page.add_style_tag(path=HERE / "sample.css")
        page.locator("#btn-agent-settings").evaluate("el => el.append('设置')")

    def snap(name):
        if name != "search":
            expect(page.locator(".spec-card.active")).to_be_in_viewport(ratio=1)
            expect(page.locator("#phases-stepper")).to_contain_text(DETAIL["workflow"]["gate_reason"])
            if variant == "B":
                expect(page.locator(".step-node.current")).to_contain_text("当前 P2")
        if name in ("split", "diff", "terminal"):
            page.wait_for_function("""() => {
              const {term, fitAddon} = window.sampleEntry
              const dims = fitAddon.proposeDimensions()
              return dims && term.cols === dims.cols && term.rows === dims.rows
            }""")
        page.mouse.move(0, 0)
        page.screenshot(path=folder / f"{name}.png", animations="disabled")
        assert not errors, errors

    expect(page.locator("#app-version")).to_have_text(VERSION)
    assert page.inner_text("#active-sessions-text").startswith("3 ")
    assert page.inner_text("#project-picker-count") == str(len(ASSETS))
    search = page.locator("#search-input")
    search.fill("换乘提醒")
    expect(page.locator(".spec-snippet")).to_have_count(2)
    expect(page.locator(".spec-card")).to_have_count(2)
    snap("search")
    page.click('[data-slug="trip-3"]')
    page.wait_for_selector(".xterm-screen")
    search.fill("")
    page.wait_for_selector(".spec-snippet", state="detached")
    page.locator(".spec-card.active").evaluate("el => el.scrollIntoView({block:'center'})")
    page.wait_for_function("""async () => {
      const {state} = await import('/static/core/state.js?v=54')
      window.sampleEntry = state.termPool['main-trip']
      window.sampleTerm = sampleEntry.term
      const buffer = sampleTerm.buffer.active
      return Array.from({length:buffer.length}, (_, i) => buffer.getLine(i).translateToString())
        .some(line => line.includes('等待人工确认'))
    }""")
    if variant == "B":
        page.evaluate((HERE / "sample.js").read_text(encoding="utf-8"), DETAIL)
    page.click("#btn-toggle-doc")
    page.wait_for_selector(".view-split")
    snap("split")
    metrics = page.evaluate("""() => {
      const get = id => document.getElementById(id)
      const width = id => get(id).offsetWidth
      return {viewport:[innerWidth,innerHeight], dpr:devicePixelRatio, scale:visualViewport.scale,
        widths:['sidebar','terminal-pane','pane-resizer','doc-pane'].map(width),
        overflow:document.documentElement.scrollWidth-innerWidth,
        text:getComputedStyle(get('doc-rendered')).color,
        terminal:sampleTerm.options.theme.background,
        tabs:document.querySelectorAll('.term-tab').length}
    }""")
    assert metrics["tabs"] == 3 and not metrics["overflow"], metrics
    assert metrics["viewport"] == [width, height] and metrics["dpr"] == metrics["scale"] == 1
    assert metrics["widths"] == {1440: [340, 549, 4, 547], 1020: [340, 339, 4, 337]}[width]
    assert metrics["terminal"] == ("#f6f8fc" if variant == "B" else "#0c0c0c")
    page.click("#btn-doc-diff")
    page.wait_for_selector(".doc-diff-line.del")
    assert page.locator(".doc-diff-line.add").count() == 3
    assert page.locator(".doc-diff-line.del").count() == 2
    if variant == "B":
        assert page.locator("[data-line]").evaluate_all(
            "rows => rows.map(row => Number(row.dataset.line))"
        ) == [5, 6, 7, 7, 8, 9, 12, 13, 14, 14, 15, 16, 17]
    snap("diff")
    page.click("#btn-toggle-doc")
    page.wait_for_selector(".view-terminal")
    snap("terminal")
    page.click("#btn-toggle-doc")
    page.click("#btn-doc-rendered")
    page.click("#btn-toggle-agent")
    page.wait_for_selector(".view-doc")
    assert page.eval_on_selector("#doc-rendered", "el => el.scrollHeight > el.clientHeight")
    snap("read")
    page.context.close()
    return metrics


def check_gallery(browser, out):
    page = browser.new_page()
    page.goto((out / "compare.html").as_uri())
    for width, height in SIZES:
        size = f"{width}x{height}"
        page.select_option("select", size)
        for variant in ["baseline", "B"]:
            for name in ["search", "terminal", "read", "diff", "split"]:
                page.click(f'nav button[value="{name}"]')
                src, w, h = page.eval_on_selector("img", """async img => {
                  await img.decode()
                  return [img.src, img.naturalWidth, img.naturalHeight]
                }""")
                assert src == (out / size / variant / f"{name}.png").as_uri()
                assert (w, h) == (width, height)
            page.keyboard.press("Space")
    page.context.close()


def test_workbench_comparison(browser, workbench_output_dir):
    out = workbench_output_dir
    print(out, flush=True)
    data = subprocess.check_output(["git", "archive", "--format=zip", BASELINE, "spec_hub_web"], cwd=HERE.parents[2])
    (out / "trip.diff").write_text(DIFF, encoding="utf-8")
    (out / "terminal.log").write_bytes(OUTPUT.encode())
    results = dict(revision=BASELINE, browser=browser.version, version=VERSION)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for width, height in SIZES:
            for variant in ["baseline", "B"]:
                results[f"{width}-{variant}"] = capture(browser, archive, out, width, height, variant)
            assert results[f"{width}-baseline"]["widths"] == results[f"{width}-B"]["widths"]
    (out / "metrics.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    shutil.copyfile(HERE / "compare.html", out / "compare.html")
    shutil.copyfile(HERE / "README.md", out / "checklist.md")
    check_gallery(browser, out)
