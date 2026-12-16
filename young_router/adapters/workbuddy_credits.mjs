const PERSONAL_CREDIT_SUMMARY = 'https://www.codebuddy.cn/billing/meter/get-user-resource-summary'

export async function fetchPersonalCredits(credential, fetchSummary = fetch) {
  const headers = {
    Authorization: `Bearer ${credential.accessToken}`,
    Accept: 'application/json',
    'Content-Type': 'application/json',
  }
  if (credential.uid) headers['X-User-Id'] = credential.uid
  if (credential.domain) headers['X-Domain'] = credential.domain

  const response = await fetchSummary(PERSONAL_CREDIT_SUMMARY, {
    method: 'POST', headers, body: '{}', redirect: 'error', signal: AbortSignal.timeout(8000),
  })
  if (!response.ok) throw new Error(`WorkBuddy credit summary returned HTTP ${response.status}`)
  const { code, data } = await response.json()
  if (code !== 0 || !Array.isArray(data?.Packages)) {
    throw new Error('WorkBuddy credit summary did not report account balances')
  }

  // Match the desktop app's balance: sum the remaining credit in its current
  // billing cycles. The resource inventory can also contain non-credit points.
  let total = 0
  for (const item of data.Packages) {
    const value = item?.CycleRemainCapacity
    const amount = typeof value === 'string' && value.trim() !== '' ? Number(value) : value
    if (!Number.isFinite(amount)) throw new Error('WorkBuddy credit summary reported an invalid balance')
    total += Math.max(0, amount)
  }
  if (!Number.isFinite(total)) throw new Error('WorkBuddy credit summary reported an invalid total')
  return { total }
}
