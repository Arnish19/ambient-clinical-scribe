const assert = require('node:assert/strict')
const { execFileSync } = require('node:child_process')
const path = require('node:path')

const [playwright, executablePath, output, v2, v1, unavailable, api, cid] = process.argv.slice(2)
const { chromium } = require(playwright)
const saved = {
  Subjective: 'T004 reviewed <subjective> & context',
  Objective: 'T004 reviewed objective\nSecond recorded line',
  Assessment: 'T004 reviewed assessment',
  Plan: 'T004 reviewed plan',
}
const original = ['Generated symptoms', 'Generated findings', 'Generated assessment', 'Generated plan']
const button = (page, name) => page.getByRole('button', { name, exact: true })
const text = (page, value) => page.getByText(value, { exact: true })
const expander = (page, label) => page.locator('summary').filter({ hasText: label })
const originalSoap = page => page.getByTestId('stExpanderDetails')
const status = (page, value) => text(page, 'Review status · ' + value).waitFor()
const shot = (page, name) => page.screenshot({ path: path.join(output, name + '.png'), fullPage: true })

async function checkOriginal(page) {
  await expander(page, 'Original generated SOAP').click()
  const details = originalSoap(page)
  for (const value of original) await details.getByText(value, { exact: true }).waitFor()
  await page.waitForFunction(() => {
    const expander = document.querySelector('[data-testid="stExpanderDetails"]')
    const sections = expander.querySelectorAll('[data-testid="stText"]')
    const lastSection = sections[sections.length - 1]
    const editor = document.querySelector('[data-testid="stTextArea"]')
    const bottom = expander.getBoundingClientRect().bottom
    return lastSection.getBoundingClientRect().bottom <= bottom && bottom <= editor.getBoundingClientRect().top
  })
}

async function open(page, id = cid) {
  await page.getByRole('textbox', { name: 'Consultation ID' }).fill(id)
  await button(page, 'Open or reload consultation').click()
}

async function edit(page, sections) {
  for (const [name, value] of Object.entries(sections)) {
    const field = page.getByRole('textbox', { name, exact: true })
    await field.fill(value)
    await field.press('Tab')
  }
  const reason = page.getByRole('textbox', { name: 'Reason for SOAP edit' })
  await reason.fill('Task 004 synthetic review')
  await reason.press('Tab')
  await button(page, 'Save SOAP revision').click()
}

async function select(page, code, label) {
  const name = code + ' — ' + label
  const picker = page.getByTestId('stMultiSelect')
  const input = picker.getByRole('combobox')
  const option = page.getByRole('option', { name, exact: true })
  const selected = button(picker, 'Remove ' + name)
  const timeout = 2500

  // Clear-all can leave the menu open. A timed review refresh can close it.
  for (let attempt = 0; attempt < 3; attempt++) {
    try {
      await input.press('Escape', { timeout })
      if (!await selected.isVisible()) {
        await button(picker, 'Open').click({ timeout })
        await option.click({ timeout })
        await input.press('Escape', { timeout })
        await selected.waitFor({ timeout })
      }
      return
    } catch (error) {
      if (error.name !== 'TimeoutError' || attempt === 2) throw error
    }
  }
}

async function confirm(page) {
  await button(page, 'Confirm ICD selections').click()
  await status(page, 'ICD confirmed')
}

async function finalize(page) {
  await page.getByText('I confirm the saved SOAP', { exact: false }).click()
  await button(page, 'Finalize reviewed document').click()
}

async function theme(page, name, value) {
  await page.getByRole('radio', { name, exact: true }).click()
  await page.waitForFunction(color => getComputedStyle(document.documentElement)
    .getPropertyValue('--scribe-page').trim() === color, value)
}

async function layout(page, width) {
  const measurable = await page.waitForFunction(() => {
    const app = document.querySelector('[data-testid="stMainBlockContainer"]')
    const soap = app?.querySelectorAll('textarea')
    if (soap?.length !== 4 || !app.querySelector('[role="combobox"]')) return null
    const controls = [...app.querySelectorAll('textarea, input, button, summary')]
      .filter(el => el.getBoundingClientRect().width && el.getBoundingClientRect().height)
    function luminance(color) {
      const channels = color.match(/[\d.]+/g).slice(0, 3).map(value => Number(value) / 255)
      const [r, g, b] = channels.map(value => value <= 0.04045
        ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
      return 0.2126 * r + 0.7152 * g + 0.0722 * b
    }
    const unreadable = controls.filter(el => el.matches('textarea, input[type=text]') && !el.disabled)
      .flatMap(el => {
        let parent = el
        while (parent && getComputedStyle(parent).backgroundColor === 'rgba(0, 0, 0, 0)') parent = parent.parentElement
        const foreground = luminance(getComputedStyle(el).color)
        const background = parent ? luminance(getComputedStyle(parent).backgroundColor) : 1
        const ratio = (Math.max(foreground, background) + 0.05) / (Math.min(foreground, background) + 0.05)
        return ratio < 4.5 ? [{ name: el.ariaLabel, ratio }] : []
      })
    return {
      root: document.documentElement.scrollWidth,
      main: document.querySelector('[data-testid="stMain"]').scrollWidth,
      clipped: controls.filter(el => {
        const rect = el.getBoundingClientRect()
        return rect.left < 0 || rect.right > innerWidth + 1
      }).map(el => el.ariaLabel || el.textContent),
      soapFont: getComputedStyle(soap[0]).fontSize,
      unreadable,
    }
  })
  const metrics = await measurable.jsonValue()
  await measurable.dispose()
  assert.ok(metrics.root <= width && metrics.main <= width && !metrics.clipped.length, JSON.stringify(metrics))
  assert.ok(parseFloat(metrics.soapFont) >= 14, JSON.stringify(metrics))
  assert.deepEqual(metrics.unreadable, [])
}

async function download(page, label, file) {
  const control = label === 'Download finalized PDF'
    ? page.getByRole('link', { name: label, exact: true })
    : page.getByRole('button', { name: new RegExp('^(download )?' + label + '$') })
  const [downloaded] = await Promise.all([page.waitForEvent('download', { timeout: 12000 }), control.click()])
  assert.equal(await downloaded.failure(), null)
  const destination = path.join(output, file || downloaded.suggestedFilename())
  await downloaded.saveAs(destination)
  const extracted = execFileSync('pdftotext', [destination, '-'], { encoding: 'utf8' })
  return { extracted: extracted.replace(/\s+/g, ' '), filename: downloaded.suggestedFilename() }
}

async function reviewState() {
  const response = await fetch(api + '/api/v2/consultations/' + cid + '/review', {
    headers: { Authorization: 'Bearer test-reviewer' },
  })
  assert.equal(response.status, 200)
  return (await response.json()).data
}

async function walkthrough(browser) {
  const reachable = [v2, v1, unavailable, api].map(url => new URL(url).origin)
  const issues = []
  async function session(width, url = v2, credential = 'test-reviewer') {
    const context = await browser.newContext({
      viewport: { width, height: 960 },
      acceptDownloads: true,
      extraHTTPHeaders: credential ? { Authorization: 'Bearer ' + credential } : {},
    })
    await context.route('**/*', route => reachable.includes(new URL(route.request().url()).origin)
      ? route.continue() : route.abort())
    const page = await context.newPage()
    page.setDefaultTimeout(9000)
    page.on('pageerror', error => issues.push(error.message))
    page.on('console', message => {
      if (message.type() === 'error') issues.push(message.text())
    })
    await page.goto(url)
    await page.getByRole('heading', { name: 'Ambient Clinical Scribe' }).waitFor()
    return page
  }

  let page = await session(1440)
  await theme(page, 'Dark', '#101923')
  await theme(page, 'Light', '#f6f5f0')
  await open(page)
  await status(page, 'Generated')
  await checkOriginal(page)
  await layout(page, 1440)
  await shot(page, 'desktop-light-generated')
  await edit(page, saved)
  await status(page, 'Draft')
  await select(page, 'R05', 'Cough')
  await select(page, 'R51', 'Headache')
  await confirm(page)
  await button(page, 'Clear all').click()
  await page.getByText('Unsaved changes.', { exact: false }).waitFor()
  assert.equal(await button(page, 'Finalize reviewed document').count(), 0)
  await select(page, 'R51', 'Headache')
  await confirm(page)
  await page.context().close()

  page = await session(1440)
  await open(page)
  await status(page, 'ICD confirmed')
  await layout(page, 1440)
  for (const [name, value] of Object.entries(saved)) {
    assert.equal(await page.getByRole('textbox', { name, exact: true }).inputValue(), value)
  }
  await checkOriginal(page)
  await text(page, 'R51 — Headache').waitFor()
  await shot(page, 'desktop-dark-restored')
  await finalize(page)
  await status(page, 'Finalized')
  const current = await reviewState()
  const pdf = await download(page, 'Download finalized PDF', 'desktop-reviewed.pdf')
  assert.equal(pdf.filename, 'review-' + current.finalized_revision_id + '.pdf')
  for (const value of [...Object.values(saved), cid, current.finalized_revision_id, 'R51 — Headache']) {
    assert.ok(pdf.extracted.includes(value.replace(/\s+/g, ' ')), value)
  }
  for (const value of [...original, 'R05', 'Cough']) assert.ok(!pdf.extracted.includes(value), value)
  await shot(page, 'desktop-dark-finalized')
  await page.context().close()
  console.log('PASS desktop session restore, finalization and downloaded PDF content')

  for (const width of [768, 390]) {
    page = await session(width)
    await open(page)
    await status(page, 'Finalized')
    await layout(page, width)
    const editor = page.getByRole('textbox', { name: 'Plan', exact: true })
    await editor.fill('Task 004 updated plan at ' + width)
    await editor.press('Tab')
    await page.getByText('Unsaved changes.', { exact: false }).waitFor()
    assert.equal(await page.getByRole('link', { name: 'Download finalized PDF' }).count(), 0)
    await edit(page, {})
    await status(page, 'Draft')
    assert.equal(await text(page, 'R51 — Headache').count(), 0)
    await select(page, 'R51', 'Headache')
    await confirm(page)
    await layout(page, width)
    await text(page, 'Review status · ICD confirmed').scrollIntoViewIfNeeded()
    await shot(page, width + '-dark-confirmed')
    await theme(page, 'Light', '#f6f5f0')
    await layout(page, width)
    await finalize(page)
    await status(page, 'Finalized')
    await download(page, 'Download finalized PDF', width + '-reviewed.pdf')
    await shot(page, width + '-light-finalized')
    await open(page, '00000000-0000-0000-0000-000000000099')
    await text(page, 'This consultation or review is unavailable.').waitFor()
    assert.equal(await editor.count(), 0)
    await page.context().close()
    console.log('PASS ' + width + ' px review, themes, download and missing consultation')
  }

  for (const [url, credential, message] of [
    [v2, null, "Sign in through your organization's gateway to open a review."],
    [v2, 'test-expired', "Sign in through your organization's gateway to open a review."],
    [v2, 'test-other', 'This consultation or review is unavailable.'],
    [unavailable, 'test-reviewer', 'The review service is unavailable. Try again.'],
  ]) {
    page = await session(390, url, credential)
    if (credential) await open(page)
    await text(page, message).waitFor()
    assert.equal(await page.locator('textarea').count(), 0)
    await page.context().close()
  }
  console.log('PASS missing and expired authorization, invisible consultation and unavailable API')

  const stale = await session(390)
  await theme(stale, 'Light', '#f6f5f0')
  page = await session(390)
  await open(stale)
  await status(stale, 'Finalized')
  await open(page)
  await edit(page, { Plan: 'Task 004 cannot render \u202e directional override' })
  await status(page, 'Draft')
  await edit(stale, { Plan: 'Task 004 older browser session edit' })
  const conflict = text(stale, 'Another save changed this consultation. Reload it before applying your edits.')
  await assertActionError(stale, conflict, 'Save SOAP revision')
  await shot(stale, '390-light-conflict')
  await open(stale)
  await status(stale, 'Draft')
  assert.match(await stale.getByRole('textbox', { name: 'Plan', exact: true }).inputValue(), /cannot render/)
  await stale.context().close()
  await select(page, 'R51', 'Headache')
  await confirm(page)
  await finalize(page)
  const renderError = text(page, 'The PDF renderer cannot display some saved characters. Review the text before finalizing.')
  await assertActionError(page, renderError, 'Finalize reviewed document')
  await status(page, 'ICD confirmed')
  assert.equal(await page.getByRole('link', { name: 'Download finalized PDF' }).count(), 0)
  await shot(page, '390-dark-pdf-error')
  await page.context().close()
  console.log('PASS stale browser save and PDF render validation')

  page = await session(1440, v1, null)
  await theme(page, 'Light', '#f6f5f0')
  await theme(page, 'Dark', '#101923')
  const wav = Buffer.from('524946462600000057415645666d74201000000001000100401f0000803e00000200100064617461020000000000', 'hex')
  await page.locator('input[type=file]').setInputFiles({ name: 'synthetic.wav', mimeType: 'audio/wav', buffer: wav })
  await button(page, 'Upload audio').click()
  await button(page, 'Generate transcript').click()
  await text(page, 'Synthetic transcript for Task 004.').waitFor()
  await button(page, 'Generate SOAP draft').click()
  const draft = page.getByRole('textbox', { name: 'Subjective draft' })
  await draft.fill('Task 004 V1 session-only SOAP')
  await draft.press('Tab')
  await button(page, 'Mark SOAP as Reviewed').click()
  await button(page, 'Generate ICD-10 suggestions').click()
  await page.getByText('Select R51', { exact: true }).click()
  await button(page, 'Confirm ICD Selection').click()
  await text(page, 'ICD selection · Reviewed in this session').waitFor()
  await button(page, 'Prepare Session-Reviewed PDF').click()
  const reviewed = await download(page, 'Download Session-Reviewed PDF', 'v1-session-reviewed.pdf')
  assert.ok(reviewed.extracted.includes('Task 004 V1 session-only SOAP'))
  assert.ok(reviewed.extracted.includes('R51 — Headache'))
  const originalReport = expander(page, 'Original AI-Generated PDF')
  await originalReport.click()
  assert.equal(await originalReport.evaluate(el => getComputedStyle(el).backgroundColor), 'rgb(32, 62, 64)')
  await button(page, 'Prepare Original AI-Generated PDF').click()
  const generated = await download(page, 'Download Original AI-Generated PDF', 'v1-generated.pdf')
  assert.ok(generated.extracted.includes(original[0]))
  assert.ok(!generated.extracted.includes('Task 004 V1 session-only SOAP'))
  await shot(page, 'v1-desktop-dark-reviewed')
  const assessmentDraft = page.getByRole('textbox', { name: 'Assessment draft', exact: true })
  await assessmentDraft.fill('Possible finding.')
  await assessmentDraft.press('Tab')
  await page.getByText(/Assessment changed\. Refresh suggestions/).waitFor()
  assert.ok(await button(page, 'Confirm ICD Selection').isDisabled())
  assert.equal(await button(page, 'Download Session-Reviewed PDF').count(), 0)
  await button(page, 'Refresh suggestions').click()
  await text(page, 'No supported ICD-10 suggestion').waitFor()
  assert.equal(await text(page, 'Select R51').count(), 0)
  await text(page, 'ICD review pending').waitFor()
  await page.context().close()
  page = await session(1440, v1, null)
  await text(page, 'Consultation workflow').waitFor()
  assert.equal(await page.locator('textarea').count(), 0)
  await page.context().close()
  console.log('PASS V1 fallback upload-to-export with synthetic responses')

  assert.deepEqual(issues, [])
}

async function assertActionError(page, error, action) {
  await error.scrollIntoViewIfNeeded()
  const message = await error.boundingBox()
  const control = await button(page, action).boundingBox()
  const gap = control.y - (message.y + message.height)
  assert.ok(gap >= 0 && gap <= 112, `Expected error near ${action}, got gap of ${gap} px`)
}

;(async () => {
  const browser = await chromium.launch({ executablePath, args: ['--disable-background-networking'] })
  try {
    console.log('Chromium ' + browser.version())
    try {
      await walkthrough(browser)
    } catch (error) {
      for (const context of browser.contexts()) {
        for (const page of context.pages()) {
          console.error(await page.locator('[data-testid="stMain"]').ariaSnapshot())
        }
      }
      throw error
    }
  } finally {
    await browser.close()
  }
})().catch(error => {
  console.error(error)
  process.exitCode = 1
})
