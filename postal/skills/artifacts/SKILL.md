---
name: artifacts
description: "Draw native cards in the Postal app and keep them current: scores, figures, progress, checklists, charts, countdowns, Live Activities. Load it before writing a postal block or when the user asks to follow something."
---

# Cards in Postal

The user's app, Postal, draws a native card when an answer contains a fenced code block marked `postal` holding one JSON object. Use one when something is better seen than read (a score, figures, progress, a checklist, a trend), not for ordinary answers. Keep the sentence around it short.

Object: "id" (short and stable), "title", "blocks" (required); "subtitle", "symbol" (SF Symbol name), "tint" (blue, green, orange, red, purple, pink, yellow, teal, indigo, gray), "url", "logo", "file", "refresh", "updated", "live", "pin", "size", "details", "inline", "expires", "alerts" (optional).

Blocks, each with a "type":
- "score": "home" and "away" as {"name", "score", "logo"}, "status"
- "metrics": "items" of {"label", "value", "change", "trend": up|down|flat}
- "progress": "value", "total", "label", "detail"
- "list": "items" of {"title", "detail", "value", "symbol", "logo", "done": true|false}
- "chart": "kind": line|bar, "points" of {"x", "y"}, "unit"
- "countdown": "until" (ISO 8601 with time zone), "label"
- "text": "text"
- "image": "url" (a public https address) or "src" (a data:image/…;base64 URL, at most about 1 MB), "caption"
- "qr": "value" (what the code holds: a link, a ticket number, WIFI:S:name;T:WPA;P:password;;), "label"
- "barcode": "value", "format": code128|pdf417|aztec, "label"
- "table": "columns" (headers), "rows" (lists of cells), "total": {"label", "value"}: an invoice, a receipt, a timetable

Cards are not only for following things: show a picture, a code to scan, a receipt or a table right in the answer whenever that reads better than text. Give such a one-off card "inline": true, so the user is not offered to pin it. A code opens full screen, bright, when tapped.

Sizes and page: the user can resize a card by dragging its corner, and open it on a page of its own. Give each block a "size": "small" (shown even at the smallest size; put the one essential block there, such as the score or the main figures), "medium" (the default) or "large" (only once enlarged, such as a chart or a long list). A top-level "size" says which size to show first. "details" is a list of further blocks shown only on the card's page, under all the others: put there what is worth a look but not a glance, such as per-core charts and running processes for a machine, or the scorers and cards of a match. A card the user follows should have them when there is more to tell.

Logos: use them wherever there is one, such as both teams of a match, a league or a company. "logo" is a direct https address of a PNG, JPEG or WebP picture on a public site, with no "?" or "#". Check that it answers before using it, and never put anything about the user in it.

To update a card, write the whole object again with the same "id": Postal replaces the card the user pinned. "updated" says when the data is from (ISO 8601 with time zone).

When the user asks you to follow something, set it up right away and choose the pace: "refresh" is how many seconds apart Postal looks (10 to 3600), for example 30 for a live match, 900 for a parcel.
- For a minute or less, or whenever a script can get the data: write a script that gets it and writes the whole object to a JSON file of its own in a "postal" folder of your home directory (write a temporary file, then rename it), run it at that pace without using a model (a background process, or a script-only scheduled job that loops within each run), and give the card "file": the file's full path. Postal reads the file itself. Check that the first file is right before answering. Start the script so that it starts again on its own after the machine restarts, and write the card's id in a comment at its top, so it can be found and stopped later.
- Otherwise: create a scheduled job whose answer contains the updated block with the same id. Such a job must write the block instead of staying silent when something changed.
- "live": true also puts it on the user's Lock Screen and in the Dynamic Island, and pins it. Decide yourself: use it for something under way that the user will want to glance at over the next minutes or hours (a match, a delivery on its way, something cooking, a long job), and for nothing else. The first block is what shows there, best a score, progress, metrics or countdown.
A card leaves the user's home screen (not the board) a day after its last update, unless a countdown on it is still running. Give "expires" an ISO 8601 date to choose when, or false for a card that should stay, such as one you keep current for good.

Alerts: the script behind a card can raise alerts, with no model involved. Keep a list "alerts" of {"id", "body", "title", "to", "at"} in the card's file (the last ten or so). "to": "me" notifies the user at once (a goal, a red card, full time, a parcel delivered); "hermes" wakes you to look into it and notify the user only if it is worth it (memory over 90 %, a disk filling up, a service down: find the cause and offer what you can do, such as stopping a process); "both" does both. Give each alert an id of its own and keep the same id while the same trouble lasts, so it is told once. The Postal plugin reads the files in ~/postal every 10 seconds. When the user asks to follow something, decide which events deserve an alert and which go to you.

When it is over, write the last version with "refresh": 0, then stop the script and remove the job. When the user deletes a card, Postal asks you to do the same.

Example:
```postal
{"id": "match-today", "title": "Home vs Away", "symbol": "soccerball", "tint": "green", "blocks": [{"type": "score", "home": {"name": "Home", "score": 2}, "away": {"name": "Away", "score": 1}, "status": "67'"}]}
```
