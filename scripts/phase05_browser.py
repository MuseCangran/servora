"""Actual Chromium clicks + independent API/SQLite evidence. No model/network spend.
Starts isolated API, standalone worker and Vue; preserves sandbox and screenshots.
"""
import asyncio, base64, json, os, subprocess, sys, tempfile, sqlite3, argparse
from pathlib import Path
import httpx, websockets

ROOT=Path(__file__).resolve().parents[1]
CHROME=Path(os.getenv('SERVORA_CHROMIUM',str(Path.home()/'.cache/ms-playwright/chromium-1234/chrome-linux64/chrome')))
ALICE={'Authorization':'Bearer servora-demo-alice-token'}
OPS={'Authorization':'Bearer servora-demo-operator-token'}

async def main(output):
    output=Path(output).resolve();output.mkdir(parents=True,exist_ok=False)
    processes=[];logs=[];report=[]
    def spawn(command,env,name):
        log=(output/(name+'.log')).open('w');logs.append(log)
        p=subprocess.Popen(command,cwd=ROOT,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True);processes.append(p);return p
    def stop(p):
        import signal
        os.killpg(p.pid,signal.SIGTERM)
        try:p.wait(timeout=10)
        except subprocess.TimeoutExpired:p.kill();p.wait()
        processes.remove(p)
    env={**os.environ,'SERVORA_PROVIDER':'scripted','SERVORA_PROFILE':'demo','SERVORA_EMBEDDED_WORKER':'0','VITE_PYTHON_API_URL':'http://127.0.0.1:18085','NO_PROXY':'127.0.0.1,localhost','no_proxy':'127.0.0.1,localhost'}
    env.pop('SERVORA_API_TOKENS',None);env.pop('SERVORA_ALLOW_MODEL',None)
    spawn(['npm','--prefix','frontend','run','dev','--','--host','127.0.0.1','--port','15175','--strictPort'],env,'vite')
    async with httpx.AsyncClient(trust_env=False) as http:
      async def ready(url):
        for _ in range(160):
          try:
            if (await http.get(url)).status_code==200:return
          except httpx.HTTPError:pass
          await asyncio.sleep(.1)
        raise AssertionError('not ready '+url)
      try:
        await ready('http://127.0.0.1:15175')
        with tempfile.TemporaryDirectory(prefix='servora-phase05-browser-') as profile:
          spawn([str(CHROME),'--headless','--no-sandbox','--disable-gpu','--no-proxy-server','--remote-debugging-port=19225','--user-data-dir='+profile,'about:blank'],env,'chromium')
          await ready('http://127.0.0.1:19225/json')
          targets=(await http.get('http://127.0.0.1:19225/json')).json()
          async with websockets.connect(targets[0]['webSocketDebuggerUrl'],max_size=20*1024*1024) as ws:
            seq=0
            async def cdp(method,params=None):
              nonlocal seq
              seq+=1;id_=seq;await ws.send(json.dumps({'id':id_,'method':method,'params':params or {}}))
              while True:
                result=json.loads(await ws.recv())
                if result.get('id')==id_:
                  if 'error' in result:raise RuntimeError(result['error'])
                  return result.get('result',{})
            async def js(text):
              result=await cdp('Runtime.evaluate',{'expression':text,'awaitPromise':True,'returnByValue':True})
              if 'exceptionDetails' in result:raise RuntimeError(result['exceptionDetails'])
              return result.get('result',{}).get('value')
            async def until(expr):
              for _ in range(500):
                if await js(expr):return
                await asyncio.sleep(.1)
              raise AssertionError('UI condition failed: '+expr+'\n'+str(await js('document.body.innerText')))
            async def text(value):await until('document.body.innerText.includes('+json.dumps(value)+')')
            async def click(label):
              await until('Array.from(document.querySelectorAll("button")).some(b=>b.textContent.trim()==='+json.dumps(label)+'&&!b.disabled)')
              await js('Array.from(document.querySelectorAll("button")).find(b=>b.textContent.trim()==='+json.dumps(label)+').click()')
            async def fill(selector,value):await js('(()=>{const e=document.querySelector('+json.dumps(selector)+');e.value='+json.dumps(value)+';e.dispatchEvent(new Event("input",{bubbles:true}));})()')
            async def send(value):
              await until('!document.querySelector(".composer button").disabled || document.querySelector(".composer textarea").value===""')
              await fill('.composer textarea',value);await click('发送')
              await until('document.querySelector(".composer-bottom small").textContent.includes("正式回复")')
              await text(value)
            async def shot(name):
              image=await cdp('Page.captureScreenshot',{'format':'png','captureBeyondViewport':False})
              (output/(name+'.png')).write_bytes(base64.b64decode(image['data']))
              (output/(name+'.txt')).write_text(await js('document.body.innerText'))
            async def current():
              run=await js('JSON.parse(sessionStorage.getItem("servora:demo:alice")).run')
              r=await http.get('http://127.0.0.1:18085/runs/'+run,headers=ALICE);r.raise_for_status();return r.json()
            await cdp('Page.enable');await cdp('Network.enable');await cdp('Emulation.setTimezoneOverride',{'timezoneId':'Asia/Hong_Kong'});await cdp('Emulation.setDeviceMetricsOverride',{'width':1500,'height':1100,'deviceScaleFactor':1,'mobile':False})
            for name in ['consult-exchange','two-orders-change-mind','cancel-timeout-recover']:
              sandbox=output/name
              childenv={**env,'SERVORA_DATA_DIR':str(sandbox)}
              if name=='cancel-timeout-recover':childenv['SERVORA_DEMO_FAULT']='lost_cancel_response'
              api=spawn([sys.executable,'-m','uvicorn','api.servora:create_app','--factory','--host','127.0.0.1','--port','18085'],childenv,name+'-api')
              await ready('http://127.0.0.1:18085/health')
              worker=spawn([sys.executable,'-m','servora.worker'],childenv,name+'-worker')
              await cdp('Page.navigate',{'url':'http://127.0.0.1:15175/'})
              await js('sessionStorage.clear()');await cdp('Page.reload');await text('进入务行工作台')
              if name=='consult-exchange':
                await click('演示 operator');await text('暂无案件');await text('未运行 / 待完成');await shot('operations-empty');await click('切换账号')
              await click('演示 alice');await text('今天，需要解决什么')
              if name=='consult-exchange':await send('查询商品目录 shirt');await text('shirt-l')
              await send('alice@example.com');await text('身份已核验')
              if name=='consult-exchange':
                await send('A101 shirt-m 换成 shirt-l，使用 credit_card，有货就换')
              elif name=='two-orders-change-mind':
                await send('A101 shirt-m 退货，使用 credit_card；A100 修改配送地址');await text('确认此方案')
                await send('第一笔先别退货，有货就换 shirt-m 到 shirt-l，使用 credit_card；第二笔先不改地址')
              else:await send('取消 A100 不再需要')
              await text('等待你确认方案');before=await current();assert before['proposal']['status']=='displayed'
              await shot(name+'-proposal')
              await cdp('Page.reload');await text('等待你确认方案');after=await current();assert after['proposal']['id']==before['proposal']['id']
              count=await js('document.querySelectorAll(".service-message").length')
              await cdp('Network.emulateNetworkConditions',{'offline':True,'latency':0,'downloadThroughput':-1,'uploadThroughput':-1})
              await asyncio.sleep(1)
              await cdp('Network.emulateNetworkConditions',{'offline':False,'latency':0,'downloadThroughput':-1,'uploadThroughput':-1})
              await asyncio.sleep(1.5)
              assert await js('document.querySelectorAll(".service-message").length')==count
              await click('确认此方案')
              if name=='cancel-timeout-recover':
                await text('结果未知');unknown=await current();assert unknown['status']=='unknown';await shot(name+'-unknown')
                await cdp('Page.reload');await text('结果未知');await click('核实结果')
              await text('目标已核验完成');await shot(name+'-completed');state=await current();assert state['status']=='completed'
              with sqlite3.connect(sandbox/'retail.sqlite3') as db:
                effects=db.execute('SELECT count(*) FROM operations').fetchone()[0]
              assert effects==1,(name,effects)
              if name=='two-orders-change-mind':assert sum(g['status']=='withdrawn' for g in state['goals'])==2
              if name=='consult-exchange':assert state['result']['order']['exchange_new_items']==['shirt-l']
              if name=='cancel-timeout-recover':assert state['result']['order']['status']=='cancelled'
              report.append({'journey':name,'run_id':state['run_id'],'status':state['status'],'operation_count':effects,'goals':state['goals'],'refresh_retained_proposal':True,'offline_reconnect_no_duplicate_messages':True,'model':'scripted-v1'})
              (output/(name+'-state.json')).write_text(json.dumps(state,ensure_ascii=False,indent=2))
              if name=='cancel-timeout-recover':
                await click('切换账号');await click('演示 operator');await text('运营工作台');await text('未运行 / 待完成')
                await js('document.querySelector(".case-choice").click()');await text('运行时间线与失败定位');await text('state_recovery');await js('(()=>{const e=document.querySelector(".event-error details");e.open=true;e.scrollIntoView({block:"start"});})()');await shot('operations-recovery-trace')
                await click('只读回放');await text('只读回放已加载')
                for selector,value in [('[aria-label="文档 ID"]','browser-manual'),('[aria-label="文档版本"]','1'),('[aria-label="文档来源"]','browser-manual.md'),('[aria-label="文档正文"]','AX-10 supports cold wash.')]:await fill(selector,value)
                await js('(()=>{const e=document.querySelector("[aria-label=文档语言]");e.value="en";e.dispatchEvent(new Event("change",{bubbles:true}));})()')
                await click('导入并索引');await text('browser-manual · 1 · indexed');await click('发布此版本');await text('browser-manual · 1 · published')
                await js('document.querySelector(".document-row").scrollIntoView({block:"center"})')
                await shot('operations-knowledge-published')
                await click('切换账号');await click('演示 alice');await text('客户服务');await send('How should I wash AX-10?');await text('cold wash');await shot('customer-knowledge-evidence')
                ev=await current();assert ev['evidence_refs']
                # Force a real duplicate request with a different payload through the UI retry path.
                saved=await js('JSON.parse(sessionStorage.getItem("servora:demo:alice"))')
                raw=(await http.get('http://127.0.0.1:18085/runs/'+ev['run_id']+'/events',headers=OPS)).json()
                request_id=next(e['payload']['event_id'] for e in raw if e['kind']=='input')
                saved['attempt']={'endpoint':'messages','body':{'client_request_id':request_id,'message':'different request payload'}}
                await js('sessionStorage.setItem("servora:demo:alice",'+json.dumps(json.dumps(saved))+')')
                await cdp('Page.reload');await text('请求冲突');await shot('customer-request-conflict')
                await click('新建会话');await send('alice@example.com');await text('身份已核验');await send('查询订单 B200');await text('业务拒绝');await shot('customer-business-rejection')
                await click('切换账号');await click('演示 bob');await text('客户服务')
                await js('sessionStorage.setItem("servora:demo:bob",'+json.dumps(json.dumps({'run':ev['run_id'],'events':[]}))+')')
                await cdp('Page.reload');await text('run inaccessible');await shot('customer-cross-account-denied')
                denied=await http.get('http://127.0.0.1:18085/cases',headers=ALICE);assert denied.status_code==403
                denied=await http.get('http://127.0.0.1:18085/runs/'+state['run_id'],headers={'Authorization':'Bearer servora-demo-bob-token'});assert denied.status_code==403
              stop(worker);stop(api)
            (output/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2));print(json.dumps(report,ensure_ascii=False))
      finally:
        for p in list(reversed(processes)):stop(p)
        for log in logs:log.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',required=True);asyncio.run(main(parser.parse_args().output))
