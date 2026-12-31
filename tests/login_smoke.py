"""Offline mobile login checks. Optional WebKit path and fictional iPhone screenshots."""

import argparse
import os
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import MOCK_BROWSER, ORIGIN, Fixture, check_widths  # noqa: E402


def mobile(browser, push=True):
    page = browser.new_page(
        viewport=dict(width=390, height=844),
        device_scale_factor=3,
        is_mobile=True,
        has_touch=True,
        locale="zh-CN",
        service_workers="block",
    )
    page.set_default_timeout(6000)
    if push:
        page.add_init_script(MOCK_BROWSER)
    else:
        page.add_init_script("""
            Object.defineProperty(navigator, 'serviceWorker', {
              get(){throw new DOMException('denied','SecurityError')}
            });
        """)
    return page


def slow_login(browser, screenshots):
    page = mobile(browser)
    fixture = Fixture()
    errors, reads, navigation = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    script_blocked = True

    def serve(route):
        url = urlsplit(route.request.url)
        if route.request.is_navigation_request():
            navigation.append(url)
        if script_blocked and parse_qs(url.query).get("web") == ["core.js"]:
            return route.abort()
        if url.path == "/api/inbox":
            reads.append(route.request)
        return fixture.serve(route)

    page.route("**/*", serve)
    page.goto(ORIGIN)
    page.wait_for_selector("#startup")
    assert page.is_hidden("#login") and page.is_disabled("#loginSubmit")
    page.evaluate("document.getElementById('loginSubmit').click()")
    page.keyboard.press("Enter")
    assert len(navigation) == 1 and not reads
    check_widths(page)
    if screenshots:
        screenshots.mkdir(exist_ok=True, parents=True)
        page.screenshot(path=screenshots / "v093-startup.png")
    script_blocked = False
    page.click("#startup a")
    page.wait_for_selector("#token")
    assert page.is_hidden("#startup") and len(navigation) == 2
    page.fill("#token", "wrong")
    page.click("#loginSubmit")
    page.wait_for_selector('#loginError:has-text("令牌无效")')
    assert len(reads) == 1 and page.is_enabled("#loginSubmit")

    # Simulate a stalled response body after HTTP 200 and a concurrent foreground event.
    page.evaluate("""() => {
        const timeout = AbortSignal.timeout.bind(AbortSignal);
        window.timeouts = [];
        AbortSignal.timeout = ms => {
          window.timeouts.push(ms);
          return timeout(ms);
        };
        const original = window.fetch;
        window.fetch = (url, options) => {
          if (!url.startsWith('/api/inbox')) return original(url, options);
          window.fetch = original;
          return Promise.resolve({ok:true, json:()=>new Promise((resolve, reject) => {
            window.expire = () => {
              const error = new DOMException('timeout', 'TimeoutError');
              Object.defineProperties(options.signal, {aborted:{value:true},reason:{value:error}});
              reject(error);
            };
          })});
        };
    }""")
    page.fill("#token", "example")
    page.check("#remember")
    page.press("#token", "Enter")
    page.wait_for_function("!!window.expire")
    assert page.is_disabled("#loginSubmit") and page.is_disabled("#token")
    page.evaluate("""() => {
      document.dispatchEvent(new Event('visibilitychange'));
      document.querySelector('#login').requestSubmit();
      window.expire();
    }""")
    page.wait_for_selector('#loginError:has-text("同步超时")')
    assert page.evaluate("timeouts") == [45000]
    assert page.input_value("#token") == "example" and page.is_checked("#remember")
    assert page.is_enabled("#loginSubmit") and not page.evaluate("localStorage['agentnote.phone']")
    assert len(navigation) == 2 and len(reads) == 1
    check_widths(page)
    if screenshots:
        page.screenshot(path=screenshots / "v093-retry.png")
    page.click("#loginSubmit")
    page.wait_for_selector("#quickState")
    assert page.evaluate("timeouts") == [45000, 45000, 15000]
    assert page.evaluate("localStorage['agentnote.phone']") == "example"
    assert not page.evaluate("sessionStorage['agentnote.phone']")
    assert page.input_value("#token") == ""
    page.reload()
    page.wait_for_selector("#quickState")
    assert len(navigation) == 3 and len(reads) == 3 and not errors, errors
    page.route("**/api/inbox*", lambda route: route.abort(), times=1)
    page.reload()
    page.wait_for_selector("#retrySaved")
    assert "连接失败" in page.inner_text("#loginError")
    assert not page.input_value("#token") and "example" not in page.inner_text("#intro")
    page.click("#retrySaved")
    page.wait_for_selector("#quickState")
    assert len(navigation) == 4 and len(reads) == 4 and not errors, errors
    assert page.evaluate("localStorage['agentnote.phone']") == "example"
    page.close()


def activation_races(browser):
    # An outstanding refresh belongs to the previous login, even if it returns 401.
    page = mobile(browser)
    fixture = Fixture()
    page.route("**/*", fixture.serve)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#quickState")
    page.evaluate("""() => {
        const original = window.fetch;
        window.fetch = () => new Promise(resolve => {
          window.finishOld = () => resolve(new Response('{}', {status:401}));
        });
        window.oldRefresh = sync();
        window.fetch = original;
    }""")
    page.click("#settings")
    page.click("#logout")
    page.fill("#token", "example")
    page.click("#loginSubmit")
    page.wait_for_selector("#quickState")
    page.evaluate("() => { finishOld(); return oldRefresh; }")
    assert page.is_visible("#inbox")
    assert page.evaluate("sessionStorage['agentnote.phone']") == "example"
    page.close()

    # Following a push link must save the successful login before loading the chat.
    page = mobile(browser)
    pending = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.path != "/api/inbox":
            return fixture.serve(route)
        if "chat" in parse_qs(url.query):
            pending.append(route)
            return
        scope = dict(device="owner", project="测试", session="x" * 24, source="电脑", id="turn")
        message = dict(**scope, category="stop", body="测试结果", created_at=1, read=True)
        return route.fulfill(json=dict(items=[message], catalog=[scope]))

    page.route("**/*", serve)
    page.goto(ORIGIN + "/#turn")
    page.fill("#token", "example")
    page.check("#remember")
    with page.expect_request("**/api/inbox?chat=1*"):
        page.click("#loginSubmit")
    page.wait_for_selector("#inbox")
    assert page.evaluate("localStorage['agentnote.phone']") == "example"
    assert not page.input_value("#token")
    pending[0].abort()
    page.wait_for_selector("#offline")
    assert page.evaluate("localStorage['agentnote.phone']") == "example"
    page.close()


def storage(browser, mode):
    page = mobile(browser, push=mode != "denied")
    fixture, errors = Fixture(), []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route("**/*", fixture.serve)
    if mode == "denied":
        page.add_init_script("""
        for (const store of ['sessionStorage','localStorage'])
          Object.defineProperty(window,store,{get(){throw new DOMException('denied','SecurityError')}});
        """)
    if mode == "quota":
        page.add_init_script("""
        const set = Storage.prototype.setItem;
        Storage.prototype.setItem = function(k,v) {
          if (this === localStorage) throw new DOMException('full','QuotaExceededError');
          return set.call(this,k,v);
        };
        """)
    page.goto(ORIGIN)
    page.fill("#token", "example")
    if mode != "session":
        page.check("#remember")
    page.click("#loginSubmit")
    page.wait_for_selector("#quickState")
    if mode == "denied":
        page.wait_for_selector('#message:has-text("无法保存登录信息")')
    else:
        if mode == "quota":
            page.wait_for_selector('#message:has-text("无法保持登录")')
        assert page.evaluate("sessionStorage['agentnote.phone']") == "example"
        assert not page.evaluate("localStorage['agentnote.phone']")
        page.reload()
        page.wait_for_selector("#quickState")
    page.click("#settings")
    if mode == "denied":
        page.wait_for_selector('#pushInfo:has-text("推送服务不可用")')
        assert page.is_hidden("#enable")
    page.click("#logout")
    page.wait_for_selector("#token")
    assert page.is_enabled("#loginSubmit") and not page.input_value("#token")
    page.reload()
    page.wait_for_selector("#token")
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    parser.add_argument("--webkit", action="store_true")
    args = parser.parse_args()
    with sync_playwright() as playwright:
        engine = playwright.webkit if args.webkit else playwright.chromium
        browser = engine.launch(executable_path=os.getenv(engine.name.upper() + "_PATH"))
        try:
            slow_login(browser, args.screenshots)
            activation_races(browser)
            for mode in ("session", "quota", "denied"):
                storage(browser, mode)
        finally:
            browser.close()
    print("PASS script failure, login timeout, retry, authorization, storage fallback and logout")
