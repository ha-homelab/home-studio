// A louvered cover can report a tilt while its position stays unknown; the
// slats must still follow the reported tilt, and nothing may invent a drop.
const {test}=require('node:test'),assert=require('node:assert/strict');

// The renderer builds one Vector3 per moving mesh; a minimal stand-in keeps this
// check free of the vendored three.js build while exercising the real code.
class Vector3{constructor(x=0,y=0,z=0){this.x=x;this.y=y;this.z=z;}
  set(x,y,z){this.x=x;this.y=y;this.z=z;return this;}copy(value){return this.set(value.x,value.y,value.z);}}
global.THREE={Vector3};

const {deriveCurtainStatus,updateBlindFabric}=require('../curtain-state.js');

function geometry(width,height,depth,offsetY=0){
  const [x,y,z]=[width/2,height/2,depth/2],positions=[];
  for(const sx of [-x,x])for(const sy of [-y,y])for(const sz of [-z,z])positions.push(sx,sy+offsetY,sz);
  return {
    attributes:{position:{array:Float32Array.from(positions),needsUpdate:false}},
    computeBoundingBox(){
      const array=this.attributes.position.array,lo=[Infinity,Infinity,Infinity],hi=[-Infinity,-Infinity,-Infinity];
      for(let i=0;i<array.length;i+=3)for(let axis=0;axis<3;axis++){lo[axis]=Math.min(lo[axis],array[i+axis]);hi[axis]=Math.max(hi[axis],array[i+axis]);}
      this.boundingBox={getCenter(target){return target.set(...[0,1,2].map(axis=>(lo[axis]+hi[axis])/2));}};
    },
    computeBoundingSphere(){},computeVertexNormals(){},
  };
}

function mesh(flag,width,height,depth,offsetY=0){
  return {isMesh:true,userData:{[flag]:true},geometry:geometry(width,height,depth,offsetY)};
}

function covering(parts){
  return {children:parts,userData:{},updateMatrixWorld(){},localToWorld(point){return point;}};
}

function blinds(){
  return covering([
    mesh('blindFabric',1,1.6,.02),mesh('blindHem',1,.03,.02,-.8),
    ...[-.6,-.2,.2,.6].map(offset=>mesh('blindSlat',.9,.004,.08,offset)),
  ]);
}

function rollers(){
  return covering([mesh('blindFabric',1,1.6,.02),mesh('blindHem',1,.03,.02,-.8)]);
}

const item={dimensions_m:{width:1,height:1.6,depth:.1}};
const extents=part=>{
  const array=part.geometry.attributes.position.array,result=[Infinity,-Infinity];
  for(let i=1;i<array.length;i+=3){result[0]=Math.min(result[0],array[i]);result[1]=Math.max(result[1],array[i]);}
  return result;
};
const slatHeight=part=>{const [lo,hi]=extents(part);return hi-lo;};
const snapshot=object=>object.children.map(child=>Array.from(child.geometry.attributes.position.array));

test('a cover can report a tilt while its position stays unknown',()=>{
  const info=deriveCurtainStatus({state:'open',cover:{current_tilt_position:35,supported_features:143}},{});
  assert.equal(info.position,null,'No position is reported');
  assert.equal(info.tilt,35,'The reported tilt survives an unknown position');
  assert.equal(info.tiltSupported,true);
});

test('an unknown position still rotates the louvres with the reported tilt',()=>{
  for(const tilt of [0,35,100]){
    const object=blinds();
    const rest=object.children.filter(child=>!child.userData.blindSlat).map(part=>Array.from(part.geometry.attributes.position.array));
    assert.notEqual(updateBlindFabric(object,item,null,tilt),null,`tilt ${tilt} renders without a position`);
    assert.deepEqual(object.children.filter(child=>!child.userData.blindSlat).map(part=>Array.from(part.geometry.attributes.position.array)),rest,
      'Fabric and hem keep the authored rest drop');
  }
  const closed=blinds(),flat=blinds();
  updateBlindFabric(closed,item,null,0);updateBlindFabric(flat,item,null,100);
  const slats=object=>object.children.filter(child=>child.userData.blindSlat);
  assert(slats(closed).every((part,index)=>slatHeight(part)>slatHeight(slats(flat)[index])*1.1),
    'Tilt 0 closes the louvres even though no position is known');
});

test('a tilt-only report keeps the drop already drawn instead of jumping to rest',()=>{
  const object=blinds();
  updateBlindFabric(object,item,60);
  const fabric=object.children.find(child=>child.userData.blindFabric),drawn=Array.from(fabric.geometry.attributes.position.array);
  assert.notDeepEqual(drawn,Array.from(geometry(1,1.6,.02).attributes.position.array),'60% is not the rest drop');
  const before=object.children.filter(child=>child.userData.blindSlat).map(part=>Array.from(part.geometry.attributes.position.array));
  assert.notEqual(updateBlindFabric(object,item,null,90),null,'The tilt-only update renders');
  assert.deepEqual(Array.from(fabric.geometry.attributes.position.array),drawn,'The drawn drop is preserved');
  assert.notDeepEqual(object.children.filter(child=>child.userData.blindSlat).map(part=>Array.from(part.geometry.attributes.position.array)),before,
    'The slats change their angle at the drawn drop');
});

test('a roller blind never invents a drop from a tilt alone',()=>{
  const object=rollers(),before=snapshot(object);
  assert.equal(updateBlindFabric(object,item,null,100),null,'No slats means no tilt-only render');
  assert.deepEqual(snapshot(object),before,'The roller is left untouched');
  assert.notEqual(updateBlindFabric(object,item,40),null,'A reported position still renders');
});

test('neither a position nor a tilt leaves the covering untouched',()=>{
  const object=blinds(),before=snapshot(object);
  assert.equal(updateBlindFabric(object,item,null,null),null);
  assert.equal(updateBlindFabric(object,item,undefined,undefined),null);
  assert.deepEqual(snapshot(object),before);
});

test('an out-of-range position is not a drop and never replaces the drawn one',()=>{
  const object=blinds();
  updateBlindFabric(object,item,70);
  const fabric=object.children.find(child=>child.userData.blindFabric),drawn=Array.from(fabric.geometry.attributes.position.array);
  updateBlindFabric(object,item,140,20);
  assert.deepEqual(Array.from(fabric.geometry.attributes.position.array),drawn,'140% keeps the drawn drop');
  const rest=blinds();
  updateBlindFabric(rest,item,140,20);
  assert.deepEqual(Array.from(rest.children.find(child=>child.userData.blindFabric).geometry.attributes.position.array),
    Array.from(geometry(1,1.6,.02).attributes.position.array),'With nothing drawn the authored rest is used');
});
