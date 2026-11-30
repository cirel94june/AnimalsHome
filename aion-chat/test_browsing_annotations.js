const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(__dirname+'/static/browsing-room.js','utf8');
const start=source.indexOf('function annotationSegments('),end=source.indexOf('function captureSelection(',start);
const fn=vm.runInNewContext(source.slice(start,end)+'\nannotationSegments');
const content='🦊甲乙丙';
const rows=fn(content,[{actor:'user',quote:'🦊甲',start_offset:0,end_offset:2},{actor:'aion',quote:'甲乙',start_offset:1,end_offset:3},{actor:'connor',quote:'wrong',start_offset:2,end_offset:4},{actor:'connor',quote:'乙',start_offset:2,end_offset:3,parent_id:'x'}]);
assert.equal(rows.map(x=>x.text).join(''),content);
assert.equal(JSON.stringify(rows.map(x=>x.actors)),JSON.stringify([['user'],['user','aion'],['aion'],[]]));
console.log('browsing annotations: OK');
