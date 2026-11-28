const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium, expect } = require(require.resolve('@playwright/test', {
    paths: [process.env.PVI_PLAYWRIGHT_ROOT || path.resolve(__dirname, '../apps/web')],
}));

async function check(profileDirectory, width, indexedPage) {
    const { url, token } = JSON.parse(fs.readFileSync(path.join(profileDirectory, 'data/runtime/session.json')));
    const browser = await chromium.launch();
    try {
        const page = await browser.newPage({ viewport: { width, height: 720 } });
        const errors = [];
        page.on('pageerror', error => errors.push(error.message));
        await page.goto(`${url}/#token=${token}`);
        await page.getByRole('button', { name: '人物', exact: true }).click();
        const faces = page.locator('.people-wall button');
        await expect(faces).toHaveCount(4);
        const pager = page.getByRole('navigation', { name: '人物分页', includeHidden: true });
        if (indexedPage) {
            await expect(pager).toBeVisible();
            await expect(pager.getByRole('button', { name: '下一页' })).toBeDisabled();
        } else {
            await expect(pager).toBeHidden();
        }
        let result;
        let savedAndUndone = false;
        for (const face of await faces.all()) {
            await face.click();
            const dialog = page.locator('.people-dialog');
            const candidate = dialog.locator('details', { hasText: '候选邻域' });
            await expect(dialog).toBeVisible();
            await expect(candidate.locator('summary')).toBeVisible();
            await expect(candidate).not.toHaveAttribute('open', '');
            const [reply] = await Promise.all([
                page.waitForResponse(r => r.url().includes('/api/pvi/people-neighbors?')),
                candidate.locator('summary').press('Enter'),
            ]);
            assert.equal(reply.status(), 200);
            result = await reply.json();
            await expect(candidate.getByRole('status')).toHaveText('半径范围已覆盖');
            if (result.items.length) {
                const slider = candidate.getByRole('slider', { name: '局部树合并步数' });
                await expect(slider).toBeVisible();
                await slider.focus();
                await slider.press('Home');
                await expect(candidate.locator('article')).toHaveCount(result.local_tree.faces.length);
                await slider.press('End');
                await expect(candidate.locator('article')).toHaveCount(1);
                await expect.poll(() => candidate.locator('img').evaluateAll(imgs =>
                    imgs.every(img => img.complete && img.naturalWidth > 0))).toBe(true);
                if (indexedPage) {
                    const saveGroup = candidate.getByRole('button', { name: '保存为人物组' });
                    if (await saveGroup.count()) {
                        await slider.press('Home');
                        await candidate.getByRole('textbox', { name: '候选组名' }).fill('映射邻域演练');
                        await saveGroup.click();
                        await expect(dialog).not.toBeVisible();
                        await face.click();
                        await expect(dialog.getByText('映射邻域演练 · 1 人')).toBeVisible();
                        await page.keyboard.press('Escape');
                        await page.getByRole('button', { name: '撤销', exact: true }).click();
                        await expect.poll(async () => {
                            const id = await face.getAttribute('data-face');
                            const response = await page.request.get(url + '/api/pvi/people?' + new URLSearchParams({face:id}));
                            return (await response.json()).saved_group;
                        }).toBeNull();
                        savedAndUndone = true;
                    }
                }
                break;
            }
            await page.keyboard.press('Escape');
            await expect(dialog).not.toBeVisible();
        }
        assert.ok(result?.items.length);
        if (indexedPage) assert.ok(savedAndUndone);
        assert.deepEqual(errors, []);
        return { result, width, faces: 4, errors, indexed_page: indexedPage, saved_and_undone: savedAndUndone };
    } finally {
        await browser.close();
    }
}

check(process.argv[2], Number(process.argv[3]), process.argv[4] === 'true')
    .then(value => console.log(JSON.stringify(value)))
    .catch(error => { console.error(error); process.exitCode = 1; });
