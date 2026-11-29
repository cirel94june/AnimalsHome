// 11-01 主页改版：图标收进分组文件夹，Dock 放常用四个（小猫：翻都翻不到、日记藏得深）
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const html = fs.readFileSync(path.join(__dirname, 'static', 'home.html'), 'utf8');
const pick = (start, end) => {
  const from = html.indexOf(start);
  assert.ok(from >= 0, start);
  return html.slice(from, html.indexOf(end, from) + end.length);
};

const context = {};
vm.createContext(context);
vm.runInContext(pick('const APPS = [', '];') + '\n' + pick('const FOLDERS = [', '];')
  + '\nlet customFolders = null; let folderRevision = 0;\n' + pick('function activeFolders()', '}') + '\n' + pick('function applyFolderState(payload)', '\n}') + '\n'
  + pick('function folderApps(folder) {', '\n}') + '\n'
  + pick('function getGridApps() {', '\n}') + '\n'
  + pick('function getGridAppIds() {', '\n}') + '\n'
  + pick('function getAppById(id) {', '\n}') + '\n'
  + pick('function hasLayoutPositions(positions, folders = customFolders) {', '\n}')
  + '\nthis.APPS = APPS; this.FOLDERS = FOLDERS;'
  + ' this.api = { getGridApps, getAppById, hasLayoutPositions, folderApps, applyFolderState };', context);
const { APPS, FOLDERS, api } = context;
const plain = value => JSON.parse(JSON.stringify(value));  // vm 里的数组和这边不是同一个原型

// 常用四个：聊天、群聊、日记本、记忆库
assert.deepStrictEqual(plain(APPS.filter(app => app.dock).map(app => app.id)), ['chat', 'chatroom', 'diary', 'memory']);
assert.strictEqual(APPS.find(app => app.id === 'diary').url, '/diary');

// 每个不在 Dock 的应用正好进一个文件夹，文件夹里没有写错的 id
const seen = new Map();
FOLDERS.forEach(folder => folder.apps.forEach(id => {
  assert.ok(APPS.some(app => app.id === id), `文件夹 ${folder.name} 里的 ${id} 不存在`);
  assert.ok(!seen.has(id), `${id} 同时在两个文件夹里`);
  seen.set(id, folder.id);
}));
// 新安装的应用可在默认抽屉之外直接出现。
assert.deepStrictEqual(plain(FOLDERS.find(f => f.id === 'folder-later').apps), ['whisper', 'dateTheater', 'hug']);

// 桌面上只剩文件夹（所有应用都分好了）
assert.deepStrictEqual(plain(api.getGridApps().map(item => item.id)), plain([...FOLDERS.map(f => f.id), ...APPS.filter(a => !a.dock && !seen.has(a.id)).map(a => a.id)]));
assert.ok(api.getAppById('folder-play').folder);
assert.strictEqual(api.getAppById('theater').url, '/theater');

// 旧排法（一个文件夹都没有）不再用；新排法认
assert.strictEqual(api.hasLayoutPositions({ theater: 0, album: 1 }), false);
assert.strictEqual(api.hasLayoutPositions({ 'folder-play': 0 }), true);
assert.strictEqual(api.hasLayoutPositions(null), false);
api.applyFolderState({folders:[],folder_revision:1});
assert.strictEqual(api.hasLayoutPositions({},[]), true);
assert.deepStrictEqual(plain(api.getGridApps().map(a=>a.id)), plain(APPS.filter(a=>!a.dock).map(a=>a.id)));
api.applyFolderState({folders:[{id:'folder-custom-x',name:'自定义',apps:['album']}],folder_revision:2});
assert.ok(api.getAppById('folder-custom-x').folder);
assert.ok(!api.getGridApps().some(a=>a.id==='album'));
assert.strictEqual(api.folderApps(api.getAppById('folder-custom-x'))[0].id,'album');
api.applyFolderState({});

// 文件夹打开用 textContent 写标题；应用格子仍由 appHTML 生成（名字过 escapeAttr）
assert.ok(html.includes("document.getElementById('folderTitle').textContent = folder.name;"));
assert.ok(/id="folderOverlay" hidden/.test(html));
// 红点：文件夹上汇总里面应用的红点；点开后里面那个应用、Dock 上的也同步亮（11-01）
assert.ok(html.includes("const APP_BADGE_KEYS = { moments: 'moments', chat: 'chat-private', chatroom: 'chat-group' };"));
assert.ok(html.includes('data-folder-badges="${keys}"'));
assert.ok(html.includes("const badgeId = badgeKey ? `data-badge=\"${badgeKey}\"` : '';"));
assert.ok(html.includes("document.querySelectorAll('[data-badge]').forEach(dot => dot.classList.toggle('show', Boolean(state[dot.dataset.badge])));"));
assert.ok(!html.includes("!options.inFolder"));

// IB 皮肤：日记本有线条图标，文件夹里的小图标也换成线条图
const skin = fs.readFileSync(path.join(__dirname, 'static', 'ib', 'ib-skin.css'), 'utf8');
assert.ok(skin.includes('.app-icon[data-app-id="diary"] .icon-img img { content: url("/static/ib/icons/diary.svg"); }'));
assert.ok(skin.includes('.mini-icon[data-app-id="theater"] img'));
assert.ok(fs.existsSync(path.join(__dirname, 'static', 'ib', 'icons', 'diary.svg')));

// 点歌台：每首歌上直接有「删除」（原来藏在「管理」里）
const station = fs.readFileSync(path.join(__dirname, 'static', 'music-station.js'), 'utf8');
assert.ok(station.includes("remove.className = 'track-delete';"));
assert.ok(station.includes('deleteTracks([track.id])'));
assert.ok(station.includes('event.stopPropagation();'));

console.log('home folders: ok');
