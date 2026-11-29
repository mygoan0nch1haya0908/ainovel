// Read-only browser regression: never submit a form or call a model.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const assert = require('node:assert/strict');

(async () => {
  const browser = await chromium.launch({headless: true, channel: 'msedge'});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto('http://127.0.0.1:8001/chapter-test');
    const before = await page.locator('form[data-outline-setup]').evaluate(form => [...new FormData(form).keys()]);
    await page.getByRole('button', {name: '世界设定与文风', exact: true}).click();
    await page.locator('#setting_style').fill('世界规则。'.repeat(1000));
    assert.equal(await page.locator('#setting_style').isVisible(), true);
    assert.equal(await page.locator('#provisional_ending').isVisible(), false);
    await page.getByRole('button', {name: '暂定结局', exact: true}).click();
    assert.equal(await page.locator('#provisional_ending').isVisible(), true);
    const after = await page.locator('form[data-outline-setup]').evaluate(form => [...new FormData(form).keys()]);
    assert.deepEqual(after, before, 'switching sections must not disable or remove form fields');
    assert.equal((await page.locator('#setting_style').inputValue()).length, 5000);
    // Native invalid events must reveal the first invalid field, even in a closed panel.
    await page.getByRole('button', {name: '世界设定与文风', exact: true}).click();
    await page.locator('#setting_style').fill('');
    await page.locator('#project_title').fill('测试小说');
    await page.getByRole('button', {name: '暂定结局', exact: true}).click();
    await page.locator('form[data-outline-setup]').evaluate(form => form.reportValidity());
    assert.equal(await page.locator('#setting_style').isVisible(), true);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'setting_style');
    await page.getByRole('button', {name: '模型与创建设置', exact: true}).click();
    await page.locator('input[name="setup_mode"][value="single_chapter"]').check();
    assert.equal(await page.locator('#book_outline').isDisabled(), true);
    assert.equal(await page.locator('#chapter_outline').evaluate(field => field.required), true);
    await page.getByRole('button', {name: '单章大纲与建议', exact: true}).click();
    assert.equal(await page.locator('#chapter_outline').isVisible(), true);
    await page.getByRole('button', {name: '模型与创建设置', exact: true}).click();
    await page.locator('input[name="setup_mode"][value="hierarchical"]').check();
    assert.equal(await page.locator('#book_outline').isDisabled(), false);
    await page.getByRole('button', {name: '世界设定与文风', exact: true}).click();
    for (const width of [1440, 900, 390]) {
      await page.setViewportSize({width, height: 900});
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true, `overflow at ${width}`);
    }
    assert.deepEqual(errors, []);
    await page.screenshot({path: '.superpowers/workspace-mobile.png', fullPage: true});
    await page.setViewportSize({width:1440,height:1000});
    await page.screenshot({path: '.superpowers/workspace-desktop.png', fullPage: true});
    const plain = await browser.newPage({javaScriptEnabled:false});
    await plain.goto('http://127.0.0.1:8001/chapter-test');
    assert.equal(await plain.locator('#setting_style').isVisible(), true);
    assert.equal(await plain.locator('#provisional_ending').isVisible(), true);
    await plain.close();
    for (const path of [
      '/projects/b24fff31-a93d-4ab0-993a-a2f452da4f1d',
      '/stages/e7090a33-3ace-403f-a0b7-8f979f607229',
      '/workflows/2b07427b-6ed8-41ac-a2d1-e7ff346cf3e8',
      '/projects/b24fff31-a93d-4ab0-993a-a2f452da4f1d/memory',
    ]) {
      const response = await page.goto('http://127.0.0.1:8001' + path);
      assert.equal(response.status(),200);
      for (const width of [1440,390]) {
        await page.setViewportSize({width,height:900});
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1),true,`${path}: overflow at ${width}`);
      }
    }
    assert.deepEqual(errors, []);
    await page.goto('http://127.0.0.1:8001/chapter-test');
    page.once('dialog', dialog => dialog.dismiss());
    await page.locator('form[data-outline-setup]').evaluate(form => form.dispatchEvent(new Event('submit', {bubbles:true,cancelable:true})));
    assert.equal(await page.locator('form[data-outline-setup]').getAttribute('aria-busy'), null);
    page.once('dialog', dialog => dialog.accept());
    // Synthetic event exercises feedback only; dispatchEvent never performs a POST.
    await page.locator('form[data-outline-setup]').evaluate(form => form.dispatchEvent(new Event('submit', {bubbles:true,cancelable:true})));
    assert.equal(await page.locator('form[data-outline-setup]').getAttribute('aria-busy'), 'true');
    console.log('Workspace UI: navigation, long text, payload, validation, responsive layout passed');
  } finally { await browser.close(); }
})().catch(error => {console.error(error); process.exitCode = 1;});
