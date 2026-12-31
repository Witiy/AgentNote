"""Desktop Web Push with actual app, Service Worker and a synthetic WNS subscription.

The browser push provider and OS notification tray are isolated. The postMessage
to the actual window goes through the registered worker. Never sends outside localhost.
"""

import json
import os
import shutil
import sys
from pathlib import Path
from uuid import uuid4

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_smoke import loopback, post_api  # noqa: E402
from test_server import subscription  # noqa: E402


def desktop(page, origin, tokens, http):
    sub = subscription()
    sub["endpoint"] = "https://wns2-db5p.notify.windows.com/w/?token=demo%2Bkey%3D"
    page.set_default_timeout(9000)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script(
        """(() => {
      const stamp = """
        + json.dumps(sub)
        + """;
      let live = false;
      Object.defineProperty(Notification, "permission", {get: () => "granted"});
      Notification.requestPermission=async () => "granted";
      const demo = { endpoint: stamp.endpoint, toJSON: () => stamp,
        unsubscribe: async () => { live=false;return true; } };
      PushManager.prototype.getSubscription = async () => live ? demo : null;
      PushManager.prototype.subscribe = async (opts) => {
        if (!opts.userVisibleOnly || opts.applicationServerKey.length !== 65) throw Error('VAPID');
        live = true;
        return demo;
      };
    })()"""
    )
    page.goto(origin)
    page.fill("#token", tokens["phone"])
    page.click("#loginSubmit")
    page.click("#settings")
    with page.expect_response("**/api/subscribe") as response:
        page.click("#enable")
    assert response.value.status == 200
    page.locator("#pushList", has_text="Microsoft WNS").wait_for(state="attached")
    page.click("#pushInventory summary")
    page.locator("#pushList", has_text="本机").wait_for()
    assert "token=" not in page.inner_text("#pushList")
    headers = {"Authorization": "Bearer " + tokens["phone"]}
    assert page.request.post(
        origin + "/api/unsubscribe", data={"endpoint": sub["endpoint"]}, headers=headers
    ).ok
    page.click("#back")
    page.click("#settings")
    page.wait_for_selector("#repairPush:visible")
    assert "不一致" in page.inner_text("#pushInfo")
    assert page.is_hidden("#testPush")
    with page.expect_response("**/api/subscribe") as repair:
        page.click("#repairPush")
    assert repair.value.status == 200
    page.locator("#pushInfo", has_text="本机已订阅").wait_for()
    assert page.is_visible("#testPush") and page.is_hidden("#repairPush")
    # Default silent delivery, so no network call to a real push provider.
    mid = str(uuid4())
    post_api(
        http,
        origin,
        "messages",
        tokens["agent"],
        source="Demo",
        id=mid,
        kind="notify",
        category="stop",
        project="通知测试",
        session="s" * 24,
        title="回合结束",
        body="测试内容",
        full_text="浏览器推送定位到原对话。",
        can_reply=True,
    )
    page.click("#back")
    page.evaluate("async () => {await navigator.serviceWorker.ready;}")
    assert page.evaluate("!!navigator.serviceWorker.controller")
    worker = page.context.service_workers[0]
    result = worker.evaluate(
        """async id => {
      let promise, notification;
      self.registration.showNotification=async (title, options) => {
        notification={title, ...options, close() {}};
      };
      async function emit(kind, values) {
        promise=null;
        const event=new Event(kind);
        Object.assign(event, values, {waitUntil: p=>{promise=p;}});
        self.dispatchEvent(event);
        if (!promise) throw Error('Missing worker handler');
        await promise;
      }
      await emit('push', {data:{json: () => ({id, title:'Demo',body:'推送摘要'})}});
      const tabs=await self.clients.matchAll({type:'window', includeUncontrolled:true});
      const tab=tabs.find(t=>new URL(t.url).pathname==='/');
      const wrong = {url:tab.url, focused:false, visibilityState:'visible',
        focus:async()=>{}, postMessage:()=>{throw Error('wrong window')}};
      self.clients.matchAll=async ()=>[{...wrong,url:tab.url+'healthz',focused:true},
        wrong,{url:tab.url,focused:true,focus:async()=>{},postMessage:(m,ports)=>tab.postMessage(m,ports)}];
      await emit('notificationclick',{notification});
      let target;
      self.clients.openWindow=async url=>{target=url};
      self.clients.matchAll=async()=>[{...wrong,focus:async()=>{throw Error('tab closed')}}];
      await emit('notificationclick',{notification});
      if (!target || !target.endsWith('#'+id)) throw Error('missing closed tab recovery');
      target='';
      self.clients.matchAll=async()=>[];
      await emit('notificationclick',{notification});
      return [notification.title, notification.body, notification.data.id, target];
    }""",
        mid,
    )
    assert result == ["Demo", "推送摘要", mid, origin + "/#" + mid]
    page.locator("#cards", has_text="浏览器推送定位到原对话").wait_for()
    assert not errors, errors
    print(
        "PASS desktop: WNS registration, stale subscription repair, worker receipt and click routing"
    )


def run(pw, browser):
    edge_path = (
        os.getenv("EDGE_PATH")
        or shutil.which("microsoft-edge")
        or shutil.which("microsoft-edge-stable")
    )
    if not edge_path and Path("/opt/microsoft/msedge/msedge").exists():
        edge_path = "/opt/microsoft/msedge/msedge"
    if edge_path:
        edge = pw.chromium.launch(executable_path=edge_path)
        try:
            print("Microsoft Edge", edge.version)
            loopback(edge.new_page(viewport=dict(width=1440, height=900)), desktop, web_push=True)
        finally:
            edge.close()
    else:
        print("Edge binary unavailable on this host. Running portable WNS fixture in Chromium.")
        context = browser.new_context(viewport=dict(width=1440, height=900))
        try:
            loopback(context.new_page(), desktop, web_push=True)
        finally:
            context.close()


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        run(pw, browser)
        browser.close()
