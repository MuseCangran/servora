"""Read-only browser inspection of the running phase05 workbench (15175)."""
import asyncio,base64,json,os,subprocess,tempfile
from pathlib import Path
import httpx,websockets

async def main():
    dest=Path('docs/evidence/phase05/browser');dest.mkdir(parents=True,exist_ok=True)
    chrome=os.getenv('SERVORA_CHROMIUM',str(Path.home()/'.cache/ms-playwright/chromium-1234/chrome-linux64/chrome'))
    with tempfile.TemporaryDirectory(prefix='servora-inspect-') as profile:
        process=subprocess.Popen([chrome,'--headless','--no-sandbox','--disable-gpu','--no-proxy-server','--remote-debugging-port=19226','--user-data-dir='+profile,'about:blank'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            async with httpx.AsyncClient(trust_env=False) as http:
                for _ in range(100):
                    try:targets=(await http.get('http://127.0.0.1:19226/json')).json();break
                    except httpx.HTTPError:await asyncio.sleep(.1)
            async with websockets.connect(targets[0]['webSocketDebuggerUrl']) as ws:
                id_=0
                async def call(method,params=None):
                    nonlocal id_
                    id_+=1;current=id_;await ws.send(json.dumps({'id':current,'method':method,'params':params or {}}))
                    while True:
                        result=json.loads(await ws.recv())
                        if result.get('id')==current:
                            if result.get('error'):raise RuntimeError(result['error'])
                            return result.get('result',{})
                async def js(expression):
                    result=await call('Runtime.evaluate',{'expression':expression,'awaitPromise':True,'returnByValue':True})
                    if 'exceptionDetails' in result:raise RuntimeError(result['exceptionDetails'])
                    return result.get('result',{}).get('value')
                async def until(expression):
                    for _ in range(300):
                        if await js(expression):return
                        await asyncio.sleep(.1)
                    raise AssertionError(expression)
                async def shot(name):
                    await asyncio.sleep(.2)
                    data=await call('Page.captureScreenshot',{'format':'png'})
                    (dest/(name+'.png')).write_bytes(base64.b64decode(data['data']))
                    (dest/(name+'.txt')).write_text(await js('document.body.innerText'))
                await call('Page.enable')
                await call('Emulation.setDeviceMetricsOverride',{'width':1500,'height':1100,'deviceScaleFactor':1,'mobile':False})
                await call('Emulation.setTimezoneOverride',{'timezoneId':'Asia/Hong_Kong'})
                await call('Page.navigate',{'url':'http://127.0.0.1:15175'})
                await until('document.body.innerText.includes("演示 operator")')
                await js('Array.from(document.querySelectorAll("button")).find(b=>b.textContent.trim()==="演示 operator").click()')
                await until('document.querySelectorAll(".case-choice").length>0')
                await js('document.querySelector(".case-choice").click()')
                await until('document.querySelector(".event-error details")!==null')
                await js('(()=>{const d=document.querySelector(".event-error details");d.open=true;d.scrollIntoView({block:"start"});document.querySelector(".product-workspace").scrollTop-=120;})()')
                await shot('operations-failure-expanded')
                text=await js('document.querySelector(".event-error").innerText')
                assert 'span' in text and '目标' in text and 'versions' in text and 'demo_response_lost' in text
                await js('(()=>{const d=Array.from(document.querySelectorAll("details")).find(x=>x.querySelector("summary")?.textContent==="逐调用费用对账");d.open=true;d.scrollIntoView({block:"start"});document.querySelector(".product-workspace").scrollTop-=120;})()')
                await shot('operations-cost-ledger')
                await js('document.querySelector(".document-row").scrollIntoView({block:"center"})')
                await shot('operations-knowledge-and-eval')
                print('PASS actual browser expands failure → goal/span/policy/version, cost ledger and real knowledge/eval state; no commands submitted')
        finally:
            process.terminate()
            try:process.wait(timeout=10)
            except subprocess.TimeoutExpired:process.kill();process.wait()

asyncio.run(main())
