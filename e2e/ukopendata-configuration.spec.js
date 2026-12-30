/*
 * Configuration page of TA-uk-open-data, driven in a browser on a real Splunk.
 * The add-on's only setting is the log level. Each save is read back from
 * splunkd's raw configs/conf-* endpoint, which neither the page nor the
 * add-on's REST handlers read.
 *
 * The add-on reads only open data, so it has no account tab and no encrypted
 * field. The last test holds that shut: if a secret field is ever added, it
 * fails until someone writes the echo test for it (ucc.expectSecretNotEchoed).
 */
const path = require('path');
const { test, expect } = require('@playwright/test');
const ucc = require('./ucc/ucc-helpers');

const GC = ucc.loadGlobalConfig(path.join(__dirname, '..'));
const APP = GC.meta.name;
const SETTINGS_CONF = `${GC.meta.restRoot.toLowerCase()}_settings`;
const PAGE_TITLE = GC.pages.configuration.title;

// Visible label and tab title written out rather than looked up in
// globalConfig.json, so a renamed or remapped field cannot move the lookup with it.
const LOG_LEVEL = 'Log level';
const LOGGING_TAB = 'Logging';

let rest;
let saved;

test.beforeAll(async () => {
    rest = await ucc.restClient();
    saved = await rest.confStanza(APP, SETTINGS_CONF, 'logging');
});

test.afterAll(async () => {
    await rest.setConf(APP, SETTINGS_CONF, 'logging', { loglevel: (saved && saved.loglevel) || 'INFO' });
    await rest.dispose();
});

test.beforeEach(async ({ page }) => {
    await ucc.login(page);
});

test('Configuration page loads the Logging tab without app errors', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
    await ucc.openTab(page, LOGGING_TAB);
    await expect(ucc.controlGroup(page, LOG_LEVEL)).toBeVisible();
    // The only tab: a second one appearing is a change someone should write a test for.
    await expect(page.getByRole('tab')).toHaveCount(1);
    errs.assertNone();
});

test('Logging tab shows the stored level, saves a new one and it survives a reload', async ({ page }) => {
    const stored = (saved && saved.loglevel) || 'INFO';
    const target = stored === 'DEBUG' ? 'WARNING' : 'DEBUG';
    await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
    await ucc.openTab(page, LOGGING_TAB);
    await expect(ucc.controlGroup(page, LOG_LEVEL)).toContainText(stored);

    await ucc.selectOption(page, page, LOG_LEVEL, target);
    expect(await ucc.saveConfigTab(page)).toBe(200);
    await ucc.expectConf(() => rest.confStanza(APP, SETTINGS_CONF, 'logging'),
        (c) => c && c.loglevel === target, `[logging] loglevel=${target} after Save`);

    await page.reload();
    await ucc.openTab(page, LOGGING_TAB);
    await expect(ucc.controlGroup(page, LOG_LEVEL)).toContainText(target);
});

test('Saving the level leaves the settings list endpoint answering', async () => {
    // The add-on ships its own handler for the list request (bin/ucc_settings_list_handler.py);
    // a save must not break it.
    const r = await rest.get(`/servicesNS/nobody/${APP}/${GC.meta.restRoot}_settings`);
    expect(r.status, r.body.slice(0, 300)).toBe(200);
    const names = JSON.parse(r.body).entry.map((e) => e.name);
    expect(names).toContain('logging');
});

test('No secret field exists, the page shows none and splunkd stores none for the add-on', async ({ page }) => {
    // Read the source globalConfig.json as JSON (the spec of the UI): any
    // encrypted field needs its own echo test before this one is relaxed.
    const src = require(path.join(__dirname, '..', 'globalConfig.json'));
    const encrypted = [];
    const walk = (o, where) => {
        if (Array.isArray(o)) o.forEach((x, i) => walk(x, `${where}[${i}]`));
        else if (o && typeof o === 'object') {
            if (o.encrypted) encrypted.push(`${where}.${o.field}`);
            for (const [k, v] of Object.entries(o)) walk(v, `${where}.${k}`);
        }
    };
    walk(src.pages, 'pages');
    expect(encrypted, 'encrypted fields need an expectSecretNotEchoed test').toEqual([]);

    await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
    await ucc.openTab(page, LOGGING_TAB);
    await expect(page.locator('input[type="password"]')).toHaveCount(0);

    // splunkd's storage/passwords, which the UCC pages never call: nothing in
    // any realm of this app.
    const r = await rest.get(`/servicesNS/nobody/${APP}/storage/passwords`, { count: '0' });
    expect(r.status).toBe(200);
    const ours = JSON.parse(r.body).entry.map((e) => e.content.realm || '')
        .filter((realm) => realm.includes(`#${APP}#`) || realm.includes(GC.meta.restRoot));
    expect(ours, 'credentials stored for the add-on').toEqual([]);
});
