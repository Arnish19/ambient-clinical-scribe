const assert = require('node:assert/strict')

const [playwright, executablePath, api, frontend, consultation, otherConsultation] = process.argv.slice(2)
const { chromium } = require(playwright)
const short = process.env.ACS_TEST_SHORT
const reviewer = process.env.ACS_TEST_REVIEWER
const outsider = process.env.ACS_TEST_OUTSIDER
const path = api + '/api/v2/consultations/' + consultation
const separation = "Sign in through your organization's gateway to open a review."
const plan = 'Task 005 authenticated synthetic plan'
const source = 'Patient: No fever.'
const button = (page, name) => page.getByRole('button', { name, exact: true })
const status = (page, value) => page.getByText('Review status · ' + value, { exact: true }).waitFor()
const headers = token => token ? { Authorization: 'Bearer ' + token } : {}

async function open(page, id) {
  await page.getByRole('textbox', { name: 'Consultation ID' }).fill(id)
  await button(page, 'Open or reload consultation').click()
}

async function denied(response, expected) {
  assert.equal(response.status(), expected)
  assert.equal(response.headers()['cache-control'], 'no-store')
  const body = await response.json()
  assert.equal(body.data, undefined)
  assert.ok(!JSON.stringify(body).includes(plan))
}

async function run(browser) {
  const context = await browser.newContext({ extraHTTPHeaders: headers(short), viewport: { width: 1440, height: 960 } })
  await context.route('**/*', route => {
    const origin = new URL(route.request().url()).origin
    return origin === frontend || origin === api ? route.continue() : route.abort()
  })
  const page = await context.newPage()
  page.setDefaultTimeout(12000)
  const sockets = []
  page.on('websocket', connection => {
    if (connection.url().endsWith('/_stcore/stream')) sockets.push(connection)
  })
  await page.goto(frontend)
  await open(page, consultation)
  await status(page, 'Generated')
  await page.setViewportSize({ width: 390, height: 960 })
  const evidence = page.getByText('Transcript evidence', { exact: true })
  await evidence.click()
  const scope = page.getByTestId('stExpander').filter({ has: evidence })
  for (const [theme, color] of [['Dark', '#101923'], ['Light', '#f6f5f0']]) {
    await page.getByRole('radio', { name: theme, exact: true }).click()
    await page.waitForFunction(value => getComputedStyle(document.documentElement)
      .getPropertyValue('--scribe-page').trim() === value, color)
    await scope.getByText('1.200–2.300 s', { exact: true }).waitFor()
    assert.equal(await scope.getByText(source, { exact: true }).count(), 2)
    assert.equal(await scope.getByText('Missing transcript evidence. Excluded from the generated SOAP.',
      { exact: true }).count(), 1)
    assert.equal(await page.getByRole('textbox', { name: 'Objective', exact: true }).inputValue(),
      'Not documented in transcript')
    assert.ok(await scope.evaluate(element => element.scrollWidth <= element.clientWidth + 1))
  }
  console.log('PASS linked transcript snippet, timestamps, and missing evidence at 390 px in both themes')
  assert.equal(sockets.length, 1)
  assert.equal(sockets[0].isClosed(), false)
  await page.getByRole('textbox', { name: 'Plan', exact: true }).fill(plan)
  await page.getByRole('textbox', { name: 'Plan', exact: true }).press('Tab')
  await page.getByRole('textbox', { name: 'Reason for SOAP edit' }).fill('Synthetic review verification')
  await page.getByRole('textbox', { name: 'Reason for SOAP edit' }).press('Tab')
  await button(page, 'Save SOAP revision').click()
  await status(page, 'Draft')
  await page.getByTestId('stMultiSelect').getByRole('button', { name: 'Open', exact: true }).click()
  await page.getByRole('option', { name: 'R51 — Headache', exact: true }).click()
  await page.getByRole('combobox').press('Escape')
  await button(page, 'Confirm ICD selections').click()
  await status(page, 'ICD confirmed')
  await page.getByText('I confirm the saved SOAP', { exact: false }).click()
  await button(page, 'Finalize reviewed document').click()
  await status(page, 'Finalized')

  const link = page.getByRole('link', { name: 'Download finalized PDF' })
  const pdf = await link.getAttribute('href')
  assert.ok(pdf.startsWith(path + '/review-finalizations/'))
  const [received] = await Promise.all([page.waitForEvent('download', { timeout: 12000 }), link.click()])
  assert.equal(await received.failure(), null)
  const response = await context.request.get(pdf)
  assert.equal(response.status(), 200)
  assert.equal(response.headers()['content-type'], 'application/pdf')
  assert.equal(response.headers()['cache-control'], 'no-store')
  assert.ok((await response.body()).subarray(0, 5).equals(Buffer.from('%PDF-')))
  console.log('PASS expiring adapter authenticates the WebSocket, V2 mutations and direct PDF download')

  assert.equal((await context.request.post(api + '/__test__/expire-short-credential')).status(), 204)
  await denied(await context.request.get(pdf), 401)
  await denied(await context.request.post(path + '/review-finalizations'), 401)
  await page.getByText(separation, { exact: true }).waitFor()
  assert.equal(await page.locator('textarea').count(), 0)
  assert.equal(await page.getByText(source, { exact: true }).count(), 0)
  assert.equal(await link.count(), 0)
  assert.equal(sockets.length, 1)
  assert.equal(sockets[0].isClosed(), false)
  await open(page, consultation)
  await page.getByText(separation, { exact: true }).waitFor()
  assert.equal(await page.locator('textarea').count(), 0)
  console.log('PASS expired credential denied immediately for HTTP and cleared on the original open WebSocket')

  await context.setExtraHTTPHeaders(headers(reviewer))
  await page.reload()
  await open(page, consultation)
  await status(page, 'Finalized')
  assert.equal(await page.getByRole('textbox', { name: 'Plan', exact: true }).inputValue(), plan)
  await context.setExtraHTTPHeaders(headers(outsider))
  await page.reload()
  await page.getByRole('textbox', { name: 'Consultation ID' }).waitFor()
  assert.equal(await page.getByRole('textbox', { name: 'Consultation ID' }).inputValue(), '')
  assert.equal(await page.locator('textarea').count(), 0)
  await open(page, consultation)
  await page.getByText('This consultation or review is unavailable.', { exact: true }).waitFor()
  await denied(await context.request.get(path + '/review'), 404)
  assert.equal(await page.getByText(source, { exact: true }).count(), 0)
  await denied(await context.request.get(pdf, { headers: headers(outsider) }), 404)
  await denied(await context.request.get(pdf.replace(consultation, otherConsultation),
    { headers: headers(outsider) }), 404)
  await context.setExtraHTTPHeaders({})
  await page.reload()
  await page.getByText(separation, { exact: true }).waitFor()
  assert.equal(await page.locator('textarea').count(), 0)
  console.log('PASS renewed session restores the review, identity change and sign-out clear the workspace')
  await context.close()
}

;(async () => {
  const browser = await chromium.launch({ executablePath, args: ['--disable-background-networking'] })
  try {
    await run(browser)
  } finally {
    await browser.close()
  }
})().catch(error => {
  console.error(error)
  process.exitCode = 1
})
