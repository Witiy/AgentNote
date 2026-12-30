"""Exercise the local flowchart renderer under strict CSP with no network access."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

WEB = Path(__file__).resolve().parents[1] / "web"
ORIGIN = "https://diagram.example"
CSP = (
    "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'; img-src 'self' data:; worker-src 'self'"
)
GRAPH = """flowchart TD
 %% Three inputs, a merge and two skip connections.
 A["图像"] --> B["特征<br/>8 × 16"]
 C[输入 2] & D[输入 3] --> E(整理)
 B -.-> H[结果]
 B & E --> F{已完成？}
 F -->|需要继续| G[[处理]] --> H
 E -.-> H
 H --> I([保存]) & J[(导出)]
"""


def inspect_graph(page, source):
    return page.evaluate(
        """source => {
          const svg = window.agentDiagram(source);
          if (!svg) return null;
          // Avoid the app's global toolbar icon dimensions when testing raw SVG.
          const host = document.getElementById('diagram-test');
          const root = host.shadowRoot || host.attachShadow({mode: 'open'});
          root.replaceChildren(svg);
          const labels = {};
          for (const t of svg.querySelectorAll('text')) {
            const {x, y, width, height} = t.getBBox();
            labels[t.textContent] = [x, y, width, height];
          }
          const {width, height} = svg.viewBox.baseVal;
          const box = svg.getBBox();
          return {
            labels, width, height,
            fits: box.x >= 0 && box.y >= 0 &&
              box.x + box.width <= width && box.y + box.height <= height,
            edges: svg.querySelectorAll('path[stroke-dasharray]').length,
            unsafe: !!svg.querySelector('script, style, foreignObject, image, a, use, [style], [href], [id]'),
            lines: [...svg.querySelectorAll('text')].map(t => t.children.length)
          };
        }""",
        source,
    )


def exercise(page):
    errors = []
    unexpected = []
    page.on("pageerror", lambda err: errors.append(str(err)))

    def route_handler(route):
        url = urlsplit(route.request.url)
        if url.netloc != urlsplit(ORIGIN).netloc:
            unexpected.append(route.request.url)
            return route.abort()
        if url.path == "/":
            return route.fulfill(
                content_type="text/html",
                headers={"Content-Security-Policy": CSP},
                body=(WEB / "index.html")
                .read_text()
                .replace("</body>", '<div id="diagram-test"></div></body>'),
            )
        if url.path in ("/app.js", "/style.css"):
            return route.fulfill(path=WEB / url.path.lstrip("/"))
        return route.fulfill(status=204)

    page.route("**/*", route_handler)
    page.add_init_script(
        """window.violations = [];
        document.addEventListener('securitypolicyviolation', e => violations.push(e.violatedDirective));"""
    )
    page.goto(ORIGIN)
    graph = inspect_graph(page, GRAPH)
    assert graph["fits"] and not graph["unsafe"] and graph["edges"] == 2
    assert "特征8 × 16" in graph["labels"] and 2 in graph["lines"]
    assert "需要继续" in graph["labels"] and graph["labels"]["保存"][1] > graph["labels"]["图像"][1]
    # Serialised SVG must stand alone without external styles or fonts.
    assert page.evaluate(
        """async () => {
          const svg = document.getElementById('diagram-test').shadowRoot.querySelector('svg');
          const img = new Image();
          img.src = 'data:image/svg+xml;charset=utf-8,' +
            encodeURIComponent(new XMLSerializer().serializeToString(svg));
          await img.decode();
          const canvas = document.createElement('canvas');
          canvas.width = img.naturalWidth;
          canvas.height = img.naturalHeight;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(img, 0, 0);
          return ctx.getImageData(0, 0, canvas.width, canvas.height).data.some(v => v > 0)
            && canvas.toDataURL('image/png').startsWith('data:image/png');
        }"""
    )
    for direction, axis, sign in (("TB", 1, 1), ("BT", 1, -1), ("LR", 0, 1), ("RL", 0, -1)):
        info = inspect_graph(page, f"graph {direction}; A[开始] -- Yes --> B((完毕)); B --> A")
        assert info["fits"] and not info["unsafe"]
        assert (info["labels"]["完毕"][axis] - info["labels"]["开始"][axis]) * sign > 0
    info = inspect_graph(page, "graph TD; A -->|授权失败| B; A -->|授权成功| C")
    left, _, w, _ = info["labels"]["授权失败"]
    assert left + w < info["labels"]["授权成功"][0]
    for bad in (
        "sequenceDiagram\n A->>B: hello",
        "flowchart TD\n A -->",
        "graph LR\n A[unterminated",
        'graph LR\n A --> B\n click B "https://invalid.example/"',
        "%%{init: {}}%%\ngraph LR; A --> B",
        "graph TD; A[\"<img src='https://invalid.example/'>\"]",
        'graph TD; A["<script>test()</script>"]',
        "graph TD; " + ";".join(f"A{i}" for i in range(49)),
        "graph TD; " + "A --> B;" * 73,
        "graph TD; " + "A" * 12000,
    ):
        assert inspect_graph(page, bad) is None
    assert not unexpected and not errors, (unexpected, errors)
    assert page.evaluate("violations") == []


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        try:
            exercise(
                browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
            )
        finally:
            browser.close()
    print("PASS local flowcharts, layout, safe fallback, SVG export and CSP")
