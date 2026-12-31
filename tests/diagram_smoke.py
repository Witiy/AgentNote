"""Exercise the local flowchart renderer under strict CSP with no network access."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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

# Multiple inputs, a feedback loop and a highlighted terminal node.
FEEDBACK = """flowchart TD
    A["Source"] --> B["Encoded input"]
    C["Current state"] --> D["Combine"]
    B --> D
    E["Parameters"] --> D
    D --> F["Change / step"]
    F --> G["Intermediate value"]
    G --> H["Next state"]
    H --> I["Measure"]
    I --> J["Output"]
    J --> K["Feedback"]
    K --> C
    J --> L["Result"]
    style F fill:#d4edda
    style G fill:#d4edda
    style H fill:#cce5ff
    style L fill:#fff3cd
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
          const labels = {}, paint = {};
          for (const t of svg.querySelectorAll('text')) {
            const {x, y, width, height} = t.getBBox();
            labels[t.textContent] = [x, y, width, height];
            const shape = t.previousElementSibling;
            if (shape) paint[t.textContent] = ['fill','stroke','stroke-width']
              .map(key => shape.getAttribute(key)).concat(t.getAttribute('fill'));
          }
          const {width, height} = svg.viewBox.baseVal;
          const box = svg.getBBox();
          return {
            labels, paint, width, height,
            arrows: svg.querySelectorAll('polygon[fill="#64857b"]').length,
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
        if url.path == "/api/version":
            asset = parse_qs(url.query)["web"][0]
            if asset == "boot.js":
                return route.fulfill(content_type="text/javascript", body="")
            if asset == "core.js":
                asset = "app.js"  # fixture uses the standalone build with math included
            assert asset in ("app.js", "style.css")
            return route.fulfill(path=WEB / asset)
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
    styled = inspect_graph(page, FEEDBACK)
    assert styled and styled["fits"] and not styled["unsafe"]
    assert len(styled["labels"]) == 12 and styled["arrows"] == 12
    labels, paint = styled["labels"], styled["paint"]
    assert labels["Current state"][1] < labels["Combine"][1] < labels["Feedback"][1]
    assert labels["Feedback"][1] == labels["Result"][1]
    assert paint["Change / step"][0] == paint["Intermediate value"][0] == "#d4edda"
    assert paint["Next state"][0] == "#cce5ff"
    assert paint["Result"][0] == "#fff3cd" and paint["Result"][3] == "#19302c"
    assert inspect_graph(page, FEEDBACK.split("    style")[0])["labels"] == labels
    extra = inspect_graph(
        page,
        "graph LR; style T fill:#fff; A --> T\r\n"
        "  style T fill: #123, stroke: #abc, stroke-width: 2px; %% paint\r\n"
        "style A color:#345,fill:#eee;",
    )
    assert extra and extra["fits"] and not extra["unsafe"]
    assert extra["paint"]["T"] == ["#123", "#abc", "2", "#fff"]
    assert extra["paint"]["A"][3] == "#345"
    for bad in (
        "sequenceDiagram\n A->>B: hello",
        "flowchart TD\n A -->",
        "graph LR\n A[unterminated",
        'graph LR\n A --> B\n click B "https://invalid.example/"',
        "%%{init: {}}%%\ngraph LR; A --> B",
        "graph TD; A[\"<img src='https://invalid.example/'>\"]",
        'graph TD; A["<script>test()</script>"]',
        "graph TD; A; style A fill:url(https://invalid.example/)",
        "graph TD; A; style A fill:#bad,background:url(#anything)",
        "graph TD; A; style A fill:#abc; click A",
        "graph TD; A; style A stroke-width:999px",
        "graph TD; A; style A fill:#12",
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
