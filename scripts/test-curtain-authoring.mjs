import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { blankProject, outlineRoom, validateProject } from '../planner/model.js';
import { buildFurnitureAsset, getCatalogModel } from '../planner/furniture.js';

const fixture = blankProject(); fixture.id = 'curtain_fixture'; fixture.title = 'Fictional curtain study';
const floor = fixture.floors[0];
floor.rooms.push({ id: 'study', name: 'Study', material: 'floor', polygon: [[0, 0], [5, 0], [5, 4], [0, 4]] });
outlineRoom(floor, floor.rooms[0]);
floor.openings.push({ id: 'window', wall_id: 'wall_1', type: 'window', offset_m: 1.5, width_m: 2, sill_m: .7, head_m: 2.3 });
floor.items.push({ id: 'curtain', name: 'Window curtain', type: 'furniture', model_id: 'curtain_pair_closed', style_id: 'scandinavian',
  room: 'study', position_m: { x: 2.5, y: .03, z: .2 }, dimensions_m: { width: 2.2, depth: .18, height: 2.4 }, rotation_deg: 0,
  entity_id: 'cover.fixture', notes: '', curtain: { opening_id: 'window', mode: 'pair' } });
if (process.argv.includes('--fixture')) {
  process.stdout.write(JSON.stringify(fixture));
} else {
  validateProject(fixture);
  const invalid = patch => { const copy = structuredClone(fixture); patch(copy.floors[0]); assert.throws(() => validateProject(copy)); };
  for (const value of [null, {}, { opening_id: 'window', mode: 'bad' }, { opening_id: 'missing', mode: 'pair' },
    { opening_id: 'window', mode: 'pair', url: 'https://invalid.test' }, { opening_id: '../window', mode: 'left' }]) invalid(f => { f.items[0].curtain = value; });
  invalid(f => { f.items[0].entity_id = 'light.fixture'; });
  invalid(f => { f.openings[0].type = 'door'; f.openings[0].sill_m = 0; });
  invalid(f => { f.items[0].model_id = 'armchair'; });
  // Blinds and shutters bind through the same field but only accept their own movement.
  const blind = (model_id, mode) => {
    const copy = structuredClone(fixture), item = copy.floors[0].items[0];
    item.model_id = model_id; item.dimensions_m = { ...getCatalogModel(model_id).dimensions_m };
    item.curtain = { opening_id: 'window', mode };
    return copy;
  };
  for (const [model_id, mode] of [['roller_blind', 'roller'], ['venetian_blind', 'slats'], ['louvered_shutter', 'slats']]) validateProject(blind(model_id, mode));
  for (const [model_id, mode] of [['roller_blind', 'slats'], ['venetian_blind', 'roller'], ['louvered_shutter', 'pair'], ['curtain_pair_open', 'roller'], ['armchair', 'roller']]) {
    assert.throws(() => validateProject(blind(model_id, mode)), `${model_id} rejects ${mode}`);
  }
  for (const patch of [copy => { copy.floors[0].items[0].entity_id = 'light.fixture'; }, copy => { copy.floors[0].items[0].curtain.opening_id = 'missing'; }]) {
    const copy = blind('venetian_blind', 'slats'); patch(copy);
    assert.throws(() => validateProject(copy), 'Blind bindings keep the cover and window rules');
  }
  const unlinked = structuredClone(fixture); unlinked.floors[0].items[0].entity_id = ''; validateProject(unlinked);
  const legacy = structuredClone(fixture); delete legacy.floors[0].items[0].curtain; validateProject(legacy);

  const THREE = await import('data:text/javascript;base64,' + fs.readFileSync(new URL('../vendor/three.module.min.js', import.meta.url)).toString('base64'));
  const context = vm.createContext({ THREE, xm: value => value, zm: value => value });
  vm.runInContext(fs.readFileSync(new URL('../curtain-state.js', import.meta.url), 'utf8'), context);
  const { deriveCurtainStatus, updateCurtainFabric } = context;
  assert.equal(deriveCurtainStatus({ state: 'open', cover: { current_position: 50 } }, {}).position, 50);
  assert.equal(deriveCurtainStatus({ state: 'unavailable', cover: { current_position: 80, last_known: { position: 25 } } }, {}).position, 25);
  assert.equal(deriveCurtainStatus({ state: 'unavailable', cover: { last_known: { position: 200 } } }, {}).position, null);
  // Tilt is a second reported axis: it needs the HA feature bit, a fresh report
  // and a valid percentage; otherwise the position keeps owning the louvres.
  assert.equal(deriveCurtainStatus({ state: 'open', cover: { current_position: 50, current_tilt_position: 35, supported_features: 143 } }, {}).tilt, 35);
  assert.equal(deriveCurtainStatus({ state: 'open', cover: { current_tilt_position: 35, supported_features: 143 } }, {}).tiltSupported, true);
  assert.equal(deriveCurtainStatus({ state: 'open', cover: { current_position: 50, current_tilt_position: 35 } }, {}).tilt, null);
  assert.equal(deriveCurtainStatus({ state: 'unavailable', cover: { current_tilt_position: 35, supported_features: 143 } }, {}).tilt, null);
  assert.equal(deriveCurtainStatus({ state: 'open', cover: { current_position: 50, current_tilt_position: 35, last_known: { position: 50 }, supported_features: 143 } }, {}).tilt, 35, 'A reported tilt is independent of remembered positions');
  for (const current_tilt_position of [-1, 101, null, undefined, '35', NaN])
    assert.equal(deriveCurtainStatus({ state: 'open', cover: { current_position: 50, current_tilt_position, supported_features: 143 } }, {}).tilt, null, `tilt ${current_tilt_position} is not a percentage`);
  const opening = [{ id: 'window', rect: [1.5, 0, 3.5, 0], start_m: [1.5, 0], end_m: [3.5, 0] }];
  for (const model_id of ['curtain_pair_open', 'curtain_pair_closed']) for (const mode of ['pair', 'left', 'right']) {
    const item = { ...floor.items[0], model_id, pattern_id: 'checks', pattern_color: '#ee3300' }, asset = buildFurnitureAsset(item);
    const object = new THREE.Group();
    for (const part of asset.meshes) {
      const geometry = new THREE.BufferGeometry();
      geometry.setAttribute('position', new THREE.Float32BufferAttribute(part.vertices.flat(), 3));
      geometry.setIndex(part.indices);
      const mesh = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial());
      mesh.userData.curtainFabric = part.curtain_fabric === true; mesh.userData.curtainPanel = part.curtain_panel;
      object.add(mesh);
    }
    const fixed = object.children.filter(mesh => !mesh.userData.curtainFabric).map(mesh => [...mesh.geometry.attributes.position.array]);
    assert(fixed.length > 0, 'Rails and rings stay fixed');
    assert(asset.meshes.filter(mesh => mesh.name.startsWith('pattern')).every(mesh => mesh.curtain_fabric), 'Patterns follow fabric');
    const coordinates = () => object.children.filter(mesh => mesh.userData.curtainFabric).flatMap(mesh => [...mesh.geometry.attributes.position.array].filter((_, index) => index % 3 === 0));
    const states = [];
    for (const position of [0, 50, 100, 0]) {
      assert(updateCurtainFabric(object, item, { openings: ['window'], mode }, position, opening, item));
      states.push(coordinates());
      assert.deepEqual(object.children.filter(mesh => !mesh.userData.curtainFabric).map(mesh => [...mesh.geometry.attributes.position.array]), fixed);
    }
    assert.deepEqual(states[0], states[3], 'Repeated updates use original vertices without cumulative drift');
    assert.notDeepEqual(states[0], states[2]);
    for (let i = 0; i < states[0].length; i++) assert(Math.abs(states[1][i] - (states[0][i] + states[2][i]) / 2) < 1e-6, 'Half open is midway between open and closed');
    if (mode === 'left') assert(Math.max(...states[2]) < 0);
    if (mode === 'right') assert(Math.min(...states[2]) > 0);
    if (mode === 'pair') assert(states[2].every(x => Math.abs(x) > .3), 'Both panels gather at opposite sides');
    const beforeUnknown = coordinates();
    assert.equal(updateCurtainFabric(object, item, { openings: ['window'], mode }, null, opening, item), null);
    assert.deepEqual(coordinates(), beforeUnknown, 'Unknown state does not invent a position');
    const rotated = { ...item, position_m: { x: 10, y: .03, z: 10 }, rotation_deg: 90 };
    const verticalWindow = [{ id: 'window', rect: [10, 9, 10, 11], start_m: [10, 9], end_m: [10, 11] }];
    updateCurtainFabric(object, rotated, { openings: ['window'], mode }, 0, verticalWindow, rotated);
    assert.deepEqual(coordinates(), states[0], 'A rotated wall uses metric window endpoints and the authored curtain orientation');
  }
  // Window coverings deform from the authored rest geometry alone, so the same
  // reported position always produces the same mesh and the endpoints are exact.
  const blindObject = item => {
    const asset = buildFurnitureAsset(item), object = new THREE.Group();
    for (const part of asset.meshes) {
      const geometry = new THREE.BufferGeometry();
      geometry.setAttribute('position', new THREE.Float32BufferAttribute(part.vertices.flat(), 3));
      geometry.setIndex(part.indices);
      const mesh = new THREE.Mesh(geometry, new THREE.MeshBasicMaterial());
      mesh.userData.blindFabric = part.blind_fabric === true;
      mesh.userData.blindHem = part.blind_hem === true;
      mesh.userData.blindSlat = part.blind_slat === true;
      object.add(mesh);
    }
    return { asset, object };
  };
  const blindItem = (model_id, mode) => ({ ...structuredClone(fixture.floors[0].items[0]), model_id,
    entity_id: 'cover.fixture', dimensions_m: { ...getCatalogModel(model_id).dimensions_m }, curtain: { opening_id: 'window', mode } });
  const verticalExtent = mesh => {
    const values = [...mesh.geometry.attributes.position.array].filter((_, index) => index % 3 === 1);
    return [Math.min(...values), Math.max(...values)];
  };
  {
    const item = blindItem('roller_blind', 'roller'), { asset, object } = blindObject(item);
    assert(asset.meshes.some(mesh => mesh.blind_fabric), 'Roller fabric is tagged for movement');
    assert(asset.meshes.some(mesh => mesh.blind_hem), 'Roller hem bar is tagged for movement');
    const fabric = object.children.find(mesh => mesh.userData.blindFabric), hem = object.children.find(mesh => mesh.userData.blindHem);
    const fixed = object.children.filter(mesh => !mesh.userData.blindFabric && !mesh.userData.blindHem);
    const fixedBefore = fixed.map(mesh => [...mesh.geometry.attributes.position.array]);
    const apply = position => updateCurtainFabric(object, item, { openings: ['window'], mode: 'roller' }, position, opening, item);
    apply(0); const closed = verticalExtent(fabric), hemClosed = verticalExtent(hem);
    apply(50); const half = verticalExtent(fabric);
    apply(100); const open = verticalExtent(fabric), hemOpen = verticalExtent(hem);
    apply(0);
    assert.deepEqual(verticalExtent(fabric), closed, 'Repeated roller updates use rest vertices without drift');
    const span = closed[1] - closed[0];
    assert(Math.abs((half[1] - half[0]) - span / 2) < 1e-6, 'Half open shows half the drop');
    assert(open[0] > closed[0] + .5, 'Rolling up lifts the entire fabric off the sill');
    // A fully raised roller keeps a visible roll; it must not collapse to a line.
    assert(open[1] - open[0] > span * .05 && open[1] - open[0] < span * .1, 'A raised roller keeps its roll at the headrail');
    assert(Math.abs((hemOpen[1] - hemOpen[0]) - (hemClosed[1] - hemClosed[0])) < 1e-6, 'The hem bar keeps its thickness while raised');
    assert(Math.abs(hemOpen[1] - open[0]) < .02, 'The hem bar follows the fabric bottom edge');
    assert.deepEqual(fixed.map(mesh => [...mesh.geometry.attributes.position.array]), fixedBefore, 'Headrail and chain stay fixed');
    assert.equal(updateCurtainFabric(object, item, { openings: ['window'], mode: 'roller' }, null, opening, item), null);
    assert.deepEqual(verticalExtent(fabric), closed, 'Unknown blind state does not invent a position');
  }
  for (const model_id of ['venetian_blind', 'louvered_shutter']) {
    const item = blindItem(model_id, 'slats'), { asset, object } = blindObject(item);
    const slats = object.children.filter(mesh => mesh.userData.blindSlat);
    assert(slats.length >= 6, `${model_id} exposes individually moving slats`);
    const frame = object.children.filter(mesh => !mesh.userData.blindSlat), frameBefore = frame.map(mesh => [...mesh.geometry.attributes.position.array]);
    const describe = () => slats.map(mesh => { const [bottom, top] = verticalExtent(mesh); return { height: top - bottom, center: (top + bottom) / 2 }; });
    const apply = position => updateCurtainFabric(object, item, { openings: ['window'], mode: 'slats' }, position, opening, item);
    apply(0); const closed = describe();
    apply(100); const open = describe();
    apply(0);
    assert.deepEqual(describe(), closed, 'Repeated slat updates use rest vertices without drift');
    assert(closed.every((slat, index) => slat.height > open[index].height), 'Closed louvres tilt away from flat');
    assert(open.every((slat, index) => slat.center >= closed[index].center - 1e-9), 'Opening gathers slats toward the headrail without moving the top one down');
    assert(open[open.length - 1].center > closed[closed.length - 1].center + .1, 'The bottom slat rises into the gathered stack');
    assert(open.every(slat => slat.height > .005), 'Gathered slats keep their thickness');
    // A reported tilt overrides the position-derived angle while the stack keeps
    // following the position, so a lowered blind stays lowered when it opens.
    const applyTilt = (position, tilt) => updateCurtainFabric(object, item, { openings: ['window'], mode: 'slats' }, position, opening, item, tilt);
    applyTilt(0, 100); const flat = describe();
    applyTilt(0, 0); const shut = describe();
    apply(0);
    assert(flat.every((slat, index) => slat.height > .005 && slat.height < shut[index].height * .9), 'Reported tilt opens the louvres while the blind stays down');
    assert.deepEqual(describe(), closed, 'Tilt updates leave no drift in the next position-only frame');
    applyTilt(100, 0); const gathered = describe();
    applyTilt(0, 0);
    assert(gathered[gathered.length - 1].center > shut[shut.length - 1].center + .1, 'A fixed tilt still gathers slats by position');
    assert(gathered.every(slat => slat.height > .005), 'Gathered louvres keep their thickness at a fixed tilt');
    const stacked = [...open].sort((a, b) => b.center - a.center);
    for (let index = 1; index < stacked.length; index++)
      assert(stacked[index].center + stacked[index].height / 2 <= stacked[index - 1].center - stacked[index - 1].height / 2 + 1e-9, 'Gathered slats stack without intersecting');
    assert.deepEqual(frame.map(mesh => [...mesh.geometry.attributes.position.array]), frameBefore, 'The blind or shutter frame stays fixed');
  }
  console.log('Curtain authoring passed: explicit binding validation, decorative compatibility, fabric/pattern tags, single and paired open/half/closed geometry, fixed rails, remembered state, and no drift; roller blinds retract their fabric and hem, louvred coverings tilt and gather, and their frames stay fixed.');
}
