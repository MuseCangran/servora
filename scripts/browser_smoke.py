"""Local Chromium CDP acceptance; does not install browsers or contact external services."""

import asyncio
import base64
import json
import os
import subprocess
import tempfile
from pathlib import Path
import httpx
import websockets


async def main():
    browser = Path(
        os.environ.get(
            "SERVORA_CHROMIUM",
            str(
                Path.home() / ".cache/ms-playwright/chromium-1234/chrome-linux64/chrome"
            ),
        )
    )
    if not browser.exists():
        raise SystemExit("Set SERVORA_CHROMIUM to a local Chromium binary")
    with tempfile.TemporaryDirectory(prefix="servora-browser-") as profile:
        process = subprocess.Popen(
            [
                str(browser),
                "--headless",
                "--no-sandbox",
                "--disable-gpu",
                "--no-proxy-server",
                "--remote-debugging-port=19222",
                "--user-data-dir=" + profile,
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            async with httpx.AsyncClient(trust_env=False) as http:
                for _ in range(100):
                    try:
                        targets = (await http.get("http://127.0.0.1:19222/json")).json()
                        break
                    except httpx.HTTPError:
                        await asyncio.sleep(0.1)
            async with websockets.connect(targets[0]["webSocketDebuggerUrl"]) as ws:
                seq = 0

                async def cdp(method, params={}):
                    nonlocal seq
                    seq += 1
                    current = seq
                    await ws.send(
                        json.dumps({"id": current, "method": method, "params": params})
                    )
                    while True:
                        reply = json.loads(await ws.recv())
                        if reply.get("id") == current:
                            if "error" in reply:
                                raise RuntimeError(reply["error"])
                            return reply.get("result", {})

                async def js(expression):
                    result = await cdp(
                        "Runtime.evaluate",
                        {
                            "expression": expression,
                            "awaitPromise": True,
                            "returnByValue": True,
                        },
                    )
                    if "exceptionDetails" in result:
                        raise RuntimeError(result["exceptionDetails"])
                    return result.get("result", {}).get("value")

                async def wait_text(text):
                    for _ in range(300):
                        if await js(
                            "document.body.innerText.includes(" + json.dumps(text) + ")"
                        ):
                            return
                        await asyncio.sleep(0.1)
                    raise AssertionError(
                        "Missing UI text: "
                        + text
                        + "\n"
                        + str(await js("document.body.innerText"))
                    )

                await cdp("Page.enable")
                await cdp(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": 1440,
                        "height": 1080,
                        "deviceScaleFactor": 1,
                        "mobile": False,
                    },
                )
                await cdp("Page.navigate", {"url": "http://127.0.0.1:15174/"})
                await wait_text("今天，需要解决什么")

                async def send(text):
                    await js(
                        "(()=>{const t=document.querySelector('textarea');t.value="
                        + json.dumps(text)
                        + ";t.dispatchEvent(new Event('input',{bubbles:true}));})()"
                    )
                    await asyncio.sleep(0.1)
                    await js(
                        "document.querySelector('form.composer').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}))"
                    )

                await send("alice@example.com")
                await wait_text("身份已核验")
                await send("查询订单 " + os.getenv("SERVORA_BROWSER_ORDER", "A100"))
                await wait_text("金额 " + os.getenv("SERVORA_BROWSER_AMOUNT", "79.90"))
                await send(
                    "取消订单 "
                    + os.getenv("SERVORA_BROWSER_ORDER", "A100")
                    + "，不再需要"
                )
                await wait_text("确认此方案")
                await js("document.querySelector('.proposal-card button').click()")
                await wait_text("取消成功")
                await js(
                    "document.querySelector('.messages').scrollTop=document.querySelector('.messages').scrollHeight"
                )
                await asyncio.sleep(0.5)
                image = await cdp(
                    "Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": False},
                )
                Path("docs/evidence/browser-cancel.png").write_bytes(
                    base64.b64decode(image["data"])
                )
                Path("docs/evidence/browser-smoke.txt").write_text(
                    await js("document.body.innerText")
                )
                print(
                    "PASS browser identity → query → server proposal card → confirm → verified cancellation"
                )
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


asyncio.run(main())
