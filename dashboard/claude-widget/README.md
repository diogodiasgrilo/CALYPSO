# HYDRA Live Seat — Claude app Home/Lock Screen widget

`widget.js` + `widget.json` are the **source of the iPhone widget**, published as a
private Claude artifact (type: iPhone widget). They are kept here, next to the
dashboard they read, so the widget cannot drift from the API that feeds it.

Artifact: <https://claude.ai/artifact/CMTH5T3ps2FQqdKyVsug8F>

## What it reads

`GET https://domytrade.com/api/public/widget` — the **unauthenticated,
aggregate-only** feed (`dashboard/backend/routers/public_widget.py`).

It is unauthenticated because the Claude widget runtime **cannot send a
credential**: its builder forbids a login token in widget code and states "use
APIs that need no key". That is also why this did not reuse `/api/widget`,
which is correctly gated behind `X-Widget-Token` and would return
`{"detail":"Not authenticated"}` forever — the exact silent failure the
Scriptable widget suffered for ten weeks after the 2026-08-03 account migration.

## Two invariants worth not breaking

1. **The parts must sum to the headline.** `locked` is derived as
   `round(net) - round(unrealized)`, NOT from `realized`. Using `realized`
   showed "−$469 locked · +$318 open" against a hero of "−$151", because
   commission sat outside both parts; rounding each part separately left it a
   further dollar out. This widget exists because a number was wrong, so its
   own arithmetic has to close.
2. **It is the LIVE SEAT, not a fleet board.** Ten strategies sit in four
   comparability groups that do not share a P&L axis. A paged list on a 162pt
   tile invites reading down one column — the global ranking
   `/api/widget/fleet` documents a refusal to produce. A fleet view belongs in
   a separate widget with its own grouping.

## Rebuilding / changing it

The `iphone-widget-builder` skill owns this format; do not hand-edit the
published artifact. From this directory:

```bash
# 1. Re-sample the live feed (required: the checker has no network)
curl -s https://domytrade.com/api/public/widget -o feed.raw.json
python3 -c "import json;d=json.load(open('feed.raw.json'));json.dump({'https://domytrade.com/api/public/widget':d},open('replies.json','w'),indent=1)"
rm feed.raw.json

# 2. Run the checker until it passes, then generate the publish payload
node <skill>/check.mjs . && node <skill>/check.mjs . --page
```

Then publish `widget.js`, `widget.json` and `preview.json` as a **new version of
the existing artifact** (never a second one), with `mode: "patch"`.
`index.html` belongs to the type and must never be sent.

⚠️ **Never commit `replies.json`** — it is a snapshot of real session P&L, and
the builder requires it not to ship with the artifact.

## Sizes

Home Screen small / medium / large / extra large, plus iPad wide, and all three
Lock Screen shapes. Money values carry `privacy: true`, so a locked iPhone
hides the figures and keeps the labels.
