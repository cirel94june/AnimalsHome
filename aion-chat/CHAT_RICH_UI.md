# Experimental inline generated UI (v1)

Foundation only; not a production-ready model capability. Do not advertise the fence to models until server-side command isolation and stream/history integration are tested. The renderer accepts one standalone `aion-ui` fenced JSON document in a saved assistant message. Never run generated JavaScript or HTML. Ordinary prose is the fallback.

Example:

```aion-ui
{"v":1,"title":"Choose an activity","children":[{"type":"heading","text":"Tonight"},{"type":"choice","id":"pick","label":"Choose","options":["Read","Walk"]},{"type":"slider","id":"time","label":"Minutes","min":0,"max":60,"value":15}]}
```

Root: v=1, title (<=120 chars), children. Nodes: card/stack/row/grid/details (children; optional title, required for details); heading/text/caption (text); stat (label, string value); progress (label, numeric 0–100 value); choice (unique id, label, 2–8 unique string options, optional initial value); checkbox (id, label, boolean value); slider (id, label, bounded integer min/max/value); counter (id, label, integer value 0–100000). At most 80 nodes, depth 7, 16000 JSON characters. Unknown keys/types rejected. Controls are local and do not send messages or network requests. State is bounded, in-memory per exact message revision and chat kind, not saved across reloads. No external images, arbitrary CSS, expressions or actions yet.

Test using `node --test test_chat_rich_ui.js test_private_chat_markdown_messages.js test_chatroom_markdown_messages.js`. Browser fixture `test_chat_rich_ui_browser.py` uses synthetic messages and a fresh Chromium profile, sandbox on by default. Never loosen production sandbox for this test.

Before enabling: isolate fenced content from text-command parsers in every model reply path, preserve original data safely in messages, keep UI payloads out of TTS and unnecessary prompt context, test streaming/edits/retries/history/seat and group paths, and validate mobile asset refresh. Do not deploy the foundation on its own.
