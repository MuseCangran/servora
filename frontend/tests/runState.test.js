import test from 'node:test'
import assert from 'node:assert/strict'
import {mergeEvents, statusLabel, canApprove, parseSSE} from '../src/lib/runState.js'

test('reconnect deduplicates by run and seq without losing published history',()=>{
  const a={run_id:'r',seq:1,kind:'published',payload:{text:'核验完成'}}
  const b={run_id:'r',seq:3,kind:'proposal_displayed',payload:{proposal:{id:'p'}}}
  assert.deepEqual(mergeEvents([a,b],[b,a,{...a,run_id:'other'}]).map(x=>[x.run_id,x.seq]),[['r',1],['other',1],['r',3]])
})
test('unknown and expired are not successful or confirmable',()=>{
  assert.match(statusLabel('unknown'),/未知/)
  assert.ok(!statusLabel('unknown').includes('成功'))
  assert.equal(canApprove({status:'unknown',proposal:{status:'displayed',expires_at:9999999999}}),false)
  assert.equal(canApprove({status:'waiting_confirmation',proposal:{status:'displayed',expires_at:1}}),false)
  assert.equal(canApprove({status:'waiting_confirmation',proposal:{status:'displayed',expires_at:9999999999}}),true)
})
test('SSE parser tolerates split records and ignores heartbeats',()=>{
  let first=parseSSE('id: 1\nevent: update\ndata: {"seq":1}\n\n: heartbeat\n\nid: 2\nda')
  assert.equal(first.events.length,1)
  const next=parseSSE(first.rest+'ta: {"seq":2}\n\n')
  assert.equal(next.events[0].seq,2)
  assert.equal(next.rest,'')
})

test('late snapshot cannot resurrect an old proposal after a newer state',async()=>{
  const {latestSnapshot}=await import('../src/lib/runState.js')
  const current={run_id:'r',state_version:10,proposal:{status:'completed'}}
  assert.equal(latestSnapshot(current,{run_id:'r',state_version:8,proposal:{status:'displayed'}}),current)
})

test('proposal diff shows only server changes and preserves exact amounts',async()=>{
  const {proposalRows}=await import('../src/lib/runState.js')
  const rows=proposalRows({before:{status:'delivered',address:{city:'NY'},amount:'89.00'},after:{status:'exchange requested',address:{city:'NY'},amount:'99.00'}})
  assert.deepEqual(rows.map(r=>[r.field,r.before,r.after]),[['status','delivered','exchange requested'],['amount','89.00','99.00']])
})

test('terminal delivery failure permits recovery while a lost network response retains original request',async()=>{
  const {retainAttempt}=await import('../src/lib/runState.js')
  assert.equal(retainAttempt({status:503,terminal:true}),false)
  assert.equal(retainAttempt({status:503}),true)
  assert.equal(retainAttempt({message:'Failed to fetch'}),true)
  assert.equal(retainAttempt({status:409}),false)
})
