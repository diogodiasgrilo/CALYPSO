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

## Design posture: Apple-plain, not branded

System background and label colours, **one content rail** (every line starts
at the same x), and colour ONLY where it carries meaning — the day's figure,
plus blue on the live seat's name. `lifetime` keeps its sign and gives up its
hue. There is no caret beside the hero: the minus sign already carries the
direction and, unlike a hue, it survives a tinted Home Screen.

An earlier build was a saturated teal tile with a 34pt group-tag gutter
(`NKD`, `LNG`). It was coherent but unmistakably third-party, and the gutter
put the row names 34pt right of every heading above them. Kept only in git
history.

The refresh button stays despite Apple having no such control, because the
builder requires one on any widget that loads data from medium up.

## Two invariants worth not breaking

1. **The parts must sum to the headline.** `locked` is derived as
   `round(net) - round(unrealized)`, NOT from `realized`. Using `realized`
   showed "−$469 locked · +$318 open" against a hero of "−$151", because
   commission sat outside both parts; rounding each part separately left it a
   further dollar out. This widget exists because a number was wrong, so its
   own arithmetic has to close.
2. **The fleet is shown, but never ranked across groups.** Ten strategies sit
   in four comparability groups that do not share a P&L axis, so every row
   carries its group tag (`IC`, `CAL`, `NAKED`, `LONG`), rows are ordered by
   group with the live seat's group first, and the rows carry **today only**.
   Lifetime across groups is the most misleading number in this system —
   different eras, different position sizes, nine of ten simulated — which is
   why `/api/widget/fleet` refuses to produce a global ranking, and why the
   only lifetime on the tile is the seat's own.

   ⚠️ **The Claude runtime floors List rows at 32pt**, and the fleet *must*
   be a `List`: the checker rejects a hand-built table both as "19 lines of
   text outside a List in large. At most 16" and as a reach fault — items a
   large family shows have to be reachable from a small one, and only a List
   pages. The Scriptable widget it replaced used ~16pt rows and fitted all ten
   rows, four spelt-out group headings, a sparkline each and a lifetime column
   on one screen. That density is **not reachable here**. The width is spent
   instead: tag, name, today, lifetime. Large shows 6 of 10 and pages; extra
   large shows all ten. Spelt-out group headings are impossible for a second
   reason — heading rows make the GROUPS themselves items small and medium
   must reach, which they cannot.

   ⚠️ The first cut of this widget dropped the fleet from **every** family,
   on the strength of a layout-checker "reach" fault that only ever argued
   against putting ten rows on a 162pt tile. That silently removed what the
   old Scriptable widget's medium and large families existed to show. The
   division is: **small and medium are the seat; large and extra large add the
   fleet** — a larger family adds a layer, it is not the small one enlarged.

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
