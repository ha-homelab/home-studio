// Real inspector/export/viewer coverage using fictional cover states only.
const assert = require('node:assert/strict'), fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const http = require('node:http'), { spawnSync } = require('node:child_process');
const { browserLaunchOptions, loadPlaywright, selectedEngines, VIEWER_LOAD_BUDGET_MS } = require('./browser-stability-diagnostics.cjs');
const root = path.resolve(__dirname, '..'), temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'curtain-browser-'));
const locales = JSON.parse(fs.readFileSync(path.join(root, 'viewer-locales/index.json'), 'utf8'));
const dictionaries = Object.fromEntries(locales.map(entry => [entry.code, JSON.parse(fs.readFileSync(path.join(root, 'viewer-locales', `${entry.code}.json`), 'utf8'))]));
const openCaptions = Object.fromEntries(locales.map(entry => [entry.code, dictionaries[entry.code].Open]));
const tiltCaptions = Object.fromEntries(locales.map(entry => [entry.code, dictionaries[entry.code].Tilt]));
const fixture = JSON.parse(spawnSync('node', ['scripts/test-curtain-authoring.mjs', '--fixture'], { cwd: root, encoding: 'utf8' }).stdout);
delete fixture.floors[0].items[0].curtain; fixture.floors[0].items[0].entity_id = '';
const engines = selectedEngines(process.env.CURTAIN_BROWSER_ENGINES || 'chromium,firefox,webkit');
const { playwright } = loadPlaywright();

(async () => {
  let server;
  try {
    server = http.createServer((request, response) => {
      const route = new URL(request.url, 'http://localhost').pathname;
      if (route === '/host') { response.setHeader('Content-Type', 'text/html'); response.end('<!doctype html><style>body{margin:0}iframe{width:100%;height:100vh;border:0}</style>'); return; }
      const file = path.resolve(root, '.' + route, route.endsWith('/') ? 'index.html' : '');
      if (!file.startsWith(root + path.sep)) { response.writeHead(403).end(); return; }
      try { response.setHeader('Content-Type', ({ '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json' })[path.extname(file)] || 'text/html'); response.end(fs.readFileSync(file)); }
      catch { response.writeHead(404).end(); }
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    const origin = `http://127.0.0.1:${server.address().port}`;
    for (const engine of engines) await exercise(engine, origin);
  } finally {
    if (server) await new Promise(resolve => server.close(resolve));
    fs.rmSync(temporary, { recursive: true, force: true });
  }
})().catch(error => { console.error(error); process.exitCode = 1; });

async function exercise(engine, origin) {
  let browser;
  try {
    browser = await playwright[engine].launch(browserLaunchOptions(engine, true));
    const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } }), page = await context.newPage(), errors = [], external = [];
    page.on('pageerror', error => errors.push(String(error)));
    await context.route('**/*', route => { if (route.request().url().startsWith(origin + '/')) return route.continue(); external.push(route.request().url()); return route.abort(); });
    await page.addInitScript(value => { if (window.top === window) localStorage.setItem('home-studio.project.v1', JSON.stringify(value)); }, fixture);
    await page.goto(origin + '/planner/'); await page.waitForFunction(() => window.planner);
    await page.locator('[data-object-kind="items"]').first().click();
    const field = name => page.locator('#inspector-body').getByLabel(name, { exact: true });
    const project = () => page.evaluate(() => planner.getProject());
    // Choosing a blind design binds the same field to its own movement only.
    await field('Design').selectOption('venetian_blind');
    await field('Window opening').selectOption('window');
    assert.deepEqual((await project()).floors[0].items[0].curtain, { opening_id: 'window', mode: 'slats' });
    assert.equal(await field('Opening direction').count(), 0, 'A slatted covering has no panel direction');
    await page.locator('#undo').click(); await page.locator('#undo').click();
    assert.deepEqual(await project(), fixture, 'Blind design and binding undo together');
    await page.locator('[data-object-kind="items"]').first().click();
    await field('Window opening').selectOption('window');
    let bound = await project();
    assert.deepEqual(bound.floors[0].items[0].curtain, { opening_id: 'window', mode: 'pair' });
    assert.equal(bound.floors[0].items[0].dimensions_m.width, 2.2);
    assert.equal(bound.floors[0].items[0].position_m.z, .185, 'Binding aligns the curtain just inside the wall');
    await page.locator('#undo').click(); assert.deepEqual(await project(), fixture, 'Binding and alignment undo together');
    await page.locator('#redo').click();
    await page.locator('[data-object-kind="rooms"]').first().click();
    await field('Depth (m)').fill('40'); await field('Depth (m)').press('Tab');
    await field('Width (m)').fill('2'); await field('Width (m)').press('Tab');
    const resized = (await project()).floors[0];
    assert.equal(resized.openings[0].width_m, 2); assert.equal(resized.openings[0].offset_m, 0);
    assert.deepEqual(resized.items[0].position_m, { x: 1, y: .03, z: .185 }, 'Bound curtain follows the clamped window and keeps its wall clearance');
    assert.deepEqual(resized.items[0].dimensions_m, bound.floors[0].items[0].dimensions_m);
    await page.locator('#undo').click(); await page.locator('#undo').click();
    assert.deepEqual(await project(), bound, 'Window-relative curtain movement undoes with the room resize');
    await page.locator('[data-object-kind="items"]').first().click();
    await field('Entity ID (optional)').fill('light.wrong'); await field('Entity ID (optional)').press('Tab');
    assert.equal(await field('Entity ID (optional)').getAttribute('aria-invalid'), 'true');
    await field('Entity ID (optional)').fill('cover.fixture'); await field('Entity ID (optional)').press('Tab');
    await field('Opening direction').selectOption('right');
    bound = await project(); assert.equal(bound.floors[0].items[0].curtain.mode, 'right');
    const source = bound.floors[0].items[0];
    const sharedColor = (await import('../planner/furniture.js')).getCatalogStyle(source.style_id).materials.metal;
    bound.floors[0].items = ['pair', 'left', 'right'].map(mode => ({ ...structuredClone(source), id: mode, entity_id: `cover.${mode}`, curtain: { opening_id: 'window', mode }, color: sharedColor, pattern_id: 'checks', pattern_color: sharedColor }));
    // The same reported cover position drives a roller blind and slatted coverings.
    const blindModels = { roller: ['roller_blind', 'roller', { width: 1.3, depth: .09, height: 1.6 }],
      venetian: ['venetian_blind', 'slats', { width: 1.3, depth: .08, height: 1.6 }],
      shutter: ['louvered_shutter', 'slats', { width: .9, depth: .06, height: 1.5 }] };
    bound.floors[0].items.push(...Object.entries(blindModels).map(([id, [model_id, mode, dimensions_m]], index) => ({
      id, name: `Blind ${id}`, type: 'furniture', model_id, style_id: 'gallery_white', room: 'study',
      position_m: { x: 1 + index * 1.2, y: .03, z: .2 }, dimensions_m, rotation_deg: 0,
      entity_id: `cover.${id}`, notes: '', curtain: { opening_id: 'window', mode } })));
    fs.writeFileSync(path.join(temporary, 'project.json'), JSON.stringify(bound));
    const compiled = spawnSync(process.env.PYTHON || 'python3', ['scripts/build-planner-project.py', '--project', path.join(temporary, 'project.json'), '--output', path.join(temporary, 'build')], { cwd: root, encoding: 'utf8' });
    assert.equal(compiled.status, 0, compiled.stderr || compiled.stdout);
    const model = JSON.parse(fs.readFileSync(path.join(temporary, 'build/ground/model-data.json')));
    assert(model.inventory.every(item => !Object.hasOwn(item, 'curtain')));
    let html = fs.readFileSync(path.join(temporary, 'build/ground/index.html'), 'utf8');
    // Read-only instrumentation exposes the actual meshes built by production
    // batching; state still enters through the ordinary authenticated port.
    html = html.replace('window.floorplan={model,', 'window.floorplan={model,get curtainGeometry(){return Object.fromEntries([...objectsById].map(([id,object])=>[id,object.children.filter(mesh=>mesh.isMesh).map(mesh=>({fabric:!!mesh.userData.curtainFabric,panel:mesh.userData.curtainPanel,blindFabric:!!mesh.userData.blindFabric,blindHem:!!mesh.userData.blindHem,blindSlat:!!mesh.userData.blindSlat,positions:Array.from(mesh.geometry.attributes.position.array),normal:Array.from(mesh.geometry.attributes.normal.array),index:mesh.geometry.index?Array.from(mesh.geometry.index.array):[...Array(mesh.geometry.attributes.position.count).keys()]}))]))},')
      .replace('<head>', '<head><script>window.__HOME_FLOORPLAN_EMBED__=true;</script>');
    await page.goto(origin + '/host');
    await page.evaluate(html => { const frame = document.createElement('iframe'); frame.sandbox = 'allow-scripts'; frame.srcdoc = html; document.body.append(frame); }, html);
    const viewer = await (await page.locator('iframe').elementHandle()).contentFrame();
    // Software WebGL on CI runners may need the repository's full cold-load
    // budget; the default 30-second wait is shorter than that budget.
    await viewer.waitForFunction(() => window.floorplan?.renderCount > 0, null, { timeout: VIEWER_LOAD_BUDGET_MS });
    await page.evaluate(items => {
      const channel = new MessageChannel(); window.channel = channel.port1; window.messages = [];
      channel.port1.onmessage = event => {
        if (event.data.type === 'map_request' && event.data.action === 'get') {
          channel.port1.postMessage({ type:'map_result', request_id:event.data.request_id, success:true, result:{ revision:0, configured:false, config:null, reference:null } }); return;
        }
        messages.push(event.data);
      };
      document.querySelector('iframe').contentWindow.postMessage({ type: 'home-floorplan:init', can_edit: true, items }, '*', [channel.port2]);
    }, model.inventory);
    await page.waitForFunction(() => messages.some(message => message.type === 'model_config'));
    const publish = async (position, remembered = false, tilt) => {
      await page.evaluate(({ position, remembered, tilt }) => channel.postMessage({ type: 'states', connected: true, states: Object.fromEntries(['pair', 'left', 'right', 'roller', 'venetian', 'shutter'].map(id => [`cover.${id}`, { state: remembered ? 'unavailable' : position === 0 ? 'closed' : 'open', cover: remembered ? { last_known: { position }, supported_features: 15 } : { current_position: position, supported_features: tilt === undefined ? 15 : 143, ...(tilt === undefined ? {} : { current_tilt_position: tilt }) } }])) }), { position, remembered, tilt });
      for (const id of ['pair', 'roller'])
        await viewer.waitForFunction(([id, expected]) => document.querySelector(`[data-home-device="${id}"]`)?.getAttribute('aria-label')?.includes(expected), [id, `${remembered ? 'last known ' : 'HA reports '}${position}%`]);
      return viewer.evaluate(() => floorplan.curtainGeometry);
    };
    const closed = await publish(0), half = await publish(50), open = await publish(100);
    for (const mode of ['pair', 'left', 'right']) {
      const fabric = data => data[mode].filter(mesh => mesh.fabric).flatMap(mesh => mesh.positions.filter((_, index) => index % 3 === 0));
      const fixed = data => data[mode].filter(mesh => !mesh.fabric);
      assert(fabric(open).length > 0, 'The exported catalog has moving fabric');
      assert.deepEqual(fixed(closed), fixed(open), 'The production renderer keeps rail batches separate');
      assert.notDeepEqual(fabric(closed), fabric(open));
      const a = fabric(closed), b = fabric(half), c = fabric(open);
      for (let index = 0; index < a.length; index++) assert(Math.abs(b[index] - (a[index] + c[index]) / 2) < 1e-6);
      if (mode === 'left') assert(Math.max(...c) < 0);
      if (mode === 'right') assert(Math.min(...c) > 0);
    }
    for (const id of ['roller', 'venetian', 'shutter']) {
      const moving = data => data[id].filter(mesh => mesh.blindFabric || mesh.blindHem || mesh.blindSlat);
      const frame = data => data[id].filter(mesh => !mesh.blindFabric && !mesh.blindHem && !mesh.blindSlat);
      assert(moving(closed).length > 0, `${id} has cover-driven parts`);
      assert.deepEqual(frame(closed), frame(open), `${id} headrail or frame batches stay fixed`);
      assert.notDeepEqual(moving(closed), moving(open), `${id} follows the reported position`);
      assert.deepEqual(moving(await publish(0)), moving(closed), `${id} roundtrips without deformation drift`);
    }
    const vertical = (data, flag) => data.roller.filter(mesh => mesh[flag]).flatMap(mesh => mesh.positions.filter((_, index) => index % 3 === 1));
    assert(Math.min(...vertical(open, 'blindFabric')) > Math.min(...vertical(closed, 'blindFabric')) + .5, 'The roller fabric rolls up from the sill');
    assert(Math.abs(Math.max(...vertical(open, 'blindHem')) - Math.min(...vertical(open, 'blindFabric'))) < .02, 'The hem bar reaches the fabric edge');
    for (const id of ['venetian', 'shutter']) {
      const slatHeight = data => data[id].filter(mesh => mesh.blindSlat).map(mesh => { const ys = mesh.positions.filter((_, index) => index % 3 === 1); return Math.max(...ys) - Math.min(...ys); });
      assert(slatHeight(closed).every((height, index) => height > slatHeight(open)[index]), `${id} louvres tilt closed`);
    }
    // Extreme positions keep every moving part a closed solid: a fully raised
    // roller keeps its roll and hem thickness, and gathered slats stack with a
    // gap instead of collapsing or intersecting each other.
    const movingParts = (data, id) => data[id].filter(mesh => mesh.blindFabric || mesh.blindHem || mesh.blindSlat);
    const height = mesh => Math.max(...mesh.positions.filter((_, index) => index % 3 === 1)) - Math.min(...mesh.positions.filter((_, index) => index % 3 === 1));
    const degenerate = mesh => {
      let count = 0;
      for (let index = 0; index < mesh.index.length; index += 3) {
        const point = offset => mesh.positions.slice(mesh.index[index + offset] * 3, mesh.index[index + offset] * 3 + 3);
        const [a, b, c] = [point(0), point(1), point(2)];
        const u = [b[0] - a[0], b[1] - a[1], b[2] - a[2]], v = [c[0] - a[0], c[1] - a[1], c[2] - a[2]];
        if (Math.hypot(u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]) / 2 < 1e-9) count++;
      }
      return count;
    };
    for (const [position, data] of [[0, closed], [50, half], [100, open]]) for (const id of ['roller', 'venetian', 'shutter']) for (const mesh of movingParts(data, id)) {
      assert(mesh.positions.every(Number.isFinite) && mesh.normal.every(Number.isFinite), `${id} stays finite at ${position}%`);
      assert.equal(degenerate(mesh), 0, `${id} keeps every triangle solid at ${position}%`);
      assert(height(mesh) > .005, `${id} keeps a visible thickness at ${position}%`);
    }
    const rollerFabric = data => data.roller.filter(mesh => mesh.blindFabric), rollerHem = data => data.roller.filter(mesh => mesh.blindHem);
    assert(height(rollerFabric(open)[0]) > .05, 'A fully raised roller keeps a roll at the headrail');
    assert(height(rollerFabric(open)[0]) < height(rollerFabric(closed)[0]) / 4, 'The raised roll is a fraction of the lowered drop');
    assert(Math.abs(height(rollerHem(open)[0]) - height(rollerHem(closed)[0])) < 1e-6, 'The hem bar keeps its size instead of flattening');
    for (const id of ['venetian', 'shutter']) for (const [position, data] of [[50, half], [100, open]]) {
      const slats = data[id].filter(mesh => mesh.blindSlat).map(mesh => ({ top: Math.max(...mesh.positions.filter((_, index) => index % 3 === 1)), bottom: Math.min(...mesh.positions.filter((_, index) => index % 3 === 1)) })).sort((a, b) => b.bottom - a.bottom);
      for (let index = 1; index < slats.length; index++) assert(slats[index].top <= slats[index - 1].bottom + 1e-9, `${id} gathers without intersecting slats at ${position}%`);
    }
    // A reported tilt is its own axis: a fully lowered blind flattens its
    // louvres at tilt 100 and closes them again at tilt 0.
    const louvreHeights = (data, id) => data[id].filter(mesh => mesh.blindSlat).map(height);
    const flat = await publish(0, false, 100), lowered = await publish(0, false, 0);
    for (const id of ['venetian', 'shutter']) {
      assert(louvreHeights(flat, id).length > 0, `${id} exposes slats for a tilt-only state`);
      assert(louvreHeights(flat, id).every((value, index) => value > .005 && value < louvreHeights(lowered, id)[index] * .9), `${id} louvres follow the reported tilt, not the position: ${JSON.stringify({flat: louvreHeights(flat, id), lowered: louvreHeights(lowered, id)})}`);
    }
    assert.notDeepEqual(movingParts(await publish(100, false, 0), 'venetian'), movingParts(lowered, 'venetian'), 'A fixed tilt still gathers slats by position');
    assert.deepEqual(await publish(50, true), half, 'Last known cover position uses the same geometry');
    assert.deepEqual(await publish(0), closed, 'State roundtrips have no deformation drift');
    assert.deepEqual(await page.evaluate(() => messages.filter(message => ['curtain_command', 'toggle', 'media_command'].includes(message.type))), []);
    // A cover can report a tilt with no position at all. The louvres still turn
    // over the drop already drawn, and the missing position stays unknown
    // instead of being rendered as 0% open.
    await page.evaluate(() => channel.postMessage({ type: 'states', connected: true, states: Object.fromEntries(['venetian', 'shutter'].map(id => [`cover.${id}`, { state: 'open', cover: { current_tilt_position: 100, supported_features: 143 } }])) }));
    for (const id of ['venetian', 'shutter'])
      await viewer.waitForFunction(id => document.querySelector(`[data-home-device="${id}"]`)?.getAttribute('aria-label')?.includes('position unknown'), id);
    const tiltOnly = await viewer.evaluate(() => floorplan.curtainGeometry);
    for (const id of ['venetian', 'shutter'])
      assert.deepEqual(movingParts(tiltOnly, id), movingParts(flat, id), `${id} follows the reported tilt while its position is unknown`);
    // Rendering never commands a device; the tilt control only appears for a
    // slatted cover whose entity advertises set_cover_tilt_position.
    await publish(0, false, 50);
    // Both caption rows must survive the common desktop viewport in every
    // translation the build embeds: a long caption such as the Polish
    // "Kąt nachylenia" must stay on its line, and an RTL script must not put
    // the percentage over the word. The label, its percentage and the slider
    // also stay stacked without colliding or clipping, and the position row
    // shares the tilt row's geometry and its RTL margin.
    await page.setViewportSize({ width: 1440, height: 900 });
    await viewer.locator('[data-home-device="venetian"]').click();
    await viewer.locator('#curtainDialog').waitFor();
    assert.equal(await viewer.locator('#curtainTiltControls').isVisible(), true, 'A slatted cover offers a tilt control');
    assert.equal(await viewer.locator('#viewerLanguage option').count(), locales.length, 'The viewer offers every embedded locale');
    assert(locales.some(entry => entry.dir === 'rtl'), 'The embedded locales include an RTL script');
    // The position and tilt rows share one markup shape: a label holding a
    // caption span and a right-floated output, with the range right below.
    const measureRow = (labelId, percentId, sliderId) => viewer.evaluate(([labelId, percentId, sliderId]) => {
      const box = element => { const rect = element.getBoundingClientRect(); return { left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom, width: rect.width, height: rect.height }; };
      // Text boxes come from a Range: an inline label and its floated output
      // report no client box of their own, but their line boxes are exact.
      const text = element => { const range = document.createRange(); range.selectNodeContents(element); return { ...box({ getBoundingClientRect: () => range.getBoundingClientRect() }), lines: [...range.getClientRects()].filter(rect => rect.width || rect.height).length }; };
      const dialog = document.getElementById('curtainDialog'), label = dialog.querySelector(`label[for="${labelId}"]`), caption = label.querySelector('span');
      return { lang: document.documentElement.lang, dir: document.documentElement.dir,
        viewport: { width: innerWidth, height: innerHeight }, dialog: box(dialog), dialogClientWidth: dialog.clientWidth, dialogScrollWidth: dialog.scrollWidth,
        label: box(label), caption: text(caption), captionText: caption.textContent, percent: text(document.getElementById(percentId)),
        percentText: document.getElementById(percentId).textContent, slider: box(document.getElementById(sliderId)) };
    }, [labelId, percentId, sliderId]);
    const measurePositionRow = () => measureRow('curtainPosition', 'curtainPercent', 'curtainPosition');
    const measureTiltRow = () => measureRow('curtainTilt', 'curtainTiltPercent', 'curtainTilt');
    // The same geometry holds in LTR and RTL: the percentage is physically
    // floated to the right edge, so the word always ends left of it.
    const checkRow = (row, locale, direction, caption, noun, percentage) => {
      const detail = `${locale} ${JSON.stringify(row)}`;
      assert.deepEqual(row.viewport, { width: 1440, height: 900 }, `The ${locale} ${noun} row is measured at the desktop viewport: ${detail}`);
      assert.equal(row.lang, locale, `The ${locale} ${noun} row uses its dictionary: ${detail}`);
      assert.equal(row.dir, direction, `The ${locale} ${noun} row uses its writing direction: ${detail}`);
      assert.equal(row.captionText, caption, `The ${locale} ${noun} word is translated: ${detail}`);
      assert.equal(row.percentText, percentage, `The ${locale} ${noun} row shows the reported percentage: ${detail}`);
      assert.equal(row.dialogScrollWidth, row.dialogClientWidth, `The ${locale} ${noun} row adds no horizontal overflow: ${detail}`);
      assert(row.caption.width > 0 && row.percent.width > 0, `Both ${locale} ${noun} labels are rendered: ${detail}`);
      assert.equal(row.caption.lines, 1, `The ${locale} ${noun} word stays on one line: ${detail}`);
      assert.equal(row.percent.lines, 1, `The ${locale} ${noun} percentage stays on one line: ${detail}`);
      assert(Math.max(row.caption.left, row.percent.left) - Math.min(row.caption.right, row.percent.right) >= 4, `The ${locale} ${noun} word and its percentage never touch: ${detail}`);
      // Scripts differ in glyph ascent and descent, and a float keeps its own
      // font's line box, so the two boxes can sit a few pixels apart on one
      // line (Thai, Bengali); a wrapped percentage would not overlap at all.
      const overlap = Math.min(row.caption.bottom, row.percent.bottom) - Math.max(row.caption.top, row.percent.top);
      assert(overlap >= Math.min(row.caption.height, row.percent.height) * .5, `The ${locale} ${noun} word and its percentage share one line: ${detail}`);
      assert(row.label.height <= row.caption.height * 1.5, `The ${locale} ${noun} label row does not wrap: ${detail}`);
      assert(row.slider.top >= row.label.bottom - .5, `The ${locale} ${noun} slider sits below its label row: ${detail}`);
      assert(!(row.slider.left < row.label.right && row.label.left < row.slider.right && row.slider.top < row.label.bottom && row.label.top < row.slider.bottom), `The ${locale} ${noun} slider never overlaps its label row: ${detail}`);
      assert(row.slider.width > row.dialogClientWidth * .6 && row.slider.height > 0, `The ${locale} ${noun} slider keeps its full width: ${detail}`);
      assert(row.slider.left >= row.dialog.left && row.slider.right <= row.dialog.right, `The ${locale} ${noun} slider stays inside the dialog: ${detail}`);
      assert(row.caption.left >= row.dialog.left + 20 && row.caption.right <= row.dialog.right - 20, `The ${locale} ${noun} word stays inside the dialog padding: ${detail}`);
      assert(row.percent.left >= row.dialog.left + 20 && row.percent.right <= row.dialog.right - 20, `The ${locale} ${noun} percentage stays inside the dialog padding: ${detail}`);
    };
    const checkRows = async (locale, direction) => {
      // The dialog was opened on the cover published at 0% position and 50% tilt.
      await checkRow(await measurePositionRow(), locale, direction, openCaptions[locale], 'position', '0%');
      await checkRow(await measureTiltRow(), locale, direction, tiltCaptions[locale], 'tilt', '50%');
    };
    const useLocale = async code => {
      await viewer.evaluate(code => { const select = document.getElementById('viewerLanguage'); select.value = code; select.dispatchEvent(new Event('change', { bubbles: true })); }, code);
      await viewer.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      if (!(await viewer.locator('#curtainDialog').evaluate(dialog => dialog.open))) {
        await viewer.locator('[data-home-device="venetian"]').click();
        await viewer.locator('#curtainDialog').waitFor();
      }
    };
    await checkRows('en', 'ltr');
    for (const entry of locales) {
      if (entry.code === 'en') continue;
      await useLocale(entry.code);
      await checkRows(entry.code, entry.dir || 'ltr');
    }
    await useLocale('en');
    await viewer.locator('#curtainTilt').evaluate(input => { input.value = '35'; input.dispatchEvent(new Event('input', { bubbles: true })); });
    await viewer.locator('#curtainTiltPercent').filter({ hasText: '35%' }).waitFor();
    await viewer.locator('#curtainTiltApply').click();
    await page.waitForFunction(() => messages.some(message => message.type === 'curtain_command' && message.action === 'set_cover_tilt_position'));
    const tiltCommand = await page.evaluate(() => messages.filter(message => message.type === 'curtain_command').at(-1));
    assert.equal(tiltCommand.entity_id, 'cover.venetian');
    assert.equal(tiltCommand.tilt_position, 35);
    await viewer.locator('#curtainDialog').evaluate(dialog => dialog.close());
    await page.setViewportSize({ width: 1440, height: 1000 });
    await viewer.locator('[data-home-device="roller"]').click();
    await viewer.locator('#curtainDialog').waitFor();
    assert.equal(await viewer.locator('#curtainTiltControls').isVisible(), false, 'A roller blind has no louvres to tilt');
    await viewer.locator('#curtainDialog').evaluate(dialog => dialog.close());
    assert.deepEqual(errors, []); assert.deepEqual(external, []);
    console.log(`Curtain browser passed in ${engine}: explicit inspector binding, alignment/Undo, cover-only validation, exported metadata, production fabric and blind batching, roller retraction, louvre tilt from position and reported tilt, live and remembered positions, fixed rails and frames, one tilt command and no other commands, and 1440x900 position and tilt rows that keep the word, its percentage and the slider stacked without overlap in every embedded locale, including the long Polish tilt caption and the RTL scripts.`);
  } finally {
    await browser?.close();
  }
}
