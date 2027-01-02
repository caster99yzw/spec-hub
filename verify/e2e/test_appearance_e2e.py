"""B07 appearance, document and terminal regression checks."""
import io
import json
import os
import shutil
import subprocess
import zipfile
from pathlib import Path

from playwright.sync_api import expect
from starlette.responses import Response

from spec_hub.app import create_app
from spec_hub.config import resolve_paths
from workbench_checks import agent_page

ROOT = Path(__file__).resolve().parents[2]


def save(out, name, data):
    (out / name).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def choose(page, value):
    page.click("#btn-agent-settings")
    page.check(f'#appearance input[value="{value}"]')
    page.keyboard.press("Escape")
    expect(page.locator("#btn-agent-settings")).to_be_focused()
    expect(page.locator("html")).to_have_attribute("data-appearance", value)


def test_appearance_settings(browser, workbench_output_dir, monkeypatch):
    out = workbench_output_dir
    monkeypatch.setenv("PATH", str(out))
    app = create_app(resolve_paths(out / "data"))
    with agent_page(app, browser) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method == "PUT" else None)
        page.add_init_script("""requestAnimationFrame(() => window.firstTheme = document.documentElement.dataset.appearance)""")
        expect(page.locator("html")).to_have_attribute("data-appearance", "light")
        page.evaluate("localStorage.setItem('spechub.appearance','corrupt')")
        page.reload()
        page.wait_for_function("window.firstTheme === 'light'")
        choose(page, "dark")
        page.reload()
        page.wait_for_function("window.firstTheme === 'dark'")
        page.evaluate("""() => {
          const fetch = window.fetch;
          window.fetch = async (path, opts) => {
            if (path !== '/api/agents' || opts.method === 'PUT') return fetch(path, opts)
            if (window.failRead) throw Error('offline')
            const response = await fetch(path, opts)
            if (window.delayRead) await new Promise(resolve => window.releaseRead = resolve)
            return response
          }
        }""")
        submit = page.locator("#agent-form [type=submit]")
        page.click("#btn-agent-settings")
        expect(submit).to_be_enabled()
        page.keyboard.press("Escape")
        page.evaluate("window.failRead = true")
        page.click("#btn-agent-settings")
        expect(page.locator("#agent-status")).to_contain_text("offline")
        expect(submit).to_be_disabled()
        expect(page.locator("#agent-form select")).to_have_count(0)
        page.evaluate("document.getElementById('agent-form').requestSubmit()")
        page.focus('#appearance [value="dark"]')
        page.keyboard.press("ArrowLeft")
        expect(page.locator("html")).to_have_attribute("data-appearance", "light")
        measure(page, out, "failed-read", ["#agent-status", "#agent-form [type=submit]", "#appearance label:has(:checked)"])
        page.screenshot(path=out / "failed-read.png")
        page.keyboard.press("Escape")
        page.evaluate("window.failRead = false; window.delayRead = true")
        page.click("#btn-agent-settings")
        page.wait_for_function("!!window.releaseRead")
        expect(submit).to_be_disabled()
        expect(page.locator("#agent-form select")).to_have_count(0)
        page.check('#appearance [value="dark"]')
        page.keyboard.press("Escape")
        page.evaluate("window.delayRead = false")
        page.click("#btn-agent-settings")
        page.get_by_label("全局默认 模型", exact=True).select_option("@custom")
        model = page.get_by_label("全局默认 自定义模型", exact=True)
        model.fill("draft-model")
        page.evaluate("window.releaseRead()")
        page.check('#appearance [value="light"]')
        page.check('#appearance [value="dark"]')
        expect(model).to_have_value("draft-model")
        measure(page, out, "draft", ["#agent-status", "#agent-default input", "#appearance label:has(:checked)"])
        page.screenshot(path=out / "draft.png")
        assert not writes
        submit.click()
        expect(page.locator("#agent-settings")).not_to_be_visible()
        assert writes == [page.url + "api/agents"]
        assert page.request.get(page.url + "api/agents").json()["settings"]["default"]["model"] == "draft-model"
        page.add_init_script("Object.defineProperty(window,'localStorage',{get(){throw Error('blocked')}})")
        page.reload()
        page.wait_for_function("window.firstTheme === 'light'")
        choose(page, "dark")
        assert len(writes) == 1
        save(out, "writes.json", writes)


def test_cached_assets(browser, workbench_output_dir):
    out = workbench_output_dir
    app = create_app(resolve_paths(out / "data"))
    data = subprocess.check_output(["git", "archive", "--format=zip", "81350e2", "spec_hub_web"], cwd=ROOT)
    legacy = True
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        @app.middleware("http")
        async def old_assets(request, call_next):
            path = request.url.path
            if legacy and (path == "/" or path.startswith("/static/") and "/vendor/" not in path):
                name = "index.html" if path == "/" else path[8:]
                mime = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}
                if Path(name).suffix in mime:
                    return Response(archive.read("spec_hub_web/" + name), media_type=mime[Path(name).suffix],
                                    headers={"Cache-Control": "no-store" if path == "/" else "max-age=3600"})
            return await call_next(request)

        def resources(page):
            page.wait_for_selector("#app-version:not(:empty)")
            return page.evaluate(r"""performance.getEntriesByType('resource').map(e => new URL(e.name))
                .filter(u => u.pathname.startsWith('/static/') && !u.pathname.includes('/vendor/')
                  && /\.(css|js)$/.test(u.pathname)).map(u => u.pathname + u.search).sort()""")

        with agent_page(app, browser) as page:
            old = resources(page)
            assert "/static/app.js?v=54" in old and "/static/style.css?v=36" in old
            legacy = False
            page.goto(page.url)
            upgraded = resources(page)
            assert "/static/style.css?v=46" in upgraded
            assert len(upgraded) >= len(old)
            assert all(p.endswith("?v=76") for p in upgraded if ".js" in p)
            expect(page.locator("html")).to_have_attribute("data-appearance", "light")
        with agent_page(app, browser) as page:
            fresh = resources(page)
            assert fresh == upgraded
        save(out, "assets.json", dict(old=old, upgraded=upgraded, fresh=fresh))


def test_document_changes(browser, workbench_output_dir, monkeypatch):
    out = workbench_output_dir
    monkeypatch.setenv("PATH", str(Path(shutil.which("git")).parent))
    repo = out / "docs"
    # Reuse a local HEAD without creating any commits.
    subprocess.run(["git", "clone", "--local", "--no-checkout", str(ROOT), str(repo)], check=True)
    subprocess.run(["git", "restore", "--source=HEAD", "--staged", "--worktree", "--",
                    "verify/assets-e2e.md", "verify/environment-e2e.md"], cwd=repo, check=True)
    tracked = repo / "verify/assets-e2e.md"
    lines = tracked.read_text("utf-8").splitlines(True)
    lines[1:2] = ["++ heading\n", "addition\n"]
    lines[-2] = "last change\n"
    tracked.write_text("".join(lines), encoding="utf-8")
    new = repo / "new.md"
    new.write_text("# 新稿\n---\n++ heading\n ", encoding="utf-8")
    app = create_app(resolve_paths(out / "data"))
    service = app.state.service
    service.projects.register("docs", str(repo))
    for slug, file in [("multi", tracked), ("new", new), ("clean", repo / "verify/environment-e2e.md")]:
        service.register_spec(file, project_name="docs", slug=slug, status="saved", no_hooks=True)
    with agent_page(app, browser) as page:
        button = page.locator("#btn-doc-diff")
        view = page.locator("#doc-diff")
        page.click('[data-slug="multi"]')
        button.click()
        expect(view.locator(".hunk")).to_have_count(2)
        expect(button).to_have_text("修改+3−2")
        expect(view.locator(".add").first).to_have_attribute("data-line", "2")
        expect(view.locator(".del").last).to_have_attribute("data-line", str(len(lines)-2))
        expect(view.locator(".context").last).to_have_attribute("data-line", str(len(lines)))
        (out / "multi.diff").write_text(page.request.get(page.url+"api/specs/multi").json()["diff"], encoding="utf-8")
        diff_colors = [".doc-diff-line.add", ".doc-diff-line.del", ".doc-diff-line.context",
                       "#btn-doc-diff .add", "#btn-doc-diff .del"]
        measure(page, out, "diff-light", diff_colors)
        page.screenshot(path=out / "diff.png")
        choose(page, "dark")
        measure(page, out, "diff-dark", diff_colors)
        page.screenshot(path=out / "dark-diff.png")
        page.click('[data-slug="new"]')
        expect(button).to_have_text("修改+4−0")
        expect(view.locator(".add").last).to_have_attribute("data-line", "4")
        page.click('[data-slug="clean"]')
        expect(button).to_be_hidden()
        expect(button).to_have_text("修改")
        expect(view).to_be_empty()
        expect(page.locator("#doc-rendered")).to_be_visible()
        def display(diff):
            page.evaluate("""async diff => {
            const mod = await import('/static/features/document.js' +
              new URL(document.querySelector('script[type=module]').src).search)
            mod.renderMarkdown('fallback', {diff})
            }""", diff)

        display("@@ -0,0 +1 @@\n+first\n@@ -3 +3,0 @@\n-last\n")
        button.click()
        expect(button).to_have_text("修改+1−1")
        expect(view.locator(".del")).to_have_attribute("data-line", "3")
        for broken in [
            "@@ -1,2 +1,2 @@\n-old\n+new  \n",
            "@@ -1 +1 @@\n-old\n+new\n@@ -3 +30 @@\n-a\n+b\n",
            "@@ -0,0 +0,0 @@\n",
        ]:
            display(broken)
            assert view.text_content() == broken
            expect(button).to_have_text("修改")
            expect(view.locator("[data-line]")).to_have_count(0)


def contrast(foreground, background):
    def luminance(color):
        values = [int(color[i:i+2], 16) / 255 for i in (1, 3, 5)]
        return sum(weight * (v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4)
                   for weight, v in zip((.2126, .7152, .0722), values))
    a, b = sorted(map(luminance, (foreground, background)))
    return (b + .05) / (a + .05)


def measure(page, out, mode, selectors=None):
    # All measured surfaces are opaque. Resolve transparent descendants to their painted parent.
    data = page.evaluate("""selectors => {
      const pairs = {}
      const rgb = value => '#' + value.match(/\\d+/g).slice(0,3)
        .map(n => Number(n).toString(16).padStart(2,'0')).join('')
      function surface(el) {
        while (getComputedStyle(el).backgroundColor === 'rgba(0, 0, 0, 0)') el = el.parentElement
        const bg = getComputedStyle(el).backgroundColor
        if (!bg.startsWith('rgb(')) throw Error(bg)
        return rgb(bg)
      }
      for (const selector of selectors || ['.brand-version','.spec-card.active .spec-card-title',
        '.spec-card.active .spec-card-date','.term-tab.active','.term-tab-meta',
        '#doc-rendered p','#doc-rendered h2','.mini-seg-btn.active','#btn-agent-settings',
        '#btn-stage-action','#session-profile','.footer-label']) {
        const el = document.querySelector(selector)
        pairs[selector] = [rgb(getComputedStyle(el).color),surface(el)]
      }
      if (selectors) return {pairs}
      const search = document.querySelector('#search-input')
      pairs.placeholder = [rgb(getComputedStyle(search,'::placeholder').color),surface(search)]
      pairs.border = [rgb(getComputedStyle(search.parentElement).borderColor),surface(search)]
      const theme = state.termPool[state.activeSessionId].term.options.theme
      for (const [k,v] of Object.entries(theme)) {
        if (['background','cursorAccent','selectionForeground','selectionBackground'].includes(k)) continue
        pairs[k] = [v, theme.background]
      }
      pairs.selection = [theme.selectionForeground, theme.selectionBackground]
      return {pairs,background:surface(document.querySelector('#xterm-container')),
              viewport:surface(document.querySelector('.slot-active .xterm-viewport'))}
    }""", selectors)
    pairs = data["pairs"]
    if not selectors:
        assert data["background"] == data["viewport"] == pairs["foreground"][1]
        page.focus("#search-input")
        focus = page.eval_on_selector(".search-box", "el => getComputedStyle(el).outlineColor")
        pairs["focus"] = ["#" + bytes(map(int, focus[4:-1].split(","))).hex(), pairs["placeholder"][1]]
        assert len([name for name in pairs if name.startswith("bright")]) == 8
    ratios = {k: round(contrast(*pair), 3) for k, pair in pairs.items()}
    save(out, mode + "-contrast.json", dict(colors=pairs, ratios=ratios))
    for key, ratio in ratios.items():
        assert ratio >= (3 if key in ("focus", "border", "cursor") else 4.5), (key, ratio)


def test_live_appearance(browser, workbench_output_dir, monkeypatch):
    out = workbench_output_dir
    monkeypatch.setenv("SPECHUB_PTY_CMD", "cmd.exe")
    monkeypatch.setenv("PROMPT", "$G")
    monkeypatch.setenv("PATH", str(Path(os.environ["SYSTEMROOT"]) / "System32"))
    app = create_app(resolve_paths(out / "data"))
    service = app.state.service
    for name in ["alpha", "beta"]:
        root = out / name
        root.mkdir()
        service.projects.register(name, str(root))
        doc = root / "doc.md"
        doc.write_text("# 工作台阅读与终端验证\n\n## 审阅\n\n" + "正文内容\n\n" * 60, encoding="utf-8")
        service.register_spec(doc, project_name=name, slug=name, status="saved", no_hooks=True)
    with agent_page(app, browser) as page:
        page.evaluate("localStorage.setItem('spechub.splitRatio', '47')")
        page.reload()
        page.click('[data-slug="alpha"]')
        page.click("#btn-toggle-agent")
        page.wait_for_selector(".slot-active .xterm-screen")
        page.wait_for_function("() => state.termPool[state.activeSessionId].term.buffer.active.cursorX>0")
        page.click(".slot-active .xterm-screen")
        page.keyboard.type("for /L %i in (1,1,80) do @echo SCROLL-%i")
        page.keyboard.press("Enter")
        try:
            page.wait_for_function("""() => {
              const b = state.termPool[state.activeSessionId].term.buffer.active
              window.scrollLines = Array.from({length:b.length},(_,i)=>b.getLine(i).translateToString(true))
              return b.baseY > 0 && scrollLines.includes("SCROLL-80") && scrollLines.at(-1)===">"
            }""")
        finally:
            (out / "scroll.log").write_text(page.evaluate("scrollLines.join('\\n')"), encoding="utf-8")
        expected = [f"SCROLL-{i}" for i in range(1, 81)]
        assert page.evaluate("scrollLines.filter(line => line.startsWith('SCROLL-'))") == expected
        page.evaluate("""() => {
          window.mainBuffer = state.termPool[state.activeSessionId].term.buffer.active
          state.termPool[state.activeSessionId].term.scrollLines(-8)
          window.savedY = mainBuffer.viewportY
        }""")
        page.click("#btn-open-chat")
        page.wait_for_selector('[data-tab-kind="chat"].active')
        page.wait_for_function("""() => Object.values(state.termPool).length === 2 &&
          Object.values(state.termPool).every(e=>e.ws.readyState===1 && e.term.buffer.active.cursorX>0)""")
        page.click(".slot-active .xterm-screen")
        page.keyboard.type("echo INPUT-PENDING")
        page.wait_for_function("""() => {
          const b = state.termPool[state.activeSessionId].term.buffer.active
          return b.getLine(b.baseY + b.cursorY).translateToString().includes('INPUT-PENDING')
        }""")
        writes, sockets = [], []
        page.on("websocket", lambda ws: sockets.append(ws.url))
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        page.evaluate("""() => {
          window.savedTerms = Object.values(state.termPool).map(e => [e.sessionId,e.term,e.ws])
          window.savedActive = state.activeSessionId
          document.querySelector('#doc-rendered').scrollTop = 140
        }""")
        for mode, bg in [("light", "#f6f8fc"), ("dark", "#202633")]:
            if mode == "dark":
                choose(page, mode)
            page.click("#project-picker-trigger")
            page.locator(".picker-option", has_text="beta" if mode == "dark" else "alpha").click()
            page.wait_for_selector('[data-slug="beta"]' if mode == "dark" else '[data-slug="alpha"]')
            if mode == "dark":
                expect(page.locator("html")).to_have_attribute("data-appearance", mode)
                page.click("#project-picker-trigger")
                page.locator(".picker-option", has_text="全部项目").click()
                expect(page.locator(".spec-card.active")).to_have_attribute("data-slug", "alpha")
            assert page.evaluate("""bg => savedActive===state.activeSessionId && savedTerms.every(([id,t,w]) =>
                state.termPool[id].term===t && state.termPool[id].ws===w && t.options.theme.background===bg)
                && mainBuffer.viewportY===savedY && savedY < mainBuffer.baseY
                && document.querySelector('#workspace-body').style.getPropertyValue('--split-ratio')==='47.00%'
                && document.querySelector('#doc-rendered').scrollTop===140""", bg)
            page.screenshot(path=out / (mode + ".png"))
            measure(page, out, mode)
        assert not writes and not sockets
        page.click(".slot-active .xterm-screen")
        page.keyboard.press("Enter")
        page.wait_for_function("""() => {
          const b = state.termPool[state.activeSessionId].term.buffer.active
          window.lines = Array.from({length:b.length},(_,i)=>b.getLine(i).translateToString(true))
          return lines.some(l=>l.trim()==='INPUT-PENDING')
        }""")
        (out / "terminal.log").write_text(page.evaluate("lines.join('\\n')"), encoding="utf-8")
        sequence = " ".join(f"\x1b[{i}mANSI" for i in [*range(30, 38), *range(90, 98)])
        sequence += "\x1b[0m\r\n\x1b[7m Approve? \x1b[0m  \x1b[38;2;185;95;55mTrueColor\x1b[0m\r\n"
        page.evaluate("""text => new Promise(resolve => {
          const term = state.termPool[state.activeSessionId].term
          term.write(text, () => { term.select(0, 1, 5); resolve(true) })
        })""", sequence)
        for mode in ["dark", "light"]:
            if mode == "light":
                choose(page, mode)
            page.evaluate("state.termPool[state.activeSessionId].term.focus()")
            page.screenshot(path=out / ("ansi-" + mode + ".png"))
        page.click('[data-tab-id="main"]')
        page.wait_for_function("() => state.termPool[state.activeSessionId].term.buffer.active===mainBuffer")
        assert page.evaluate("mainBuffer.viewportY===savedY && mainBuffer.getLine(savedY).translateToString().includes('SCROLL-')")
        assert page.evaluate("""Array.from({length:mainBuffer.length}, (_,i) =>
            mainBuffer.getLine(i).translateToString(true)).filter(line => line.startsWith("SCROLL-"))""") == expected
        assert not writes and not sockets
        save(out, "events.json", dict(writes=writes, reconnects=sockets,
                                     sessions=page.evaluate("savedTerms.map(([id]) => id)")))
        close = page.locator('[data-tab-kind="chat"] .term-tab-close')
        close.focus()
        page.evaluate("""async () => {
          const version = new URL(document.querySelector('script[type="module"]').src).search
          const {renderTerminalTabs} = await import('/static/features/tabs.js' + version)
          renderTerminalTabs()
        }""")
        expect(close).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("#btn-cancel-gate")).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator("#gate-modal")).to_be_hidden()
        expect(close).to_be_visible()
        assert not writes
        close.press("Enter")
        page.get_by_role("button", name="确认结束", exact=True).click()
        expect(close).to_have_count(0)
        expect(page.locator('[data-tab-id="main"]')).to_have_attribute("aria-selected", "true")
        assert writes == [page.url + "api/sessions/" + page.evaluate("savedActive")]
        page.click("#btn-stop-session")
        expect(page.locator("#gate-modal-title")).to_contain_text("主会话")
        page.click("#btn-cancel-gate")
        assert len(writes) == 1
        page.click("#btn-stop-session")
        page.get_by_role("button", name="确认结束", exact=True).click()
        expect(page.locator("#btn-start-session")).to_be_visible()
        assert len(writes) == 2
