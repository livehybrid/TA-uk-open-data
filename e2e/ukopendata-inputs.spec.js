/*
 * Inputs page of TA-uk-open-data, driven in a browser on a real Splunk:
 * create, disable, enable, edit and delete one input of every service in
 * globalConfig.json. After each step the input's stanza is read from
 * splunkd's raw configs/conf-inputs endpoint, which the page and the add-on's
 * REST handler never read, so a form that maps a label to the wrong key, or a
 * handler that drops a write, fails here.
 *
 * A new input starts enabled and runs once, so the add-on is pointed at the
 * compose mocks first (ta_uk_open_data_endpoints.conf, the same override the
 * pytest suite uses) and the override is put back afterwards.
 */
const path = require('path');
const { test, expect } = require('@playwright/test');
const ucc = require('./ucc/ucc-helpers');

const GC = require(path.join(__dirname, '..', 'globalConfig.json'));
const APP = GC.meta.name;
const PAGE_TITLE = GC.pages.inputs.title;
const ENDPOINTS_CONF = 'ta_uk_open_data_endpoints';
const OVERRIDES = {
    carbonintensity: `${(process.env.MOCK_URL_IN_SPLUNK || 'http://mock:8080').replace(/\/$/, '')}/p/e2e`,
    nhs: (process.env.NHS_REPLAY_SPLUNK_URL || 'http://mocknhs:8080').replace(/\/$/, ''),
};

// What the page should save, per service: the visible label typed into and the
// inputs.conf key it must land under. Written out here, not looked up from
// globalConfig.json by field name, so a renamed or remapped field cannot move
// the lookup with it.
const COMMON = { name: 'Name', interval: 'Interval (s)', index: 'Index' };
const FIELDS = {
    carbon_intensity: { ...COMMON, lookback_days: 'Lookback (days)' },
    carbon_intensity_regional: { ...COMMON, lookback_days: 'Lookback (days)', regions: 'Regions' },
    nhs_ae: { ...COMMON, financial_years: 'Financial years' },
    nhs_ambulance: { ...COMMON, since: 'Since (YYYY-MM)' },
};
const VALUES = {
    carbon_intensity: {
        create: { interval: '3600', index: 'main', lookback_days: '3' },
        edit: { interval: '7200', lookback_days: '5' },
    },
    carbon_intensity_regional: {
        create: { interval: '3600', index: 'main', lookback_days: '2', regions: '13,16' },
        edit: { lookback_days: '4', regions: '1,18' },
    },
    nhs_ae: {
        create: { interval: '86400', index: 'main', financial_years: '2025-26' },
        edit: { financial_years: '2025-26,2026-27' },
    },
    nhs_ambulance: {
        create: { interval: '86400', index: 'main', since: '2026-01' },
        edit: { interval: '43200', since: '2025-04' },
    },
};
// A value each service's own validator must refuse, by visible label, and the
// message the page shows for it (written out, as above).
const REFUSED = {
    carbon_intensity: ['Lookback (days)', '31', '1-30 days.'],
    carbon_intensity_regional: ['Regions', '13,19', 'Comma-separated numbers 1-18.'],
    nhs_ae: ['Name', '9_starts_with_a_digit',
        'Name must begin with a letter and contain only letters, digits and underscores.'],
    nhs_ambulance: ['Since (YYYY-MM)', '2026-13', 'YYYY-MM, e.g. 2024-04.'],
};

let rest;
const savedOverrides = {};

test.beforeAll(async () => {
    rest = await ucc.restClient();
    for (const [stanza, url] of Object.entries(OVERRIDES)) {
        savedOverrides[stanza] = await rest.confStanza(APP, ENDPOINTS_CONF, stanza);
        if (savedOverrides[stanza] === null) {
            const r = await rest.post(`/servicesNS/nobody/${APP}/configs/conf-${ENDPOINTS_CONF}`,
                { name: stanza, base_url: url });
            expect([200, 201], `create [${stanza}] override: ${r.body.slice(0, 300)}`).toContain(r.status);
        } else {
            await rest.setConf(APP, ENDPOINTS_CONF, stanza, { base_url: url });
        }
    }
});

test.afterAll(async () => {
    for (const [stanza, before] of Object.entries(savedOverrides)) {
        if (before === null) await rest.del(`/servicesNS/nobody/${APP}/configs/conf-${ENDPOINTS_CONF}/${stanza}`);
        else await rest.setConf(APP, ENDPOINTS_CONF, stanza, { base_url: before.base_url || '' });
    }
    await rest.dispose();
});

test.beforeEach(async ({ page }) => ucc.login(page));

test('every input service has test values', () => {
    const services = GC.pages.inputs.services.map((s) => s.name).sort();
    expect(services).toEqual(Object.keys(VALUES).sort());
    expect(services).toEqual(Object.keys(REFUSED).sort());
});

test('Inputs page loads, offers every service and raises no app errors', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    await ucc.gotoUccPage(page, APP, 'inputs', PAGE_TITLE);
    await page.getByRole('button', { name: 'Create New Input' }).click();
    for (const title of ['Carbon Intensity', 'Carbon Intensity (regional)', 'NHS A&E (monthly)', 'NHS Ambulance (monthly)']) {
        await expect(page.getByRole('menuitem', { name: title, exact: true })).toBeVisible();
    }
    await page.keyboard.press('Escape');
    errs.assertNone();
});

for (const service of GC.pages.inputs.services) {
    const label = (key) => FIELDS[service.name][key];
    const byLabel = (vals) => Object.fromEntries(Object.entries(vals).map(([f, v]) => [label(f), v]));
    const stanza = (name) => rest.inputStanza(APP, service.name, name);

    test(`${service.name}: create, disable, enable, edit and delete through the page`, async ({ page }) => {
        const errs = ucc.watchAppErrors(page, APP);
        const name = `e2e_${service.name}_${Date.now().toString(36)}`;
        const { create, edit } = VALUES[service.name];
        try {
            await ucc.gotoUccPage(page, APP, 'inputs', PAGE_TITLE);

            // Create (the dialog has no secret field to leak)
            const d = await ucc.openCreateInput(page, service.title);
            await expect(d.locator('input[type="password"]')).toHaveCount(0);
            await ucc.fillForm(d, byLabel({ name, ...create }));
            await ucc.submitDialog(page, 'Add');
            await expect(ucc.inputRow(page, name)).toBeVisible();
            const made = await ucc.expectConf(() => stanza(name), (c) => c !== null, `[${service.name}://${name}] created`);
            for (const [f, v] of Object.entries(create)) expect(made[f], `created ${f}`).toBe(v);
            expect(ucc.isTrue(made.disabled), 'a new input starts enabled').toBe(false);

            // Disable, then enable
            await ucc.toggleRow(page, name);
            await ucc.expectConf(() => stanza(name), (c) => c && ucc.isTrue(c.disabled), 'disabled after the switch');
            await ucc.toggleRow(page, name);
            await ucc.expectConf(() => stanza(name), (c) => c && !ucc.isTrue(c.disabled), 'enabled after the switch');

            // Edit: after a reload the dialog opens with what was saved, and the update lands
            await page.reload();
            await expect(ucc.inputRow(page, name)).toBeVisible({ timeout: 60000 });
            await ucc.rowAction(page, name, 'Edit');
            const e = ucc.dialog(page);
            await expect(e).toBeVisible();
            for (const [f, v] of Object.entries(create)) expect(await ucc.readText(e, label(f)), `edit shows ${f}`).toBe(v);
            await ucc.fillForm(e, byLabel(edit));
            await ucc.submitDialog(page, 'Update');
            const want = { ...create, ...edit };
            const after = await ucc.expectConf(() => stanza(name),
                (c) => c && Object.entries(edit).every(([f, v]) => c[f] === v), 'edited values saved');
            // Whole stanza: the fields not edited must survive the update.
            for (const [f, v] of Object.entries(want)) expect(after[f], `after edit ${f}`).toBe(v);

            // Delete
            await ucc.rowAction(page, name, 'Delete');
            await ucc.submitDialog(page, 'Delete');
            await expect(ucc.inputRow(page, name)).toHaveCount(0);
            await ucc.expectConf(() => stanza(name), (c) => c === null, `[${service.name}://${name}] removed`);
            errs.assertNone();
        } finally {
            await rest.deleteInput(APP, service.name, name);
        }
    });

    test(`${service.name}: a value the validator refuses is not saved`, async ({ page }) => {
        const [badLabel, badValue, msg] = REFUSED[service.name];
        const name = badLabel === 'Name' ? badValue : `e2e_bad_${service.name}`;
        try {
            await ucc.gotoUccPage(page, APP, 'inputs', PAGE_TITLE);
            const d = await ucc.openCreateInput(page, service.title);
            await ucc.fillForm(d, byLabel({ name, ...VALUES[service.name].create }));
            if (badLabel !== 'Name') await ucc.fillText(d, badLabel, badValue);
            await d.getByRole('button', { name: 'Add', exact: true }).click();
            await expect(d.getByText(msg).first()).toBeVisible();
            await page.waitForTimeout(3000);
            expect(await stanza(name)).toBeNull();
            await d.getByRole('button', { name: 'Cancel', exact: true }).click();
        } finally {
            await rest.deleteInput(APP, service.name, name);
        }
    });
}
