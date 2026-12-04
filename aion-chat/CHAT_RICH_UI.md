# Experimental inline generated UI (v1)

Development candidate, not approved for production. The route-local streaming wrapper
quarantines one standalone aion-ui fenced JSON document before chat/TTS/tool
processing. Only successfully completed validated UI is saved in a separate
rich_ui attachment (type, v, spec), not appended to chat text. The renderer
activates only saved AI-message attachments; raw fences in old text or user
messages remain inert. The original HTML/SVG works feature is separate.

Example:

```aion-ui
{"v":1,"title":"Choose an activity","children":[{"type":"heading","text":"Tonight"},{"type":"choice","id":"pick","label":"Choose","options":["Read","Walk"]},{"type":"slider","id":"time","label":"Minutes","min":0,"max":60,"value":15}]}
```

Root: v=1, title (<=120 chars), children. Nodes: card/stack/row/grid/details
(children; optional title, required for details); heading/text/caption (text);
stat (label, string value); progress (label, numeric 0–100 value); choice
(unique id, label, 2–8 unique string options, optional initial value); checkbox
(id, label, boolean value); slider (id, label, bounded integer min/max/value);
counter (id, label, integer value 0–100000). At most 80 nodes, depth 7, 16000
JSON characters. Unknown keys/types rejected. Controls are local until an explicit save or draft action. Local progress is
bounded to 32 records / approximately 180 KB in the browser, keyed by chat kind,
scope, message id and exact spec. Explicit “保存到家里” writes a validated state
sidecar into the existing AI message attachment using an immediate SQLite
transaction and a revision check. Other devices restore saved progress after
refresh; a stale conflicting save is rejected, and a newer server revision
wins on reload. No new database table or schema migration. This uses the
existing chat access boundary, not the separate owner-approval system.
“把结果告诉动物” fills the existing composer with bounded, readable plain text
only when that message is in the active conversation and the composer is
empty/idle. The user must press the ordinary send button to invoke a model.
No external images, arbitrary CSS, expressions, or arbitrary actions yet.

Prompt: stable, optional-use instruction in chat-only ability prefixes; never in
the global capability builder. No extra model call. The same protocol works for
provider routes and seats. Normal chat output is released without waiting for a
newline unless a possible fence header must be examined. Hidden payloads are
bounded and not sent to TTS, previews or command processing. An invalid or
incomplete recognized block falls back to text; canceled/failed attempts cannot
reuse prior attachments. CLI session continuation is disabled for transformed UI
replies. Ordinary prose and ordinary Markdown remain subject to existing tool
policies; the protocol does not sanitize arbitrary quoted/code-example commands.

Test using node --test test_chat_rich_ui.js test_private_chat_markdown_messages.js
test_chatroom_markdown_messages.js. Python tests:
test_rich_ui_protocol.py, test_rich_ui_stream.py, test_rich_ui_prompt.py,
test_rich_ui_route_integration.py plus existing chat/transport regressions.
Browser fixture test_chat_rich_ui_browser.py uses synthetic messages and a fresh
Chromium profile, sandbox on by default. Never loosen production sandbox for this
test; a disposable isolated container may run an in-memory synthetic fixture.

Before production: check latest deployed SHA and concurrent candidates, audit
all reply/edit/cancel/forward paths and attachment history behavior, test real
model protocol compliance and token/cache impact with owner authorization,
and verify mobile assets. Realtime cross-device state push, private-data
retention controls for local drafts, richer charts and safe computed values
remain future stages. Browser-state fixture test_rich_ui_state_browser.py
requires real Chromium; test_rich_ui_state_dom.js exercises actual renderer
and page adapters in a DOM double. Never relax VPS sandbox to run the fixture.
