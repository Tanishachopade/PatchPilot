// Browser end-to-end flow for the PatchPilot web UI (driven by
// tests/integration/test_web_browser.py). Uses the Node Playwright package.
//   node web_flow.cjs BASE_URL TOKEN REPO_URL ISSUE RATIONALE_SNIPPET SCREENSHOT_DIR
// Prints one JSON line with what it observed; exits non-zero on any failed check.
const { chromium } = require('playwright');

function check(condition, message) {
  if (!condition) throw new Error('check failed: ' + message);
}

(async () => {
  const [base, token, repoUrl, issue, rationale, shots] = process.argv.slice(2);
  const result = { statesSeen: [] };
  const browser = await chromium.launch();
  try {
    // 1. Without the token: only the sign-in form; a wrong token is refused.
    const stranger = await browser.newPage();
    await stranger.goto(base);
    await stranger.getByRole('textbox', { name: 'Access token' }).waitFor();
    check((await stranger.getByRole('textbox', { name: 'GitHub repository URL' }).count()) === 0, 'no form before sign-in');
    await stranger.getByRole('textbox', { name: 'Access token' }).fill('wrong-token');
    await stranger.getByRole('button', { name: 'Sign in' }).click();
    await stranger.getByText('The access token is not valid.').waitFor();
    check(!(await stranger.locator('body').innerText()).includes('New run'), 'no pages for strangers');
    await stranger.close();

    // 2. Sign in with the link; the token leaves the address bar.
    const page = await browser.newPage({ viewport: { width: 1400, height: 1000 } });
    const errors = [];
    page.on('pageerror', (e) => errors.push(String(e)));
    await page.goto(`${base}/?token=${token}`);
    await page.getByRole('textbox', { name: 'GitHub repository URL' }).waitFor();
    check(!page.url().includes(token), 'token removed from the URL');
    await page.screenshot({ path: `${shots}/1-new-run.png` });

    // 3. Invalid input is refused with a message.
    await page.getByRole('textbox', { name: 'GitHub repository URL' }).fill('http://example.com/not/github');
    await page.getByRole('textbox', { name: 'Issue description' }).fill(issue);
    await page.getByRole('button', { name: 'Start run' }).click();
    await page.getByText('The repository URL is not accepted.').waitFor();

    // 4. Submit the real run.
    await page.getByRole('textbox', { name: 'GitHub repository URL' }).fill(repoUrl);
    await page.getByRole('textbox', { name: 'Issue description' }).fill(issue);
    await page.getByRole('button', { name: 'Start run' }).click();
    await page.getByText('Run queued.').waitFor();
    result.urlAfterSubmit = page.url();

    // 5. Monitor live progress until the review appears (no manual reload).
    const deadline = Date.now() + 300000;
    while (Date.now() < deadline) {
      const text = await page.locator('[data-testid="stMain"]').innerText();
      for (const state of ['Queued', 'Preparing (cloning)', 'Running', 'Finished', 'Failed']) {
        if (text.includes(state) && !result.statesSeen.includes(state)) result.statesSeen.push(state);
      }
      if (text.includes('Patch review')) break;
      check(!text.includes('The run failed'), 'the run failed: ' + text.slice(0, 2000));
      await page.waitForTimeout(500);
    }
    await page.getByText('Patch review').waitFor({ timeout: 5000 });
    await page.screenshot({ path: `${shots}/2-review.png`, fullPage: true });
    const main = await page.locator('[data-testid="stMain"]').innerText();
    check(main.includes('Review state: Waiting for review'), 'pending review');
    const codes = await page.locator('[data-testid="stCode"]').allInnerTexts();
    check(codes.some((c) => c.includes('+    return a + b')), 'diff shown');
    check(!main.includes(rationale), 'no model reasoning shown');
    check((await page.locator('[data-testid="stDownloadButton"]').count()) === 0, 'no download button');
    result.fingerprintShown = codes.find((c) => /^[0-9a-f]{64}$/.test(c.trim()))?.trim();

    // 6. Approve (name + confirmation), then export to a new file.
    await page.getByRole('textbox', { name: 'Your name' }).first().fill('Browser reviewer');
    await page.getByText('I reviewed this exact patch').click();
    await page.getByRole('button', { name: 'Approve', exact: true }).click();
    await page.getByText('Patch approved.').waitFor();
    await page.getByRole('button', { name: 'Export approved patch to a new file' }).click();
    await page.getByText('Patch exported to a new file.').waitFor();
    const after = await page.locator('[data-testid="stCode"]').allInnerTexts();
    result.exportPath = after.map((c) => c.trim()).find((c) => c.endsWith('.patch'));
    check(result.exportPath, 'export path shown');
    await page.screenshot({ path: `${shots}/3-exported.png`, fullPage: true });

    // 7. Runs list and an observability page.
    await page.getByRole('link', { name: 'Runs', exact: true }).click();
    await page.getByText('Open run details').waitFor();
    check((await page.locator('[data-testid="stMain"]').innerText()).includes('Runs'), 'runs page');
    await page.getByRole('link', { name: 'Overview', exact: true }).click();
    await page.getByText('Read-only observability dashboard.').waitFor();
    result.pageErrors = errors;
    check(errors.length === 0, 'no page errors: ' + errors.join('; '));
    console.log(JSON.stringify(result));
  } finally {
    await browser.close();
  }
})().catch((err) => {
  console.error(String(err && err.stack ? err.stack : err));
  process.exit(1);
});
