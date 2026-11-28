const fs = require('node:fs');
const { chromium } = require('playwright');

async function verify() {
  const request = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (request.surface !== 'web' || request.check_ids.join() !== 'check-checkout') {
    throw new Error('unexpected checkout scope');
  }
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    await page.goto(request.system.target.endpoint_refs[0]);
    await page.getByRole('button', { name: 'Place order', exact: true }).click();
    const fields = ['run_id', 'journey_id', 'unit_id', 'system_id', 'attempt_id',
      'manifest_revision_consumed', 'check_ids', 'inputs', 'dependency_evidence'];
    const result = Object.fromEntries(fields.map(key => [key, request[key]]));
    try {
      await page.getByRole('heading', { name: 'Order confirmed', exact: true }).waitFor({ timeout: 800 });
      const orderId = await page.getByLabel('Order ID').textContent();
      if (!/^order-[1-9][0-9]*$/.test(orderId)) throw new Error('invalid visible order ID');
      Object.assign(result, { outcome: 'passed', observation: 'Browser displayed order confirmation',
        outputs: { order_id: orderId } });
    } catch {
      Object.assign(result, { outcome: 'failed', observation: 'Submission confirmation unavailable', outputs: {} });
    }
    process.stdout.write(JSON.stringify(result));
  } finally {
    await browser.close();
  }
}

verify().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
