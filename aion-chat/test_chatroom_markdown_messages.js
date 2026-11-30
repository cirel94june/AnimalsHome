'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const ROOT = __dirname;

function functionBlock(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(start, -1, `missing ${startMarker}`);
  assert.notEqual(end, -1, `missing ${endMarker}`);
  return source.slice(start, end);
}

function loadMessageRenderer(roomType = 'connor_1v1') {
  const source = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.js'), 'utf8');
  const markdown = require('./static/chatroom-markdown.js');
  const rendererSource = [
    functionBlock(source, 'function crReactionEntries', 'function crCanRateAiMsg'),
    functionBlock(source, 'function crMsgSenderLineHtml', 'function crEnsureMsgMenu'),
    functionBlock(source, 'const CR_STRUCTURED_LINE_RE', 'let crProactiveCompanionshipStatus'),
    functionBlock(source, 'function crBubbleUnitHtml', 'function crBandVibrationNoteHtml'),
    functionBlock(source, 'function msgHTML', 'let crReactionPopover'),
  ].join('\n');

  const context = {
    AVATARS: {
      user: '/avatar-user.png',
      aion: '/avatar-aion.png',
      connor: '/avatar-connor.png',
    },
    currentRoom: {type:roomType},
    crIsSeat: () => false,
    crIsAiSender: sender => sender !== 'user' && sender !== 'system',
    crReasoningChipHtml: () => '',
    crReplyUsageChipHtml: () => '',
    crMemoryRecordMsgIds: new Set(),
    crName: sender => ({ user: 'Test User', aion: 'Primary AI', connor: 'Second AI' })[sender],
    crStripWishFulfillmentMarker: value => value,
    crWithWishFallbackAttachments: message => message.attachments || [],
    crBandVibrationNoteHtml: () => '',
    crMsgFeedbackHtml: () => '',
    esc: markdown.escapeHtml,
    escWithTransfer: markdown.escapeHtml,
    escWithImages: markdown.escapeHtml,
    renderToyAttachments: () => '',
    renderAttachments: () => '',
    timeStr: () => '16:42',
    window: { LoungeVisitUI: null, ChatroomMarkdown: markdown, SystemNoticeUI: require('./static/system-notice-ui.js') },
  };
  vm.createContext(context);
  vm.runInContext(`${rendererSource}\nthis.renderMessage = msgHTML;`, context);
  return context.renderMessage;
}

test('old background toy tags in either AI reply become folded display-only notices', () => {
  for (const sender of ['aion','connor']) {
    const html = loadMessageRenderer()({id:'old-toy',sender,created_at:1,attachments:[],content:'[SVAKOM:LOOP:4,1,2,2,0]查岗正文'});
    assert.doesNotMatch(html, /SVAKOM:LOOP/);
    assert.match(html, /<details class="system-notice-details">/);
    assert.match(html, /查岗正文/);
    assert.match(html, /SVAKOM:循环:4秒,慢速旋转伸缩/);
  }
});

function renderStreamingMessage(sender = 'aion', roomType = 'connor_1v1') {
  const source = fs.readFileSync(path.join(ROOT, 'static', 'chatroom.js'), 'utf8');
  const rendererSource = [
    functionBlock(source, 'function crMessageUnitHtml', 'const CR_MESSAGE_SPECIAL_TOKEN_RE'),
    functionBlock(source, 'function startStreamingBubble', 'function crStripScheduleCommands'),
  ].join('\n');
  let appended = null;
  const messagesEl = {
    querySelector: () => null,
    appendChild: row => { appended = row; },
  };
  const context = {
    AVATARS: { user: '/avatar-user.png', aion: '/avatar-aion.png', connor: '/avatar-connor.png' },
    crName: actor => actor === 'connor' ? 'Second AI' : 'Primary AI',
    crMsgSenderLineHtml: actor => `<div class="sender-line"><span>${actor}</span></div>`,
    document: {
      createElement: () => ({
        className: '',
        id: '',
        innerHTML: '',
        querySelector: () => ({}),
      }),
    },
    esc: value => String(value),
    currentRoom:{type:roomType},
    crIsSeat: () => false,
    messagesEl,
    scrollToBottom: () => {},
  };
  vm.createContext(context);
  vm.runInContext(`${rendererSource}\nstartStreamingBubble('${sender}', 'stream-1');`, context);
  return appended?.innerHTML || '';
}

test('markdown renders expressive text without executing raw HTML or remote images', () => {
  const markdown = require('./static/chatroom-markdown.js');
  const html = markdown.render([
    '# 大字报',
    '',
    '**粗体**、*斜体*和~~删除线~~',
    '',
    '> 先喝几口水。',
    '',
    '- 第一件事',
    '- 第二件事',
    '',
    '<script>alert(1)</script>',
    '![追踪图](https://tracker.example/pixel.png)',
    '[危险链接](javascript:alert(1))',
  ].join('\n'));

  assert.match(html, /<h1>大字报<\/h1>/);
  assert.match(html, /<strong>粗体<\/strong>/);
  assert.match(html, /<em>斜体<\/em>/);
  assert.match(html, /<s>删除线<\/s>/);
  assert.match(html, /<blockquote>/);
  assert.match(html, /<ul>/);
  assert.match(html, /&lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(html, /<script|<img|javascript:/i);
  assert.match(html, /追踪图/);
  assert.match(html, /危险链接/);
});

test('user markdown gives plain lines and a heading separate bubbles under one avatar', () => {
  const html = loadMessageRenderer()({
    id: 'user-1', sender: 'user', created_at: 1, attachments: [],
    content: '先听我说。\n# 我的大字报\n**今天也要开心。**',
  });

  assert.equal((html.match(/class="avatar"/g) || []).length, 1);
  assert.equal((html.match(/class="bubble markdown-body"/g) || []).length, 3);
  assert.match(html, /<p>先听我说。<\/p>/);
  assert.match(html, /<h1>我的大字报<\/h1>/);
  assert.match(html, /<strong>今天也要开心。<\/strong>/);
});

test('AI bold closes after Chinese punctuation before the next sentence', () => {
  const html = loadMessageRenderer()({
    id: 'ai-cjk-bold', sender: 'connor', created_at: 1, attachments: [],
    content: '看见了。**那不是“脾气好”，是把所有关系责任都打包退回给她。**什么都依着、不主动找。',
  });
  assert.match(html, /看见了。<strong>那不是“脾气好”，是把所有关系责任都打包退回给她。<\/strong>什么都依着/);
});

test('Chinese bold supports adjacent quotes and nested inline formatting', () => {
  const markdown = require('./static/chatroom-markdown.js');
  assert.equal(markdown.render('他说**“先喝水。”**然后起身。'), '<p>他说<strong>“先喝水。”</strong>然后起身。</p>\n');
  assert.equal(markdown.render('**先*喝水*。**然后**起身。**走走。'), '<p><strong>先<em>喝水</em>。</strong>然后<strong>起身。</strong>走走。</p>\n');
});

test('Chinese bold compatibility preserves literal code, escapes, and unmatched markers', () => {
  const markdown = require('./static/chatroom-markdown.js');
  const literal = '**先喝水。**然后起身。';
  assert.equal(markdown.render('`' + literal + '`'), '<p><code>' + literal + '</code></p>\n');
  assert.equal(markdown.render('```\n' + literal + '\n```'), '<pre><code>' + literal + '\n</code></pre>\n');
  assert.equal(markdown.render(String.raw`\*\*先喝水。\*\*然后起身。`), '<p>' + literal + '</p>\n');
  assert.equal(markdown.render('先喝水。**然后起身。'), '<p>先喝水。**然后起身。</p>\n');
});

test('user bubble splitting keeps markdown lists, quotes, and fenced code intact', () => {
  const markdown = require('./static/chatroom-markdown.js');
  const parts = markdown.splitUserBubbleParts([
    '开场。',
    '- 第一项',
    '- 第二项',
    '> 第一行引用',
    '> 第二行引用',
    '```js',
    'const answer = 42;',
    '```',
  ].join('\n'));

  assert.deepEqual(parts, [
    '开场。',
    '- 第一项\n- 第二项',
    '> 第一行引用\n> 第二行引用',
    '```js\nconst answer = 42;\n```',
  ]);
});

test('user identity header sits above the right-aligned bubble', () => {
  const html = loadMessageRenderer()({
    id: 'user-layout-1', sender: 'user', created_at: 1, attachments: [],
    content: '气泡贴着右侧安全线。',
  });

  const unit = html.indexOf('class="message-unit user user-message-unit"');
  const header = html.indexOf('class="message-header user-message-header"');
  const avatar = html.indexOf('class="avatar"');
  const content = html.indexOf('class="unit-content"');
  const bubble = html.indexOf('class="bubble markdown-body"');

  assert.ok(unit >= 0, 'user message should expose its right-aligned layout');
  assert.ok(unit < header && header < avatar && avatar < content, 'avatar should sit in the user header above the content');
  assert.ok(content < bubble, 'user bubble should begin below the identity header');
});

test('AI markdown is one wide text flow without a bubble or repeated avatar', () => {
  const html = loadMessageRenderer()({
    id: 'ai-1', sender: 'aion', created_at: 1, attachments: [],
    content: '## 醒得正好。\n\n先喝水，再慢慢起身。\n\n*别着急。*',
  });

  assert.equal((html.match(/class="avatar"/g) || []).length, 1);
  assert.doesNotMatch(html, /class="bubble/);
  assert.equal((html.match(/class="ai-message-content markdown-body"/g) || []).length, 1);
  assert.match(html, /<h2>醒得正好。<\/h2>/);
  assert.match(html, /<em>别着急。<\/em>/);
});

test('AI identity header sits above the full-width reply body', () => {
  const html = loadMessageRenderer()({
    id: 'ai-layout-1', sender: 'connor', created_at: 1, attachments: [],
    content: '正文从头像下方顶格开始。',
  });

  const headerStart = html.indexOf('class="message-header"');
  const avatar = html.indexOf('class="avatar"');
  const senderLine = html.indexOf('class="sender-line"');
  const headerEnd = html.indexOf('class="unit-content"');
  const body = html.indexOf('class="message-text-flow connor"');

  assert.ok(headerStart >= 0, 'AI message should expose a dedicated header row');
  assert.ok(headerStart < avatar && avatar < headerEnd, 'avatar should stay inside the header row');
  assert.ok(headerStart < senderLine && senderLine < headerEnd, 'name and actions should stay inside the header row');
  assert.ok(headerEnd < body, 'reply body should begin after the header row');
});

test('streaming AI reply uses the same identity header above its live body', () => {
  const html = renderStreamingMessage('aion');

  assert.match(html, /class="message-unit aion ai-message-unit"/);
  assert.match(html, /class="message-header"/);
  assert.ok(html.indexOf('class="message-header"') < html.indexOf('class="message-live-content'));
});

test('plain AI line breaks become readable paragraphs inside the same text flow', () => {
  const html = loadMessageRenderer()({
    id: 'ai-2', sender: 'connor', created_at: 1, attachments: [],
    content: '第一段。\n第二段。\n第三段。',
  });

  assert.equal((html.match(/class="avatar"/g) || []).length, 1);
  assert.equal((html.match(/class="ai-message-content markdown-body"/g) || []).length, 1);
  assert.equal((html.match(/<p>/g) || []).length, 3);
});


test('family group uses multiple bubbles and preserves structured Markdown', () => {
  const md = require('./static/chatroom-markdown.js');
  assert.deepEqual(md.splitGroupBubbleParts('哈哈！\n\n@狐狸 你过来！'), ['哈哈！','@狐狸 你过来！']);
  assert.deepEqual(md.splitGroupBubbleParts('- a\n\n- b'), ['- a\n\n- b']);
  assert.deepEqual(md.splitGroupBubbleParts('```js\n\nlet a=1\n```'), ['```js\n\nlet a=1\n```']);
  const html = loadMessageRenderer('group')({id:'group-msg',sender:'aion',created_at:1,attachments:[],content:'哈哈！\n\n@狐狸 你过来！'});
  assert.equal((html.match(/class="bubble markdown-body"/g)||[]).length,2);
  assert.match(renderStreamingMessage('aion','group'),/message-live-content bubble markdown-body/);
});


test('stored likes are displayed on the original message, only in the group', () => {
  const msg={id:'liked',sender:'aion',created_at:1,content:'哈哈',attachments:[{type:'group_likes',actors:['connor','connor','unknown']}]};
  const group=loadMessageRenderer('group')(msg);
  assert.match(group,/class="group-reaction-chip"[^>]*>❤️ 1<\/button>/);
  assert.doesNotMatch(loadMessageRenderer('connor_1v1')(msg),/class="group-reactions"/);
});


test('reaction chips combine emoji counts, escape kaomoji, and identify own reaction', () => {
  const msg={id:'r',sender:'aion',created_at:1,content:'hello',attachments:[{type:'group_reactions',items:[{actor:'user',emoji:'😂'},{actor:'connor',emoji:'😂'},{actor:'ai3',emoji:'(>_<)'}]}]};
  const html=loadMessageRenderer('group')(msg);
  assert.match(html,/group-reaction-chip mine[^>]*>😂 2<\/button>/);
  assert.match(html,/\(&gt;_&lt;\) 1<\/button>/);
});


test('natural group bubbles use single line breaks and whole sentences, without deleting words', () => {
  const md = require('./static/chatroom-markdown.js');
  assert.deepEqual(md.splitGroupBubbleParts('哈哈哈！\n@Lucien 快来！\n狗蛋你不许跑。'), ['哈哈哈！','@Lucien 快来！','狗蛋你不许跑。']);
  const first='！'+ '这只鸟今天在厨房里认真地研究一碗面条。'.repeat(4);
  const second='狐狸走进去看见他把面条挂在了墙上。'.repeat(4);
  const parts=md.splitGroupBubbleParts(first+second);
  assert.ok(parts.length>1);
  assert.equal(parts.join(''),first+second);
  assert.ok(parts.every(x=>/[。！？!?…]$/.test(x)));
  const inline='**重要**'+first+second;
  assert.deepEqual(md.splitGroupBubbleParts(inline),[inline]);
  assert.deepEqual(md.splitGroupBubbleParts('项目：\n- 任务一\n- 任务二'),['项目：\n- 任务一\n- 任务二']);
  const html=loadMessageRenderer('group')({id:'n',sender:'aion',created_at:1,attachments:[],content:'哈哈！\n你过来。\n我要给你看一只鸡。'});
  assert.equal((html.match(/class="bubble markdown-body"/g)||[]).length,3);
});
