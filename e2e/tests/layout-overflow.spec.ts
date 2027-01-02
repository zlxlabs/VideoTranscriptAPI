import { expect, test } from '@playwright/test';
import { resetBackend } from '../reset-backend';

const baseURL = process.env.VTA_BROWSER_PORT
  ? `http://127.0.0.1:${process.env.VTA_BROWSER_PORT}`
  : '';
const longUrl = `https://x.com/${'L'.repeat(220)}`;
const longTitle = `LongTitle${'T'.repeat(220)}`;
const viewports = [
  { name: 'desktop', width: 1280, height: 800 },
  { name: 'mobile', width: 375, height: 667 },
];

test.beforeEach(async ({ request }) => {
  if (!baseURL) throw new Error('VTA_BROWSER_PORT must be set by the browser test runner');
  await resetBackend(request, baseURL);
});

async function expectNoHorizontalOverflow(page: import('@playwright/test').Page): Promise<void> {
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth, 'document must not scroll horizontally').toBeLessThanOrEqual(
    dimensions.clientWidth,
  );
}

async function expectControlsInsideCards(
  page: import('@playwright/test').Page,
  cardSelector: string,
  controlSelector: string,
  referenceSelector: string,
): Promise<void> {
  const reference = await page.locator(referenceSelector).first().boundingBox();
  expect(reference, 'short-text reference control must be visible').not.toBeNull();
  const controls = await page.locator(cardSelector).evaluateAll((cards, selector) =>
    cards.flatMap((card) => {
      const cardBox = card.getBoundingClientRect();
      return Array.from(card.querySelectorAll(selector)).map((control) => {
        const box = control.getBoundingClientRect();
        return {
          label: control.textContent?.trim() ?? '',
          cardLeft: cardBox.left,
          cardRight: cardBox.right,
          cardTop: cardBox.top,
          cardBottom: cardBox.bottom,
          left: box.left,
          right: box.right,
          top: box.top,
          bottom: box.bottom,
          height: box.height,
        };
      });
    }),
    controlSelector,
  );
  expect(controls.length, 'cards must contain measurable controls').toBeGreaterThan(0);
  for (const control of controls) {
    expect(control.left, `${control.label} left edge must stay inside its card`).toBeGreaterThanOrEqual(
      control.cardLeft - 0.5,
    );
    expect(control.right, `${control.label} right edge must stay inside its card`).toBeLessThanOrEqual(
      control.cardRight + 0.5,
    );
    expect(control.top, `${control.label} top edge must stay inside its card`).toBeGreaterThanOrEqual(
      control.cardTop - 0.5,
    );
    expect(control.bottom, `${control.label} bottom edge must stay inside its card`).toBeLessThanOrEqual(
      control.cardBottom + 0.5,
    );
    expect(control.height, `${control.label} must remain a single-line control`).toBeLessThanOrEqual(
      (reference?.height ?? 0) * 1.3,
    );
  }
}

for (const viewport of viewports) {
  test(`recent tasks keep long text and actions inside cards at ${viewport.name}`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await page.addInitScript(({ longUrlValue, longTitleValue }) => {
      localStorage.setItem('vta_task_history', JSON.stringify([
        {
          id: 'layout-long',
          title: longTitleValue,
          url: longUrlValue,
          original_text: ` ${longUrlValue} `,
          timestamp: '2026-10-21T12:00:00.000Z',
          view_token: 'browser-fixture-view',
        },
        {
          id: 'layout-short',
          title: 'Short reference task',
          url: 'https://x.com/short',
          original_text: 'https://x.com/short',
          timestamp: '2026-10-21T11:00:00.000Z',
          view_token: 'browser-fixture-view',
        },
      ]));
    }, { longUrlValue: longUrl, longTitleValue: longTitle });
    await page.goto('/add_task_by_web');

    const longCard = page.locator('.history-item:has([data-task-id="layout-long"])');
    await expect(longCard).toBeVisible();
    await expect(longCard.locator('.history-title')).toHaveText(longTitle);
    await expectNoHorizontalOverflow(page);
    await expectControlsInsideCards(
      page,
      '.history-item',
      '.history-btn',
      '.history-item:has([data-task-id="layout-short"]) .history-btn',
    );
    await expect(longCard.locator('.history-original-text')).toHaveCount(1);
    await expect(longCard.locator('.history-url')).toHaveCount(0);
    await page.locator('.fade-in').evaluateAll((elements) => {
      elements.forEach((element) => element.getAnimations().forEach((animation) => animation.finish()));
    });

    if (viewport.width === 1280) {
      await page.screenshot({ path: '/tmp/vta-layout-overflow-home-1280.png', fullPage: true });
    } else {
      await page.screenshot({ path: '/tmp/vta-layout-overflow-home-375.png', fullPage: true });
    }
  });

  test(`history rows keep long text and actions inside cards at ${viewport.name}`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await page.goto('/static/history.html');
    await page.locator('#apiKeyInput').fill('browser-fixture-token');
    await page.locator('#historyQueryBtn').click();
    await expect(page.locator('#filterBar')).toBeVisible();
    await page.locator('#filterSource').selectOption('upload');
    const longRow = page.locator('#listArea .task-row').filter({ hasText: longTitle });
    await expect(longRow).toBeVisible();
    await expect(longRow.locator('.task-title')).toHaveAttribute('title', longTitle);
    await expect(longRow.locator('.task-author')).toContainText(longUrl);
    await expectNoHorizontalOverflow(page);
    await expectControlsInsideCards(
      page,
      '#listArea .task-row',
      '.btn-stop-share',
      '#listArea .task-row:has(.task-title:text("浏览器本地上传样本")) .btn-stop-share',
    );
  });

  test(`transcript page keeps a long title and actions inside sections at ${viewport.name}`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await page.goto('/view/browser-layout-overflow');
    await expect(page.locator('.header h1')).toContainText(longTitle);
    await expect(page.locator('#summary-content-block')).toContainText(longUrl);
    await expectNoHorizontalOverflow(page);
    await expectControlsInsideCards(
      page,
      '.section',
      'button, a.btn',
      '.section button',
    );
  });

  test(`speaker roster transcript keeps long names inside cards at ${viewport.name}`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    await page.goto('/view/browser-speaker-roster-view');
    await expect(page.locator('.speaker-roster')).toBeVisible();
    await expect(page.locator('.dialog-item')).toHaveCount(14);
    await expectNoHorizontalOverflow(page);
    // The long dual-evidence alias pill, long Chinese display name and the
    // roster controls must all wrap instead of overflowing their cards.
    const rosterBox = await page.locator('.speaker-roster').boundingBox();
    expect(rosterBox).not.toBeNull();
    for (const pill of await page.locator('.speaker-roster .roster-pill').all()) {
      const box = await pill.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.x + box!.width).toBeLessThanOrEqual((rosterBox!.x + rosterBox!.width) + 0.5);
    }
    await expectControlsInsideCards(page, '.section', 'button, a.btn', '.section button');
  });

  test(`processing and error pages do not scroll horizontally at ${viewport.name}`, async ({ page }) => {
    await page.setViewportSize({ width: viewport.width, height: viewport.height });
    for (const path of ['/view/processing', '/view/failed']) {
      await page.goto(path);
      await expectNoHorizontalOverflow(page);
    }
  });
}

// Reading-page wide layout (#532): docked TOC (>=1280px) caps card at 1200px
// and reserves space via body padding; chapterless / overlay pages reserve space
// symmetrically around the expanded overlay TOC (900px/1080px/1200px at
// 1280/1720/2560px). Status pages keep the 900px card.
const layoutViewports = [375, 768, 1024, 1279, 1280, 1400, 1720, 2560];

interface ContainerMetrics {
  left: number;
  right: number;
  width: number;
  tocLeft: number | null;
  docked: boolean;
  wideMargin: boolean;
}

async function measureContainer(page: import('@playwright/test').Page): Promise<ContainerMetrics> {
  return page.evaluate(() => {
    const card = document.querySelector('.container')!.getBoundingClientRect();
    const toc = document
      .querySelector('.floating-toc-container.toc-docked')
      ?.getBoundingClientRect();
    return {
      left: card.left,
      right: card.right,
      width: card.width,
      tocLeft: toc ? toc.left : null,
      docked: Boolean(toc),
      wideMargin: document.body.classList.contains('toc-wide-margin'),
    };
  });
}

async function gotoChapteredTranscript(page: import('@playwright/test').Page): Promise<void> {
  const island =
    '<script type="application/json" id="chapters-data">'
    + JSON.stringify([
      { index: 0, title: 'Chapter One', gist: 'Opening gist', start_time: 0, start_seg: 0, jump_ok: false },
    ])
    + '</script>';
  await page.route('**/view/browser-layout-overflow', async (route) => {
    const response = await route.fetch();
    const body = await response.text();
    const marker = '<script src="/static/js/floating-toc.js';
    expect(body, 'fixture page must load the floating TOC script').toContain(marker);
    await route.fulfill({ response, body: body.replace(marker, island + marker) });
  });
  await page.goto('/view/browser-layout-overflow');
  await expect(page.locator('.floating-toc-container')).toBeAttached();
}

for (const width of layoutViewports) {
  test(`chaptered reading page keeps card clear of the TOC at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await gotoChapteredTranscript(page);
    await expectNoHorizontalOverflow(page);
    const metrics = await measureContainer(page);

    if (width >= 1280) {
      expect(metrics.docked, 'TOC must dock at or above 1280px').toBe(true);
      expect(metrics.wideMargin, 'body must reserve docked panel space').toBe(true);
      expect(metrics.tocLeft).not.toBeNull();
      expect(metrics.right, 'card right edge must not pass the TOC left edge')
        .toBeLessThanOrEqual(metrics.tocLeft! + 0.5);
      const leftBlank = metrics.left;
      const rightGap = metrics.tocLeft! - metrics.right;
      expect(
        Math.abs(leftBlank - rightGap),
        'card must stay centered in the space left of the docked TOC',
      ).toBeLessThanOrEqual(2);
    } else {
      expect(metrics.docked, 'TOC must not dock below 1280px').toBe(false);
      expect(metrics.wideMargin, 'body must not reserve panel space below 1280px').toBe(false);
      const viewportWidth = await page.evaluate(() => document.documentElement.clientWidth);
      expect(
        Math.abs(metrics.left - (viewportWidth - metrics.right)),
        'card must stay centered below the dock breakpoint',
      ).toBeLessThanOrEqual(2);
      if (width === 1024 || width === 1279) {
        expect(Math.abs(metrics.width - 900), 'card must keep the 900px cap below 1280px')
          .toBeLessThanOrEqual(1.5);
      }
    }

    if (width >= 1720) {
      expect(Math.abs(metrics.width - 1200), 'card must cap at 1200px on wide viewports')
        .toBeLessThanOrEqual(1.5);
    }

  });
}

for (const [width, expected] of [[1280, 900], [1720, 1080], [2560, 1200]]) {
  test(`chapterless unpinned card keeps its width at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/view/browser-layout-overflow');
    const metrics = await measureContainer(page);
    const viewportWidth = await page.evaluate(() => document.documentElement.clientWidth);
    expect(Math.abs(metrics.width - expected)).toBeLessThanOrEqual(1.5);
    expect(Math.abs(metrics.left - (viewportWidth - metrics.right))).toBeLessThanOrEqual(2);
    await expectNoHorizontalOverflow(page);
  });
}

for (const width of [1279, 1280, 1366, 1440, 1535, 1536, 1720]) {
  test(`chapterless pinned TOC reserves space at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    await page.goto('/view/browser-layout-overflow');
    const toc = page.locator('#floating-toc');
    await expect(toc).toBeAttached();
    const initial = await measureContainer(page);
    const assertPinnedLayout = async (viewportWidth: number) => {
      await expect(toc).toHaveClass(/\bpinned\b/);
      if (viewportWidth >= 1280) {
        await expect(page.locator('body')).toHaveClass(/\btoc-pinned-margin\b/);
      } else {
        await expect(page.locator('body')).not.toHaveClass(/\btoc-pinned-margin\b/);
      }
      await toc.evaluate((el) => el.getAnimations().forEach((animation) => animation.finish()));
      const box = await toc.boundingBox();
      expect(box).not.toBeNull();
      expect(box!.width).toBeGreaterThanOrEqual(280);
      const card = await measureContainer(page);
      if (viewportWidth >= 1280) {
        expect(card.right).toBeLessThanOrEqual(box!.x + 0.5);
      } else {
        expect(Math.abs(card.left - (viewportWidth - card.right))).toBeLessThanOrEqual(2);
      }
      await expectNoHorizontalOverflow(page);
    };
    // Hover near the top of the collapsed bar so the cursor remains inside the
    // panel when its height shrinks from wrapped collapsed content (~372px) to
    // expanded single-line content (~163px). Default center hover drops :hover
    // and oscillates in floating-toc.css.
    await toc.hover({ position: { x: 20, y: 30 } });
    const hovered = await measureContainer(page);
    expect(Math.abs(hovered.left - initial.left)).toBeLessThanOrEqual(1);
    await expect.poll(async () => toc.evaluate((el) => {
      const header = el.querySelector('.toc-header');
      const width = el.getBoundingClientRect().width;
      const headerOpacity = header ? Number(getComputedStyle(header).opacity) : 0;
      const running = el.getAnimations({ subtree: true }).some((animation) => animation.playState === 'running');
      return width >= 280 && headerOpacity === 1 && !running;
    })).toBe(true);
    await page.locator('#toc-pin-btn').click();
    await assertPinnedLayout(width);
    await page.reload();
    await assertPinnedLayout(width);
    const intermediateWidth = width >= 1280 ? 1279 : 1280;
    await page.setViewportSize({ width: intermediateWidth, height: 900 });
    await assertPinnedLayout(intermediateWidth);
    await page.setViewportSize({ width, height: 900 });
    await assertPinnedLayout(width);
    await page.locator('#toc-pin-btn').click();
    const unpinned = await measureContainer(page);
    expect(Math.abs(unpinned.left - initial.left)).toBeLessThanOrEqual(1);
    await expectNoHorizontalOverflow(page);
  });
}

test('status pages keep the 900px card at 1720px', async ({ page }) => {
  await page.setViewportSize({ width: 1720, height: 900 });
  for (const path of ['/view/processing', '/view/failed', '/view/cleaned']) {
    await page.goto(path);
    await expectNoHorizontalOverflow(page);
    const metrics = await measureContainer(page);
    expect(Math.abs(metrics.width - 900), `${path} card must stay at 900px`)
      .toBeLessThanOrEqual(1.5);
  }
});
