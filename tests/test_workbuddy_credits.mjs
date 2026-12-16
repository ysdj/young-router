import assert from 'node:assert/strict'
import test from 'node:test'
import { fetchPersonalCredits } from '../young_router/adapters/workbuddy_credits.mjs'

const credential = { accessToken: 'fake', uid: 'example', domain: 'www.codebuddy.cn' }

test('personal balance uses the current billing cycles from the official summary', async () => {
  const packages = [
    { CycleRemainCapacity: '0', CycleTotalCapacity: '5000' },
    { CycleRemainCapacity: 0, CycleTotalCapacity: '200' },
  ]
  const fetchSummary = async (url, request) => {
    assert.equal(url, 'https://www.codebuddy.cn/billing/meter/get-user-resource-summary')
    assert.equal(request.method, 'POST')
    assert.equal(request.headers.Authorization, 'Bearer fake')
    assert.equal(request.headers['X-User-Id'], 'example')
    assert.equal(request.body, '{}')
    return Response.json({ code: 0, data: { Packages: packages } })
  }
  assert.deepEqual(await fetchPersonalCredits(credential, fetchSummary), { total: 0 })
  packages.push({ CycleRemainCapacity: '3.25' }, { CycleRemainCapacity: 2 })
  assert.deepEqual(await fetchPersonalCredits(credential, fetchSummary), { total: 5.25 })
})

test('no readable summary cannot become either zero or a package inventory balance', async () => {
  for (const response of [
    Response.json({}, { status: 503 }),
    Response.json({ code: 14018, data: { Packages: [] } }),
    Response.json({ code: 0, data: { Response: { Data: { Accounts: [{ CycleCapacityRemainPrecise: '150000' }] } } } }),
    Response.json({ code: 0, data: { Packages: [{ CycleRemainCapacity: null }] } }),
  ]) {
    let calls = 0
    await assert.rejects(fetchPersonalCredits(credential, async () => {
      calls++
      return response
    }))
    assert.equal(calls, 1)
  }
})
