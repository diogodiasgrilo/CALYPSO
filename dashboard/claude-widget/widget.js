// HYDRA — the live seat and the fleet behind it, from the dashboard's
// aggregate-only public feed.
//
// APPLE-LIKE, deliberately. System background rather than a branded tile,
// primary/secondary ink rather than tinted text, and colour ONLY where it
// carries meaning: the day's figure. Lifetime keeps its sign and gives up its
// hue. The earlier teal build is kept at dashboard/claude-widget for history.
//
// ONE CONTENT RAIL. Every line starts at the same x. The build before this
// one put a group tag in a 34pt gutter, so the names sat 34pt right of the
// header above them and, once the tag printed only once per group, most rows
// showed a blank there and looked arbitrarily indented.
//
// Each family is a LAYER. small and medium are the seat placing real orders;
// large and extra large add the fleet. Rows carry TODAY and lifetime, never a
// cross-group ranking: lifetime side by side spans different eras, different
// position sizes, and nine of ten are simulated, which is why the fleet API
// refuses to produce one. Groups are marked by a rule, not by a heading row:
// a per-group item makes the GROUPS themselves things small and medium must
// be able to reach, and they cannot.

const FEED = "https://domytrade.com/api/public/widget";
const FULL = { maxWidth: "infinity", maxHeight: "infinity" };
const LEFT = { maxWidth: "infinity", frameAlign: "leading" };

// Apple's own greens and reds, in the pairs that clear 4.5:1 both ways: the
// system green is below 3:1 on white, so light mode takes a deeper one.
const GAIN = { light: "#1E7B34", dark: "#30D158" };
const LOSS = { light: "#C62B20", dark: "#FF453A" };
const LIVE = { light: "#0A6CD8", dark: "#0A84FF" };

const t = (s, font, weight, o = {}) => Text(String(s),
  { font, weight, color: "primary", lineLimit: 1, ...o });
const second = (s, font = 15, o = {}) => t(s, font, "regular", { color: "secondary", ...o });
const round = (icon, label, action, o = {}) => Button({ action },
  Icon(icon, { label, font: 17, color: "secondary", width: 32, height: 32, ...o }));
const root = { containerBackground: "background", tint: LIVE, color: "primary",
  lineGap: 3, padding: 4, ...FULL };

const nf = (locale, o) => new Intl.NumberFormat(locale, o);
// A money column is read downwards, so every figure in it is written the same
// way: "-$11.2k" beside "-$2,588" made the larger loss look like the smaller.
const amount = (v, locale) => (v >= 100000
  ? nf(locale, { maximumFractionDigits: 1 }).format(v / 1000) + "k"
  : nf(locale, { maximumFractionDigits: 0 }).format(v));
const money = (v, locale) => (typeof v !== "number" ? "—"
  : v === 0 ? "$0"
  : (v < 0 ? "−" : "+") + "$" + amount(Math.abs(v), locale));
// A day with no trade is not a gain, so zero is neutral and unsigned.
const hue = v => (typeof v !== "number" || v === 0 ? "secondary" : v > 0 ? GAIN : LOSS);

// THE MOTIF, in Apple's capacity-bar idiom (Battery, Fitness): one capsule,
// solid for what is already realised, translucent for what is still riding on
// open sides. Each length is that part's SHARE of the day's movement, so the
// bar is whole at any scale and empty-but-whole at zero.
const split = (r, u, w, h) => {
  const mag = Math.abs(r || 0) + Math.abs(u || 0);
  const rw = mag > 0 ? Math.round(w * Math.abs(r || 0) / mag) : 0;
  return ZStack({ align: "leading", width: w, height: h, clip: "capsule", privacy: true,
    label: "Locked in " + Math.round(Math.abs(r || 0)) + " dollars, still open "
      + Math.round(Math.abs(u || 0)) + " dollars" },
    Rectangle({ fill: "fill", width: w, height: h }),
    HStack({ spacing: 0, width: w, height: h, frameAlign: "leading" },
      Rectangle({ fill: hue(r), width: rw, height: h }),
      Rectangle({ fill: { color: hue(u), opacity: 0.4 }, width: Math.max(0, w - rw), height: h })));
};

// Each session's own result, from the differences of the cumulative curve, on
// a zero line: gains above, losses below, a flat day as a dot on the line.
const sessions = (spark, w, h) => {
  const s = Array.isArray(spark) ? spark : [], d = [];
  for (let i = 1; i < s.length; i++) d.push((s[i] || 0) - (s[i - 1] || 0));
  const take = d.slice(-14);
  if (!take.length) return ZStack({ width: w, height: h }, Rectangle({ fill: "separator", width: w, height: 1 }));
  const span = Math.max(1, ...take.map(v => Math.abs(v))), bw = 8, half = (h - 2) / 2;
  const gap = take.length > 1 ? Math.max(2, (w - take.length * bw) / (take.length - 1)) : 0;
  return ZStack({ align: "center", width: w, height: h, privacy: true, label: "The last sessions" },
    Rectangle({ fill: "separator", width: w, height: 1 }),
    HStack({ spacing: gap, align: "center", height: h },
      take.map(v => VStack({ spacing: 0, width: bw, height: h },
        ZStack({ align: "bottom", width: bw, height: half },
          v >= 0 ? Capsule({ fill: v > 0 ? GAIN : "quaternary", width: bw,
            height: Math.max(bw, Math.round(Math.abs(v) / span * half)) }) : null),
        ZStack({ align: "top", width: bw, height: half },
          v < 0 ? Capsule({ fill: LOSS, width: bw,
            height: Math.max(bw, Math.round(Math.abs(v) / span * half)) }) : null)))));
};

const COL_T = 62, COL_L = 70;

// A rule where the group changes, the way Settings and Mail separate sections
// -- no gutter, no abbreviation, no heading row. Every row still NAMES its
// group and its P&L shape to VoiceOver, which is where the words belong once
// the tile has no room for them.
const fleetBoard = (groups, L, h) => {
  const out = [];
  (groups || []).forEach(g => (g.rows || []).forEach((r, i) => out.push(
    ZStack({ align: "top", height: h, maxWidth: "infinity" },
      i === 0 && out.length ? Rectangle({ fill: "separator", height: 1, maxWidth: "infinity" }) : null,
      HStack({ height: h, maxWidth: "infinity", spacing: 6, align: "center",
        label: (r.name || r.id) + ", " + (g.label || "") + ", " + (g.pnl_shape || "")
          + (r.live ? ", the live seat" : "") + ", " + (r.days || 0) + " days, "
          + money(r.today, L) + " today, " + money(r.lifetime, L) + " lifetime" },
        // The live seat is marked by WEIGHT and hue together: a tinted Home
        // Screen strips the hue, and weight survives it.
        t(r.name || r.id, 15, r.live ? "semibold" : "regular",
          { ...LEFT, color: r.live ? LIVE : "primary" }),
        t(money(r.today, L), 15, "regular", { color: hue(r.today), width: COL_T,
          textAlign: "trailing", frameAlign: "trailing", monospacedDigit: true, privacy: true }),
        t(money(r.lifetime, L), 15, "regular", { color: "secondary", width: COL_L,
          textAlign: "trailing", frameAlign: "trailing", monospacedDigit: true, privacy: true }))))));
  return out;
};

const headCols = n => HStack({ spacing: 6, height: 18, maxWidth: "infinity" },
  second(n + " strategies", 13, LEFT),
  second("today", 13, { width: COL_T, textAlign: "trailing", frameAlign: "trailing", fixedSize: true }),
  second("lifetime", 13, { width: COL_L, textAlign: "trailing", frameAlign: "trailing", fixedSize: true }));

widget = {
  layout: 2,
  initialState: { seat: null, today: null, groups: null, when: "", at: 0 },
  refreshMinutes: 15,
  async load(ctx) {
    const res = await fetch(FEED);
    if (!res.ok) throw new Error("HTTP " + res.status + " for the HYDRA public feed: "
      + (await res.text()).slice(0, 200));
    const d = await res.json();
    if (!d || typeof d !== "object" || !d.today) throw new Error("the HYDRA feed sent no session data");
    ctx.state.seat = d.seat && d.seat.id ? d.seat : null;
    ctx.state.today = d.today;
    // The seat's own group leads: reading past a page to find the one
    // strategy placing real orders is the wrong order on a glance tile.
    // Cap in load(), not render(): a List is capped at 40 rows and the tree
    // at 400 nodes, and a fleet past either is refused by the iPhone outright.
    let room = 40;
    const gs = (Array.isArray(d.groups) ? d.groups : []).slice();
    gs.sort((x, y) => ((y.rows || []).some(r => r.live) ? 1 : 0)
      - ((x.rows || []).some(r => r.live) ? 1 : 0));
    ctx.state.groups = gs.map(g => {
      const rows = (g.rows || []).slice(0, Math.max(0, room));
      room -= rows.length;
      return { id: g.id, label: g.label, pnl_shape: g.pnl_shape, rows };
    }).filter(g => g.rows.length);
    ctx.state.when = d.market_open ? (d.next_entry ? "next " + d.next_entry : "open")
      : (d.next_entry && d.next_entry_day ? d.next_entry_day + " " + d.next_entry : "closed");
    ctx.state.at = ctx.now;
  },
  leftOut: { small: ["refresh"] },
  actions: { async refresh(ctx) { await widget.load(ctx); } },

  render(ctx) {
    const f = ctx.family, cw = ctx.width - 40, L = ctx.locale;
    const s = ctx.state, d = s.today, seat = s.seat || {};
    const col = { ...root, align: "leading", spacing: 0 };
    const name = seat.name || "Live seat";

    if (!d) return VStack({ ...col, align: "center", spacing: 12, frameAlign: "center" },
      Icon("chart-line", { font: f === "small" ? 44 : 56, color: "secondary" }),
      t(f === "small" ? (ctx.loadError ? "No reading" : "Reading")
        : (ctx.loadError ? "No reading now" : "Reading HYDRA"), 17, "semibold"));

    const again = a => round("arrow-clockwise", "Refresh", "refresh", { frameAlign: a });
    // LOCKED is `net - unrealized`, not `realized`. Commission is already paid
    // so it belongs with what is locked in, and derived this way the two parts
    // sum EXACTLY to the hero. Round FIRST, then subtract: rounding each part
    // on its own left the tile a dollar out of true.
    const locked = typeof d.net === "number" && typeof d.unrealized === "number"
      ? Math.round(d.net) - Math.round(d.unrealized) : d.realized;
    const open = money(d.unrealized, L) + " open";
    // No caret beside the hero: the minus sign already carries the direction,
    // and unlike a hue it survives a tinted Home Screen on its own.
    const hero = fs => t(money(d.net, L), fs, "bold", { color: hue(d.net),
      contentTransition: "numericText", accentable: true, privacy: true, ...LEFT });
    const legend = (fs, o = {}) => second(money(locked, L) + " locked · " + open, fs,
      { privacy: true, ...LEFT, ...o });
    const tally = fs => second((d.entries ?? 0) + (d.entries === 1 ? " entry · " : " entries · ")
      + (d.stops ?? 0) + (d.stops === 1 ? " stop" : " stops"), fs, LEFT);
    const stale = ctx.now - (s.at || 0) > 30 * 60000;

    // Label at the top, the value block anchored at the foot -- Stocks'
    // arrangement. Hero-then-Spacer left a dead band directly under the
    // biggest thing on the tile, which reads as missing content rather than
    // as margin.
    if (f === "small") return VStack({ ...col, spacing: 0 },
      second(name, 13, LEFT), Spacer({ minLength: 0 }),
      hero(28), split(locked, d.unrealized, cw, 8),
      second(open, 13, { privacy: true, padding: { top: 6 }, ...LEFT }));

    if (f === "medium") return VStack(col,
      HStack({ align: "top", spacing: 12, maxWidth: "infinity" },
        VStack({ align: "leading", spacing: 0, ...LEFT },
          t(name, 15, "semibold", LEFT), hero(34)), again("topTrailing")),
      Spacer({ minLength: 0 }),
      split(locked, d.unrealized, cw, 10),
      VStack({ align: "leading", spacing: 8, padding: { top: 8 } },
        legend(15), stale ? HStack({ spacing: 4 }, second("as of", 13, { fixedSize: true }),
          Text({ date: s.at, style: "relative", font: 13, color: "secondary", lineLimit: 1 }))
          : tally(13)));

    const wide = f === "extraWide", xl = f === "extraLarge";
    const bw = wide ? (cw - 32) / 2 : cw;
    const gs = s.groups || [];
    const nRows = gs.reduce((n, g) => n + (g.rows || []).length, 0);
    // Head (72) + the column line (18) + the page arrows' own line (24).
    // Whole rows must fill what is left, or the host shrinks them to squeeze
    // in a half-drawn extra.
    const area = (ctx.height - 40) - 82 - 18 - 24;
    const fit = Math.max(1, Math.min(12, Math.floor(area / 32)));
    const rowH = Math.min(56, Math.max(32, Math.floor(area / fit)));

    // One size per line, so the seat's name and the market's state match.
    const strip = VStack({ align: "leading", spacing: 2, ...LEFT },
      HStack({ align: "center", spacing: 6, maxWidth: "infinity", height: 18,
        padding: { trailing: 34 } },
        t(name, 15, "semibold", { ...LEFT, minScale: 0.8 }),
        second(s.when || "", 15, { fixedSize: true })),
      hero(28), legend(15, { padding: { top: 2, bottom: 6 } }));

    const board = List({ id: "fleet", spacing: 0 }, fleetBoard(gs, L, rowH));

    const past = VStack({ align: "leading", spacing: 8, ...LEFT },
      second("Each of the last sessions", 13), sessions(seat.spark, bw, 92));

    if (wide) return VStack(col, HStack({ spacing: 32, align: "top", ...FULL },
      VStack({ align: "leading", spacing: 16, width: bw, maxHeight: "infinity" },
        strip, split(locked, d.unrealized, bw, 8), Spacer({ minLength: 0 }), past),
      VStack({ align: "leading", spacing: 8, width: bw, maxHeight: "infinity" },
        headCols(nRows), board)));

    // The refresh button is laid OVER the corner, not placed in a row: in a
    // row its 32pt height would set the height of an 18pt line.
    return VStack(col, ZStack({ align: "topTrailing", maxWidth: "infinity" },
      strip, again("topTrailing")), headCols(nRows), board);
  },

  lockScreen: {
    circular: ctx => { const d = ctx.state.today;
      return VStack({ align: "center", spacing: 0 },
        Text("P&L", { font: 13, color: "secondary", lineLimit: 1 }),
        Text(d ? money(d.net, ctx.locale) : "—",
          { font: 15, weight: "semibold", lineLimit: 1, minScale: 0.6, privacy: true })); },
    rectangular: ctx => { const d = ctx.state.today, seat = ctx.state.seat || {};
      return VStack({ align: "leading", spacing: 0, maxWidth: "infinity", frameAlign: "leading" },
        Text(seat.name || "HYDRA", { font: 15, weight: "semibold", lineLimit: 1 }),
        Text(d ? money(d.net, ctx.locale) + " today" : "No reading",
          { font: 15, lineLimit: 1, minScale: 0.6, privacy: true }),
        Text(d ? money(d.unrealized, ctx.locale) + " still open" : "—",
          { font: 15, color: "secondary", lineLimit: 1, minScale: 0.6, privacy: true })); },
    inline: ctx => { const d = ctx.state.today;
      return Text(d ? "HYDRA " + money(d.net, ctx.locale) + " today" : "HYDRA no reading",
        { lineLimit: 1, privacy: true }); },
  },
};
