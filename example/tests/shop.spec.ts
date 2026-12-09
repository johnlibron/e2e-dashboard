import { test, expect } from './fixtures';

// A tiny fake app served from page.route, so the demo needs no server or network.
test.beforeEach(async ({ page }) => {
  await page.route('http://demo.local/**', async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === '/') {
      return route.fulfill({
        contentType: 'text/html',
        body: `<html><head><title>Demo shop</title></head><body><h1>Demo shop</h1><button>Checkout</button><p id=out></p>
<script>
  console.log('shop booted');
  document.querySelector('button').onclick = async () => {
    const r = await fetch('/api/orders', { method: 'POST', headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ sku: 'ABC-1', qty: 1, card: { number: '4111', password: 'hunter2' } }) });
    document.querySelector('#out').textContent = r.ok ? 'Order placed' : 'Something went wrong';
    if (!r.ok) console.error('checkout failed', r.status);
  };
</script></body></html>`,
      });
    }
    if (pathname === '/api/orders' && route.request().headers()['x-fail'] !== '1') {
      return route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ id: 42, token: 'secret' }) });
    }
    return route.fulfill({ status: 500, contentType: 'application/json', body: '{"error":"payment service unavailable"}' });
  });
});

test('places an order', async ({ page }) => {
  await page.goto('/');
  await test.step('check out', async () => {
    await page.getByRole('button', { name: 'Checkout' }).click();
  });
  await expect(page.getByText('Order placed')).toBeVisible();
});

test('shows the order confirmation when payment is down', async ({ page }) => {
  await page.setExtraHTTPHeaders({ 'x-fail': '1' });
  await page.goto('/');
  await page.getByRole('button', { name: 'Checkout' }).click();
  await expect(page.getByText('Order placed')).toBeVisible({ timeout: 2000 });
});
