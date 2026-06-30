"""Dashboard — localhost monitoring + status API (port from config; NOT 8765).

A trader's cockpit onto the engine:
  * ALERT banner      — advance "about to trade WHAT / WHERE / WHEN" warning (incl. BREACHED)
  * NIFTY command     — spot, implied/actual future, basis, ATM, VIX + PIN-RISK levels
  * THE SCREAM        — about-to-breach state + same-side / opposite-side cross-instrument confluence
  * TRADE JOURNAL     — one row per round-trip (entry -> exit price), above the option chain
  * BURST BOARD       — every instrument ranked by how close it is to bursting a level
  * BREACH ALERTS     — instruments that have ALREADY breached a pin-risk level
  * NIFTY LEAN        — bullish / bearish from the OTHER instruments' pin-risk breaches
  * OPTION CHAIN      — NIFTY ATM +/- N ladder (LTP / VWAP / OI / vol) with OI magnets
  * POSITION          — the live paper position
"""

from __future__ import annotations


def build_app(orch):
    import os
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles

    app = FastAPI(title="VAJRA", docs_url="/docs")

    # Serve the operator's downloaded alert sounds from vajra/sounds/ (drop your .mp3/.wav here).
    sounds_dir = os.path.join(os.path.dirname(__file__), "sounds")
    os.makedirs(sounds_dir, exist_ok=True)
    app.mount("/sounds", StaticFiles(directory=sounds_dir), name="sounds")

    @app.get("/api/state")
    def state():
        return JSONResponse(orch.latest_state)

    @app.get("/api/health")
    def health():
        return {"ok": True, "engine": "VAJRA"}

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(_PAGE)

    return app


_PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"/><meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>VAJRA</title>
<style>
  :root{--bg:#0a0e15;--panel:#121925;--panel2:#0d141e;--ink:#e8eef6;--mut:#8a98ab;
        --up:#27d07a;--dn:#ef5552;--acc:#f5a623;--blue:#4aa3ff;--line:#1f2a39;--itm:#16202e;}
  *{box-sizing:border-box} body{margin:0;background:var(--bg);color:var(--ink);
    font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
  header{padding:11px 18px;border-bottom:1px solid var(--line);display:flex;align-items:center;
    gap:11px;flex-wrap:wrap;background:var(--panel2)}
  h1{font-size:17px;margin:0;letter-spacing:3px} .sub{color:var(--mut)} .sp{flex:1}
  .pill{padding:2px 9px;border:1px solid var(--line);border-radius:11px;font-size:11.5px;color:var(--mut)}
  .pill b{color:var(--ink)} .live-off{color:var(--up);border-color:#1c3a2a} .live-on{color:var(--dn)}
  .today{font-size:13px} .today b{font-size:16px;color:var(--acc)}
  .cap{font-size:13px;color:var(--mut)} .cap b{font-size:19px;color:var(--up);letter-spacing:.5px}
  main{padding:12px 16px;display:grid;gap:12px;grid-template-columns:1fr 1fr}
  .full{grid-column:1/-1}
  .card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
  .lbl{color:var(--mut);font-size:11px;letter-spacing:.6px;text-transform:uppercase;margin-bottom:6px}
  .up{color:var(--up)} .dn{color:var(--dn)} .mut{color:var(--mut)} .acc{color:var(--acc)} .blue{color:var(--blue)}
  .big{font-size:32px;font-weight:700;letter-spacing:1px}
  .row{display:flex;gap:16px;flex-wrap:wrap;align-items:baseline}
  .kv{display:flex;flex-direction:column;min-width:64px} .kv .v{font-size:15px;font-weight:600} .kv .k{font-size:10px;color:var(--mut)}
  /* ALERT banner */
  .alert{grid-column:1/-1;border-radius:10px;padding:13px 18px;font-size:17px;font-weight:700;
    display:flex;align-items:center;gap:14px;border:1px solid var(--line)}
  .alert .rd{font-size:13px;font-weight:600;opacity:.85} .alert .sp{flex:1}
  .a-watch{background:#10151e;color:var(--mut)}
  .a-arm{background:linear-gradient(90deg,#2a2008,#1a140a);color:var(--acc);border-color:#5a4410;animation:pulse 1.1s infinite}
  .a-fire{background:#0f2a1b;color:var(--up);border-color:#1c5a38;animation:bigpulse 0.9s infinite;font-size:18px}
  .a-breach{background:linear-gradient(90deg,#3a0d0d,#2a1408);color:#ff7a59;border-color:#7a2a1c;animation:pulse 0.9s infinite;font-size:18px}
  .a-trade{background:#0f2030;color:var(--blue);border-color:#1c456a}
  @keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(245,166,35,.0)}50%{box-shadow:0 0 16px 1px rgba(245,166,35,.35)}}
  @keyframes bigpulse{0%,100%{box-shadow:0 0 0 0 rgba(55,224,138,.0)}50%{box-shadow:0 0 22px 3px rgba(55,224,138,.55)}}
  /* pin levels */
  .lvl{display:flex;justify-content:space-between;padding:5px 8px;border:1px solid var(--line);border-radius:7px;margin-top:6px;background:var(--panel2)}
  .lvl .t{color:var(--mut);font-size:11px} .lvl .p{font-size:16px;font-weight:700} .lvl .d{font-size:11px}
  .band{height:8px;background:var(--panel2);border:1px solid var(--line);border-radius:5px;position:relative;margin-top:8px}
  .band .mark{position:absolute;top:-3px;bottom:-3px;width:3px;background:var(--acc)}
  table{width:100%;border-collapse:collapse;font-size:11.6px} th,td{text-align:right;padding:3.5px 7px;border-bottom:1px solid var(--line)}
  th{color:var(--mut);font-weight:500;position:sticky;top:0;background:var(--panel)} th:first-child,td:first-child{text-align:left}
  .scroll{max-height:300px;overflow:auto} .scroll.sm{max-height:210px}
  .meter{height:9px;background:var(--panel2);border-radius:6px;overflow:hidden;border:1px solid var(--line)}
  .meter>div{height:100%}
  .cond{display:flex;align-items:center;gap:8px;padding:4px 0;border-bottom:1px dotted var(--line)}
  .cond .ic{width:14px;text-align:center;font-weight:700} .cond .nm{width:140px} .cond .dt{color:var(--mut);font-size:11px;min-width:84px}
  .cond .pb{flex:1;height:6px;background:var(--panel2);border-radius:4px;overflow:hidden;border:1px solid var(--line)} .cond .pb>div{height:100%}
  .gauge{height:10px;background:var(--panel2);border-radius:6px;overflow:hidden;border:1px solid var(--line);margin-top:5px} .gauge>div{height:100%}
  .badge{padding:1px 7px;border-radius:9px;font-size:10.5px;font-weight:700}
  .b-up{background:#10301f;color:var(--up)} .b-dn{background:#321414;color:var(--dn)} .b-neu{background:#1b2330;color:var(--mut)} .b-arm{background:#322611;color:var(--acc)}
  .tag{padding:1px 6px;border-radius:5px;font-size:10px} .t-entry{background:#10243a;color:var(--blue)} .t-exit{background:#321414;color:var(--dn)} .t-scale{background:#322611;color:var(--acc)}
  .heat{position:relative} .heat>span{position:absolute;left:0;top:0;bottom:0;border-radius:4px;opacity:.22}
  .oicell{position:relative} .oibar{position:absolute;top:1px;bottom:1px;border-radius:3px;opacity:.30} .oibar.ce{right:0;background:var(--dn)} .oibar.pe{left:0;background:var(--up)}
  tr.atm{background:#13202c} tr.atm td{border-color:#2a3a4d} .itm{background:var(--itm)}
  .strike{font-weight:700;text-align:center!important}
  tr.live-trade{background:#16202e;box-shadow:inset 3px 0 0 var(--acc)}
  td.mag{font-weight:700;box-shadow:inset 0 0 0 1px var(--acc);border-radius:3px}
  .card.stale{box-shadow:inset 3px 0 0 var(--dn)}
  .leg{font-size:10.5px;color:var(--mut);margin-top:5px}
/* ===== NIFTY HERO PANEL ===== (assumes --bg/--panel/--panel2/--ink/--mut/--up/--dn/--acc/--blue/--line exist) */
#niftycard{position:relative}
.nhead{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px}
.nhead .lbl{font-size:12px;letter-spacing:.5px;color:var(--mut);text-transform:uppercase}
.nhead .right{display:flex;gap:6px;align-items:center}
.narm{font-size:10px;font-weight:700;padding:2px 8px;border-radius:5px;letter-spacing:.5px;border:1px solid var(--line);color:var(--mut)}
.narm.s-WATCHING{color:var(--blue);border-color:rgba(74,163,255,.5);background:rgba(74,163,255,.1)}
.narm.s-ABOUT_TO_BREACH{color:var(--acc);border-color:rgba(245,166,35,.5);background:rgba(245,166,35,.12)}
.narm.s-BREACHED{color:var(--dn);border-color:rgba(239,85,82,.5);background:rgba(239,85,82,.12)}
.narm.s-IN_TRADE{color:var(--up);border-color:rgba(39,208,122,.5);background:rgba(39,208,122,.12)}

.nspotrow{display:flex;align-items:baseline;gap:10px;justify-content:center;margin:2px 0 12px}
#nspot{font-size:46px;font-weight:800;letter-spacing:1px;line-height:1}
.ndelta{font-size:15px;font-weight:700}
.ndelta.up{color:var(--up)}.ndelta.dn{color:var(--dn)}.ndelta.mut{color:var(--mut)}

/* HERO BAND */
.bandwrap{position:relative;margin:6px 2px 4px}
.bandends{display:flex;justify-content:space-between;font-size:10px;color:var(--mut);margin-bottom:4px;letter-spacing:.4px}
.bandends .e{display:flex;flex-direction:column}
.bandends .e.r{text-align:right;align-items:flex-end}
.bandends .e .pin{font-weight:700;font-size:13px}
.bandends .e.l .pin{color:var(--dn)}
.bandends .e.r .pin{color:var(--up)}
.track{position:relative;height:46px;border-radius:9px;border:1px solid var(--line);overflow:hidden;
  background:linear-gradient(90deg,
    rgba(239,85,82,.16) 0%, rgba(239,85,82,.05) 14%,
    rgba(39,208,122,.06) 42%, rgba(39,208,122,.06) 58%,
    rgba(39,208,122,.05) 86%, rgba(39,208,122,.16) 100%)}
/* danger-side intensifier */
#niftycard.hot-dn .track::before,#niftycard.hot-up .track::after{content:"";position:absolute;top:0;bottom:0;width:22%;pointer-events:none}
#niftycard.hot-dn .track::before{left:0;background:linear-gradient(90deg,rgba(239,85,82,.28),transparent)}
#niftycard.hot-up .track::after{right:0;background:linear-gradient(270deg,rgba(39,208,122,.28),transparent)}
#niftycard.is-critical.hot-dn .track::before{background:linear-gradient(90deg,rgba(239,85,82,.5),transparent)}
#niftycard.is-critical.hot-up .track::after{background:linear-gradient(270deg,rgba(245,166,35,.5),transparent)}
#niftycard.is-breach .track{animation:trackflash 1s steps(1) infinite}
@keyframes trackflash{50%{border-color:var(--dn)}}
.midline{position:absolute;left:50%;top:6px;bottom:6px;width:1px;background:var(--line)}
/* spot marker */
#spotMarker{position:absolute;top:-4px;bottom:-4px;left:50%;width:0;transition:left .4s cubic-bezier(.4,0,.2,1);z-index:3}
#spotMarker .stem{position:absolute;top:0;bottom:0;left:-1.5px;width:3px;background:var(--ink);border-radius:2px;box-shadow:0 0 8px rgba(232,238,246,.4)}
#spotMarker .cap{position:absolute;top:-3px;left:50%;transform:translateX(-50%);width:0;height:0;border-left:5px solid transparent;border-right:5px solid transparent;border-top:7px solid var(--ink)}
#niftycard.is-critical #spotMarker .stem{background:var(--acc)}
#niftycard.is-critical #spotMarker .cap{border-top-color:var(--acc)}
#niftycard.is-breach.hot-dn #spotMarker .stem{background:var(--dn)}
#niftycard.is-breach.hot-dn #spotMarker .cap{border-top-color:var(--dn)}
#niftycard.is-breach.hot-up #spotMarker .stem{background:var(--up)}
#niftycard.is-breach.hot-up #spotMarker .cap{border-top-color:var(--up)}
#niftycard.is-breach #spotMarker .stem{animation:mkpulse .7s ease-in-out infinite}
@keyframes mkpulse{50%{box-shadow:0 0 14px rgba(239,85,82,.9)}}
.banddist{display:flex;justify-content:space-between;font-size:10px;color:var(--mut);margin-top:4px}

/* DANGER BANNER */
.nbanner{margin:10px 0;text-align:center;font-size:15px;font-weight:800;letter-spacing:.6px;padding:7px;border-radius:8px;border:1px solid var(--line);background:var(--panel2)}
.nbanner.safe{color:var(--blue)}
.nbanner.approach.up,.nbanner.approach.dn,.nbanner.critical.up,.nbanner.critical.dn{color:var(--acc)}
.nbanner.critical{border-color:rgba(245,166,35,.5);background:rgba(245,166,35,.08)}
.nbanner.breach{animation:bantxt .7s ease-in-out infinite}
.nbanner.breach.up{color:var(--up);border-color:rgba(39,208,122,.5);background:rgba(39,208,122,.1)}
.nbanner.breach.dn{color:var(--dn);border-color:rgba(239,85,82,.5);background:rgba(239,85,82,.1)}
@keyframes bantxt{50%{opacity:.55}}

/* CE / PE */
.cepe{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin:12px 0}
.opt{background:var(--panel2);border:1px solid var(--line);border-radius:9px;padding:10px 12px;position:relative;overflow:hidden}
.opt::before{content:"";position:absolute;top:0;left:0;right:0;height:2px;opacity:.6}
.opt.ce::before{background:var(--dn)}
.opt.pe::before{background:var(--up)}
.opt .tag{font-size:11px;letter-spacing:.6px;color:var(--mut);display:flex;justify-content:space-between;align-items:baseline}
.opt .tag .ks{color:var(--ink);font-weight:700;font-size:14px;letter-spacing:.5px}
.opt .px{font-size:24px;font-weight:800;margin-top:3px;letter-spacing:1px}
.opt.ce .px{color:var(--dn)}
.opt.pe .px{color:var(--up)}

/* BUY callout */
.nbuy{margin:10px 0;display:flex;align-items:center;gap:8px;justify-content:center;background:rgba(245,166,35,.1);border:1px solid rgba(245,166,35,.45);border-radius:8px;padding:7px 10px}
.nbuy .k{font-size:10px;letter-spacing:1px;color:var(--acc);font-weight:700}
.nbuy .v{font-size:14px;font-weight:800;color:var(--ink)}
.nbuy.up{background:rgba(39,208,122,.1);border-color:rgba(39,208,122,.45)}
.nbuy.up .k{color:var(--up)}
.nbuy.dn{background:rgba(239,85,82,.1);border-color:rgba(239,85,82,.45)}
.nbuy.dn .k{color:var(--dn)}

/* secondary stats */
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:6px}
.stat{background:var(--panel2);border:1px solid var(--line);border-radius:8px;padding:7px 9px}
.stat .sv{font-size:14px;font-weight:700}
.stat .sv.up{color:var(--up)}.stat .sv.dn{color:var(--dn)}.stat .sv.mut{color:var(--mut)}
.stat .sk{font-size:9px;letter-spacing:.4px;color:var(--mut);margin-top:2px}

/* provenance / freshness */
#calcinfo{margin-top:12px;font-size:11px;line-height:1.5;color:var(--mut)}
#calcinfo b{color:var(--ink);font-weight:700}
#calcinfo .up{color:var(--up)}#calcinfo .dn{color:var(--dn)}#calcinfo .mut{color:var(--mut)}
#freshwrap{margin-top:8px}
.freshtrack{height:4px;background:var(--panel2);border:1px solid var(--line);border-radius:3px;overflow:hidden}
#freshbar{height:100%;width:0;transition:width .6s ease,background .3s ease;background:var(--up)}
#freshlbl{font-size:10px;color:var(--mut);margin-top:4px}

/* narrow / 1-column survival */
@media (max-width:560px){
  .stats{grid-template-columns:repeat(2,1fr)}
  #nspot{font-size:38px}
}
</style></head><body>
<header>
  <h1>⚡ VAJRA</h1><span class="sub">pin-risk / gamma-explosion · paper engine</span>
  <span class="sp"></span>
  <span class="cap">CAPITAL <b id="capital">—</b> <span id="capitalpct" class="mut"></span> <span id="capbreak" class="mut" style="font-size:11px"></span></span>
  <span class="today pill">TRADES TODAY <b id="today">0</b></span>
  <span id="sdate" class="pill">date …</span>
  <span id="liveflag" class="pill">LIVE_ORDERS …</span>
  <span id="expiry" class="pill">expiry …</span>
  <span id="rmode" class="pill">routing …</span>
  <span id="sndbtn" class="pill" style="cursor:pointer" title="Alerts: upper-approach / lower-approach / trade-taken / sister-breach. Click to enable (browser requires a click before audio).">🔇 sound off</span>
  <span id="clock" class="pill">—</span>
</header>
<main>
  <div id="alert" class="alert a-watch"><span id="alerticon">●</span><span id="alerttxt">—</span><span class="sp"></span><span id="alertrd" class="rd"></span></div>

<!-- ===== NIFTY HERO PANEL — drop in as the first .card in the grid ===== -->
<section class="card" id="niftycard">
  <div class="nhead">
    <span class="lbl">NIFTY — execution instrument</span>
    <span class="right">
      <span id="narm" class="narm" style="display:none"></span>
      <span id="lvlstale" class="badge b-dn" style="display:none">⚠ STALE</span>
    </span>
  </div>

  <!-- towering spot + delta -->
  <div class="nspotrow">
    <span id="nspot">—</span>
    <span id="ndelta" class="ndelta mut"></span>
  </div>

  <!-- HERO BAND: lower-pin ... spot ... upper-pin -->
  <div class="bandwrap">
    <div class="bandends">
      <span class="e l"><span>▼ LOWER PIN</span><span class="pin" id="nlo">—</span></span>
      <span class="e r"><span>UPPER PIN ▲</span><span class="pin" id="nup">—</span></span>
    </div>
    <div class="track">
      <div class="midline"></div>
      <div id="spotMarker"><div class="stem"></div><div class="cap"></div></div>
    </div>
    <div class="banddist">
      <span>→ <span id="ndnd">—</span></span>
      <span><span id="nupd">—</span> ←</span>
    </div>
  </div>

  <!-- single danger banner (proximity + which side) -->
  <div id="nbanner" class="nbanner safe">—</div>

  <!-- BUY target callout (from arming) -->
  <div id="nbuy" class="nbuy" style="display:none">
    <span class="k">BUY</span><span class="v" id="nbuytxt">—</span>
  </div>

  <!-- CE / PE @ ATM strike -->
  <div class="cepe">
    <div class="opt ce">
      <div class="tag"><span>ATM CALL</span><span class="ks">K <span id="natmce_k">—</span></span></div>
      <div class="px" id="natmce">—</div>
    </div>
    <div class="opt pe">
      <div class="tag"><span>ATM PUT</span><span class="ks">K <span id="natmpe_k">—</span></span></div>
      <div class="px" id="natmpe">—</div>
    </div>
  </div>

  <!-- secondary stats -->
  <div class="stats">
    <div class="stat"><div class="sv" id="nfut">—</div><div class="sk" id="nfutlbl">FUTURE</div></div>
    <div class="stat"><div class="sv" id="nbasis">—</div><div class="sk" id="nbasislbl">BASIS</div></div>
    <div class="stat"><div class="sv" id="nvix">—</div><div class="sk">INDIA VIX</div></div>
    <div class="stat"><div class="sv" id="noi">—</div><div class="sk">OI MAG CE/PE</div></div>
  </div>

  <!-- provenance + freshness -->
  <div id="calcinfo"><span class="mut">levels not yet calculated</span></div>
  <div id="freshwrap" style="display:none">
    <div class="freshtrack"><div id="freshbar"></div></div>
    <div id="freshlbl"></div>
  </div>
</section>

  <!-- THE SCREAM: about to breach + cross-instrument confluence (kept beside NIFTY) -->
  <section class="card">
    <div class="lbl">the scream — about to breach? who agrees / disagrees?</div>
    <div class="row" style="justify-content:space-between">
      <div><span id="setupstate" class="big">—</span> <span id="leanbadge" class="badge b-neu">—</span> <span id="entrystatus" class="badge b-neu" style="display:none"></span></div>
      <div id="screamtarget" class="big acc" style="text-align:right">—</div>
    </div>
    <div id="screammsg" class="arm-msg" style="margin-top:8px">—</div>
    <div style="margin-top:10px;display:flex;gap:14px">
      <div style="flex:1"><div class="lbl up">same side (confirming)</div><div id="sameSide" class="mut">—</div></div>
      <div style="flex:1"><div class="lbl dn">opposite side (warning)</div><div id="oppSide" class="mut">—</div></div>
    </div>
  </section>

  <!-- TRADE JOURNAL (round-trip, one row each) — brought up top (#2/#3) -->
  <section class="card full">
    <div class="row" style="justify-content:space-between;align-items:center"><div class="lbl">trade journal — one row per round-trip · entry → exit price</div><div id="blotsum" class="mut"></div></div>
    <div class="scroll"><table id="blot"><thead><tr>
      <th>in</th><th>out</th><th>side</th><th>strike</th><th>lots</th><th>entry</th><th>exit</th><th>P&L %</th><th>P&L Rs</th><th>exit reason</th><th>confluence (same / opp)</th>
    </tr></thead>
      <tbody id="blotrows"><tr><td class="mut" colspan="11">no trades yet today</td></tr></tbody></table></div>
    <div class="leg">exit: <span class="up">TRAIL_SL</span> = trailing profit · <span class="dn">SL_HIT</span> = hard stop · <span class="blue">EXPIRY_FLATTEN / END_OF_SESSION</span> = forced close &nbsp;|&nbsp; confluence: <span class="up">STRONG</span> / <span class="acc">MILD</span> / <span class="mut">LONE</span> / <span class="dn">CONFLICTED</span></div>
  </section>

  <!-- BURST BOARD -->
  <section class="card">
    <div class="lbl">burst board — who is about to pop a pin-risk level</div>
    <div class="scroll sm"><table id="burst"><thead><tr><th>instrument</th><th>wt</th><th>spot</th><th>state</th><th>→ nearest level</th><th>heat</th></tr></thead><tbody id="burstrows"></tbody></table></div>
  </section>

  <!-- BREACH ALERTS -->
  <section class="card">
    <div class="lbl">breach alerts — already through a pin-risk level</div>
    <div id="breachbox" class="scroll sm"></div>
  </section>

  <!-- LIVE EVENTS — feed gaps / rejections / anomalies the engine logged -->
  <section class="card">
    <div class="lbl">live events <span id="stalebadge" class="badge b-dn" style="display:none">LEVELS STALE</span></div>
    <div id="eventbox" class="scroll sm"></div>
  </section>

  <!-- NIFTY LEAN (bullish/bearish from the other instruments) -->
  <section class="card">
    <div class="lbl">NIFTY lean — bullish / bearish from the OTHER instruments (where a pin-risk breach may come)</div>
    <div class="row" style="justify-content:space-between;align-items:center">
      <div><span id="niftylean" class="big">—</span> <span id="decision" class="badge b-neu">—</span></div>
      <div style="text-align:right"><div class="mut">BIAS_EWMA</div><div id="bias" class="big">0.0000</div><div class="mut">thr <span id="thr">—</span> · conv <span id="conv">—</span></div></div>
    </div>
    <div class="gauge"><div id="biasbar"></div></div>
    <div style="margin-top:9px;display:flex;gap:14px">
      <div style="flex:1"><div class="lbl up">▲ pulling NIFTY UP (broke UPPER)</div><div id="leanup" class="mut">—</div></div>
      <div style="flex:1"><div class="lbl dn">▼ pulling NIFTY DOWN (broke LOWER)</div><div id="leandn" class="mut">—</div></div>
    </div>
    <div id="reason" class="mut" style="margin-top:6px"></div>
    <div id="flags" class="mut" style="margin-top:4px"></div>
  </section>

  <!-- POSITION -->
  <section class="card">
    <div class="lbl">NIFTY position (paper)</div>
    <div id="position" style="margin-top:6px"></div>
  </section>

  <!-- OPTION CHAIN — pushed below the journal (#2) -->
  <section class="card full">
    <div class="lbl">NIFTY option chain — CE ◄ strike ► PE  (OI bars show the magnets)</div>
    <div class="scroll"><table id="chain"><thead><tr>
      <th>OI</th><th>vol</th><th>vwap</th><th>CE ltp</th><th class="strike">STRIKE</th><th>PE ltp</th><th>vwap</th><th>vol</th><th>OI</th>
    </tr></thead><tbody id="chainrows"></tbody></table></div>
  </section>

  <!-- UNIVERSE -->
  <section class="card full">
    <div class="lbl">universe — tracked everywhere, executed on NIFTY only (by weight)</div>
    <div class="scroll"><table id="uni"><thead><tr>
      <th>instrument</th><th>wt</th><th>spot</th><th>Δ</th><th>future</th><th>basis</th><th>lower</th><th>upper</th><th>→up</th><th>→dn</th><th>state</th><th>dir</th><th>str</th><th>vol×</th>
    </tr></thead><tbody id="urows"></tbody></table></div>
  </section>

  <!-- PIN-RISK LEVEL HISTORY — kept at the VERY BOTTOM (operator rule) -->
  <section class="card full">
    <div class="row" style="justify-content:space-between;align-items:center"><div class="lbl">pin-risk level history — every recompute &amp; when</div><div id="lvlhsum" class="mut"></div></div>
    <div class="scroll sm"><table id="lvlh"><thead><tr>
      <th>time</th><th>trigger</th><th>lower</th><th>upper</th><th>band</th><th>ATM</th><th>ITM CE k@vwap</th><th>ITM PE k@vwap</th><th>basis</th>
    </tr></thead><tbody id="lvlhrows"><tr><td class="mut" colspan="9">no levels calculated yet</td></tr></tbody></table></div>
  </section>
</main>
<script>
const f=(x,d=2)=>x==null?'—':Number(x).toFixed(d);
const i0=x=>x==null?'—':Math.round(x).toLocaleString();
const inr=x=>x==null?'—':'Rs '+Math.round(x).toLocaleString('en-IN');
const cls=v=>v>0?'up':(v<0?'dn':'mut');
const sgn=v=>v>0?'+':'';
const arr=d=>d==null||Math.abs(d)<1e-9?'':(d>0?'▲':'▼');
function stcls(s){return s&&s.endsWith('UP')?'up':(s&&s.endsWith('DOWN')?'dn':'mut');}
function stbadge(s){const c=s&&s.endsWith('UP')?'b-up':(s&&s.endsWith('DOWN')?'b-dn':'b-neu');return '<span class="badge '+c+'">'+s+'</span>';}

// ---- ALERT SOUNDS — distinct per event, EDGE-triggered (no constant ting-ting). ----
// Drop your downloaded files in vajra/sounds/ with these exact names:
const SND={upper:new Audio('/sounds/approach_upper.mp3'), lower:new Audio('/sounds/approach_lower.mp3'),
           trade:new Audio('/sounds/trade_taken.mp3'),   sister:new Audio('/sounds/sister_breach.mp3'),
           profit:new Audio('/sounds/profit.mp3'),       stoploss:new Audio('/sounds/stoploss.mp3')};
Object.values(SND).forEach(a=>{a.preload='auto'; a.volume=0.85;});
let soundOn=false,_lastSide=null,_lastEntry=null,_breached=new Set(),_lastExit=null;
function playSnd(a){ if(!soundOn||!a) return; try{ a.currentTime=0; a.play().catch(()=>{});}catch(e){} }
(function(){const b=document.getElementById('sndbtn'); if(b) b.onclick=function(){
  soundOn=!soundOn; b.textContent=soundOn?'🔔 sound on':'🔇 sound off'; b.className='pill '+(soundOn?'live-on':'');
  if(soundOn) playSnd(SND.trade);   // the click unlocks browser audio + confirms it works
};})();

// ===== NIFTY HERO PANEL render — call renderNiftyPanel(s.nifty, s.arming, s) every second =====
function renderNiftyPanel(n, a, s) {
  n = n || {}; a = a || {}; s = s || {};
  const f   = (x, d = 2) => x == null ? '—' : Number(x).toFixed(d);
  const cls = v => v > 0 ? 'up' : (v < 0 ? 'dn' : 'mut');
  const sgn = v => v > 0 ? '+' : '';
  const arr = d => (d == null || Math.abs(d) < 1e-9) ? '' : (d > 0 ? '▲' : '▼');
  const $   = id => document.getElementById(id);

  // spot + delta
  $('nspot').textContent = f(n.spot, 2);
  const nd = $('ndelta');
  nd.textContent = (n.delta != null ? arr(n.delta) + ' ' + sgn(n.delta) + f(n.delta) : '');
  nd.className = 'ndelta ' + cls(n.delta);

  // CE / PE @ ATM strike
  $('natmce').textContent = f(n.atm_ce);
  $('natmpe').textContent = f(n.atm_pe);
  $('natmce_k').textContent = (n.atm ?? '—');
  $('natmpe_k').textContent = (n.atm ?? '—');

  // secondary stats
  $('nfut').textContent = f(n.future);
  $('nfutlbl').textContent = (n.future_mode === 'ACTUAL' ? 'FUT · actual' : 'FUT · implied');
  const nb = $('nbasis');
  nb.textContent = (n.basis == null ? '—' : sgn(n.basis) + f(n.basis));
  nb.className = 'sv ' + cls(n.basis);
  $('nbasislbl').textContent = (n.basis == null ? 'BASIS' : (n.basis >= 0 ? 'BASIS · prem' : 'BASIS · disc'));
  $('nvix').textContent = f(n.vix);
  $('noi').textContent = (n.max_oi_ce ?? '—') + ' / ' + (n.max_oi_pe ?? '—');

  // pin level numbers on band ends
  $('nlo').textContent = f(n.lower);
  $('nup').textContent = f(n.upper);

  const du = n.dist_up, dd = n.dist_dn;
  const haveBand = (n.lower != null && n.upper != null && n.spot != null);
  const span = haveBand ? ((n.upper - n.lower) || 1) : 1;
  const card = $('niftycard');

  // spot marker position (clamped to 4%..96% so it never clips the rounded caps)
  if (haveBand) {
    const clamped = Math.max(0, Math.min(1, (n.spot - n.lower) / span));
    $('spotMarker').style.left = (4 + clamped * 92) + '%';
  }

  // danger state (priority: breach > critical(<=2) > approach(<=5) > safe)
  let state = 'safe', sideClass = '';
  const nearest = Math.min(du == null ? 1e9 : du, dd == null ? 1e9 : dd);
  if (du != null && du <= 0)      { state = 'breach-up'; sideClass = 'up'; }
  else if (dd != null && dd <= 0) { state = 'breach-dn'; sideClass = 'dn'; }
  else {
    const upNear = (du != null && du < (dd == null ? 1e9 : dd));
    sideClass = upNear ? 'up' : 'dn';
    if (nearest <= 2)      state = 'critical';
    else if (nearest <= 5) state = 'approach';
    else                   state = 'safe';
  }

  // single danger banner (one source of truth for proximity + side)
  const banner = $('nbanner');
  let btext, bmod;
  if (state === 'breach-up')      { btext = '▲ BREACHED UPPER +' + f(Math.abs(du)); bmod = 'breach up'; }
  else if (state === 'breach-dn') { btext = '▼ BREACHED LOWER −' + f(Math.abs(dd)); bmod = 'breach dn'; }
  else if (state === 'critical')  { btext = (sideClass === 'up' ? '▲' : '▼') + ' ' + f(nearest, 1) + ' PTS — BREACH IMMINENT'; bmod = 'critical ' + sideClass; }
  else if (state === 'approach')  { btext = (sideClass === 'up' ? '▲' : '▼') + ' ' + f(nearest, 1) + ' PTS — APPROACHING ' + (sideClass === 'up' ? 'UPPER' : 'LOWER'); bmod = 'approach ' + sideClass; }
  else                            { btext = f(nearest, 1) + ' PTS TO NEAREST PIN'; bmod = 'safe'; }
  banner.textContent = btext;
  banner.className = 'nbanner ' + bmod;

  // per-end distance chips
  const chip = v => { if (v == null) return '—'; if (v <= 0) return 'BREACH'; return f(v, v < 10 ? 1 : 0) + ' pts'; };
  $('ndnd').textContent = chip(dd);
  $('nupd').textContent = chip(du);

  // band hot-side tint + breach/critical card classes
  card.classList.remove('hot-up', 'hot-dn', 'is-breach', 'is-critical');
  if (state === 'breach-up' || state === 'breach-dn') card.classList.add('is-breach');
  else if (state === 'critical') card.classList.add('is-critical');
  if (sideClass === 'up') card.classList.add('hot-up');
  else if (sideClass === 'dn') card.classList.add('hot-dn');

  // BUY target (from arming), coloured by lean
  const buy = $('nbuy'), tgt = a.target;
  if (tgt && tgt.label) {
    buy.style.display = '';
    $('nbuytxt').textContent = tgt.label;
    buy.className = 'nbuy ' + (a.lean === 'UP' ? 'up' : (a.lean === 'DOWN' ? 'dn' : ''));
  } else buy.style.display = 'none';

  // arming state pill
  const pill = $('narm');
  if (a.state) { pill.style.display = ''; pill.textContent = a.state.replace(/_/g, ' '); pill.className = 'narm s-' + a.state; }
  else pill.style.display = 'none';

  // calc provenance
  const C = n.calc, tt = ms => ms ? new Date(ms).toLocaleTimeString() : '—', ci = $('calcinfo');
  if (!C) ci.innerHTML = '<span class="mut">levels not yet calculated</span>';
  else ci.innerHTML =
    'calc <b>' + tt(C.ts) + '</b> <span class="mut">(' + (C.trigger || '') + ')</span> · ' +
    'CE <b>' + C.k_ce + '</b>@' + f(C.vwap_ce) + ' · PE <b>' + C.k_pe + '</b>@' + f(C.vwap_pe) +
    ' · <span class="dn">L ' + f(C.lower) + '</span> / <span class="up">U ' + f(C.upper) + '</span>';

  // freshness bar + re-anchor countdown
  const fbarWrap = $('freshwrap'), fbar = $('freshbar'), flbl = $('freshlbl');
  if (C && n.held_age_secs != null) {
    fbarWrap.style.display = '';
    const h = n.hold_secs || 1800, age = n.held_age_secs;
    const frac = Math.max(0, Math.min(1, age / h));
    const mmss = sec => Math.floor(sec / 60) + 'm' + String(Math.round(sec % 60)).padStart(2, '0') + 's';
    const left = Math.max(0, h - age);
    fbar.style.width = (frac * 100) + '%';
    fbar.style.background = s.levels_stale ? 'var(--dn)' : (frac > 0.85 ? 'var(--dn)' : (frac > 0.5 ? 'var(--acc)' : 'var(--up)'));
    flbl.textContent = s.levels_stale ? 'STALE · held ' + mmss(age) : 'held ' + mmss(age) + ' · re-anchor ~' + Math.ceil(left / 60) + 'm';
    flbl.style.color = s.levels_stale ? 'var(--dn)' : 'var(--mut)';
  } else fbarWrap.style.display = 'none';

  // stale flag
  const stale = !!s.levels_stale;
  $('lvlstale').style.display = stale ? '' : 'none';
  card.classList.toggle('stale', stale);
}

async function tick(){
  let s; try{ s=await (await fetch('/api/state')).json(); }catch(e){ return; }
  const n=s.nifty||{}, a=s.arming||{}, d=s.decision||{}, p=s.position, e=s.expiry||{}, ts=s.trades_summary||{}, cap=s.capital||{};
  document.getElementById('today').textContent=ts.trades_today||0;
  document.getElementById('capital').textContent=inr(cap.equity);
  const cpct=document.getElementById('capitalpct'); cpct.textContent=(cap.pnl_pct!=null?'('+sgn(cap.pnl_pct)+cap.pnl_pct+'%)':''); cpct.className=cls(cap.pnl_pct);
  document.getElementById('capbreak').innerHTML=(cap.cash!=null?'· cash '+inr(cap.cash)+' / deployed '+inr(cap.deployed)+' / unrl <span class="'+cls(cap.unrealized)+'">'+sgn(cap.unrealized)+inr(cap.unrealized)+'</span>':'');
  const lf=document.getElementById('liveflag'); lf.innerHTML='LIVE_ORDERS <b>'+(s.live_orders?'ON':'OFF')+'</b>'; lf.className='pill '+(s.live_orders?'live-on':'live-off');
  document.getElementById('sdate').innerHTML='date <b>'+(s.session_date||'—')+'</b>';
  document.getElementById('expiry').innerHTML='expiry <b>'+(e.date||'—')+'</b> '+(e.basis_mode||'');
  document.getElementById('rmode').innerHTML='routing <b>'+(d.routing_mode||'—')+'</b>';
  document.getElementById('clock').textContent= s.round_ts? new Date(s.round_ts).toLocaleTimeString():'—';

  // ALERT banner = THE SCREAM (about to breach / cross-instrument confluence)
  const al=document.getElementById('alert'); const tgt=a.target; const st=a.state; const cf=a.confluence||{};
  let acls,ic,txt;
  if(st==='IN_TRADE'&&p){acls='a-trade';ic='●';txt='IN TRADE — '+p.direction+' '+p.right+' '+p.strike+'  ·  '+(p.trail_armed?'TRAIL armed · ':'')+'P&L '+inr(p.unrealized_pnl);}
  else if(st==='BREACHED'){acls=(a.lean==='UP'?'a-fire':'a-breach');ic='🚨';txt=a.message||'';}
  else if(st==='ABOUT_TO_BREACH'){acls='a-arm';ic='⚠';txt=a.message||'';}
  else if(st==='WATCHING'){acls='a-watch';ic='👁';txt=a.message||'';}
  else {acls='a-watch';ic='●';txt=a.message||'tracking the universe';}
  al.className='alert '+acls; document.getElementById('alerticon').textContent=ic; document.getElementById('alerttxt').textContent=txt;
  document.getElementById('alertrd').textContent=(cf.verdict?cf.verdict.replace('_',' ')
    +(cf.net_pull!=null?' ('+(cf.same_pull>=0?'+':'')+f(cf.same_pull,2)+' / -'+f(cf.opp_pull,2)+' = '+(cf.net_pull>=0?'+':'')+f(cf.net_pull,2)+')':''):'');
  // escalate a feed gap / failed exit DURING an open trade — must not stay buried in the strip
  const _ev=s.events||[]; const _crit = p && _ev.some(e=>(e.type==='FEED_GAP'||e.type==='EXIT_REJECTED') && s.round_ts!=null && (s.round_ts-(e.ts||0))<=60000);
  al.style.outline = _crit?'2px solid var(--dn)':''; al.style.outlineOffset = _crit?'2px':'';

  // PIN-RISK LEVEL HISTORY — every recompute with its time + inputs (newest first)
  const lh=s.level_history||[];
  document.getElementById('lvlhsum').innerHTML = lh.length? ('<b>'+lh.length+'</b> recomputes today'):'';
  document.getElementById('lvlhrows').innerHTML = lh.length? lh.slice().reverse().map(L=>{
    const band=(L.upper!=null&&L.lower!=null)?f(L.upper-L.lower,1):'—';
    const tcol=L.trigger==='post_exit'?'acc':(L.trigger==='prev_close_seed'?'mut':'blue');
    return '<tr><td>'+(L.ts?new Date(L.ts).toLocaleTimeString():'—')+'</td>'+
      '<td class="'+tcol+'">'+(L.trigger||'')+'</td>'+
      '<td class="dn">'+f(L.lower)+'</td><td class="up">'+f(L.upper)+'</td><td class="mut">'+band+'</td>'+
      '<td>'+(L.atm??'—')+'</td>'+
      '<td class="mut">'+(L.k_ce??'—')+' @ '+f(L.vwap_ce)+'</td>'+
      '<td class="mut">'+(L.k_pe??'—')+' @ '+f(L.vwap_pe)+'</td>'+
      '<td class="'+cls(L.basis)+'">'+sgn(L.basis)+f(L.basis)+'</td></tr>';}).join('')
    : '<tr><td class="mut" colspan="9">no levels calculated yet</td></tr>';

  // NIFTY hero panel (band-as-hero redesign)
  renderNiftyPanel(n, a, s);

  // THE SCREAM panel — state + target + same/opposite-side confluence
  const ss=document.getElementById('setupstate'); ss.textContent=(a.state||'—').replace(/_/g,' ');
  ss.className='big '+(st==='BREACHED'?(a.lean==='DOWN'?'dn':'up'):(st==='ABOUT_TO_BREACH'?'acc':(st==='IN_TRADE'?'blue':'mut')));
  const lb=document.getElementById('leanbadge');lb.textContent=a.lean||'—';lb.className='badge '+(a.lean==='UP'?'b-up':(a.lean==='DOWN'?'b-dn':'b-neu'));
  // entry status badge: ENTERED (green) or the rejection reason (red) — why a breach did/didn't fire
  const es=document.getElementById('entrystatus'); const eb=a.entry_block;
  if(eb && eb!=='ENTERED'){es.style.display='';es.textContent='BLOCKED: '+eb;es.className='badge b-dn';}
  else if(eb==='ENTERED'){es.style.display='';es.textContent='ENTERED';es.className='badge b-up';}
  else{es.style.display='none';}
  document.getElementById('screamtarget').textContent = tgt?tgt.label.replace('BUY ',''):'—';
  document.getElementById('screammsg').textContent = a.message||'—';
  document.getElementById('screammsg').className='arm-msg '+(st==='ABOUT_TO_BREACH'?'acc':'mut');
  const pbi=cf.pulls_by_instrument||{};
  const instSpan=(x,c)=>'<span class="'+c+'">'+x+'</span>'+(pbi[x]!=null?' <span class="mut">('+f(pbi[x],2)+')</span>':'');
  const byPull=(a,b)=>(pbi[b]||0)-(pbi[a]||0);
  document.getElementById('sameSide').innerHTML = (cf.same_side&&cf.same_side.length)? cf.same_side.slice().sort(byPull).map(x=>instSpan(x,'up')).join(', '):'<span class="mut">none</span>';
  document.getElementById('oppSide').innerHTML = (cf.opp_side&&cf.opp_side.length)? cf.opp_side.slice().sort(byPull).map(x=>instSpan(x,'dn')).join(', '):'<span class="mut">none</span>';

  // BURST BOARD
  const bb=s.burst_board||[];
  document.getElementById('burstrows').innerHTML=bb.slice(0,14).map(b=>{
    const near=Math.min(Math.abs(b.dist_up??1e9),Math.abs(b.dist_dn??1e9));
    // a carried-forward STALE instrument (feed gap) must not read as a live breach: mute the side
    // coloring, badge it, and dim the row — mirroring the universe table (council: burst board showed stale as live).
    const stale=!!b.stale;
    const staleTag=stale?' <span class="badge" style="font-size:9px;padding:0 4px;background:var(--dn);color:#fff">STALE</span>':'';
    const side=stale?'<span class="mut">stale — last known</span>':(b.breached?('BREACHED '+b.breached):((b.dist_up!=null&&Math.abs(b.dist_up)<=Math.abs(b.dist_dn))?'▲ '+f(b.dist_up)+' to upper':'▼ '+f(b.dist_dn)+' to lower'));
    const hc=b.heat>=0.85?'var(--dn)':(b.heat>=0.6?'var(--acc)':'var(--blue)');
    return '<tr'+(stale?' style="opacity:.55"':'')+'><td>'+b.instrument+staleTag+'</td><td class="mut">'+f(b.weight,3)+'</td><td>'+f(b.spot)+'</td><td>'+stbadge(b.state)+'</td>'+
      '<td class="'+((b.breached&&!stale)?stcls(b.state):'mut')+'">'+side+'</td>'+
      '<td class="heat"><span style="width:'+Math.round(b.heat*100)+'%;background:'+hc+'"></span>'+Math.round(b.heat*100)+'</td></tr>';}).join('');

  // BREACH ALERTS
  const ba=s.breach_alerts||[];
  const _agoStr=ms=>{if(!ms)return '';const s=Math.max(0,Math.round((Date.now()-ms)/1000));return s<60?s+'s ago':Math.floor(s/60)+'m'+(s%60)+'s ago';};
  const _clock=ms=>ms?new Date(ms).toLocaleTimeString():'';
  // rows arrive newest-breach-first from the engine; the TIME column shows when each broke its level.
  document.getElementById('breachbox').innerHTML = ba.length? ('<table><thead><tr>'+
      '<th style="text-align:left">instrument</th><th>state</th><th style="text-align:left">breach</th>'+
      '<th style="text-align:right">breach time</th></tr></thead><tbody>'+ba.map(b=>{
    const past=b.breached==='UP'?Math.abs(b.dist_up):Math.abs(b.dist_dn);
    const when=b.breach_ts?(_clock(b.breach_ts)+' <span class="mut" style="font-size:10px">'+_agoStr(b.breach_ts)+'</span>'):'<span class="mut">—</span>';
    return '<tr><td><b>'+b.instrument+'</b> <span class="mut">'+f(b.weight,3)+'</span></td>'+
      '<td>'+stbadge(b.state)+'</td><td class="'+(b.breached==='UP'?'up':'dn')+'">'+(b.breached==='UP'?'▲ broke UPPER':'▼ broke LOWER')+' by '+f(past)+'</td>'+
      '<td style="text-align:right" class="'+(b.breached==='UP'?'up':'dn')+'">'+when+'</td></tr>';}).join('')+'</tbody></table>')
    : '<div class="mut" style="padding:8px 2px">none — every instrument is inside its pin-risk band</div>';

  // LIVE EVENTS strip + stale-levels badge
  const ev=s.events||[];
  const ecls=t=>(t==='FEED_GAP'||t==='EXIT_REJECTED')?'dn':(t==='ENTRY_REJECTED'||t==='ANOMALY')?'acc':'mut';
  const eicon=t=>(t==='FEED_GAP'||t==='EXIT_REJECTED')?'🚨':(t==='ENTRY_REJECTED'||t==='ANOMALY')?'⚠':'•';
  const tt2=ms=>ms?new Date(ms).toLocaleTimeString():'';
  document.getElementById('eventbox').innerHTML = ev.length? ('<table><tbody>'+ev.slice().reverse().map(e=>
    '<tr><td class="'+ecls(e.type)+'">'+eicon(e.type)+' <b>'+e.type.replace(/_/g,' ')+'</b></td><td class="mut">'+(e.summary||'')+'</td><td class="mut" style="text-align:right">'+tt2(e.ts)+'</td></tr>').join('')+'</tbody></table>')
    : '<div class="mut" style="padding:8px 2px">none — feed clean, no gaps or rejections</div>';
  // STALE LEVELS — the events-strip badge (the NIFTY card's own stale styling is in renderNiftyPanel)
  document.getElementById('stalebadge').style.display = s.levels_stale?'':'none';

  // OPTION CHAIN — OI bars, ATM marker, ITM shading, OI-magnet (max-OI) strikes, bid/ask spread tooltip
  const ch=s.nifty_chain||[]; let maxoi=1; ch.forEach(r=>{maxoi=Math.max(maxoi,r.ce_oi||0,r.pe_oi||0);});
  const mce=n.max_oi_ce, mpe=n.max_oi_pe;
  const spT=(b,a)=>(b!=null&&a!=null&&a>0)?('bid '+f(b)+' / ask '+f(a)+' · spread '+f(a-b)):'';
  document.getElementById('chainrows').innerHTML=ch.map(r=>{
    const cew=Math.round(100*(r.ce_oi||0)/maxoi), pew=Math.round(100*(r.pe_oi||0)/maxoi);
    const ceItm=r.off<0?' itm':'', peItm=r.off>0?' itm':'';
    const ceMag=(mce!=null&&r.strike===mce)?' mag':'', peMag=(mpe!=null&&r.strike===mpe)?' mag':'';
    return '<tr class="'+(r.is_atm?'atm':'')+'">'+
      '<td class="oicell'+ceItm+ceMag+'"><span class="oibar ce" style="width:'+cew+'%"></span>'+i0(r.ce_oi)+(ceMag?' ◀':'')+'</td>'+
      '<td class="mut'+ceItm+'">'+i0(r.ce_vol)+'</td><td class="mut'+ceItm+'">'+f(r.ce_vwap)+'</td>'+
      '<td class="up'+ceItm+'" title="'+spT(r.ce_bid,r.ce_ask)+'">'+f(r.ce_ltp)+'</td>'+
      '<td class="strike">'+r.strike+(r.is_atm?' ◄':'')+'</td>'+
      '<td class="dn'+peItm+'" title="'+spT(r.pe_bid,r.pe_ask)+'">'+f(r.pe_ltp)+'</td>'+
      '<td class="mut'+peItm+'">'+f(r.pe_vwap)+'</td><td class="mut'+peItm+'">'+i0(r.pe_vol)+'</td>'+
      '<td class="oicell'+peItm+peMag+'"><span class="oibar pe" style="width:'+pew+'%"></span>'+i0(r.pe_oi)+(peMag?' ▶':'')+'</td></tr>';}).join('');

  // NIFTY LEAN — bullish/bearish from the OTHER instruments (the bloc relay). PRIMARY signal is the
  // DIRECTION-INDEPENDENT absolute_net_pull (Σ weighted pull signed by each instrument's OWN up/down
  // breach), fall back to the decision bias_ewma when there is no active approach. NOTE: do NOT use
  // net_pull here — it is measured RELATIVE to our trade direction, so it INVERTS the label on a
  // DOWN setup (the bug that showed 'NIFTY BULLISH' while the bloc was 6-DOWN/1-UP). arming.lean
  // stays NIFTY's own breach direction in the SCREAM — a different thing.
  const cfL=(a&&a.confluence)||{}; const np=cfL.absolute_net_pull;
  const bias=d.bias_ewma||0;
  const blocSig=(np!=null && Math.abs(np)>1e-6)?np:bias;
  const lean = blocSig>0?'BULLISH':(blocSig<0?'BEARISH':'NEUTRAL');   // no deadband — reacts to any non-zero pull
  const nl=document.getElementById('niftylean'); nl.textContent='NIFTY '+lean;
  nl.className='big '+(blocSig>0?'up':(blocSig<0?'dn':'mut'));
  const dec=document.getElementById('decision');dec.textContent=d.decision||'—';dec.className='badge '+((d.decision||'').startsWith('FIRE')?'b-up':'b-neu');
  document.getElementById('bias').textContent=f(bias,4);document.getElementById('bias').className='big '+cls(bias);
  document.getElementById('thr').textContent=f(d.threshold,2);document.getElementById('conv').textContent=f(d.conviction,3);
  const bbar=document.getElementById('biasbar');const mag=Math.min(1,Math.abs(bias)/Math.max(0.01,(d.threshold||0.25)*2));bbar.style.width=(mag*100)+'%';bbar.style.background=bias>=0?'var(--up)':'var(--dn)';
  // the OTHER instruments pulling NIFTY each way (broke their pin-risk levels), heaviest first
  const board=(s.burst_board||[]);
  const upi=board.filter(b=>b.breached==='UP'&&!b.stale).sort((x,y)=>(y.weight||0)-(x.weight||0)).map(b=>b.instrument+' '+f(b.weight,3));
  const dni=board.filter(b=>b.breached==='DOWN'&&!b.stale).sort((x,y)=>(y.weight||0)-(x.weight||0)).map(b=>b.instrument+' '+f(b.weight,3));
  document.getElementById('leanup').innerHTML = upi.length? upi.map(x=>'<span class="up">'+x+'</span>').join('<br>'):'<span class="mut">none</span>';
  document.getElementById('leandn').innerHTML = dni.length? dni.map(x=>'<span class="dn">'+x+'</span>').join('<br>'):'<span class="mut">none</span>';
  document.getElementById('reason').innerHTML = (lean!=='NEUTRAL'? '<b class="'+(blocSig>0?'up':'dn')+'">'+lean+'</b> — watch the '+(blocSig>0?'UPPER':'LOWER')+' NIFTY pin-risk level for the breach' : 'balanced — no clear cross-instrument lean');
  document.getElementById('flags').innerHTML='divergence <b class="'+(d.divergence?'dn':'mut')+'">'+d.divergence+'</b> · reversal_freeze <b class="'+(d.reversal_freeze?'dn':'mut')+'">'+d.reversal_freeze+'</b> · expiry_gate <b class="'+(d.expiry_gate?'up':'dn')+'">'+d.expiry_gate+'</b>';

  // POSITION — exit mode, entry→peak→now, partial qty, distance to the next stop, exit ladder
  document.getElementById('position').innerHTML = !p ? '<div class="mut">flat — no open position</div>' : (function(){
    const ep=p.exit_plan||{};
    const mode = p.trail_armed?['TRAILING','up']:((p.last_premium<=p.entry_fill*0.97)?['HARD-STOP NEAR','dn']:['ARMING (trails at +10%)','mut']);
    const nextStop = p.trail_armed?p.trail_floor:ep.hard_sl;
    const dStop = nextStop!=null?(p.last_premium-nextStop):null;
    const urg=v=>v==null?'mut':(v<2?'dn':(v<=5?'acc':'up'));
    const fromPeak=(p.peak_premium-p.last_premium)*p.qty_remaining;
    const partial = p.qty_remaining<p.qty_total;
    return '<div class="row"><div class="big '+(p.direction==='UP'?'up':'dn')+'">'+p.direction+' '+p.right+' '+p.strike+'</div>'+
      '<div class="kv"><span class="v '+mode[1]+'">'+mode[0]+'</span><span class="k">EXIT MODE</span></div>'+
      '<div class="kv"><span class="v">'+p.qty_remaining+'/'+p.qty_total+(partial?' <span class="acc">partial</span>':'')+'</span><span class="k">'+p.lots+' lots · qty</span></div>'+
      '<div class="kv"><span class="v">'+f(p.entry_fill)+' → <span class="acc">'+f(p.peak_premium)+'</span> → '+f(p.last_premium)+'</span><span class="k">ENTRY → PEAK → NOW</span></div>'+
      '<div class="kv"><span class="v '+cls(p.unrealized_pnl)+'">'+sgn(p.unrealized_pnl)+inr(p.unrealized_pnl)+'</span><span class="k">UNREALIZED P&L</span></div>'+
      '<div class="kv"><span class="v '+(fromPeak>0?'dn':'mut')+'">'+(fromPeak>0?'-'+inr(fromPeak):'—')+'</span><span class="k">GIVEN FROM PEAK</span></div>'+
      '<div class="kv"><span class="v '+(p.trail_armed?'up':'mut')+'">'+(p.trail_armed?f(p.trail_floor):'arming')+'</span><span class="k">TRAIL FLOOR</span></div>'+
      '<div class="kv"><span class="v '+urg(dStop)+'">'+(dStop!=null?f(dStop)+' pts':'—')+'</span><span class="k">→ NEXT STOP @'+(nextStop!=null?f(nextStop):'—')+'</span></div>'+
      '<div class="kv"><span class="v mut">'+inr(p.cost)+'</span><span class="k">DEPLOYED</span></div></div>'+
      '<div class="leg">exit ladder — <span class="dn">hard SL '+f(ep.hard_sl)+'</span> · trail arms at +10% '+f(ep.trail_activate)+' · <span class="up">min-profit floor +7% '+f(ep.min_profit)+'</span></div>';
  })();

  // TRADE JOURNAL — one row per round-trip (entry → exit), newest first (#3)
  const _stk = ts.streak>0?('<b class="up">+'+ts.streak+'W</b>'):(ts.streak<0?('<b class="dn">'+Math.abs(ts.streak)+'L</b>'):'<b class="mut">—</b>');
  document.getElementById('blotsum').innerHTML='today <b>'+(ts.trades_today||0)+'</b> · <b>'+(ts.closed||0)+'</b> closed · W/L <b class="up">'+(ts.wins||0)+'</b>/<b class="dn">'+(ts.losses||0)+'</b> ('+f(ts.win_rate_pct,0)+'%) · streak '+_stk+' · avg <span class="up">+'+inr(ts.avg_win)+'</span>/<span class="dn">'+inr(ts.avg_loss)+'</span> · realized <b class="'+cls(ts.realized_pnl)+'">'+sgn(ts.realized_pnl||0)+inr(ts.realized_pnl||0)+'</b>';
  const exitcls=r=>(r==='TRAIL_SL')?'up':(r==='SL_HIT'?'dn':((r==='EXPIRY_FLATTEN'||r==='END_OF_SESSION')?'blue':'mut'));
  const jr=(s.journal||[]); document.getElementById('blotrows').innerHTML = jr.length? jr.slice().reverse().map(t=>{
    const sidec=t.direction==='UP'?'up':'dn';
    const live=t.status!=='CLOSED';
    const tout=live?'<span class="acc">live</span>':new Date(t.exit_ts).toLocaleTimeString();
    const exitp=t.exit_price==null?'—':f(t.exit_price)+(live?' *':'');
    const vc=t.verdict==='CONFLICTED'?'dn':(t.verdict==='STRONG'?'up':(t.verdict==='MILD'?'acc':'mut'));
    const conf=t.verdict? '<span class="'+vc+'">'+t.verdict+'</span> <span class="mut">'+((t.same_side||[]).length)+'↑'+(t.conflicted?(' / '+(t.opp_side||[]).length+'↓'):'')+'</span>' : '-';
    const reason=live?'<span class="mut">open</span>':'<span class="'+exitcls(t.exit_reason)+'">'+(t.exit_reason||'-')+'</span>';
    return '<tr class="'+(live?'live-trade':'')+'"><td>'+new Date(t.entry_ts).toLocaleTimeString()+'</td><td>'+tout+'</td>'+
      '<td><span class="'+sidec+'">'+t.direction+' '+t.right+'</span></td><td>'+t.strike+'</td><td>'+t.lots+'</td>'+
      '<td>'+f(t.entry_price)+'</td><td>'+exitp+'</td>'+
      '<td class="'+cls(t.pnl_pct)+'"><b>'+sgn(t.pnl_pct)+f(t.pnl_pct,1)+'%</b></td>'+
      '<td class="'+cls(t.pnl)+'">'+sgn(t.pnl)+inr(t.pnl)+'</td><td>'+reason+'</td><td>'+conf+'</td></tr>';}).join('')
    : '<tr><td class="mut" colspan="11">no trades yet today</td></tr>';

  // UNIVERSE — STOCK badge + N/A levels for non-index (replay: only NIFTY/indices are real), proximity color, age
  const inss=Object.entries(s.instruments||{}).sort((x,y)=>(y[1].weight||0)-(x[1].weight||0));
  document.getElementById('urows').innerHTML=inss.map(([k,i])=>{
    const stock=(i.is_index===false);
    const noLev=(i.upper==null||i.lower==null);
    const tag=stock?' <span class="badge b-neu" style="font-size:9px;padding:0 4px">STOCK</span>':'';
    // feed-gapped this round -> carried last-known (or N/A); flag it so it is never read as live.
    const staleTag=i.stale?' <span class="badge" style="font-size:9px;padding:0 4px;background:var(--dn);color:#fff">STALE</span>':'';
    const age=(i.freshness_age_secs!=null&&!noLev)?' <span class="mut" style="font-size:9px">'+Math.round(i.freshness_age_secs)+'s</span>':'';
    const NA='<span class="mut">N/A</span>';
    const proxU=v=>v==null?'mut':(v<=0?'up':(v<=7?'acc':'mut'));
    const proxD=v=>v==null?'mut':(v<=0?'dn':(v<=7?'acc':'mut'));
    return '<tr'+(i.stale?' style="opacity:.55"':'')+'><td>'+k+tag+staleTag+'</td><td class="mut">'+f(i.weight,3)+'</td><td>'+f(i.spot)+'</td>'+
      '<td class="'+cls(i.delta)+'">'+arr(i.delta)+sgn(i.delta)+f(i.delta)+'</td><td class="mut">'+f(i.future)+'</td><td class="'+cls(i.basis)+'">'+sgn(i.basis)+f(i.basis,2)+'</td>'+
      '<td>'+(noLev?NA:f(i.lower))+'</td><td>'+(noLev?NA:f(i.upper))+'</td>'+
      '<td class="'+proxU(i.dist_up)+'">'+(noLev?'—':f(i.dist_up))+'</td><td class="'+proxD(i.dist_dn)+'">'+(noLev?'—':f(i.dist_dn))+'</td>'+
      '<td>'+stbadge(i.state)+age+'</td><td class="'+cls(i.dir)+'">'+(i.dir>0?'+1':(i.dir<0?'-1':'0'))+'</td><td>'+f(i.strength,2)+'</td><td>'+f(i.vol_ratio,2)+'</td></tr>';}).join('');

  // ---- SOUND ALERTS — edge-triggered, debounced (fire once per episode, never every tick) ----
  if(soundOn){
    const approaching=(a.state==='ABOUT_TO_BREACH'||a.state==='BREACHED');
    const side=approaching?a.lean:null;                       // 'UP' | 'DOWN' | null
    if(side && side!==_lastSide) playSnd(side==='UP'?SND.upper:SND.lower);   // advance warning, per side
    _lastSide=side;                                           // clears when not approaching -> can re-fire
    const ekey=(a.entry_block==='ENTERED'&&p)?(''+p.strike+p.right+p.entry_fill):null;
    if(ekey && ekey!==_lastEntry){ playSnd(SND.trade); _lastEntry=ekey; }   // once per new trade
    // sister/index breach sound: ring ONCE when an instrument first breaches; it re-arms ONLY when
    // the breach clears (it leaves breach_alerts) and later breaches again. NO timer — a steady breach
    // is silent after the first ring. (operator: "if it breached once, don't sound it again".)
    const nb=new Set((s.breach_alerts||[]).filter(b=>b.instrument!=='NIFTY').map(b=>b.instrument));
    nb.forEach(i=>{ if(!_breached.has(i)) playSnd(SND.sister); });
    _breached=nb;
    // exit sounds: a newly CLOSED trade -> profit.mp3 or stoploss.mp3 by realized P&L (covers trail/SL/flatten)
    const _cl=(s.journal||[]).filter(t=>t.status==='CLOSED');
    const _lc=_cl.length?_cl[_cl.length-1]:null;
    if(_lc){
      if(_lastExit===null || _lc.exit_ts<_lastExit) _lastExit=_lc.exit_ts;   // prime / session reset (no retro sound)
      else if(_lc.exit_ts>_lastExit){ _lastExit=_lc.exit_ts; playSnd(_lc.pnl>=0?SND.profit:SND.stoploss); }
    }
  }
}
tick(); setInterval(tick, 250);
</script>
</body></html>"""


__all__ = ["build_app"]
