/* Run with node --test test_studio_navigation.js. No live server. */
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.join(__dirname, 'static');
const read = name => fs.readFileSync(path.join(root, name), 'utf8');
const helper = read('studio-nav.js');

function click(route, {embedded=true, prior=false, throwing=false, modified=false, method=true}={}) {
  let handle, called=[];
  const window = {};
  window.parent = embedded ? (method ? {openSubPage(r) { if(throwing) throw Error('unavailable'); called.push(r); }} : {}) : window;
  vm.runInNewContext(helper, {window, document:{addEventListener(type,fn) {assert.equal(type,'click');handle=fn;}}});
  const event = {defaultPrevented:prior,button:0,metaKey:modified,target:{closest:()=>({dataset:{homeRoute:route}})},preventDefault(){this.defaultPrevented=true;}};
  handle(event);
  return {called, prevented:event.defaultPrevented};
}

test('embedded links use shell without losing page state', () => {
  for (const route of ['/', '/repair', '/family-studio']) assert.deepEqual(click(route),{called:[route],prevented:true});
});
test('standalone and unavailable shell keep ordinary link', () => {
  for(const opts of [{embedded:false},{throwing:true},{method:false},{modified:true}]) assert.deepEqual(click('/',opts),{called:[],prevented:false});
});
test('cancelled album selection and unknown routes are not intercepted', () => {
  assert.deepEqual(click('/',{prior:true}),{called:[],prevented:true});
  assert.deepEqual(click('/outside'),{called:[],prevented:false});
});
test('album preserves in-page back before shell navigation', () => {
  const script=read('album.js');
  const handler=script.match(/  \$\('backButton'\)\.addEventListener\('click', event => \{[\s\S]*?\n  \}\);/)[0];
  for(const consumed of [true,false]) {
    let callback, event={defaultPrevented:false,preventDefault(){this.defaultPrevented=true;}};
    vm.runInNewContext(handler,{$:()=>({addEventListener(type,fn){callback=fn;}}),window:{handleAlbumBack:()=>consumed}});
    callback(event);
    assert.equal(event.defaultPrevented,consumed);
  }
  assert.match(read('album.html'), /id="backButton"[^>]*href="\/"[^>]*data-home-route="\/"/);
});
test('studio owns repair entry and native back returns to studio', () => {
  const home=read('home.html');
  assert.match(home, /id: 'family-studio'/);
  assert.doesNotMatch(home, /id: 'repair'|, 'repair',/);
  assert.match(read('family-studio.html'), /data-home-route="\/repair" href="\/repair"/);
  assert.match(read('repair.html'), /href="\/family-studio" data-home-route="\/family-studio"/);
  assert.match(read('chat.js'), /if \(path === '\/repair'\) \{\s*openSubPage\('\/family-studio'\)/);
});
