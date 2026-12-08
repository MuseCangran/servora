import test from 'node:test'
import assert from 'node:assert/strict'
import { canConfirm } from '../src/lib/proposals.js'
test('only displayed, unexpired server proposal is confirmable', () => {
  const p={status:'displayed',expires_at:200,id:'p',version:1}
  assert.equal(canConfirm(p,100),true)
  assert.equal(canConfirm({...p,status:'unknown'},100),false)
  assert.equal(canConfirm({...p,status:'invalidated'},100),false)
  assert.equal(canConfirm(p,201),false)
  assert.equal(canConfirm(null,100),false)
})
