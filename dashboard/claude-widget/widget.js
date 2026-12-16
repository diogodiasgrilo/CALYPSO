// HYDRA — the live seat and the fleet behind it, from the dashboard's
// aggregate-only public feed.
//
// The motif: ONE capsule split into what is locked in and what is still open.
// That split is the point: reading only the locked part is what made the old
// widget show -$496 on a day that was -$156.
//
// Each family is a LAYER, not the same tile resized. small and medium are the
// seat placing real orders -- the number you glance at. large and extraLarge
// add the fleet: all ten strategies, every row tagged with its comparability
// group, ordered by group and never ranked across them.
//
// The rows carry TODAY and not lifetime, deliberately. Lifetime across groups
// is the most misleading number in this system -- different eras, different
// position sizes, nine of ten simulated -- so the only lifetime on the tile is
// the seat's own. That is why the fleet API refuses to produce a global rank.

const FEED = "https://domytrade.com/api/public/widget";
const FULL = { maxWidth: "infinity", maxHeight: "infinity" };
const LEFT = { maxWidth: "infinity", frameAlign: "leading" };

const system = ({ ground, well, ink, gray, accent, muted }) => {
  const t = (s, font, weight, o = {}) => Text(String(s), { font, weight, color: ink, lineLimit: 1, ...o });
  return { ground, well, ink, gray, accent, muted, t,
    second: (s, font = 15, o = {}) => t(s, font, "regular", { color: gray, ...o }),
    round: (icon, label, action, o = {}) => Button({ action }, Icon(icon, { label, font: 17, color: gray, width: 32, height: 32, ...o })),
    root: { containerBackground: { linear: [ground, ground] }, tint: accent, color: ink, lineGap: 3, padding: 4, ...FULL } }; };

const P = (light, dark) => ({ light, dark });
const { t, second, round, root, gray, muted, accent, well } = system({
  ground: P("#045A7E", "#003A54"), well: P("#014867", "#012A3E"), ink: "#FFFFFF",
  gray: P("#FFFFFFC7", "#FFFFFFB8"), accent: "#FED48C", muted: P("#FFFFFFBF", "#FFFFFF9E") });

// Gain and loss must not look alike on a glance tile, so each carries a hue
// AND a caret. Both are light on the deep ground, so both clear 4.5:1, and a
// tinted Home Screen strips the hue but keeps the caret.
const GAIN = "#7EE8C7", LOSS = "#FFB0A3", TRACK = "#FFFFFF2E", FLAT = "#FFFFFF59";

const nf = (locale, o) => new Intl.NumberFormat(locale, o);
// At most 4 significant digits in a hero, so dollars, never cents.
const amount = (v, locale) => (v >= 10000
  ? nf(locale, { maximumFractionDigits: 1 }).format(v / 1000) + "k"
  : nf(locale, { maximumFractionDigits: 0 }).format(v));
const money = (v, locale) => (typeof v !== "number" ? "—"
  : v === 0 ? "$0"
  : (v < 0 ? "−" : "+") + "$" + amount(Math.abs(v), locale));
const hue = v => (typeof v !== "number" || v === 0 ? gray : v > 0 ? GAIN : LOSS);
const caret = v => Icon(typeof v === "number" && v !== 0 ? (v > 0 ? "caret-up" : "caret-down") : "minus",
  { label: typeof v === "number" && v !== 0 ? (v > 0 ? "Up" : "Down") : "Flat", font: 17, style: "bold", color: hue(v) });

// THE MOTIF. One capsule, two tones: solid = already realised, translucent =
// still riding on open sides. Each length is that part's SHARE of the day's
// movement, so the bar is whole at any scale, and empty-but-whole at zero.
const split = (r, u, w, h) => {
  const mag = Math.abs(r || 0) + Math.abs(u || 0);
  const rw = mag > 0 ? Math.round(w * Math.abs(r || 0) / mag) : 0;
  return ZStack({ align: "leading", width: w, height: h, clip: "capsule", privacy: true,
    label: "Locked in " + Math.round(Math.abs(r || 0)) + " dollars, still open "
      + Math.round(Math.abs(u || 0)) + " dollars" },
    Rectangle({ fill: TRACK, width: w, height: h }),
    HStack({ spacing: 0, width: w, height: h, frameAlign: "leading" },
      Rectangle({ fill: hue(r), width: rw, height: h }),
      Rectangle({ fill: { color: hue(u), opacity: 0.45 }, width: Math.max(0, w - rw), height: h })));
};

// Each session's own result, from the differences of the cumulative curve, on
// a zero line: gains above, losses below, a flat day as a dot on the line.
const sessions = (spark, w, h) => {
  const s = Array.isArray(spark) ? spark : [], d = [];
  for (let i = 1; i < s.length; i++) d.push((s[i] || 0) - (s[i - 1] || 0));
  const take = d.slice(-14);
  if (!take.length) return ZStack({ width: w, height: h }, Rectangle({ fill: TRACK, width: w, height: 1 }));
  const span = Math.max(1, ...take.map(v => Math.abs(v))), bw = 8, half = (h - 2) / 2;
  const gap = take.length > 1 ? Math.max(2, (w - take.length * bw) / (take.length - 1)) : 0;
  return ZStack({ align: "center", width: w, height: h, privacy: true, label: "The last sessions" },
    Rectangle({ fill: TRACK, width: w, height: 1 }),
    HStack({ spacing: gap, align: "center", height: h },
      take.map(v => VStack({ spacing: 0, width: bw, height: h },
        ZStack({ align: "bottom", width: bw, height: half },
          v >= 0 ? Capsule({ fill: v > 0 ? GAIN : FLAT, width: bw,
            height: Math.max(bw, Math.round(Math.abs(v) / span * half)) }) : null),
        ZStack({ align: "top", width: bw, height: half },
          v < 0 ? Capsule({ fill: LOSS, width: bw,
            height: Math.max(bw, Math.round(Math.abs(v) / span * half)) }) : null)))));
};

// A group's tag, short enough to repeat on EVERY row. The group rides on the
// row rather than on a spacer heading above it: ten rows page in two, where
// fourteen would page in three, and nothing is grouped by position alone.
const TAG = { ic_0dte: "IC", calendar_multiday: "CAL", undefined_risk_0dte: "NAKED", long_gamma_0dte: "LONG" };

// One font size across the row, and no slot before the tag: the rows then
// start exactly where the Header does. The live seat is marked by WEIGHT and
// hue together, never by hue alone -- a tinted Home Screen strips the hue.
const fleet = (groups, L, h) => {
  const rows = [];
  (groups || []).forEach(g => (g.rows || []).forEach(r => rows.push(
    HStack({ height: h, maxWidth: "infinity", spacing: 6, align: "center",
      label: (r.name || r.id) + ", " + (g.label || "") + (r.live ? ", live seat" : "")
        + ", " + money(r.today, L) + " today" },
      second(TAG[g.id] || "—", 15, { color: muted, width: 58, fixedSize: true, frameAlign: "leading" }),
      t(r.name || r.id, 15, r.live ? "semibold" : "regular",
        { ...LEFT, color: r.live ? accent : "#FFFFFF" }),
      t(money(r.today, L), 15, "regular", { color: hue(r.today), width: 78,
        textAlign: "trailing", frameAlign: "trailing", monospacedDigit: true, privacy: true })))));
  return rows;
};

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
    // Cap the board in load(), not in render(): a List is capped at 40 rows
    // and the tree at 400 nodes, and a fleet that grew past either would be
    // refused by the iPhone outright rather than merely paged.
    let room = 40;
    const gs = (Array.isArray(d.groups) ? d.groups : []).slice();
    gs.sort((x, y) => ((y.rows || []).some(r => r.live) ? 1 : 0)
      - ((x.rows || []).some(r => r.live) ? 1 : 0));
    ctx.state.groups = gs.map(g => {
      const rows = (g.rows || []).slice(0, Math.max(0, room));
      room -= rows.length;
      return { id: g.id, label: g.label, rows };
    }).filter(g => g.rows.length);
    // What the market is doing, in the fewest words that stay true after dark.
    // "... 3 stops · open" reads as "3 stops open", so the market is named.
    ctx.state.when = d.market_open ? (d.next_entry ? "next " + d.next_entry : "market open")
      : (d.next_entry && d.next_entry_day ? d.next_entry_day + " " + d.next_entry : "market closed");
    ctx.state.at = ctx.now;
  },
  leftOut: { small: ["refresh"] },
  actions: { async refresh(ctx) { await widget.load(ctx); } },

  render(ctx) {
    const f = ctx.family, cw = ctx.width - 40, L = ctx.locale;
    const s = ctx.state, d = s.today, seat = s.seat || {};
    const col = { ...root, align: "leading", spacing: 0 };
    const name = seat.name || "Live seat";

    // Nothing yet, or a load that failed with nothing to show: same skeleton.
    if (!d) return VStack({ ...col, align: "center", spacing: 12, frameAlign: "center" },
      Icon("chart-line", { font: f === "small" ? 44 : 56, style: "duotone", color: accent, fill: well }),
      // Shorter words in small: at 17 semibold its room holds about 11.
      t(f === "small" ? (ctx.loadError ? "No reading" : "Reading")
        : (ctx.loadError ? "No reading now" : "Reading HYDRA"), 17, "semibold"));

    const again = a => round("arrow-clockwise", "Refresh", "refresh", { frameAlign: a });
    // LOCKED is `net - unrealized`, not `realized`. Commission is already paid,
    // so it belongs with what is locked in -- and derived this way the two parts
    // sum EXACTLY to the hero. Using `realized` showed "-$460 locked + $318
    // open" against a hero of "-$151": a $9 commission gap, unexplained on the
    // face of the tile. A widget whose parts do not add up to its own headline
    // is the same defect class as the one this rebuild fixed.
    // Round FIRST, then subtract. Rounding each part on its own left the tile
    // a dollar out of true (-468.05 -> -468 and +317.50 -> +318 sum to -150,
    // beside a hero of -151). Deriving the shown figure from the shown hero
    // makes the two parts add up to it exactly, at any value.
    const locked = typeof d.net === "number" && typeof d.unrealized === "number"
      ? Math.round(d.net) - Math.round(d.unrealized) : d.realized;
    const open = money(d.unrealized, L) + " open";
    const label = fs => second(name + " today", fs, { ...LEFT, minScale: 0.8 });
    const hero = fs => HStack({ spacing: 6 },
      t(money(d.net, L), fs, "bold", { color: hue(d.net), contentTransition: "numericText",
        accentable: true, privacy: true }), caret(d.net));
    const legend = fs => second(money(locked, L) + " locked · " + open, fs,
      { color: muted, privacy: true, ...LEFT });
    const tally = fs => second((d.entries ?? 0) + (d.entries === 1 ? " entry · " : " entries · ")
      + (d.stops ?? 0) + (d.stops === 1 ? " stop" : " stops") + (s.when ? " · " + s.when : ""),
      fs, { color: muted, ...LEFT });
    const stale = ctx.now - (s.at || 0) > 30 * 60000;
    const age = stale ? HStack({ spacing: 4 }, second("as of", 13, { color: muted, fixedSize: true }),
      Text({ date: s.at, style: "relative", font: 13, color: muted, lineLimit: 1 })) : null;

    // Small keeps four things: whose number it is, the number, the motif, and
    // how much of it is not settled. Counts are a second value, so they go.
    if (f === "small") return VStack({ ...col, spacing: 0 },
      label(13), hero(28), Spacer({ minLength: 0 }),
      split(locked, d.unrealized, cw, 10),
      second(open, 13, { color: muted, privacy: true, padding: { top: 8 }, ...LEFT }));

    // Medium adds the layer small drops: the counts, the session's state, and
    // a way to reload.
    if (f === "medium") return VStack(col,
      HStack({ align: "top", spacing: 12, maxWidth: "infinity" },
        VStack({ align: "leading", spacing: 2, ...LEFT }, label(15), hero(34)), again("topTrailing")),
      Spacer({ minLength: 0 }),
      split(locked, d.unrealized, cw, 12),
      VStack({ align: "leading", spacing: 6, padding: { top: 8 } }, legend(15), age || tally(13)));

    // large and up: the seat compressed to a strip, then the fleet beneath it.
    const wide = f === "extraWide", xl = f === "extraLarge";
    const bw = wide ? (cw - 32) / 2 : cw;
    // Rows are sized so WHOLE rows fill the room left over: a leftover band
    // makes the host shrink the rows to squeeze one more in, half-drawn.
    // The label row is as tall as the refresh button in it (32), not as tall
    // as its own 13pt text -- which is what made the first estimate 15pt short
    // and left a band the host tried to squeeze another half-row into.
    const area = (ctx.height - 40) - (125 + (xl || wide ? 20 : 0));
    const rowH = Math.min(56, Math.max(32, Math.floor(area / Math.max(1, Math.floor(area / 32)))));
    const rows = fleet(s.groups, L, rowH);

    // The legend gets a line of its own here. Beside a 34pt hero it ran out
    // of room and ended in dots -- and a tile that truncates its own
    // reconciliation is the defect this widget exists to correct.
    const strip = VStack({ align: "leading", spacing: 4, ...LEFT },
      HStack({ align: "center", spacing: 8, maxWidth: "infinity" },
        label(13), Spacer({ minLength: 0 }),
        t(money(seat.lifetime, L) + " lifetime", 13, "regular",
          { color: hue(seat.lifetime), privacy: true, fixedSize: true }),
        again("trailing")),
      hero(34), split(locked, d.unrealized, bw, 8), xl || wide ? legend(13) : null);

    const board = List({ id: "fleet", spacing: 0 },
      Header({ height: 30 }, second(rows.length + " strategies · 4 groups", 13,
        { ...LEFT, minScale: 0.7 })), rows);

    const past = VStack({ align: "leading", spacing: 8, ...LEFT },
      second("Each of the last sessions", 13, { color: muted }),
      sessions(seat.spark, bw, 92));

    const total = t(money(seat.lifetime, L) + " lifetime · " + (seat.days || 0)
      + (seat.days === 1 ? " day" : " days"), 15, "semibold",
      { color: hue(seat.lifetime), privacy: true, ...LEFT });

    // iPad landscape is the one place both layers fit side by side.
    if (wide) return VStack(col, HStack({ spacing: 32, align: "top", ...FULL },
      VStack({ align: "leading", spacing: 16, width: bw, maxHeight: "infinity" },
        strip, Spacer({ minLength: 0 }), past, total),
      VStack({ align: "leading", spacing: 8, width: bw, maxHeight: "infinity" }, board)));

    return VStack(col,
      VStack({ align: "leading", padding: { bottom: 6 }, ...LEFT }, strip), board);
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
