// The panel crosses the authenticated host boundary; the viewer never reads HA directly.
const {test}=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../custom_components/home_floorplan/static/panel.js'),'utf8');
const plain=value=>JSON.parse(JSON.stringify(value));

function fixture(){
  let Panel;const messages=[];
  vm.runInNewContext(source,{HTMLElement:class{},customElements:{get(){},define(name,type){Panel=type;}},
    localStorage:{getItem(){return null;}}});
  const panel=Object.assign(Object.create(Panel.prototype),{generation:1,isConnected:true,serverCanEdit:false,dryRun:false,
    readableEntities:new Set(['cover.venetian','cover.shutter','cover.roller','sensor.not_a_cover']),
    controllableEntities:new Set(),savedItems:[],displayEntities:new Set(),vacuumSources:[],scopedStates:true,tvFrameCache:{},
    curtains:{profiles:{},power:{},memory:{},checks:{}},port:{postMessage(message){messages.push(plain(message));}},
    refreshTVFrame(){},refreshCameraFrames(){},refreshMediaArtwork(){},
    _hass:{connected:true,user:{id:'fixture_reader',is_admin:false},states:{
      'cover.venetian':{state:'open',last_updated:'2026-12-07T10:00:00Z',
        attributes:{friendly_name:'Fictional venetian',current_position:40,current_tilt_position:35,supported_features:143,secret:'PRIVATE'}},
      'cover.shutter':{state:'closed',last_updated:'2026-12-07T10:00:00Z',
        attributes:{friendly_name:'Fictional shutter',current_position:0,current_tilt_position:0,supported_features:143}},
      'cover.roller':{state:'open',last_updated:'2026-12-07T10:00:00Z',
        attributes:{friendly_name:'Fictional roller',current_position:100,supported_features:15}},
      'sensor.not_a_cover':{state:'35',last_updated:'2026-12-07T10:00:00Z',
        attributes:{friendly_name:'Fictional sensor',current_tilt_position:35,supported_features:143}},
    }},
  });
  for(const entity_id of panel.readableEntities)panel.savedItems.push({entity_id});
  return {panel,messages,publish(){panel.publishEntityStates();return messages.at(-1);}};
}

test('a reported cover tilt crosses into the viewer snapshot exactly, including zero',()=>{
  const f=fixture(),states=f.publish().states;
  assert.equal(states['cover.venetian'].cover.current_position,40);
  assert.equal(states['cover.venetian'].cover.current_tilt_position,35);
  assert.equal(states['cover.venetian'].cover.supported_features,143);
  assert.equal(states['cover.shutter'].cover.current_tilt_position,0,'zero is a reported tilt, not a missing one');
  assert.equal(states['cover.roller'].cover.current_position,100);
  assert.equal(states['cover.roller'].cover.current_tilt_position,undefined,'a cover without tilt must not invent one');
  assert.doesNotMatch(JSON.stringify(states),/PRIVATE|secret/);
});

test('a tilt-only update republishes the new angle and never leaves a stale one behind',()=>{
  const f=fixture(),cover=f.panel._hass.states['cover.venetian'].attributes;
  for(const tilt of [0,100,42]){
    cover.current_tilt_position=tilt;
    const state=f.publish().states['cover.venetian'];
    assert.equal(state.cover.current_tilt_position,tilt);
    assert.equal(state.cover.current_position,40,'tilt does not move the fabric position');
  }
  delete cover.current_tilt_position;
  assert.equal(f.publish().states['cover.venetian'].cover.current_tilt_position,undefined,
    'losing the tilt attribute withdraws it instead of reusing the previous angle');
});

test('tilt-looking attributes on other domains are never projected as a cover',()=>{
  const states=fixture().publish().states;
  assert.equal(states['sensor.not_a_cover'].cover,undefined);
  assert.equal(states['sensor.not_a_cover'].state,'35');
});
