const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(__dirname+'/static/browsing-room.js','utf8');
const start=source.indexOf('function mergedDiscoveries('),end=source.indexOf('async function removeMaterial(',start);
assert(start>=0&&end>start);
const fn=vm.runInNewContext(source.slice(start,end)+'\nmergedDiscoveries');
const rows=fn({favorites:[{actor:'aion',material_id:'same',title:'Bird',reflection:'first',saved_at:1},{actor:'connor',material_id:'same',title:'Bird',reflection:'second',saved_at:2}],shares:[{actor:'aion',material_id:'same',id:'share',note:'third',created_at:3}]});
assert.equal(rows.length,2);
assert.equal(rows[0].actor,'aion');
assert.equal(rows[0].kind,'收藏 · 共读');
assert.equal(rows[0].favoriteNote,'first');
assert.equal(rows[0].shareNote,'third');
assert.equal(rows[0].shareId,'share');
assert.equal(rows[1].actor,'connor');
assert.equal(rows[1].favoriteNote,'second');
assert.equal(rows[1].shareId,undefined);
console.log('browsing discoveries: OK');

const archiveStart=source.indexOf('function mergedShareHistory('),archiveEnd=source.indexOf('let archiveRows=',archiveStart);
const archive=vm.runInNewContext(source.slice(archiveStart,archiveEnd)+'\nmergedShareHistory');
const shelf={id:'s',source:'shelf',actor:'aion',material_id:'same',created_at:2,note:'shelf'};
const group={id:'g',source:'group',actor:'aion',material_id:'same',created_at:3,note:'group'};
const archived=archive([shelf,group,group,{...group,actor:'connor',id:'x'}]);
assert.equal(archived.length,2);
assert.equal(archived.find(x=>x.actor==='aion').records.length,2);
assert.equal(archived.find(x=>x.actor==='aion').time,3);

const chat=fs.readFileSync(__dirname+'/static/chatroom.js','utf8');
const shareStart=chat.indexOf('function crBrowsingShareMessage('),shareEnd=chat.indexOf('function msgHTML(',shareStart);
const parseShare=vm.runInNewContext(chat.slice(shareStart,shareEnd)+'\ncrBrowsingShareMessage');
const card={type:'link_preview',browsing_material_id:'a'.repeat(32),description:'旧文字'};
const old={id:'browse_'+'a'.repeat(64),content:'分享了一份浏览室材料。',attachments:[card]};
assert.equal(parseShare(old).note,'旧文字');
assert.equal(parseShare(old).attachments[0].description,'');
assert.equal(card.description,'旧文字'); // rendering must not mutate the stored message
assert.equal(parseShare({...old,id:'normal'}),null);
const full='<script> [心里嘀咕：原话] '+ '完整'.repeat(700);
assert.equal(parseShare({...old,content:full,attachments:[{...card,browsing_note_in_content:true}]}).note,full);
console.log('browsing share archive + inert chat projection: OK');
