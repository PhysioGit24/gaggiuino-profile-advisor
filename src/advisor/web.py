"""Local web UI for the profile advisor.

Serves a single self-contained page (no external assets, works offline) backed
by the same engine.recommend() the CLI uses. Bound to localhost by default.

Safety: the browser flow mirrors the CLI. Getting a recommendation never touches
the machine (dry run). Pushing requires an explicit button, shows the exact
profile that would be sent plus a bounds check, and only sends after a second
explicit confirm — the same "print the diff, ask, then push" contract.

There is no login, so every POST and every /api/ read is checked for where it came
from: see `refusal`.

After a shot the page asks one question, better, same or worse than the last
one; rating and notes are under "More".

The page has a coffee library (reuse a previously-searched bean by name). It is
English only, but names render with dir="auto" so Hebrew displays correctly.
"""

import ipaddress
import json
import logging
import os
import pathlib
import threading
import time
import urllib.parse
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from advisor import (calibrate, capture, card, clock, coffee_input, diagnose, engine, jsonfile,
                     machine, power, prefs, preview, shots, store, sync, vision)

# Reject decoded request bodies larger than this (base64 image uploads).
_MAX_BODY_BYTES = 12 * 1024 * 1024

log = logging.getLogger(__name__)

# Bricolage Grotesque, subset to Latin (OFL, see assets/OFL.txt).
_FONT = pathlib.Path(__file__).resolve().parent / "assets" / "bricolage.woff2"

_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="dark">
<meta name="theme-color" content="#120d0a">
<title>Gaggiuino</title>
<link rel="icon" href="data:,">
<style>
  @font-face { font-family:BG; src:url(/font.woff2) format("woff2"); font-weight:600 800; font-display:swap; }
  :root {
    --bg:#120d0a; --panel:#241a14; --raised:#3a2a20; --line:#3a2a20; --ink:#fbeedd; --muted:#b59f92;
    --accent:#d0a07c; --fill:#785441; --ring:#9a6a48; --track:#33251c; --dot:#e0b05c;
    --good:#8fbf8a; --warn:#e0b05c; --bad:#ee7d6c;
    --head:BG,-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { background:var(--bg); }
  body { margin:0; color:var(--ink); font:16px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }
  .wrap { max-width:430px; margin:0 auto;
    padding:calc(env(safe-area-inset-top) + 18px) calc(env(safe-area-inset-right) + 20px)
            calc(env(safe-area-inset-bottom) + 104px) calc(env(safe-area-inset-left) + 20px); }
  .num { font-variant-numeric:tabular-nums; }
  h1, h2, h3, .btn, .vbtn, .pill, .big { font-family:var(--head); }
  h1 { margin:0; font-size:32px; font-weight:800; letter-spacing:-.02em; line-height:1.15; }
  button, input, select { font:inherit; color:inherit; }
  button { cursor:pointer; border:0; background:transparent; border-radius:14px; min-height:44px; min-width:44px; }
  input, select { width:100%; min-height:44px; padding:10px 12px; border:1px solid var(--line); border-radius:12px;
    background:var(--bg); color:var(--ink); font-size:16px; }
  input[type=checkbox] { min-height:0; }
  :focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
  input::placeholder { color:#998478; }
  a { color:var(--accent); }

  /* headings and the bottom tab bar */
  .head { display:flex; align-items:center; justify-content:space-between; gap:10px; min-height:44px; margin-bottom:10px; }
  .topbtn { padding:8px 15px; border-radius:99px; background:var(--panel); color:var(--accent); font-weight:600; }
  nav { position:fixed; z-index:50; left:max(16px, calc(50% - 199px)); right:max(16px, calc(50% - 199px));
    bottom:calc(env(safe-area-inset-bottom) + 12px); height:58px; border-radius:29px; background:#2e2119;
    display:flex; align-items:center; justify-content:space-around; }
  /* the page fades out under the bar and is solid down to the screen's edge */
  body::after { content:""; position:fixed; z-index:49; left:0; right:0; bottom:0; pointer-events:none;
    height:calc(env(safe-area-inset-bottom) + 100px); background:linear-gradient(transparent, var(--bg) 35%); }
  nav button { min-width:64px; color:var(--muted); font-weight:600; font-size:14px; }
  nav button[aria-current="page"] { color:var(--accent); }

  /* the ring: one shot, thicker where the pressure was higher */
  .ringbox { position:relative; display:grid; place-items:center; margin:6px 0 4px; }
  .ringbox > svg { width:min(320px, 100%, 42vh); height:auto; overflow:visible; }
  .mid { position:absolute; text-align:center; display:flex; flex-direction:column; gap:2px;
    color:#d9c6b6; max-width:62%; }
  /* a long profile name stays inside the ring: two lines, then an ellipsis */
  .mid .pn { display:-webkit-box; -webkit-box-orient:vertical; -webkit-line-clamp:2; overflow:hidden;
    overflow-wrap:anywhere; align-self:center; max-width:min(150px, 19.5vh); }
  .big { font-size:60px; line-height:1; font-weight:800; color:var(--ink); }
  .big small { font-size:26px; }

  /* machine status strip */
  .status { display:flex; align-items:center; gap:10px; flex-wrap:wrap; min-height:44px; }
  .dot { width:8px; height:8px; border-radius:50%; background:var(--muted); flex:none; }
  .dot.on { background:var(--good); } .dot.hot { background:var(--dot); } .dot.off { background:#5a473b; }
  .status .lbl { color:var(--muted); font-size:14px; }
  .status .temp { font-size:16px; font-weight:700; }
  .pill { padding:8px 15px; border-radius:99px; background:var(--panel); color:var(--accent); font-weight:600; }
  .status .pill { margin-inline-start:auto; }
  .pill:disabled { opacity:.45; cursor:default; }

  /* Today: the ring, then the cards under it */
  .heroNote { text-align:center; color:var(--muted); font-size:14px; margin:0 0 14px; }
  .lab { color:var(--muted); font-size:14px; }
  .bean { display:flex; align-items:center; gap:4px 8px; flex-wrap:wrap; color:var(--muted); font-size:14px; }
  .bean b { color:var(--ink); }
  .bean button { color:var(--accent); margin-inline-start:auto; }
  #beanMachine { flex-basis:100%; }
  #beanMachine:empty { display:none; }
  .filed { display:flex; align-items:center; justify-content:space-between; gap:10px; }

  /* while a shot runs */
  body:not(.live) #liveBar, body:not(.live) #liveCards { display:none; }
  body.live #todayHead, body.live #heroNote, body.live #lastShot, body.live #beanCard,
  body.live[data-view="shot"] nav, body.live[data-view="shot"]::after { display:none; }
  body.live #v-shot { display:flex; flex-direction:column; }
  body.live #statusRow { order:1; }
  #liveBar .pill:first-child { color:var(--ink); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .two { display:flex; gap:10px; }
  .two > * { flex:1; min-width:0; }
  .val { display:flex; justify-content:space-between; align-items:baseline; font-family:var(--head); }
  .val b { font-size:36px; font-weight:800; }

  /* sections and cards */
  h2.sec { font-size:18px; margin:22px 2px 10px; }
  .panel, .card { background:var(--panel); border-radius:18px; padding:14px 16px; }
  .card { margin-bottom:10px; }

  /* push overrides */
  .ovr { display:flex; gap:8px; margin:10px 0 4px; align-items:flex-end; }
  .ovrf { flex:1; }
  .ovrf label { display:block; color:var(--muted); font-size:12px; text-transform:uppercase;
    letter-spacing:.07em; margin-bottom:4px; }
  .ovrf input { width:100%; }
  .ovrf .was { display:block; color:var(--muted); font-size:11px; margin-top:3px; min-height:14px; }
  .ovrf input.changed { border-color:var(--accent); color:var(--accent); }
  .ovrRemember { display:flex; align-items:center; min-height:44px; color:var(--muted); font-size:12px; }
  .ovrRemember input { width:auto; margin-inline-end:6px; }

  /* profile comparison */
  .simcard { background:var(--panel); border:1px solid transparent; border-radius:18px;
    padding:14px; margin-bottom:10px; }
  .simcard.out { opacity:.55; }
  .simcard summary { display:block; min-height:44px; cursor:pointer; list-style:none; }
  .simcard summary::-webkit-details-marker { display:none; }
  .simcard .one { display:-webkit-box; -webkit-line-clamp:1; -webkit-box-orient:vertical; overflow:hidden;
    color:var(--muted); font-size:14px; margin-top:3px; }
  .simcard[open] .one { display:none; }
  .simcard > svg { margin-top:12px; }
  .simcard .hd { display:flex; justify-content:space-between; align-items:baseline; gap:10px; }
  .simcard .nm { font-size:14px; font-weight:600; }
  .simcard .sc { font-variant-numeric:tabular-nums; font-size:16px; font-weight:700; color:var(--accent); }
  .simcard .src { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.07em; }
  .simcard .desc { color:var(--muted); font-size:12px; line-height:1.5; margin-top:7px; }
  .simcard ul { margin:6px 0 0; padding-inline-start:16px; }
  .simcard li { font-size:12px; line-height:1.5; }
  .simcard li.good { color:var(--good); }
  .simcard li.bad { color:var(--muted); }
  .simcard .exits { color:var(--muted); font-size:11px; margin-top:5px; line-height:1.45; }
  .simcard .real { border-top:1px solid var(--line); margin-top:9px; padding-top:8px;
    font-size:12px; color:var(--ink); }
  .simcard .real b { color:var(--accent); }
  .simcard .twin { color:var(--muted); font-size:11px; margin-top:3px; }
  .simcard li.tst { color:var(--ink); }
  .simcard li.tst .bc { color:var(--muted); font-size:11px; }
  .simcard.isref { border-color:var(--accent); }

  /* machine profiles */
  .fam { border-top:1px solid var(--line); padding:9px 0; }
  .fam:first-child { border-top:0; }
  .fam .base { font-size:13px; font-weight:600; }
  .fam .ver { display:flex; justify-content:space-between; gap:10px;
    font-size:12px; color:var(--muted); margin-top:4px; }
  .fam .ver .nm { color:var(--ink); }
  .fam .sel { color:var(--accent); font-size:11px; }
  .fam .vdiff { color:var(--muted); font-size:11px; margin:2px 0 0 10px; line-height:1.45; }
  .fam .dupe { color:var(--bad); font-size:11px; margin-top:3px; }

  /* calibration */
  .coef { border-top:1px solid var(--line); padding:8px 0; }
  .coef:first-child { border-top:0; }
  .coef .k { display:flex; justify-content:space-between; gap:10px; font-size:13px; }
  .coef .k b { font-weight:600; }
  .coef .k .n { font-variant-numeric:tabular-nums; }
  .coef .why { color:var(--muted); font-size:11px; margin-top:3px; line-height:1.45; }
  .coef.moved .k .n { color:var(--accent); }
  .coefgrp { color:var(--muted); font-size:11px; text-transform:uppercase;
    letter-spacing:.09em; margin:12px 0 4px; }

  /* rating */
  .vrow { display:flex; gap:8px; margin-bottom:10px; }
  .vbtn { flex:1; min-height:48px; background:var(--raised); font-weight:700; }
  .vbtn[aria-pressed="true"] { background:var(--fill); box-shadow:inset 0 0 0 2px var(--accent); }
  .vbtn:disabled { opacity:.45; cursor:default; }
  .grindrow { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .grindrow input.grind { width:130px; }
  .gsave { min-height:44px; }
  .more { margin-top:4px; }
  .more summary { line-height:44px; cursor:pointer; color:var(--muted); font-weight:600; font-size:13px; }
  .stars { display:flex; gap:7px; }
  .star { width:44px; height:44px; background:var(--raised); color:var(--muted); font-weight:700; }
  .star.on { background:var(--fill); color:var(--ink); }
  .actrow { display:flex; gap:8px; margin-top:12px; flex-wrap:wrap; }
  .rrow { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }
  .card > .rrow:first-child { margin-top:0; }
  .taste summary { display:flex; justify-content:space-between; align-items:center; min-height:44px;
    cursor:pointer; list-style:none; }
  .taste summary::-webkit-details-marker { display:none; }
  .taste summary em { font-style:normal; color:var(--accent); }
  .verdict + .taste { border-top:1px solid var(--line); margin-top:10px; }
  .card > .more, details.more.card { padding-block:0; margin-top:0; }
  details.more.card[open] { padding-bottom:14px; }
  .rrow input.notes { flex:1; min-width:150px; }
  .rrow input.yield { max-width:86px; }
  .profrow { display:flex; gap:8px; align-items:center; margin-top:10px; }
  .profrow select { flex:1; min-width:0; }
  .profrow .lbl { color:var(--muted); font-size:12px; white-space:nowrap; }
  .btn { padding:11px 18px; border-radius:16px; background:var(--raised); color:var(--ink); font-weight:700; }
  .btn.primary { background:var(--fill); }
  .btn.primary:disabled { opacity:.45; cursor:default; }

  /* verdict */
  .verdict h3 { margin:2px 0 8px; font-size:19px; font-weight:700; }
  .verdict li { color:var(--muted); font-size:14px; margin:3px 0; list-style:none; }
  .verdict ul { margin:0; padding:0; }
  .verdict .then { color:var(--muted); font-size:13px; margin-top:8px; font-style:italic; }
  .conf { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.08em; }

  /* shot rows, a card per day */
  .list { padding:2px 14px; }
  .row1 { display:flex; align-items:center; gap:12px; width:100%; padding:8px 0; border-radius:0;
    border-top:1px solid var(--line); text-align:start; }
  .row1:first-child { border-top:0; }
  .row1 > svg { flex:none; }
  .row1 .txt { flex:1; min-width:0; display:flex; flex-direction:column; }
  .row1 .txt b { font-family:var(--head); }
  .row1 .txt span { color:var(--muted); font-size:14px; }
  .row1 .ch { color:var(--muted); font-size:22px; flex:none; transition:transform .15s; }
  .row1[aria-expanded="true"] .ch { transform:rotate(90deg); }
  .detail { padding:4px 0 8px; }
  .detail .card, .detail .chart:not(:empty) { background:#2e2119; }
  /* coffees: label and value rows, and a bag being checked */
  .kv { display:flex; align-items:center; justify-content:space-between; gap:14px; min-height:44px;
    padding:8px 0; border-top:1px solid var(--line); }
  .kv:first-child { border-top:0; }
  .kv > span:last-child { color:var(--accent); text-align:end; }
  label.kv > span:last-child { text-align:start; }
  label.kv { flex-direction:column; align-items:stretch; gap:6px; }
  button.row1 .txt { padding:4px 0; }
  .row1 .txt [dir] { text-align:left; }   /* a Hebrew name lines up with its row */
  .bag { margin-bottom:22px; }
  .bag h2 { margin:0 0 10px; font-size:26px; }
  .bag .note { color:var(--warn); font-size:13px; margin-bottom:8px; }
  #scanRing .mid b { font:700 20px/1.25 var(--head); color:var(--ink); }
  #scanRing:empty { display:none; }
  body[data-view="scan"] nav, body[data-view="scan"]::after { display:none; }
  .flags { color:var(--warn); font-size:12.5px; margin-bottom:8px; }

  .chart:not(:empty) { background:var(--panel); border-radius:18px; padding:8px 10px 10px; margin:10px 0; }
  .simcard .chart:not(:empty), .simcard > svg { background:none; padding:0; }
  .chart svg { width:100%; height:auto; display:block; }
  /* Uniform scaling now: the chart used to be stretched to a fixed height, which
     would stretch the axis labels with it. A slightly shorter chart with legible
     numbers beats a taller one with squashed ones. */
  .ax { fill:var(--muted); font-size:13.5px; font-variant-numeric:tabular-nums; }
  .legend { display:flex; gap:4px 14px; font-size:12px; color:var(--muted); margin-top:4px; flex-wrap:wrap; }
  .legend i { display:inline-block; width:10px; height:2px; vertical-align:middle; margin-inline-end:5px; }
  .legend b { font-weight:600; font-variant-numeric:tabular-nums; color:var(--ink); }

  .muted { color:var(--muted); font-size:13px; }
  .err { color:var(--bad); }
  .banner { border:1px solid var(--line); border-radius:10px; padding:10px 12px; font-size:13px; margin-top:10px; }
  .banner.bad { border-color:var(--bad); color:var(--bad); }
  .banner.warn { border-color:var(--warn); color:var(--warn); }

  .bigbtn { display:block; width:100%; margin-top:10px; padding:15px; background:var(--panel);
    border-radius:16px; font-weight:700; font-family:var(--head); }

  /* coffee form */
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:12px; }
  .f { margin-bottom:12px; }
  .f label { display:block; font-size:12px; font-weight:600; color:var(--muted); margin-bottom:5px; }
  .tabs { display:flex; gap:6px; margin:0 0 14px; border-bottom:1px solid var(--line); }
  .tab { background:none; border:0; border-radius:0; border-bottom:2px solid transparent; color:var(--muted);
         font:inherit; font-size:13px; font-weight:600; padding:7px 10px; cursor:pointer; }
  .tab.on { color:var(--ink); border-bottom-color:var(--accent); }
  .ph { display:grid; grid-template-columns:82px 1fr; gap:4px 10px; padding:9px 0;
        border-bottom:1px solid var(--line); font-size:13px; }
  .ph b { font-weight:600; }
  .ph .phwhy { grid-column:2; color:var(--muted); font-size:12px; line-height:1.5; }
  .warnbox { border:1px solid var(--line); border-left:3px solid var(--warn, #c9922e);
             padding:9px 11px; margin:14px 0 0; font-size:12.5px; color:var(--muted);
             line-height:1.55; border-radius:0 5px 5px 0; }
  .f.chk { display:flex; align-items:flex-end; }
  .f.chk label { display:flex; align-items:center; gap:7px; min-height:44px; margin:0; cursor:pointer; }
  .f.chk input { width:auto; margin:0; }
  @keyframes flash { from { border-color:var(--accent); } to { border-color:var(--line); } }
  .filled { animation:flash 1.2s ease-out; }
  .chips { display:flex; gap:7px; flex-wrap:wrap; margin:12px 0; }
  .chip { background:var(--bg); border:1px solid var(--line); border-radius:999px; padding:5px 12px; font-size:13px; }
  .alt { border-top:1px solid var(--line); padding-top:11px; margin-top:11px; }
  .alt b { display:block; font-size:14px; }
  .alt .why { color:var(--muted); font-size:13px; }

  /* machine: genuinely full screen */
  #machine { position:fixed; inset:0; background:var(--bg); z-index:60; display:none; }
  #machine.on { display:block; }
  #machine iframe { width:100%; height:100%; border:0; display:block; }
  #machineBack { position:fixed; top:calc(env(safe-area-inset-top) + 10px); inset-inline-start:10px;
    z-index:61; background:rgba(18,13,10,.92); border:1px solid var(--line); color:var(--ink);
    padding:8px 14px; font-size:13px; font-weight:600; backdrop-filter:blur(6px); }
  #machineOff { padding:calc(env(safe-area-inset-top) + 66px) 24px 24px; }   /* clear of "back" */

  /* sheets */
  .sheet { position:fixed; inset:0; background:rgba(0,0,0,.6); z-index:70; display:none;
    align-items:flex-end; justify-content:center; }
  .sheet.on { display:flex; }
  .sheet > div { background:var(--panel); border-radius:22px 22px 0 0;
    padding:20px 20px calc(env(safe-area-inset-bottom) + 20px); width:100%; max-width:430px;
    max-height:88vh; overflow:auto; }
  .sheet h3 { margin:0 0 4px; font-size:17px; }
  #modalChanges { margin:0 0 10px; padding-inline-start:18px; text-align:left; }
  #modalChanges:empty { display:none; }
  #pushNums { font-size:20px; font-weight:700; }
  #pushNums div { margin:2px 0; }
  pre { background:var(--bg); border:1px solid var(--line); border-radius:10px; padding:11px;
    overflow:auto; font-size:11.5px; max-height:230px; margin:10px 0; }
  @media (prefers-reduced-motion:reduce) {
    * { animation:none !important; transition:none !important; scroll-behavior:auto !important; }
  }
</style>
</head>
<body>

<!-- ─────────── TODAY ─────────── -->
<div class="wrap" id="v-shot">
  <div class="head" id="todayHead"><h1 id="todayTitle">Today's shot</h1></div>
  <div class="head" id="liveBar">
    <span class="pill" id="liveCoffee" dir="auto"></span><span class="pill num" id="liveTemp"></span>
  </div>

  <div class="status" id="statusRow">
    <span class="dot off" id="dot"></span>
    <span class="temp num" id="temp">—</span>
    <span class="lbl" id="statusLbl">connecting…</span>
    <button class="pill" id="powerBtn" style="display:none"></button>
  </div>
  <div id="warnBox"></div>

  <div class="ringbox" id="hero"></div>
  <div class="heroNote" id="heroNote" dir="auto"></div>
  <div class="two" id="liveCards">
    <div class="card"><div class="lab">Pressure</div>
      <div class="val num"><b id="livePressure">—</b><span>bar</span></div></div>
    <div class="card"><div class="lab">In the cup</div>
      <div class="val num"><b id="liveGrams">—</b><span>g</span></div></div>
  </div>

  <div id="lastShot"></div>

  <div class="card bean" id="beanCard">
    <span>Brewing</span>
    <b id="beanName" dir="auto">No coffee selected</b>
    <span id="beanProfile" dir="auto"></span>
    <button id="changeBean">change</button>
    <span id="beanMachine" role="status" dir="auto"></span>
  </div>
</div>

<!-- ─────────── SHOTS ─────────── -->
<div class="wrap" id="v-shots" style="display:none">
  <div class="head"><h1>Shots</h1></div>
  <div id="shotList"><div class="muted">No shots recorded yet.</div></div>
  <button class="bigbtn" id="olderBtn" style="display:none">Show older</button>
</div>

<!-- ─────────── COFFEE (recommender) ─────────── -->
<div class="wrap" id="v-sim" style="display:none">
  <div class="head"><button class="topbtn" id="backFromSim">‹ Back</button></div>
  <h1 style="margin-bottom:14px">Compare</h1>
  <div class="f"><label for="simSel">Which bean?</label>
    <select id="simSel"><option value="">— pick a saved coffee —</option></select>
  </div>
  <div class="f" id="simRefWrap" style="display:none"><label for="simRef">Compared against</label>
    <select id="simRef"></select>
  </div>
  <details class="more" style="margin-bottom:8px"><summary>How to read this</summary>
  <div class="muted">
    Every profile is described as a <b>difference from the one above</b> — same bean, same
    grind, same dose. These are directions, not promises: your grind moves the cup further
    than any of them. The curves are what each profile <b>commands</b>; phase lengths are
    ceilings and most end early on the conditions marked under them.
  </div></details>
  <div id="simList"></div>
</div>

<div class="wrap" id="v-coffee" style="display:none">
  <div class="head"><h1>Coffees</h1><button class="topbtn" id="addBtn">+ Add</button></div>
  <div id="coffeeList"></div>
  <h2 class="sec">Add coffees</h2>
  <div class="card list" id="addRows">
    <button class="row1" id="addOne"><span class="txt">Photograph a bag</span><span class="ch" aria-hidden="true">›</span></button>
    <button class="row1" id="addMany"><span class="txt">Choose several photos</span><span class="ch" aria-hidden="true">›</span></button>
    <button class="row1" id="addType"><span class="txt">Type it in</span><span class="ch" aria-hidden="true">›</span></button>
  </div>
  <div class="muted" id="scanHelp"></div>
  <input id="scanOne" type="file" accept="image/*" capture="environment" hidden>
  <input id="scanMany" type="file" accept="image/*" multiple hidden>
</div>

<!-- one coffee -->
<div class="wrap" id="v-bean" style="display:none">
  <div class="head"><button class="topbtn" id="beanBack">‹ Coffees</button><button class="topbtn" id="beanEdit">Edit</button></div>
  <div class="lab" id="beanRoaster" dir="auto"></div>
  <h1 id="beanTitle" dir="auto"></h1>
  <div class="flags" id="beanNote" role="status"></div>
  <div class="card list" id="beanFacts" style="margin-top:12px"></div>
  <h2 class="sec">Best profile for it</h2>
  <div id="result"></div>
  <button class="bigbtn" id="beanDelete" style="color:var(--bad)">Delete this coffee</button>
</div>

<!-- type it in, or edit -->
<div class="wrap" id="v-form" style="display:none">
  <div class="head"><button class="topbtn" id="formBack">‹ Back</button></div>
  <h1 id="formTitle" style="margin-bottom:6px">Type it in</h1>
  <div class="muted" id="formHint" style="margin-bottom:12px"></div>
  <form id="form">
    <div class="f">
      <label for="roastLevel">Roast level *</label>
      <select id="roastLevel" required>
        <option value="">Choose…</option>
        <option value="light">light</option>
        <option value="medium-light">medium-light</option>
        <option value="medium">medium</option>
        <option value="medium-dark">medium-dark</option>
        <option value="dark">dark</option>
      </select>
    </div>
    <div class="grid2">
      <div class="f"><label for="name">Name *</label><input id="name" dir="auto" autocomplete="off" required></div>
      <div class="f"><label for="roaster">Roaster</label><input id="roaster" dir="auto" autocomplete="off"></div>
      <div class="f"><label for="process">Process</label>
        <select id="process"><option value="">—</option><option>washed</option><option>natural</option>
        <option>honey</option><option>anaerobic</option><option>other</option></select></div>
      <div class="f"><label for="roastDate">Roast date (DD-MM)</label><input id="roastDate" dir="auto" placeholder="13-08" autocomplete="off"></div>
      <div class="f"><label for="area">Origin</label><input id="area" dir="auto" placeholder="Yirgacheffe, Ethiopia" autocomplete="off"></div>
      <div class="f"><label for="variety">Variety</label><input id="variety" dir="auto" placeholder="Geisha" autocomplete="off"></div>
      <div class="f"><label for="altitude">Altitude (m)</label><input id="altitude" dir="auto" placeholder="1800 or 1500-1800" autocomplete="off"></div>
      <div class="f"><label for="notes">Tasting notes</label><input id="notes" dir="auto" placeholder="floral, honey, lemon" autocomplete="off"></div>
      <div class="f"><label for="robusta">Robusta %</label><input id="robusta" dir="auto" placeholder="0" autocomplete="off"></div>
      <div class="f chk"><label><input type="checkbox" id="isBlend"> It's a blend</label></div>
    </div>
    <div class="err" id="formErr" role="alert" style="margin-bottom:10px"></div>
    <button class="btn primary" type="submit" style="width:100%">Save coffee</button>
  </form>
</div>

<!-- photos being read, then checked -->
<div class="wrap" id="v-scan" style="display:none">
  <div class="head"><button class="topbtn" id="scanCancel">Cancel</button><span class="pill num" id="scanCount"></span></div>
  <div class="ringbox" id="scanRing"></div>
  <div id="bags"></div>
</div>

<!-- ─────────── MACHINE ─────────── -->
<div class="wrap" id="v-machine" style="display:none">
  <div class="head"><h1>Machine</h1></div>
  <div class="card">
    <div class="status"><span class="dot off" id="mDot"></span><span class="temp num" id="mTemp">—</span>
      <span class="lbl" id="mStatus">connecting…</span>
      <button class="pill" id="mPower" style="display:none"></button></div>
    <div class="muted" id="plugInfo">—</div>
  </div>
  <div class="card">
    <div class="f" style="margin:0"><label for="machineHost">Machine address</label>
      <div style="display:flex; gap:8px">
        <input id="machineHost" dir="ltr" placeholder="gaggiuino.local">
        <button class="btn" id="machineHostBtn">Save</button>
      </div>
      <div class="muted" style="margin-top:6px" id="hostHint"></div>
    </div>
  </div>
  <h2 class="sec">Your preferences</h2>
  <div class="card">
    <div class="muted" style="margin-bottom:8px">
      Applied to every recommendation, before the 88–96°C limit. A number pinned to a
      specific bean beats these.
    </div>
    <div class="ovr">
      <div class="ovrf"><label for="prefTemp">Temperature °C</label>
        <input id="prefTemp" type="number" step="0.5" inputmode="decimal"></div>
      <div class="ovrf"><label for="prefRatio">Ratio</label>
        <input id="prefRatio" type="number" step="0.05" inputmode="decimal"></div>
    </div>
    <div id="prefSummary" class="muted" style="font-size:11px; margin-top:6px"></div>
    <div style="display:flex; gap:8px; margin-top:8px">
      <button class="btn" id="prefSave">Save</button>
      <button class="btn" id="prefReset">Clear</button>
    </div>
  </div>
  <h2 class="sec">What your shots taught it</h2>
  <div class="card">
    <div id="calibBody" class="muted">—</div>
    <div style="display:flex; gap:8px; margin-top:10px">
      <button class="btn" id="calibToggle">—</button>
      <button class="btn" id="calibRefresh">Recompute</button>
    </div>
  </div>
  <h2 class="sec">On the machine</h2>
  <div id="machinePanel" class="muted">—</div>
  <button class="bigbtn" id="machineBtn">Open the machine's screen</button>
</div>

<nav aria-label="Sections">
  <button data-tab="shot">Today</button>
  <button data-tab="shots">Shots</button>
  <button data-tab="coffee">Coffees</button>
  <button data-tab="machine">Machine</button>
</nav>

<!-- ─────────── the machine's own screen (full screen) ─────────── -->
<div id="machine">
  <button id="machineBack">← back</button>
  <iframe id="machineFrame" title="Gaggiuino"></iframe>
  <div id="machineOff" style="display:none"></div>
</div>

<!-- ─────────── sheets ─────────── -->
<div class="sheet" id="beanSheet"><div role="dialog" aria-modal="true" aria-labelledby="beanSheetTitle" tabindex="-1">
  <h3 id="beanSheetTitle">Which coffee are you brewing?</h3>
  <div class="muted" style="margin-bottom:14px">Shots get filed against this.</div>
  <select id="activeSel" aria-label="Coffee"><option value="">— none —</option></select>
  <div style="display:flex; gap:8px; margin-top:14px">
    <button class="btn primary" id="activeSetBtn" style="flex:1">Set</button>
    <button class="btn" id="beanClose">Cancel</button>
  </div>
</div></div>

<div class="sheet" id="pushSheet"><div role="dialog" aria-modal="true" aria-labelledby="pushSheetTitle" tabindex="-1">
  <h3 id="pushSheetTitle">Push to the machine?</h3>
  <p id="pushNums" dir="ltr"></p>
  <p id="modalWillDo"></p>
  <ul id="modalChanges" dir="ltr"></ul>
  <p id="modalBounds" role="status"></p>
  <label class="ovrRemember"><input type="checkbox" id="ovrRemember">
    Remember these for this bean</label>
  <div class="err" id="ovrErr"></div>
  <div style="display:flex; flex-direction:column; gap:8px">
    <button class="btn primary" id="modalConfirm">Confirm push</button>
    <button class="btn" id="modalCancel">Cancel</button>
  </div>
  <details class="more" id="ovrFold"><summary>Change the numbers</summary>
  <div class="ovr">
    <div class="ovrf"><label for="ovrTemp">Temperature °C</label>
      <input id="ovrTemp" type="number" step="0.5" inputmode="decimal">
      <span class="was" id="wasTemp"></span></div>
    <div class="ovrf"><label for="ovrRatio">Ratio 1:</label>
      <input id="ovrRatio" type="number" step="0.05" inputmode="decimal">
      <span class="was" id="wasRatio"></span></div>
    <div class="ovrf"><label for="ovrDose">Dose g</label>
      <input id="ovrDose" type="number" step="0.1" inputmode="decimal">
      <span class="was" id="wasDose"></span></div>
  </div>
  </details>
  <details class="more"><summary>Raw JSON</summary><pre id="modalProfile" dir="ltr"></pre></details>
  <div id="modalResult"></div>
</div></div>

<script>
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let lastShots = [], older = [], noOlder = false, shotSig = null;
let savedCoffees = [], lastRec = null, lastSavedId = null,
    lastCoffeeName = "", lastCoffeeRoaster = "", pending = null,
    machineHost = null, frameLoaded = false, expanded = null, latestShot = null;

// ── views ───────────────────────────────────────────────────────────────
const VIEWS = ["shot", "shots", "coffee", "bean", "form", "scan", "sim", "machine"];
// Screens reached from a tab. They share one history entry, so the phone's back
// button goes up a screen instead of leaving.
const SUB = ["bean", "form", "scan", "sim"];
let formFor = {kind: "new"}, simFrom = "coffee", bags = [];
const unsavedBags = () => bags.some(b => b.status !== "saved");
const parentView = v => v === "sim" ? simFrom
  : v !== "form" ? "coffee"
  : formFor.kind === "bag" ? "scan" : formFor.kind === "edit" ? "bean" : "coffee";

function showView(v) {
  const from = document.body.dataset.view;
  const reviewing = from === "scan" || (from === "form" && formFor.kind === "bag");
  if (reviewing && v !== "scan" && !(v === "form" && formFor.kind === "bag")) {
    if (unsavedBags() && !confirm("Leave without saving these bags?")) return false;
    bags = [];
  }
  for (const n of VIEWS) $("v-" + n).style.display = n === v ? "" : "none";
  const tab = SUB.includes(v) ? "coffee" : v;
  document.querySelectorAll("nav button").forEach(b => {
    if (b.dataset.tab === tab) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
  document.body.dataset.view = v;
  // Today and Shots can show the same shot: redraw, so both have what was typed.
  if (lastShots.length) { shotSig = null; renderShots(lastShots); }
  if (v === "machine") { loadPrefs(); loadCalibration(); loadMachineProfiles(); }
  window.scrollTo(0, 0);
  if (SUB.includes(v)) { if (!history.state) history.pushState({sub: true}, ""); }
  else if (history.state && history.state.sub) history.back();
  try { localStorage.setItem("gpa-view", v); } catch (e) {}
}
function loadFrame() {
  if (frameLoaded || !machineHost) return;   // ~470KB bundle: only when asked for
  frameLoaded = true;
  $("machineFrame").src = `http://${machineHost}/`;
}

// A sheet takes focus while open and gives it back to what opened it.
let opener = null;
function layer(el, on) {
  el.classList.toggle("on", on);
  if (!el.matches(".sheet")) return;
  if (on) { opener = document.activeElement; el.firstElementChild.focus(); }
  else if (opener) { opener.focus(); opener = null; }
}

// Sheets and the machine's screen sit on top of a tab. Opening one adds a
// history entry, so the phone's back button closes it instead of leaving.
function sheet(id, on) {
  const el = $(id);
  if (el.classList.contains("on") === on) return;
  layer(el, on);
  if (on) history.pushState({layer: id}, "");
  else if (history.state && history.state.layer === id) history.back();
}
window.onpopstate = () => {
  const open = document.querySelectorAll(".sheet.on, #machine.on");
  if (open.length) { open.forEach(x => layer(x, false)); return; }
  const v = document.body.dataset.view;
  if (SUB.includes(v) && !history.state && showView(parentView(v)) === false)
    history.pushState({sub: true}, "");
};
window.onbeforeunload = e => { if (unsavedBags()) e.preventDefault(); };

document.querySelectorAll("nav button").forEach(b => b.onclick = () => showView(b.dataset.tab));
$("machineBtn").onclick    = () => { sheet("machine", true); loadFrame(); refresh(); };
$("machineBack").onclick   = () => sheet("machine", false);
$("backFromSim").onclick   = () => showView(simFrom);
$("changeBean").onclick    = () => { $("activeSel").value = activeCoffeeId || ""; sheet("beanSheet", true); };
$("beanClose").onclick     = () => sheet("beanSheet", false);
$("modalCancel").onclick   = () => sheet("pushSheet", false);
document.querySelectorAll(".sheet").forEach(s =>
  s.addEventListener("click", e => { if (e.target === s) sheet(s.id, false); }));

// ── the ring ────────────────────────────────────────────────────────────
// A shot drawn clockwise from the top with a small gap. It is thicker where the
// pressure was higher, 0 to 10 bar. With no readings it is a thin circle.
function ring(points, size, opts) {
  const o = opts || {}, small = size < 100;
  const R = size * (small ? .385 : .35);
  const wmin = size * (small ? .029 : .022), wmax = size * (small ? .125 : .084);
  const frac = o.frac == null ? 1 : Math.min(1, Math.max(0, o.frac));
  const p = (points || []).map(v => Math.min(10, Math.max(0, +v || 0)));
  const n = small ? 70 : 160, m = p.length;
  // Read between the points, so a jump from one to the next is a slope, not a corner.
  const raw = Array.from({length: n + 1}, (_, i) => {
    if (!m) return 0;
    const x = Math.min(m - 1, Math.max(0, i / n * m - .5)), k = Math.floor(x);
    return p[k] + (p[Math.min(m - 1, k + 1)] - p[k]) * (x - k);
  });
  const out = [], inn = [], half = Math.max(4, m ? Math.round(n / m) : 4);  // wider while there are few points
  for (let i = 0; i <= n; i++) {
    const near = raw.slice(Math.max(0, i - half), i + half + 1);
    const w = wmin + (wmax - wmin) * near.reduce((a, b) => a + b, 0) / near.length / 10;
    const a = (8 + 344 * frac * i / n - 90) * Math.PI / 180;
    out.push([(R + w / 2) * Math.cos(a), (R + w / 2) * Math.sin(a)]);
    inn.push([(R - w / 2) * Math.cos(a), (R - w / 2) * Math.sin(a)]);
  }
  const xy = q => `${q[0].toFixed(1)} ${q[1].toFixed(1)}`;
  let body = o.track ? `<circle r="${R}" fill="none" stroke="var(--track)" stroke-width="${size * .025}"/>` : "";
  if (frac > 0.005) {
    body += `<path d="M${out.concat(inn.slice().reverse()).map(xy).join(" L")}Z" fill="var(--ring)"/>`;
    for (const i of [0, n]) {
      const [a, b] = [out[i], inn[i]];
      body += `<circle cx="${((a[0] + b[0]) / 2).toFixed(1)}" cy="${((a[1] + b[1]) / 2).toFixed(1)}"
        r="${(Math.hypot(a[0] - b[0], a[1] - b[1]) / 2).toFixed(1)}" fill="var(--ring)"/>`;
    }
  }
  if (o.dots)
    body += [[62, -138, 7], [98, -118, 5], [126, -88, 7.5], [144, -50, 5.5]].map(([x, y, r]) =>
      `<circle cx="${x * size / 320}" cy="${y * size / 320}" r="${r * size / 320}" fill="var(--dot)"/>`).join("");
  return `<svg width="${size}" height="${size}" viewBox="${-size / 2} ${-size / 2} ${size} ${size}"
    aria-hidden="true">${body}</svg>`;
}

// ── compare every profile against one bean ──────────────────────────────
// The curves are what each profile *commands*. Nothing here predicts the shot —
// the puck decides that — so the only measured numbers on a card come from the
// shot log, and they are labelled as such.
function fillSimPicker() {
  const sel = $("simSel"), had = sel.value;
  sel.innerHTML = `<option value="">— pick a saved coffee —</option>` +
    savedCoffees.map(c => `<option value="${esc(c.id || c.file)}">${esc(coffeeLabel(c))}</option>`).join("");
  if (had) sel.value = had;
}

function simCard(c) {
  const out = c.excluded;
  const chart = (!out && c.curve && c.curve.t.length > 1)
    ? shotChart(c.curve, {compact: true, commanded: true}) : "";
  const exits = (c.curve && c.curve.exits.length)
    ? `<div class="exits">${c.curve.exits.map(e =>
        esc(`${e.atSeconds}s: ${e.text}`)).join("<br>")}` +
      (c.curve.openEnded ? "<br>the last phase runs until the shot's stop condition" : "") + `</div>`
    : "";
  const good = (c.strengths || []).map(x => `<li class="good">${esc(x)}</li>`).join("");
  const bad  = (c.weaknesses || []).map(x => `<li class="bad">${esc(x)}</li>`).join("");
  const h = c.history;
  const real = h ? `<div class="real">You've pulled this ${h.shots} time${h.shots > 1 ? "s" : ""} on this bean —
      last one <b>${h.durationSeconds != null ? h.durationSeconds.toFixed(0) + "s" : "—"}</b>
      ${h.yieldGrams ? "for <b>" + h.yieldGrams.toFixed(0) + "g</b>" : ""}
      ${h.bestRating ? "· best rating " + h.bestRating + "/5" : ""}</div>` : "";
  const twin = c.sameShotAs ? `<div class="twin">Same shot as ${esc(c.sameShotAs)} — different settings baked in.</div>`
             : (c.alsoKnownAs || []).length ? `<div class="twin">Also on the machine as ${esc(c.alsoKnownAs.join(", "))}.</div>` : "";

  const t = c.taste || {};
  const isRef = t.isReference;
  const tasteBlock = !isRef && t.summary
      ? `<ul>${(t.differences || []).map(d =>
            `<li class="tst">${esc(d.text)}<span class="bc"> — ${esc(d.because)}</span></li>`).join("")}` +
        (t.forgiveness ? `<li class="tst">${esc(t.forgiveness)}</li>` : "") + `</ul>`
    : "";

  // One line each until tapped: the difference that matters most.
  const first = (t.differences || [])[0];
  const line = out ? `Not an option here: ${c.exclusionReason || ""}`
    : isRef ? "The others are compared with this one."
    : first ? cap(first.text) : "Much the same cup.";

  return `<details class="simcard${out ? " out" : ""}${isRef ? " isref" : ""}">
    <summary>
      <span class="hd"><span class="nm" dir="auto">${esc(c.name)}</span>
        <span class="sc">${out ? "—" : Math.round(c.score)}</span></span>
      <span class="one">${esc(line)}</span>
    </summary>
    <div class="src">${esc((c.sources || []).join(" · "))}</div>
    ${out ? "" : `${tasteBlock}${chart}${exits}<div class="desc">${esc(c.summary)}</div>
             <ul>${good}${bad}</ul>${twin}${real}`}
  </details>`;
}

async function loadSimulation(coffeeId, reference) {
  const box = $("simList");
  if (!coffeeId) {
    box.innerHTML = `<div class="muted">Pick a bean to compare against.</div>`;
    $("simRefWrap").style.display = "none";
    return;
  }
  box.innerHTML = `<div class="muted">Grading the library…</div>`;
  try {
    const res = await fetch("/api/simulate", {method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify({coffeeId, reference: reference || ""})});
    const d = await res.json();
    if (!res.ok) { box.innerHTML = `<div class="err">${esc(d.error || "Couldn't compare.")}</div>`; return; }

    // Any profile can be the yardstick — usually the one you're actually brewing.
    const opts = d.cards.filter(c => !c.excluded);
    $("simRef").innerHTML = opts.map(c =>
      `<option value="${esc(c.name)}"${c.name === d.reference ? " selected" : ""}>${esc(c.name)}</option>`).join("");
    $("simRefWrap").style.display = opts.length ? "" : "none";

    const usable = opts.length;
    box.innerHTML = `<div class="muted" style="margin-bottom:10px">${usable} profiles graded for
        <b>${esc(d.coffee.name || "this bean")}</b> (${esc(d.coffee.roastLevel)}), best fit first.</div>` +
      d.cards.map(simCard).join("");
  } catch (e) { box.innerHTML = `<div class="err">${esc(String(e))}</div>`; }
}
$("simSel").onchange = () => loadSimulation($("simSel").value, "");
$("simRef").onchange = () => loadSimulation($("simSel").value, $("simRef").value);

// ── what's on the machine ───────────────────────────────────────────────
// The machine holds a flat list of names and no history. Two profiles for the
// same bag are indistinguishable once you've forgotten which was which, so this
// spells out what separates them.
function renderMachineProfiles(fams) {
  if (!fams.length) { $("machinePanel").textContent = "Nothing read from the machine."; return; }
  $("machinePanel").innerHTML = `<div class="panel">` + fams.map(f => {
    const vers = f.versions.map(v => `
      <div class="ver"><span class="nm" dir="auto">${esc(v.name)}</span>
        <span>${v.selected ? `<span class="sel">selected</span>` : ""} id ${v.id}</span></div>
      ${v.diff ? `<div class="vdiff">vs ${esc(v.diffFrom || "")}: ${esc(v.diff)}</div>` : ""}`).join("");
    const dupe = f.duplicate
      ? `<div class="dupe">⚠ two profiles share this name — run <code>recommend profiles --dedupe</code></div>` : "";
    return `<div class="fam"><div class="base" dir="auto">${esc(f.base)}</div>${vers}${dupe}</div>`;
  }).join("") + `</div>`;
}

async function loadMachineProfiles() {
  try {
    const d = await (await fetch("/api/machine-profiles")).json();
    renderMachineProfiles(d.families || []);
  } catch (e) { $("machinePanel").textContent = "Couldn't read the machine's profiles."; }
}

// ── standing preferences ────────────────────────────────────────────────
// Instructions, not evidence. Nothing here feeds the calibration below it — see
// prefs.py for why counting one preference twice is the failure being avoided.
function renderPrefs(p) {
  $("prefTemp").value = p.temperatureOffsetC || 0;
  $("prefRatio").value = p.ratioOffset || 0;
  let text = esc(p.summary || "");
  if ((p.supersedesCalibration || []).length)
    text += ` Your ${p.supersedesCalibration.join(" and ")} preference stands in for what your
             shots suggested, rather than adding to it.`;
  $("prefSummary").innerHTML = text;
}

async function loadPrefs() {
  try { renderPrefs(await (await fetch("/api/prefs")).json()); }
  catch (e) { $("prefSummary").textContent = "Couldn't read your preferences."; }
}

async function savePrefs(body) {
  try {
    renderPrefs(await (await fetch("/api/prefs", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json());
    loadCalibration();   // the panel below may have just been superseded
  } catch (e) { $("prefSummary").textContent = "Couldn't save that."; }
}

$("prefSave").onclick = () => savePrefs({
  temperatureOffsetC: parseFloat($("prefTemp").value) || 0,
  ratioOffset: parseFloat($("prefRatio").value) || 0, enabled: true});
$("prefReset").onclick = () => savePrefs({reset: true});

// ── calibration ─────────────────────────────────────────────────────────
// Read-only apart from the on/off switch: every number below is recomputed
// from the shot log, so there is nothing to edit and nothing to forget.
let calibOn = true;

function coefRow(label, e) {
  const moved = e.calibrated ? " moved" : "";
  const shifted = e.value === e.default ? "" : ` <span class="muted">(ships at ${e.default})</span>`;
  const why = [`${e.shots}/${e.minimumShots} shots`, e.observed, e.limit].filter(Boolean).join(" · ");
  return `<div class="coef${moved}"><div class="k"><b>${esc(label)}</b>` +
         `<span class="n">${e.value}${shifted}</span></div>` +
         `<div class="why">${esc(why)}</div></div>`;
}

function renderCalibration(c) {
  calibOn = !!c.enabled;
  $("calibToggle").textContent = calibOn ? "Use shipped values" : "Use my shots";
  const D = c.diagnose || {};
  let html = c.enabled
    ? `<div class="why" style="margin-bottom:6px">From ${c.shotsConsidered} usable shot(s). ` +
      `Every value is clamped near the one that ships; the 88–96°C limit sits above all of it.</div>`
    : `<div class="why" style="margin-bottom:6px">Off — these are the values the tool ships with.</div>`;
  html += `<div class="coefgrp">Diagnosis</div>`;
  html += coefRow("Fast, seconds", D.FALLBACK_FAST_SECONDS);
  html += coefRow("Slow, seconds", D.FALLBACK_SLOW_SECONDS);
  html += coefRow("Flow runs fast at", D.FLOW_FAST);
  html += coefRow("Flow undershoots at", D.FLOW_UNDERSHOOT);
  const roasts = Object.keys(c.roast || {}).sort();
  if (roasts.length) {
    html += `<div class="coefgrp">Recommendation</div>`;
    for (const r of roasts) {
      html += coefRow(`${r} · temperature °C`, c.roast[r].temperatureOffsetC);
      html += coefRow(`${r} · ratio`, c.roast[r].ratioOffset);
    }
  }
  const g = c.grinder || {};
  html += `<div class="coefgrp">Your grinder — reported only</div>`;
  html += `<div class="coef"><div class="why">` +
          (g.slopeGsPerStep === null || g.slopeGsPerStep === undefined
            ? esc(`${g.shots}/${g.minimumShots} shots · ${g.observed || ""}`)
            : esc(`${g.slopeGsPerStep > 0 ? "+" : ""}${g.slopeGsPerStep} g/s per step · ${g.observed}`)) +
          `</div></div>`;
  $("calibBody").innerHTML = html;
}

async function loadCalibration() {
  $("calibBody").textContent = "reading your shots…";
  try { renderCalibration(await (await fetch("/api/calibration")).json()); }
  catch (e) { $("calibBody").textContent = "Couldn't read the shot log."; }
}
$("calibRefresh").onclick = loadCalibration;
$("calibToggle").onclick = async () => {
  $("calibBody").textContent = "…";
  try {
    renderCalibration(await (await fetch("/api/calibration", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({enabled: !calibOn})
    })).json());
  } catch (e) { $("calibBody").textContent = "Couldn't save that."; }
};

// ── saved coffees ───────────────────────────────────────────────────────
const coffeeLabel = c => c.roaster ? `${c.name} · ${c.roaster}` : (c.name || c.id);
async function loadSaved() {
  try { savedCoffees = (await (await fetch("/api/coffees")).json()).coffees || []; }
  catch (e) { savedCoffees = []; }
  const opts = savedCoffees.map(c => `<option value="${esc(c.id)}">${esc(coffeeLabel(c))}</option>`).join("");
  const keep = $("activeSel").value;
  $("activeSel").innerHTML = `<option value="">— none —</option>` + opts;
  $("activeSel").value = keep;
  renderCoffees();
}

// ── the coffee list ─────────────────────────────────────────────────────
const cap = t => t ? t[0].toUpperCase() + t.slice(1) : "";

function coffeeRow(c) {
  return `<button class="row1" data-file="${esc(c.file)}"><span class="txt">
      <span dir="auto">${esc(c.roaster || "")}</span><b dir="auto">${esc(c.name || c.id)}</b>
      <span>${esc([cap(c.roastLevel), cap(c.process)].filter(Boolean).join(" · "))}</span></span>
    <span class="ch" aria-hidden="true">›</span></button>`;
}

function renderCoffees() {
  const active = savedCoffees.filter(c => c.id === activeCoffeeId);
  const rest = savedCoffees.filter(c => !active.includes(c));
  const group = (title, list) => list.length
    ? `<h2 class="sec">${title}</h2><div class="card list">${list.map(coffeeRow).join("")}</div>` : "";
  $("coffeeList").innerHTML = savedCoffees.length
    ? group("Brewing now", active) + group("All coffees", rest)
    : `<div class="muted">No coffees yet. Add your first bag below.</div>`;
  $("coffeeList").querySelectorAll("[data-file]").forEach(b => b.onclick = () =>
    openCoffee(savedCoffees.find(c => c.file === b.dataset.file)));
}
$("addBtn").onclick = () => $("addRows").scrollIntoView({block: "center", behavior: "smooth"});

// ── one coffee ──────────────────────────────────────────────────────────
let shown = null, asked = 0;    // the coffee on screen; late replies are dropped

const altitudeText = a => !a ? "" : a.min === a.max ? String(a.min) : `${a.min}-${a.max}`;

// A saved record as the form's fields. The roast date goes back as it was given.
function formFields(c) {
  return {name: c.name || "", roaster: c.roaster || "", roastLevel: c.roastLevel || "",
    process: c.process || "", variety: c.variety || "", area: (c.origin && c.origin.region) || "",
    altitude: altitudeText(c.altitudeMeters), notes: (c.flavorNotes || []).join(", "),
    robustaPercent: c.robustaPercent || "", isBlend: !!c.isBlend, roastDate: c.bagRoastDate || ""};
}

const factRows = rows => rows.filter(r => r[1]).map(([k, v]) =>
  `<div class="kv"><span>${esc(k)}</span><span dir="auto">${esc(v)}</span></div>`).join("");

function openCoffee(c) {
  if (!c) return;
  shown = c;
  $("beanNote").textContent = "";
  const o = c.origin || {}, d = c.daysSinceRoast;
  $("beanRoaster").textContent = c.roaster || "";
  $("beanTitle").textContent = c.name || c.id;
  $("beanFacts").innerHTML = factRows([
    ["Roast", cap(c.roastLevel)], ["Process", cap(c.process)],
    ["Roasted", !(d >= 0) ? "" : d === 0 ? "today" : d === 1 ? "1 day ago" : `${d} days ago`],
    ["Origin", [o.farm, o.region, o.country].filter(Boolean).join(", ")],
    ["Variety", c.variety], ["Altitude", c.altitudeMeters ? `${altitudeText(c.altitudeMeters)} m` : ""],
    ["Notes", (c.flavorNotes || []).join(", ")],
    ["Blend", c.isBlend ? "yes" : ""], ["Robusta", c.robustaPercent ? `${c.robustaPercent}%` : ""]]);
  showView("bean");
  recommendFor(c);
}

async function recommendFor(c) {
  const mine = ++asked;
  lastRec = null; lastSavedId = c.id || c.file;
  lastCoffeeName = c.name || ""; lastCoffeeRoaster = c.roaster || "";
  $("result").innerHTML = `<div class="muted">Finding the best profile…</div>`;
  const post = async (url, body) => {
    const res = await fetch(url, {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify(body)});
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Something went wrong.");
    return data;
  };
  try {
    const data = await post("/api/recommend", {coffeeId: c.file});
    // Only for the curve: without it the card is still complete.
    const sim = await post("/api/simulate", {coffeeId: c.id || c.file}).catch(() => null);
    if (mine !== asked) return;
    lastRec = data.recommendation;
    const card = sim && sim.cards.find(x => x.name === lastRec.recommendedProfile.name);
    renderRec(lastRec, card && card.curve);
  } catch (e) {
    if (mine === asked) $("result").innerHTML = `<div class="err">${esc(e.message)}</div>`;
  }
}

$("beanBack").onclick = () => showView("coffee");
$("beanDelete").onclick = async () => {
  if (!shown || !confirm(`Delete ${coffeeLabel(shown)}? Its shots stay in the list.`)) return;
  const j = await (await fetch("/api/coffees/delete", {method:"POST",
    headers:{"Content-Type":"application/json"}, body: JSON.stringify({id: shown.file})})).json();
  if (j.deleted === false) alert("Couldn't delete that coffee — it's no longer on disk.");
  await loadSaved();
  showView("coffee");
};

// ── type it in, or edit ─────────────────────────────────────────────────
const FORM_IDS = {name:"name", roaster:"roaster", roastLevel:"roastLevel", process:"process",
  variety:"variety", area:"area", altitude:"altitude", notes:"notes", robustaPercent:"robusta",
  roastDate:"roastDate"};

function openForm(target, fields) {
  formFor = target;
  const edit = target.kind === "edit";
  for (const [key, id] of Object.entries(FORM_IDS)) $(id).value = fields[key] ?? "";
  $("isBlend").checked = !!fields.isBlend;
  $("name").disabled = $("roaster").disabled = edit;
  $("formTitle").textContent = edit ? "Edit coffee" : target.kind === "bag" ? "Check the bag" : "Type it in";
  $("formHint").textContent = edit
    ? "Shots are filed under the name and roaster. To change them, delete and add again." : "";
  $("formErr").textContent = "";
  showView("form");
}
const formValues = () => ({
  ...Object.fromEntries(Object.entries(FORM_IDS).map(([key, id]) => [key, $(id).value])),
  isBlend: $("isBlend").checked});

async function saveCoffee(body) {
  try {
    const res = await fetch("/api/coffees/save", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)});
    const j = await res.json();
    return res.ok ? j : {error: j.error || "Couldn't save that."};
  } catch (e) { return {error: "Couldn't reach the app. Nothing was saved."}; }
}

$("form").addEventListener("submit", async e => {
  e.preventDefault();
  $("formErr").textContent = "";
  const target = formFor, values = formValues();
  const j = await saveCoffee(target.kind === "edit"
    ? {...values, replace: true, id: target.file} : values);
  if (j.error) { $("formErr").textContent = j.error; return; }
  await loadSaved();
  if (target.kind === "bag") {
    Object.assign(target.bag, {status: "saved", fields: values, existed: j.existed});
    showView("scan"); renderScan();
  } else {
    openCoffee(savedCoffees.find(c => c.file === j.id));
    if (target.kind === "new" && j.existed) $("beanNote").textContent = "Updated the coffee you already had.";
  }
});
$("addType").onclick = () => openForm({kind: "new"}, {});
$("beanEdit").onclick = () => openForm({kind: "edit", file: shown.file}, formFields(shown));
$("formBack").onclick = () => showView(parentView("form"));

let choice = 0;   // the machine can stall: only the last choice's reply is shown
async function setActiveCoffee(id, name, profName, profSource, needsPush) {
  if (!id) return;
  const mine = ++choice;
  sheet("beanSheet", false);
  $("beanMachine").textContent = "Switching the machine…";
  let d;
  try {
    d = await (await fetch("/api/active-coffee", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({coffeeId:id, coffeeName:name||"", profileName:profName||"", profileSource:profSource||""})})).json();
  } catch (e) { d = {error: "No answer from the app. Check which profile the machine is on."}; }
  if (mine !== choice) return;
  const m = d.machine || {message: d.error || ""};
  let said = m.message;
  if (m.status === "needsPush") {
    // Never over a sheet that is already open.
    if (needsPush && !document.querySelector(".sheet.on")) needsPush();
    else said += " Open it in Coffees and tap Push.";
  }
  $("beanMachine").textContent = said;
  refresh();
}
$("activeSetBtn").onclick = () => {
  const id = $("activeSel").value, c = savedCoffees.find(x => x.id === id);
  if (!c) return;
  const p = (lastRec && lastSavedId === id) ? lastRec.recommendedProfile : {};
  setActiveCoffee(id, coffeeLabel(c), p.name || "", p.source || "");
};

// ── recommend ───────────────────────────────────────────────────────────
function renderRec(rec, curve) {
  const p = rec.recommendedProfile, chips = [];
  if (rec.suggestedTemperatureC != null) chips.push(`<span class="chip"><b>${rec.suggestedTemperatureC}°C</b></span>`);
  if (rec.suggestedRatio) chips.push(`<span class="chip">${esc(rec.suggestedRatio)}</span>`);
  chips.push(`<span class="chip">${esc(rec.confidence || "")} confidence</span>`);
  const alts = (rec.alternatives || []).map(a =>
    `<div class="alt"><b dir="auto">${esc(a.name)}</b><div class="why" dir="auto">${esc(a.why||"")}</div></div>`).join("");
  const g = rec.generated;
  const params = {temperature: rec.suggestedTemperatureC, doseGrams: rec.suggestedDoseGrams,
                  yieldGrams: rec.suggestedYieldGrams};
  $("result").innerHTML = `
    <div class="panel">
      ${g ? `<div class="tabs">
        <button class="tab on" id="tabLib">From your library</button>
        <button class="tab" id="tabGen">Generated for this bean</button>
      </div>` : ""}
      <div id="paneLib">
        <h2 style="margin:0 0 2px; font-size:19px" dir="auto">${esc(p.name)}</h2>
        <div class="muted">${esc(p.source || "")}</div>
        <div class="chips">${chips.join("")}</div>
        ${curve && curve.t.length > 1 ? `<div class="chart">${shotChart(curve, {compact: true, commanded: true})}</div>` : ""}
        ${rec.grindDirection ? `<h2 class="sec">Grind</h2><div class="muted">${esc(rec.grindDirection)}</div>` : ""}
        <h2 class="sec">Why</h2><div class="muted" dir="auto">${esc(rec.rationale)}</div>
        ${alts ? `<h2 class="sec">Alternatives</h2>${alts}` : ""}
        <div style="display:flex; gap:8px; margin-top:16px; flex-wrap:wrap">
          <button class="btn primary" id="pushBtn">Push to machine</button>
          <button class="btn" id="toSim">Compare</button>
          ${lastSavedId ? `<button class="btn" id="brewThisBtn">I'm brewing this</button>` : ""}
        </div>
        <div class="muted" style="margin-top:8px">Nothing is sent until you confirm.</div>
      </div>
      ${g ? genPane(g, chips) : ""}
    </div>`;
  $("toSim").onclick = () => {
    simFrom = "bean"; fillSimPicker(); $("simSel").value = lastSavedId;
    showView("sim"); loadSimulation(lastSavedId, "");
  };
  const btn = $("pushBtn");
  if (p.name && !/not yet synced/.test(p.name)) btn.onclick = () => openPush(p.name, p.source, params);
  else btn.disabled = true;
  const bb = $("brewThisBtn");
  // The bean as it is now: by the time the machine answers, another may be on screen.
  const brew = (name, source) => {
    const bean = {id: lastSavedId, name: lastCoffeeName, roaster: lastCoffeeRoaster};
    setActiveCoffee(bean.id, bean.name, name, source,
                    btn.disabled && source !== "generated" ? null
                      : () => openPush(name, source, params, bean));
    showView("shot");
  };
  if (bb) bb.onclick = () => brew(p.name, p.source);

  if (!g) return;
  const show = which => {
    $("tabLib").classList.toggle("on", which === "lib");
    $("tabGen").classList.toggle("on", which === "gen");
    $("paneLib").hidden = which !== "lib";
    $("paneGen").hidden = which !== "gen";
  };
  $("tabLib").onclick = () => show("lib");
  $("tabGen").onclick = () => show("gen");
  $("pushGenBtn").onclick = () => openPush(g.profile.name, "generated", params);
  const gb = $("brewGenBtn");
  if (gb) gb.onclick = () => brew(g.profile.name, "generated");
}

// The generated pane. Every phase shows what it does and why it's there —
// without that this is just a wall of numbers nobody can check.
function genPane(g, chips) {
  const unit = ph => ph.type === "pressure" ? "bar" : "ml/s";
  const rows = g.profile.phases.map((ph, i) => {
    const ends = [];
    if (ph.durationSeconds) ends.push(`${ph.durationSeconds}s`);
    if (ph.exitCondition) ends.push(`or ${ph.exitCondition.value} ${
      ph.exitCondition.type === "pressure" ? "bar" : ph.exitCondition.type === "flow" ? "ml/s" : "g"}`);
    return `<div class="ph">
      <b>${esc(ph.label || ("Phase " + (i+1)))}</b>
      <div>${ph.target} ${unit(ph)} <span class="muted">· ${esc(ends.join(" "))}</span></div>
      <div class="phwhy">${esc(g.reasons[i] || "")}</div>
    </div>`;
  }).join("");
  const tail = g.reasons.length > g.profile.phases.length
    ? `<div class="muted" style="font-size:12px; margin-top:10px">${esc(g.reasons[g.reasons.length-1])}</div>` : "";
  return `<div id="paneGen" hidden>
    <h2 style="margin:0 0 2px; font-size:19px" dir="auto">${esc(g.profile.name)}</h2>
    <div class="muted">generated · ${esc(g.archetype)} · ${g.profile.phases.length} phases</div>
    <div class="chips">${chips.join("")}</div>
    <h2 class="sec">What it does</h2>
    ${rows}${tail}
    <div class="warnbox">
      <b>Nobody wrote this by hand.</b> It was built from the same rules as the recommendation,
      and checked against tighter limits than a push needs — 10 bar rather than 12, 8 ml/s rather
      than 10, and every phase has to be able to end. It still goes through the same preview and
      confirmation as any other profile, and you can read the exact JSON before it is sent.
      ${g.libraryScore != null ? `It scores ${g.score} against what this bean wants, where
      "${esc(g.libraryName || "")}" scores ${g.libraryScore} — but it was built from that target,
      so a high number is expected. The gap is what's informative, not the score.` : ""}
    </div>
    <div style="display:flex; gap:8px; margin-top:16px; flex-wrap:wrap">
      <button class="btn primary" id="pushGenBtn">Push to machine</button>
      ${lastSavedId ? `<button class="btn" id="brewGenBtn">I'm brewing this</button>` : ""}
    </div>
    <div class="muted" style="margin-top:8px">Nothing is sent until you confirm.</div>
  </div>`;
}

// ── push (gated: preview, then explicit confirm) ────────────────────────
let pushedFromShot = null;
// What the engine recommended, so the modal can show what you're departing from.
let recommendedParams = {};
// What the shot being fixed ran on.
let pushWas = {};

// The safe range from CLAUDE.md, enforced again server-side before anything is
// sent. Checking here too is courtesy, not security: it tells you before you
// press the button rather than after.
const SAFE_TEMP = [85, 98], SAFE_YIELD = [1, 150], SAFE_DOSE = [5, 40];

const ratio = (y, d) => y && d ? "1:" + +(y / d).toFixed(1) : null;
// What the ratio box opens with.
const boxRatio = p => p.yieldGrams && p.doseGrams ? +(p.yieldGrams / p.doseGrams).toFixed(2) : null;

function overrideParams() {
  const num = id => { const v = parseFloat($(id).value); return isNaN(v) ? null : v; };
  const dose = num("ovrDose"), r = num("ovrRatio");
  // Untouched, send the yield it was opened with: the rounded ratio can't drift it.
  const same = r === boxRatio(recommendedParams) && dose === (recommendedParams.doseGrams ?? null);
  return {temperature: num("ovrTemp"), doseGrams: dose,
          yieldGrams: same ? recommendedParams.yieldGrams ?? null
                      : r === null || dose === null ? null : Math.round(r * dose * 2) / 2};
}

function checkOverrides() {
  const p = overrideParams();
  const problems = [];
  // A box that opened empty has no recommendation behind it; left empty, the
  // profile keeps its own number.
  const missing = key => p[key] === null && recommendedParams[key] != null;
  if (missing("temperature") || p.temperature !== null && (p.temperature < SAFE_TEMP[0] || p.temperature > SAFE_TEMP[1]))
    problems.push(`temperature must be ${SAFE_TEMP[0]}–${SAFE_TEMP[1]}°C`);
  if (missing("doseGrams") || p.doseGrams !== null && (p.doseGrams < SAFE_DOSE[0] || p.doseGrams > SAFE_DOSE[1]))
    problems.push(`dose must be ${SAFE_DOSE[0]}–${SAFE_DOSE[1]}g`);
  if (p.yieldGrams !== null && (p.yieldGrams <= SAFE_YIELD[0] || p.yieldGrams > SAFE_YIELD[1]))
    problems.push(`yield must be under ${SAFE_YIELD[1]}g`);
  else if (missing("yieldGrams") && $("ovrRatio").value === "") problems.push("enter a ratio");

  for (const [id, was, opened, unit] of [["ovrTemp", "wasTemp", recommendedParams.temperature, ""],
       ["ovrDose", "wasDose", recommendedParams.doseGrams, ""],
       ["ovrRatio", "wasRatio", boxRatio(recommendedParams), "1:"]]) {
    const v = parseFloat($(id).value);
    const changed = !isNaN(v) && opened != null && Math.abs(v - opened) > 1e-9;
    $(id).classList.toggle("changed", changed);
    $(was).textContent = changed ? `recommended ${unit}${opened}` : "";
  }
  const wasTemp = pushWas.temperature ?? recommendedParams.temperature;
  const now = ratio(p.yieldGrams, p.doseGrams);
  const before = ratio(pushWas.yieldGrams ?? recommendedParams.yieldGrams, recommendedParams.doseGrams);
  $("pushNums").innerHTML = [
    p.temperature === null ? "the profile's temperature"
      : `${p.temperature} °C` + (wasTemp != null && wasTemp !== p.temperature ? `, was ${wasTemp}` : ""),
    now === null ? "the profile's ratio"
      : `Ratio ${now}` + (before !== null && before !== now ? `, was ${before}` : ""),
  ].map(row => `<div>${esc(row)}</div>`).join("");
  if (problems.length || Object.values(p).includes(null)) $("ovrFold").open = true;
  $("ovrErr").textContent = problems.length ? problems.join(" · ") : "";
  // Only what the preview on screen described can be confirmed.
  $("modalConfirm").disabled = problems.length > 0 || previewed !== pushBody();
  return problems.length === 0;
}
["ovrTemp","ovrRatio","ovrDose"].forEach(id => {
  $(id).oninput = checkOverrides;
  // Re-run the dry-run preview on change, so the JSON shown is always the JSON
  // that would actually be sent — a stale preview beside an edited number is
  // exactly the kind of quiet mismatch this modal exists to prevent.
  $(id).onchange = () => { if (checkOverrides() && pending) refreshPushPreview(); };
});

// `bean` is who the push is for. Passed in rather than read from the page's
// recommendation, which may be for another bean.
let pendingBeanId = null;
// `previewed` is the request whose reply is on screen; `pushSeq` numbers the
// requests, so a late reply can't fill a sheet opened since.
let previewed = null, pushSeq = 0;
const pushBody = () => JSON.stringify({...pending, ...overrideParams()});
async function openPush(name, source, params, bean) {
  bean = bean || {id: lastSavedId, name: lastCoffeeName, roaster: lastCoffeeRoaster};
  pendingBeanId = bean.id || null;
  pushedFromShot = null;
  previewed = null;
  pending = {name, source, coffeeName: bean.name, coffeeRoaster: bean.roaster, ...(params||{})};
  recommendedParams = {...(params || {})};
  pushWas = {};
  $("ovrFold").open = false;
  $("ovrTemp").value = params && params.temperature != null ? params.temperature : "";
  $("ovrDose").value = params && params.doseGrams != null ? params.doseGrams : "";
  $("ovrRatio").value = boxRatio(recommendedParams) ?? "";
  $("ovrRemember").checked = false;
  $("ovrRemember").parentElement.style.display = pendingBeanId ? "" : "none";
  $("ovrErr").textContent = "";
  checkOverrides();
  $("modalResult").innerHTML = "";
  for (const id of ["modalWillDo", "modalChanges", "modalBounds", "modalProfile"]) $(id).textContent = "";
  sheet("pushSheet", true);
  await refreshPushPreview();
}

// The dry run. Re-run whenever a number changes, so what's displayed is always
// what would actually be sent.
async function refreshPushPreview() {
  const mine = ++pushSeq, sent = pushBody();
  previewed = null; $("modalConfirm").disabled = true;
  let res, d;
  try {
    res = await fetch("/api/apply", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({...JSON.parse(sent), confirm:false})});
    d = await res.json();
  } catch (e) { d = {error: "Couldn't load the preview. Nothing was sent."}; }
  if (mine !== pushSeq) return;
  if (!res || !res.ok || d.error) {
    $("modalWillDo").textContent = d.error || "Could not load that profile.";
    $("modalProfile").textContent = ""; $("modalChanges").textContent = ""; $("modalBounds").textContent = "";
  } else {
    $("modalWillDo").textContent = d.action;
    $("modalChanges").innerHTML = d.changes.map(c => `<li>${esc(c)}</li>`).join("");
    $("modalBounds").className = `banner${d.boundsOk ? "" : " bad"}`;
    $("modalBounds").textContent = d.bounds;
    $("modalProfile").textContent = JSON.stringify(d.profile, null, 2);
    if (d.boundsOk && d.canPush !== false) previewed = sent;
  }
  checkOverrides();
}
$("modalConfirm").onclick = async () => {
  if (!checkOverrides()) return;
  const sent = previewed, mine = pushSeq, shot = pushedFromShot;
  if (!sent || sent !== pushBody()) return;
  previewed = null; $("modalConfirm").disabled = true;
  const remember = $("ovrRemember").checked ? pendingBeanId : null;
  let res, d;
  try {
    res = await fetch("/api/apply", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({...JSON.parse(sent), rememberFor: remember, confirm:true})});
    d = await res.json();
  } catch (e) { d = {error: "No answer from the app. Check the machine's profiles before trying again."}; }
  const ok = res && res.ok, said = d.message || d.error || "";
  // Another push may be on the sheet by now: say it without filling that one.
  if (mine !== pushSeq) alert(said);
  else $("modalResult").innerHTML = `<pre class="${ok ? "" : "err"}" style="white-space:pre-wrap"
    dir="auto">${esc(said)}</pre>`;
  // Pushing the change is deciding. File the shot it came from.
  if (ok && shot) markHandled(shot);
  if (ok) $("beanMachine").textContent = "";   // "isn't on the machine yet" is over
  refresh();
  loadMachineProfiles();   // the machine's profile list just changed
};

function scaleAndEncode(file) {
  return new Promise((resolve, reject) => {
    const rd = new FileReader();
    rd.onerror = reject;
    rd.onload = () => {
      const img = new Image();
      img.onerror = reject;
      img.onload = () => {
        const max = 1600; let w = img.width, h = img.height;
        if (w > max || h > max) { const s = Math.min(max/w, max/h); w = Math.round(w*s); h = Math.round(h*s); }
        const cv = document.createElement("canvas"); cv.width = w; cv.height = h;
        cv.getContext("2d").drawImage(img, 0, 0, w, h);
        resolve(cv.toDataURL("image/jpeg", 0.8).split(",")[1]);
      };
      img.src = rd.result;
    };
    rd.readAsDataURL(file);
  });
}
// Photos are read one at a time (the free key is rate limited), never stored,
// and nothing is saved until a card's Save is tapped.
let canScan = false, pumping = false, readingSince = 0;
const NO_KEY = "To read bags from photos, make a free Gemini key at aistudio.google.com, set it as " +
  "GEMINI_API_KEY where this app runs, and restart it. Typing a coffee in works without one.";

async function loadCanScan() {
  try { canScan = !!(await (await fetch("/api/prefs")).json()).canScan; } catch (e) { return; }
  $("scanHelp").textContent = canScan ? "" : NO_KEY;
}
for (const [button, input] of [["addOne", "scanOne"], ["addMany", "scanMany"]]) {
  $(button).onclick = () => {
    if (canScan) $(input).click();
    else { $("scanHelp").textContent = NO_KEY; $("scanHelp").scrollIntoView({block: "center"}); }
  };
  $(input).onchange = () => {
    const files = [...$(input).files];
    $(input).value = "";
    if (!files.length) return;
    bags = files.map(file => ({file, status: "waiting", fields: {}}));
    $("bags").innerHTML = "";
    showView("scan"); renderScan(); pump();
  };
}

async function readBag(bag) {
  let b64;
  try { b64 = await scaleAndEncode(bag.file); }
  catch (e) { throw new Error("Couldn't open that photo."); }
  const res = await fetch("/api/extract", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({imageBase64: b64, mediaType: "image/jpeg"})});
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Couldn't read that.");
  if (!Object.values(data.fields || {}).some(Boolean)) throw new Error("Couldn't read anything on that bag.");
  return data.fields;
}

async function pump() {
  if (pumping) return;
  pumping = true;
  const creep = setInterval(drawScanRing, 500);
  let bag;
  while ((bag = bags.find(b => b.status === "waiting"))) {
    bag.status = "reading"; readingSince = performance.now(); renderScan();
    try { bag.fields = await readBag(bag); bag.status = "done"; }
    catch (e) { bag.status = "failed"; bag.error = e.message; }
  }
  clearInterval(creep);
  pumping = false;
  renderScan();
}

// Filled by the bags finished, creeping on while one is being read.
function drawScanRing() {
  const left = bags.filter(b => b.status === "waiting" || b.status === "reading").length;
  if (!left) { $("scanRing").innerHTML = ""; return; }
  const part = .9 * (1 - Math.exp(-(performance.now() - readingSince) / 5000));
  $("scanRing").innerHTML = ring([7], 210, {frac: (bags.length - left + part) / bags.length, track: true}) +
    `<div class="mid"><b>Reading<br>the bag</b></div>`;
}

const sameBag = f => `${String(f.name || "").trim().toLowerCase()}|${String(f.roaster || "").trim().toLowerCase()}`;
const ROASTS = ["light", "medium-light", "medium", "medium-dark", "dark"];

function bagCard(bag, i) {
  const f = bag.fields, n = `Bag ${i + 1}`;
  if (bag.status === "waiting" || bag.status === "reading")
    return `<div class="card muted">${n}: ${bag.status === "reading" ? "being read" : "waiting"}</div>`;
  if (bag.status === "failed")
    return `<div class="card"><div class="lab">${n}</div><div class="err" role="alert">${esc(bag.error)}</div>
      <div class="actrow"><button class="btn primary" data-act="retry">Try again</button>
        <button class="btn" data-act="edit">Type it in</button>
        <button class="btn" data-act="drop">Remove</button></div></div>`;
  if (bag.status === "saved")
    return `<div class="card"><div class="lab">${bag.existed ? "Updated the saved coffee" : "Saved"}</div>
      <b dir="auto">${esc(f.name)}</b></div>`;
  const twin = f.name && bags.some(o => o !== bag && o.fields.name && sameBag(o.fields) === sameBag(f));
  const old = f.name && savedCoffees.some(c => sameBag(c) === sameBag(f));
  const note = twin ? "Another bag here has the same name and roaster, so saving this one updates that coffee."
    : old ? "Already in your coffees. Saving updates it." : "";
  const ask = [];
  if (bag.ask.name) ask.push(`<label class="kv"><span>Name</span>
      <input data-key="name" dir="auto" autocomplete="off" placeholder="Not on the bag" value="${esc(f.name || "")}"></label>`);
  if (bag.ask.roastLevel) ask.push(`<label class="kv"><span>Roast level</span>
      <select data-key="roastLevel"><option value="">Not on the bag. Choose</option>${ROASTS.map(r =>
        `<option${r === f.roastLevel ? " selected" : ""}>${r}</option>`).join("")}</select></label>`);
  return `<div class="lab" dir="auto">${esc(f.roaster || "")}</div>
    <h2 dir="auto">${esc(f.name || "Name not on the bag")}</h2>
    <div class="card list">${factRows([["Origin", f.area], ["Process", cap(f.process)],
      ["Variety", f.variety], ["Altitude", f.altitude ? `${f.altitude} m` : ""], ["Notes", f.notes],
      ["Roast date", f.roastDate], ["Roast level", bag.ask.roastLevel ? "" : cap(f.roastLevel)]])}${ask.join("")}</div>
    ${note ? `<div class="note">${note}</div>` : ""}
    <div class="err" role="alert">${esc(bag.error || "")}</div>
    <div class="two"><button class="btn primary" data-act="save">Save coffee</button>
      <button class="btn" data-act="edit">Edit</button></div>`;
}

// One element per bag, and a card being typed in is left alone.
function renderScan() {
  const box = $("bags");
  while (box.children.length > bags.length) box.lastChild.remove();
  bags.forEach((bag, i) => {
    // What the bag didn't say is asked for on its card.
    if (bag.status === "done" && !bag.ask)
      bag.ask = {name: !bag.fields.name, roastLevel: !bag.fields.roastLevel};
    const el = box.children[i] || box.appendChild(document.createElement("div"));
    el.className = "bag";
    if (el.contains(document.activeElement) && el.querySelector("input, select") && bag.status === "done") return;
    el.innerHTML = bagCard(bag, i);
    el.querySelectorAll("[data-key]").forEach(x => x.oninput = () => { bag.fields[x.dataset.key] = x.value; });
    el.querySelectorAll("[data-act]").forEach(x => x.onclick = () => bagAct(bag, x.dataset.act));
  });
  const reading = bags.findIndex(b => b.status === "reading");
  const many = bags.length === 1 ? "1 bag" : `${bags.length} bags`;
  $("scanCount").textContent = reading < 0 ? many : `${reading + 1} of ${many}`;
  $("scanCancel").textContent = unsavedBags() ? "Cancel" : "Done";
  drawScanRing();
}

async function bagAct(bag, act) {
  if (document.activeElement) document.activeElement.blur();
  if (act === "retry") { bag.status = "waiting"; delete bag.ask; renderScan(); pump(); }
  else if (act === "drop") {
    bags.splice(bags.indexOf(bag), 1);
    if (!bags.length) showView("coffee"); else { $("bags").innerHTML = ""; renderScan(); }
  }
  else if (act === "edit") openForm({kind: "bag", bag}, bag.fields);
  else if (act === "save") {
    const missing = [!String(bag.fields.name || "").trim() && "name",
                     !bag.fields.roastLevel && "roast level"].filter(Boolean);
    if (missing.length) { bag.error = `Still needed: ${missing.join(" and ")}.`; renderScan(); return; }
    bag.error = "";
    const j = await saveCoffee(bag.fields);
    if (j.error) bag.error = j.error;
    else { Object.assign(bag, {status: "saved", existed: j.existed}); await loadSaved(); }
    renderScan();
  }
}
$("scanCancel").onclick = () => showView("coffee");

// ── the shot screen ─────────────────────────────────────────────────────
const FLAGS = {truncated:"cut short", switchLeftOn:"brew switch left on",
               overPressure:"spent time over 12 bar"};
// How a shot ended. Information, not a fault — a flow-idle end is the ordinary
// stop-on-weight case, where the pump finished before the switch was flipped.
const ENDED = {flowIdle:"ended when the flow stopped, switch still on",
               maxDuration:"stopped at the safety cap", connectionLost:"the machine went offline mid-shot", switchOff:""};
const stars = n => "★★★★★".slice(0, n || 0) + "☆☆☆☆☆".slice(0, 5 - (n || 0));

// Shot timestamps are stored in local time with an offset ("...T09:02:23+03:00").
// Slice, never parse: Date() would re-shift the handful of legacy naive stamps.
const fmtTs = ts => String(ts || "").slice(0, 16).replace("T", " ");
// Shots you've finished with. The newest shot sits open with its controls until
// you've dealt with its verdict; then it collapses into the
// list like every other one, so the top of the page is only ever the thing that
// still wants a decision. Per-browser, and only a hint — losing it re-opens a
// card, which is harmless.
let handled = new Set();
try { handled = new Set(JSON.parse(localStorage.getItem("gpa-handled") || "[]")); } catch (e) {}
// The button just tapped still has focus, which would hold the redraw back.
function redrawNow() {
  if (document.activeElement) document.activeElement.blur();
  shotSig = null;
  renderShots(lastShots);
}
function markHandled(ts) {
  if (!ts) return;
  handled.add(ts);
  try { localStorage.setItem("gpa-handled", JSON.stringify([...handled].slice(-60))); } catch (e) {}
  redrawNow();
}
function unmarkHandled(ts) {
  handled.delete(ts);
  try { localStorage.setItem("gpa-handled", JSON.stringify([...handled])); } catch (e) {}
  redrawNow();
}
const fmtClock = ts => String(ts || "").slice(11, 16);
// What the cup weighed: what you typed, else what the machine measured, else
// nothing — never a 0 that only means "no reading".
const shotYield = s => {
  const g = (s && (s.yieldGrams || s.finalWeightGrams)) || null;
  return g ? g.toFixed(0) : "—";
};

// The running shot, as seen by this page: {at: seconds so far, p: pressure by
// second}. The ring fills toward 60 s.
let live = null, capturing = false;
function renderLive(d, st) {
  const at = d.shotElapsedSeconds || 0;
  if (!live || at < live.at) { live = {at, p: []}; shotSig = null; }   // a new shot
  live.at = at;
  if (st.pressure != null) live.p[Math.floor(at)] = st.pressure;
  let last = 0;
  const points = Array.from({length: Math.floor(at) + 1}, (_, i) => last = live.p[i] ?? last);
  $("hero").innerHTML = ring(points, 320, {frac: at / 60, track: true}) +
    `<div class="mid"><span>Shot time</span><b class="big num">${at.toFixed(0)}<small> s</small></b>
      <span class="pn" dir="auto">${esc(d.shotProfileName || "")}</span></div>`;
  $("livePressure").textContent = st.pressure != null ? st.pressure.toFixed(1) : "—";
  // A flat 0.0 is this machine's "no scale reading", not a weight.
  $("liveGrams").textContent = st.weight ? st.weight.toFixed(1) : "—";
  $("liveTemp").textContent = st.temperature != null ? `${st.temperature.toFixed(1)}°` : "—";
  $("liveCoffee").textContent = $("beanName").textContent;
}

async function refresh() {
  let d;
  try { d = await (await fetch("/api/machine")).json(); } catch (e) { return; }

  // machine address -> the iframe and the settings sheet
  if (d.host && d.host !== machineHost) { machineHost = d.host; frameLoaded = false; }
  if (!$("machineHost").value && d.host && document.activeElement !== $("machineHost"))
    $("machineHost").value = d.host;
  $("hostHint").textContent = d.online ? `Connected to ${d.host}.`
    : `Not reachable${d.lastError ? " — " + d.lastError : ""}.`;
  if ($("machine").classList.contains("on")) {
    $("machineFrame").style.display = d.online ? "" : "none";
    $("machineOff").style.display = d.online ? "none" : "";
    $("machineOff").innerHTML = d.online ? "" :
      `<div class="banner warn">Can't reach the machine at ${esc(d.host||"")}${d.lastError ? " — " + esc(d.lastError) : ""}</div>`;
    if (d.online) loadFrame();
  }

  // status strip
  const st = d.status || {}, dot = $("dot");
  const ready = st.temperature != null && st.targetTemperature &&
                st.temperature >= st.targetTemperature - 1.5;
  dot.className = "dot " + (d.capturing ? "hot" : d.online ? (ready ? "on" : "hot") : "off");
  $("temp").textContent = d.online && st.temperature != null ? `${st.temperature.toFixed(1)}°` : "—";
  $("statusLbl").textContent = !d.online ? "machine offline"
    : d.capturing ? "pulling a shot"
    : ready ? "ready" : (st.targetTemperature ? `heating to ${st.targetTemperature.toFixed(0)}°` : "on");

  // power
  const pw = d.power || {}, pb = $("powerBtn");
  if (pw.configured) {
    pb.style.display = ""; pb.textContent = pw.on ? "switch off" : "start machine";
    pb.disabled = false;
    if (pw.on && pw.idleOffInSeconds != null)
      $("statusLbl").textContent += ` · off in ${Math.ceil(pw.idleOffInSeconds/60)}m`;
  } else { pb.style.display = "none"; }
  // The Machine tab shows the same strip.
  const mp = $("mPower");
  mp.style.display = pb.style.display; mp.textContent = pb.textContent; mp.disabled = pb.disabled;
  $("mDot").className = dot.className;
  $("mTemp").textContent = $("temp").textContent;
  $("mStatus").textContent = $("statusLbl").textContent;
  $("plugInfo").textContent = pw.configured
    ? `${pw.name || "plug"} — ${pw.on ? "on" : "off"}, auto-off after ${Math.round((pw.idleTimeoutSeconds||0)/60)} min`
    : "Smart plug not set up. Run: recommend power setup";

  // warnings
  $("warnBox").innerHTML = (d.warnings || []).map(w =>
    `<div class="banner ${w.level === "bad" ? "bad" : "warn"}">${esc(w.text)}</div>`).join("");

  // active coffee
  const ac = d.activeCoffee;
  const brewing = (ac && ac.coffeeId) || null;
  if (brewing !== activeCoffeeId) { activeCoffeeId = brewing; renderCoffees(); }
  $("beanName").textContent = ac && ac.coffeeId ? (ac.coffeeName || ac.coffeeId) : "No coffee selected";
  $("beanProfile").textContent = ac && ac.profileName ? ac.profileName : "";
  $("beanName").style.color = ac && ac.coffeeId ? "" : "var(--warn)";

  // hero + shots
  const shots = d.recentShots || [];
  days = d.days || [];
  latestShot = shots[0] || null;
  capturing = !!d.capturing;
  document.body.classList.toggle("live", capturing);
  if (capturing) renderLive(d, st);
  else if (live) { live = null; shotSig = null; }   // put the last shot's ring back
  renderShots(shots);
}

// The 2s poll must not yank the rating controls out from under you: re-render
// only when the data actually changed, and never while a field inside has focus.
let activeCoffeeId = null;   // what the server says is being brewed
function renderShots(shots) {
  // Once older pages are loaded, a shot that drops out of the newest ten stays listed.
  if (older.length || noOlder) {
    const now = new Set(shots.map(s => s.timestamp));
    older = lastShots.concat(older).filter(s => !now.has(s.timestamp))
      .filter((s, i, a) => a.findIndex(o => o.timestamp === s.timestamp) === i);
  }
  lastShots = shots;
  const all = shots.concat(older);
  // The server sends ten; fewer means there is nothing older to ask for.
  $("olderBtn").style.display = !noOlder && (shots.length >= 10 || older.length) ? "" : "none";
  const sig = JSON.stringify([[...handled].length, days, savedCoffees.map(c => [c.id, c.preferredDoseGrams]), all.map(s =>
    [s.timestamp, s.rating, s.notes, s.grindSetting, s.yieldGrams, s.profileName,
     s.grindSource, s.verdict, s.comparedTo, s.previous, s.coffeeId, s.tasteRead, handled.has(s.timestamp), s.diagnosis && s.diagnosis.headline])]);
  const typing = document.activeElement &&
    (document.activeElement.closest("#shotList") || document.activeElement.closest("#lastShot"));
  if (sig === shotSig || typing) return;
  shotSig = sig;
  renderLastShot(shots[0]);
  renderShotList(all);
}

// ── older shots, a page at a time ───────────────────────────────────────
// The "+" in a timestamp has to be encoded, or it arrives as a space.
const shotPage = async before =>
  (await fetch("/api/shots?before=" + encodeURIComponent(before))).json();

// Pages until there are `want` older shots than the newest ten, or no more.
async function loadOlder(want) {
  let got = [], before = lastShots[lastShots.length - 1].timestamp, more = true;
  while (more && got.length < want) {
    const d = await shotPage(before);
    if (d.error) throw new Error(d.error);
    got = got.concat(d.shots);
    more = d.more && d.shots.length > 0;
    if (more) before = got[got.length - 1].timestamp;
  }
  older = got;
  noOlder = !more;
}

$("olderBtn").onclick = async () => {
  const b = $("olderBtn");
  b.disabled = true;
  try { await loadOlder(older.length + 1); shotSig = null; renderShots(lastShots); }
  catch (e) { alert("Couldn't load older shots."); }
  b.disabled = false;
};

// Today: the last shot's ring, then the controls — that's the loop.
function renderLastShot(s) {
  const box = $("lastShot");
  if (!capturing) {
    $("todayTitle").textContent = !s || String(s.timestamp).slice(0, 10) === days[0] ? "Today's shot" : "Last shot";
    $("hero").innerHTML = ring(s && s.ring, 320, {dots: !!s}) + `<div class="mid">` + (s
      ? `<b class="big num">${s.durationSeconds != null ? s.durationSeconds.toFixed(0) : "—"}<small> s</small></b>
         <span class="pn">${shotYield(s)} g out · <bdi>${esc(s.profileName || "")}</bdi></span>`
      : `<b class="big">—</b><span>no shots yet</span>`) + `</div>`;
    $("heroNote").textContent = s ? `${beanOf(s)} · ${fmtWhen(s.timestamp)}` : "";
  }
  if (!s) { box.innerHTML = ""; return; }
  if (handled.has(s.timestamp)) {
    box.innerHTML = `<div class="card filed"><span class="muted">You've dealt with this one.</span>
      <button class="btn reopenShot" data-ts="${esc(s.timestamp)}">Reopen this one</button></div>`;
    wireShot(box, s);
    return;
  }
  box.innerHTML = `${flagLine(s)}
    ${rateBlock(s, true)}
    ${endedLine(s)}
    <div class="chart" id="chart-${esc(s.timestamp)}"></div>`;
  wireShot(box, s);
  showLeadChart(s.timestamp);
}

const beanOf = s => s.coffeeName || (savedCoffees.find(c => c.id === s.coffeeId) || {}).name || (s.coffeeId === "_unassigned" ? "" : s.coffeeId) || "not filed";

const flagLine = s => (s.anomalies || []).length
  ? `<div class="flags">⚠ ${esc((s.anomalies).map(a => FLAGS[a] || a).join(" · "))}</div>` : "";

// Not a warning: says how the shot closed, and what was cut off the end.
const endedLine = s => {
  const text = ENDED[s.endedOn];
  if (!text) return "";
  const cut = s.trimmedSamples ? ` · ${s.trimmedSamples} flat samples trimmed` : "";
  return `<div class="muted" style="font-size:11px; margin-top:4px">${esc(text + cut)}</div>`;
};

// Typed but not saved, by shot: a redraw or a verdict tap must not lose it.
const drafts = new Map();
const draft = ts => drafts.get(ts) || {};
const moreOpen = new Map();

// Today and yesterday in the brewing timezone, from the server: the browser may
// be in another one, and timestamps are sliced here, never parsed.
let days = [];

function fmtWhen(ts) {
  const d = String(ts || "").slice(0, 10);
  return `${d === days[0] ? "today" : d === days[1] ? "yesterday" : dayName(ts)} ${fmtClock(ts)}`;
}

function comparedLine(p) {
  const cup = [p.yieldGrams ? `${p.yieldGrams.toFixed(0)} g` : "",
               p.durationSeconds != null ? `in ${p.durationSeconds.toFixed(0)} s` : ""]
    .filter(Boolean).join(" ");
  return [fmtWhen(p.timestamp), cup].filter(Boolean).join(", ");
}

function verdictRow(s) {
  const ts = esc(s.timestamp || "");
  if (!s.coffeeId || s.coffeeId === "_unassigned") {
    if (!savedCoffees.length)
      return `<div class="muted" style="margin-bottom:10px">Save a coffee first, then file this shot under it.</div>`;
    const pick = draft(s.timestamp).coffee ?? "";
    return `<div class="muted">Which coffee was this? File it to compare it.</div>
      <div class="rrow" style="margin:8px 0 10px">
        <select class="fileas" data-ts="${ts}" aria-label="Coffee this shot was made with" dir="auto">
          <option value="">— pick a coffee —</option>${savedCoffees.map(c =>
            `<option value="${esc(c.id)}"${c.id === pick ? " selected" : ""}>${esc(coffeeLabel(c))}</option>`).join("")}
        </select>
        <button class="btn assignBtn" data-ts="${ts}">File it</button>
      </div>`;
  }
  const p = s.previous;
  if (!p) return `<div class="muted" style="margin-bottom:10px">No recent shot of this coffee to compare with. Next time I'll ask how it compares.</div>`;
  return `<div style="margin-bottom:8px">How was it next to ${esc(comparedLine(p))}?</div>
    <div class="vrow" role="group" aria-label="Compared with that shot">${
      [["better", "Better"], ["same", "Same"], ["worse", "Worse"]].map(([v, label]) =>
        `<button class="vbtn" data-ts="${ts}" data-verdict="${v}" aria-pressed="${
          s.verdict === v && s.comparedTo === p.timestamp}">${label}</button>`).join("")}</div>`;
}

// The box opens with the shot's own number, else last time's, unless last
// time's advice was to move the grinder: then an old number is likely wrong.
function grindRow(s) {
  const ts = esc(s.timestamp || ""), p = s.previous || {};
  const own = s.grindSetting || "", {grind: typed, emptied} = draft(s.timestamp);
  const carried = own || emptied || p.grindChangeAdvised ? "" : p.grindSetting || "";
  const value = typed ?? (own || carried);
  const same = typed === undefined && (carried || (own && s.grindSource === "carried"));
  const hint = !own && p.grindChangeAdvised && p.grindSetting ? `was ${p.grindSetting} — now?` : "grind";
  return `<div class="grindrow"><label class="grindrow"><span class="muted">Grind</span>
      <input class="grind" data-ts="${ts}" dir="ltr" placeholder="${esc(hint)}" value="${esc(value)}"></label>
    <button class="btn gsave" data-ts="${ts}"${unsaved(s, typed) ? "" : " hidden"}>Save</button>
    <span class="muted samelast">${same ? "same as last time" : ""}</span></div>`;
}

const unsaved = (s, typed) => typed !== undefined && typed.trim() !== (s.grindSetting || "");

// After a save. A box you emptied stays empty: last time's number mustn't come
// back and be saved as carried. A number typed while saving isn't saved yet.
function grindSaved(ts, sent = "") {
  const d = {...draft(ts)};
  if (d.grind?.trim() === sent) {
    if (!sent) d.emptied = true;
    delete d.grind;
  }
  drafts.set(ts, d);
}

// What a save sends about the grind. An untouched empty box sends nothing.
function grindFields(scope, s) {
  const value = scope.querySelector(`.grind[data-ts="${s.timestamp}"]`).value.trim();
  const own = s.grindSetting || "";
  if (!value) return own ? {grindSetting: ""} : {};
  if (value === own) return {grindSetting: value};
  return {grindSetting: value,
          grindSource: draft(s.timestamp).grind === undefined ? "carried" : "typed"};
}

// The answers asked for up front, then the advice, then everything else.
function rateBlock(s, lead) {
  const ts = esc(s.timestamp || ""), d = draft(s.timestamp);
  const rating = d.rating ?? s.rating;
  const open = moreOpen.get(s.timestamp) ?? !!s.rating;
  return `<div class="card">${verdictRow(s)}
    ${grindRow(s)}</div>
    <div class="card">${verdictBlock(s, lead)}${tasteRow(s)}</div>
    <details class="more card" data-ts="${ts}"${open ? " open" : ""}>
      <summary>More</summary>
      <div class="muted" style="margin-bottom:7px">How was it?</div>
      <div class="stars">${[1,2,3,4,5].map(n =>
        `<button class="star${rating === n ? " on" : ""}" data-ts="${ts}" data-rate="${n}" aria-pressed="${rating === n}">${n}</button>`).join("")}</div>
      <div class="rrow">
        <input class="yield num" aria-label="Yield in grams" data-ts="${ts}" dir="ltr" inputmode="decimal"
               placeholder="${s.finalWeightGrams ? "yield g" : "yield g — type it"}"
               value="${esc(d.yield ?? s.yieldGrams ?? "")}">
      </div>
      <div class="profrow">
        <span class="lbl">on profile</span>
        <select class="prof" aria-label="Profile it ran on" data-ts="${ts}" dir="auto">${profileOptions(d.prof ?? s.profileName)}</select>
      </div>
      <div class="rrow">
        <button class="btn primary rsave" data-ts="${ts}"${tasteBusy.has(s.timestamp) ? " disabled" : ""}>Save &amp; update</button>
      </div>
    </details>
    <div class="rrow"><button class="btn rchart" data-ts="${ts}">curve</button></div>`;
}

// The note box is in sight when the advice asks how it tasted.
const tasteOpen = new Map();
// Shots whose note is being saved, and those Gemini just failed on.
const tasteBusy = new Set(), tasteErrors = new Map();
const TASTE_WORDS = {astringent: "drying", stale: "stale beans"};

// What Gemini understood, unless the note has been changed since.
function tasteLine(s) {
  const error = tasteErrors.get(s.timestamp), read = s.tasteRead;
  if (error) return error;
  if (!read || read.note !== (draft(s.timestamp).notes ?? s.notes ?? "").trim()) return "";
  return read.tastes.length ? "I read this as: " + read.tastes.map(t => TASTE_WORDS[t] || t).join(", ")
                            : "I couldn't find a taste fault in that note.";
}

function tasteRow(s) {
  const ts = esc(s.timestamp || ""), notes = draft(s.timestamp).notes ?? s.notes ?? "";
  const asked = /tasting note/i.test((s.diagnosis && s.diagnosis.headline) || "");
  const open = tasteOpen.get(s.timestamp) ?? (asked || !!notes);
  const busy = tasteBusy.has(s.timestamp);
  return `<details class="taste" data-ts="${ts}"${open ? " open" : ""}>
    <summary><span>Taste</span><em>${notes ? "Your note" : "Add a note"}</em></summary>
    <div class="rrow">
      <input class="notes" aria-label="Taste note" data-ts="${ts}" dir="auto" placeholder="How did it taste? Any words" value="${esc(notes)}">
      <button class="btn primary rsave" data-ts="${ts}"${busy ? " disabled" : ""}>${busy ? "Reading…" : "Save note"}</button>
    </div>
    <div class="muted tasteread" role="status">${esc(tasteLine(s))}</div>
  </details>`;
}

// Filled by loadProfiles(); until then the select still offers the shot's own
// profile, so it is never empty and never silently loses what was recorded.
let profileNames = {machine: [], library: []};

function profileOptions(current) {
  const cur = current || "";
  const seen = new Set();
  const opt = (n, group) => {
    if (!n || seen.has(n)) return "";
    seen.add(n);
    return `<option value="${esc(n)}"${n === cur ? " selected" : ""}>${esc(n)}${group}</option>`;
  };
  let html = cur ? opt(cur, "") : `<option value="">— unknown —</option>`;
  html += profileNames.machine.map(n => opt(n, " · on the machine")).join("");
  html += profileNames.library.map(n => opt(n, "")).join("");
  return html;
}

async function loadProfiles() {
  try {
    const j = await (await fetch("/api/profiles")).json();
    profileNames = {machine: j.names || [], library: j.library || []};
  } catch (e) { /* offline: the shot's own profile is still offered */ }
}

function verdictBlock(s, lead) {
  const d = s.diagnosis;
  if (!d || !d.headline) return "";
  const ev = (d.evidence || []).map(e => `<li>${esc(e)}</li>`).join("");
  // Only recipe verdicts can be pushed. A grind change is yours to make at the
  // grinder — a button there would be theatre.
  const sug = d.suggested;
  const act = sug ? `<button class="btn primary applyFix"
      data-ts="${esc(s.timestamp)}">${esc(fixLabel(sug, doseFor(savedCoffees.find(x => x.id === s.coffeeId))))}</button>` : "";
  // Only the featured card can be filed away — the rest are already lines.
  const done = lead ? `<button class="btn doneShot" data-ts="${esc(s.timestamp)}">${
      sug ? "Not this time" : "Got it"}</button>` : "";
  return `<div class="verdict">
      <div class="lab">${lead ? "Next shot" : "Advice"}</div>
      <h3>${esc(d.headline)}</h3><ul>${ev}</ul>
      ${d.secondary ? `<div class="then">Then, if that isn't enough: ${esc(d.secondary)}</div>` : ""}
      <div class="conf" style="margin-top:8px">${esc(d.confidence || "")} confidence</div>
      ${(act || done) ? `<div class="actrow">${act}${done}</div>` : ""}
    </div>`;
}
// engine.DEFAULT_DOSE_GRAMS.
const doseFor = c => (c && c.preferredDoseGrams) || 18;
function fixLabel(sug, dose) {
  if (sug.temperature != null)
    return `Push ${sug.from && sug.from.temperature ? sug.from.temperature + "° → " : ""}${sug.temperature}°`;
  if (sug.yieldGrams != null) {
    const r = g => ratio(Math.round(g), dose);   // rounded as the sheet rounds it
    return `Push ${sug.from && sug.from.yieldGrams ? r(sug.from.yieldGrams) + " → " : ""}${r(sug.yieldGrams)}`;
  }
  return "Push the change";
}

const MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(" ");
function dayName(ts) {
  const d = String(ts || "").slice(0, 10);
  if (d === days[0]) return "Today";
  if (d === days[1]) return "Yesterday";
  const [y, m, n] = d.split("-");
  if (!MONTHS[m - 1]) return "Undated";
  return `${+n} ${MONTHS[m - 1]}${y === String(days[0]).slice(0, 4) ? "" : " " + y}`;
}

function renderShotList(arr) {
  const el = $("shotList");
  if (!arr.length) { el.innerHTML = `<div class="muted">No shots recorded yet.</div>`; return; }
  let html = "", day = null;
  for (const s of arr) {
    const ts = esc(s.timestamp || ""), name = dayName(s.timestamp);
    const y = (s.yieldGrams || s.finalWeightGrams) || null;
    const secs = s.durationSeconds != null ? s.durationSeconds.toFixed(0) + " s" : "— s";
    const nums = y ? `${y.toFixed(0)} g in ${secs}` : `${secs}, no weight`;
    const sub = [fmtClock(s.timestamp), s.profileName,
                 !s.coffeeId || s.coffeeId === "_unassigned" ? "not filed" : "",
                 (s.anomalies || []).length ? "⚠" : ""].filter(Boolean).join(" · ");
    if (name !== day) {
      html += `${day === null ? "" : "</div>"}<h2 class="sec">${esc(name)}</h2><div class="card list">`;
      day = name;
    }
    html += `<button class="row1" data-open="${ts}" aria-expanded="false">
        ${ring(s.ring, 52)}
        <span class="txt"><b class="num">${esc(nums)}</b><span dir="auto">${esc(sub)}</span></span>
        <span class="ch" aria-hidden="true">›</span>
      </button>
      <div class="detail" id="d-${ts}" hidden>
        ${flagLine(s)}
        <div class="muted" style="margin-bottom:8px" dir="auto">${esc(beanOf(s))} · ${esc(s.profileName || "")}</div>
        ${rateBlock(s, false)}
        ${endedLine(s)}
        <div class="chart" id="chart-${ts}"></div>
      </div>`;
  }
  el.innerHTML = html + "</div>";
  el.querySelectorAll(".row1[data-open]").forEach(r => r.onclick = () => {
    const ts = r.getAttribute("data-open"), det = el.querySelector(`[id="d-${ts}"]`);
    const open = !det.hidden;
    det.hidden = open; r.setAttribute("aria-expanded", String(!open));
    expanded = open ? null : ts;
  });
  arr.forEach(s => wireShot(el, s));
  const det = expanded && el.querySelector(`[id="d-${expanded}"]`);
  if (det) {
    det.hidden = false;
    el.querySelector(`.row1[data-open="${expanded}"]`).setAttribute("aria-expanded", "true");
  }
}

function wireShot(scope, s) {
  const ts = s.timestamp;
  const keep = (key, value) => drafts.set(ts, {...draft(ts), [key]: value});
  for (const [cls, key] of [["grind","grind"], ["notes","notes"], ["yield","yield"], ["prof","prof"], ["fileas","coffee"]])
    scope.querySelectorAll(`.${cls}[data-ts="${ts}"]`).forEach(x => x.oninput = () => {
      keep(key, x.value);
      if (key === "notes") {
        tasteErrors.delete(ts);
        x.closest(".taste").querySelector(".tasteread").textContent = tasteLine(s);
      }
      if (key !== "grind") return;
      const row = x.closest("div");
      row.querySelector(".samelast").textContent = "";
      row.querySelector(".gsave").hidden = !unsaved(s, x.value);
    });
  scope.querySelectorAll(`.star[data-ts="${ts}"]`).forEach(b => b.onclick = () => {
    scope.querySelectorAll(`.star[data-ts="${ts}"]`).forEach(x => {
      x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", String(x === b));
    });
    keep("rating", Number(b.getAttribute("data-rate")));
  });
  scope.querySelectorAll(`.more[data-ts="${ts}"] summary`).forEach(x =>
    x.onclick = () => moreOpen.set(ts, !x.parentNode.open));
  scope.querySelectorAll(`.taste[data-ts="${ts}"] summary`).forEach(x =>
    x.onclick = () => tasteOpen.set(ts, !x.parentNode.open));
  scope.querySelectorAll(`.vbtn[data-ts="${ts}"]`).forEach(b => b.onclick = () => saveVerdict(scope, s, b));
  scope.querySelectorAll(`.gsave[data-ts="${ts}"]`).forEach(b => b.onclick = () => saveGrind(scope, s, b));
  scope.querySelectorAll(`.rsave[data-ts="${ts}"]`).forEach(b => b.onclick = () => rateShot(scope, s, b));
  scope.querySelectorAll(`.rchart[data-ts="${ts}"]`).forEach(b => b.onclick = () => toggleChart(scope, ts));
  scope.querySelectorAll(`.assignBtn[data-ts="${ts}"]`).forEach(b => b.onclick = () =>
    assignShot(ts, scope.querySelector(`.fileas[data-ts="${ts}"]`).value));
  scope.querySelectorAll(`.applyFix[data-ts="${ts}"]`).forEach(b => b.onclick = () => applyFix(s));
  scope.querySelectorAll(`.doneShot[data-ts="${ts}"]`).forEach(b => b.onclick = () => markHandled(ts));
  scope.querySelectorAll(`.reopenShot[data-ts="${ts}"]`).forEach(b => b.onclick = () => unmarkHandled(ts));
}

// Redraw after a save, even though the tap left focus inside the card.
async function redraw() {
  if (document.activeElement) document.activeElement.blur();
  // Older pages don't come with the poll: read the same number again.
  if (older.length) { try { await loadOlder(older.length); } catch (e) {} }
  shotSig = null;
  await refresh();
}

async function saveVerdict(scope, s, btn) {
  const all = scope.querySelectorAll(`.vbtn[data-ts="${s.timestamp}"]`);
  all.forEach(b => b.disabled = true);
  const body = {timestamp: s.timestamp,
    verdict: btn.getAttribute("aria-pressed") === "true" ? null : btn.getAttribute("data-verdict"),
    comparedTo: s.previous.timestamp, ...grindFields(scope, s)};
  try {
    const j = await (await fetch("/api/shots/verdict", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json();
    if (j.error) alert(j.error);
    else grindSaved(s.timestamp, body.grindSetting);
  } catch (e) { alert(String(e)); }
  await redraw();
  all.forEach(b => b.disabled = false);
}

// Only the grind, so it can be kept without answering or opening "More".
async function saveGrind(scope, s, btn) {
  btn.disabled = true;
  const body = {timestamp: s.timestamp, ...grindFields(scope, s)};
  try {
    const j = await (await fetch("/api/shots/rate", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json();
    if (j.error) alert(j.error);
    else grindSaved(s.timestamp, body.grindSetting);
  } catch (e) { alert(String(e)); }
  await redraw();
  btn.disabled = false;
}

async function rateShot(scope, s, btn) {
  const ts = s.timestamp;
  const on = scope.querySelector(`.star[data-ts="${ts}"].on`);
  const body = {timestamp: ts,
    rating: on ? Number(on.getAttribute("data-rate")) : null,
    notes: (scope.querySelector(`.notes[data-ts="${ts}"]`) || {}).value ?? null,
    ...grindFields(scope, s),
    yieldGrams: (scope.querySelector(`.yield[data-ts="${ts}"]`) || {}).value ?? null,
    profileName: (scope.querySelector(`.prof[data-ts="${ts}"]`) || {}).value ?? null};
  const label = btn.textContent, noted = !!(body.notes || "").trim();
  btn.disabled = true; btn.textContent = noted ? "Reading…" : "…";
  tasteErrors.delete(ts);
  if (noted) {
    tasteBusy.add(ts);
    // The shot's other save button waits too.
    scope.querySelectorAll(`.rsave[data-ts="${ts}"]`).forEach(b => b.disabled = true);
  }
  try {
    const j = await (await fetch("/api/shots/rate", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)})).json();
    if (j.error) alert(j.error);
    else {
      grindSaved(ts, body.grindSetting);
      // Reading a note takes seconds: keep whatever was changed meanwhile.
      const d = {...draft(ts)}, edited = d.notes !== undefined && d.notes !== body.notes;
      for (const [key, sent] of [["notes","notes"], ["yield","yieldGrams"], ["prof","profileName"], ["rating","rating"]])
        if (d[key] === body[sent]) delete d[key];
      drafts.set(ts, d);
      if (j.tasteError && !edited) tasteErrors.set(ts, j.tasteError);
    }
  } catch (e) { alert(String(e)); }
  finally { tasteBusy.delete(ts); btn.disabled = false; btn.textContent = label; redraw(); }
}

// A recipe verdict can be pushed; the push flow (preview + confirm) is unchanged.
function applyFix(s) {
  const sug = s.diagnosis && s.diagnosis.suggested;
  if (!sug || !s.profileName) return;
  // The bean's full name, so the fix replaces its profile instead of adding one
  // that has lost the roaster.
  const c = savedCoffees.find(x => x.id === s.coffeeId);
  const had = (sug.from || {}).yieldGrams || (s.settings || {}).targetYieldGrams || s.yieldGrams || s.finalWeightGrams;
  const grams = g => Math.round(g) || null;
  // All three, so nothing is typed and only the suggested one changes.
  openPush(s.profileName, s.profileSource || "community",
           {temperature: sug.temperature || s.targetTemperatureC,
            doseGrams: doseFor(c),
            yieldGrams: grams(sug.yieldGrams || had)},
           c ? {id: c.id, name: c.name, roaster: c.roaster || ""} : {name: s.coffeeName || "", roaster: ""});
  pushedFromShot = s.timestamp;   // after openPush, which clears it
  pushWas = {temperature: s.targetTemperatureC, yieldGrams: grams(had)};
  checkOverrides();
}

async function assignShot(ts, id) {
  if (!id) return;
  try {
    const j = await (await fetch("/api/shots/assign", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({timestamp: ts, coffeeId: id})})).json();
    if (!j.ok) alert(j.error || "Couldn't file that shot.");
  } catch (e) { alert(String(e)); }
  await redraw();
}

// The newest shot's card shows its curve unasked. It is redrawn with the card, so
// keep what was fetched, and remember if you closed it.
let leadChart = {ts: null};
async function showLeadChart(ts) {
  if (leadChart.ts !== ts) leadChart = {ts, html: "", closed: false, loading: false};
  const mine = leadChart, find = () => $("lastShot").querySelector(`[id="chart-${ts}"]`), box = find();
  if (mine.closed || !box) return;
  box.innerHTML = mine.html || "…";
  if (mine.html || mine.loading) return;
  mine.loading = true;
  const got = await fetchChart(ts);
  mine.loading = false;
  if (got.ok) mine.html = got.html;          // a failure is tried again on the next redraw
  const now = find();                        // the card may have been redrawn meanwhile
  if (now && leadChart === mine && !mine.closed) now.innerHTML = got.html;
}

async function fetchChart(ts) {
  try {
    const j = await (await fetch("/api/shots/trace", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({timestamp: ts})})).json();
    return j.trace ? {ok: true, html: shotChart(j.trace, j)}
                   : {ok: false, html: esc(j.error || "no trace")};
  } catch (e) { return {ok: false, html: esc(String(e))}; }
}

async function toggleChart(scope, ts) {
  const box = scope.querySelector(`[id="chart-${ts}"]`);
  if (!box) return;
  if (scope.id === "lastShot") {
    leadChart.closed = !!box.innerHTML;
    if (leadChart.closed) box.innerHTML = ""; else showLeadChart(ts);
    return;
  }
  if (box.innerHTML) { box.innerHTML = ""; return; }
  box.textContent = "…";
  box.innerHTML = (await fetchChart(ts)).html;
}

// Two Y scales, because the numbers are not comparable: pressure and flow share
// a 0-12 left axis (bar and g/s land in the same range on this machine), weight
// gets its own right axis in grams. Both are labelled — an unlabelled curve is a
// shape, not a measurement.
function shotChart(tr, meta) {
  const t = tr.t || [];
  const none = `<div class="muted" style="margin-top:10px">No curve — this shot recorded no readings.</div>`;
  if (t.length < 2) return none;
  // Compact is the same renderer at card size — a second chart function would
  // be a second thing to keep honest.
  const small = meta && meta.compact;
  const W = 320, H = small ? 160 : 220, ML = 24, MR = small ? 10 : 30, MT = 20, MB = 34;
  const x0 = ML, x1 = W - MR, y0 = MT, y1 = H - MB;
  const t0 = t[0], tEnd = t[t.length - 1] || 1, span = (tEnd - t0) || 1;
  const X = v => x0 + (x1 - x0) * ((v - t0) / span);
  const Y = (v, hi) => y1 - (y1 - y0) * Math.min(1, Math.max(0, v / hi));

  const has = k => (tr[k] || []).some(v => v !== null && v !== undefined && v !== 0);
  const peak = k => Math.max(0, ...(tr[k] || []).filter(v => v !== null && v !== undefined));

  // Left axis holds bar and g/s; right axis holds grams, rounded to a round number.
  const LEFT_HI = Math.max(12, Math.ceil(Math.max(peak("pressure"), peak("flow")) / 3) * 3);
  // Only what is actually drawn on the right axis sets its scale — waterPumped
  // runs well above the yield and would squash the weight curve into the floor.
  const RIGHT_HI = Math.max(20, Math.ceil(peak("weight") / 20) * 20);

  const series = [
    {key:"pressure",       label:(meta && meta.commanded) ? "commanded pressure" : "pressure",
                                                 unit:"bar",  hi:LEFT_HI,  colour:"var(--accent)"},
    {key:"targetPressure", label:"target / limit bar", unit:"bar",  hi:LEFT_HI,  colour:"var(--accent)", dash:"4 3", faint:1},
    {key:"flow",           label:(meta && meta.commanded) ? "commanded flow"
                                  : (meta && meta.flowDerived) ? "flow (from weight)" : "flow",
                                                 unit:(meta && meta.commanded) ? "ml/s" : "g/s",
                                                 hi:LEFT_HI,  colour:"var(--good)"},
    {key:"targetFlow",     label:"target flow",  unit:"g/s",  hi:LEFT_HI,  colour:"var(--good)", dash:"4 3", faint:1},
    {key:"weight",         label:"weight",       unit:"g",    hi:RIGHT_HI, colour:"var(--ink)", right:1},
  ];

  let paths = "", legend = "";
  for (const sr of series) {
    if (!has(sr.key)) continue;          // absent, or a flat zero: not a measurement
    const vals = tr[sr.key];
    let d = "", pen = false;
    vals.forEach((v, i) => {
      if (v === null || v === undefined) { pen = false; return; }
      d += (pen ? "L" : "M") + X(t[i]).toFixed(1) + "," + Y(v, sr.hi).toFixed(1) + " ";
      pen = true;
    });
    paths += `<path d="${d}" fill="none" stroke="${sr.colour}" stroke-width="${sr.faint ? 1.1 : 1.8}"
      ${sr.dash ? `stroke-dasharray="${sr.dash}"` : ""} ${sr.faint ? 'opacity="0.45"' : ""}
      stroke-linejoin="round" stroke-linecap="round"/>`;
    legend += `<span><i style="background:${sr.colour}${sr.faint ? ";opacity:.45" : ""}"></i>${esc(sr.label)}
      <b>${peak(sr.key).toFixed(1)} ${esc(sr.unit)}</b></span>`;
  }
  if (!paths) return none;

  // Four bands, so the left and right axes share their gridlines.
  const BANDS = 4;
  let grid = "", ticks = "";
  for (let i = 0; i <= BANDS; i++) {
    const y = y1 - (y1 - y0) * (i / BANDS);
    grid += `<line x1="${x0}" y1="${y.toFixed(1)}" x2="${x1}" y2="${y.toFixed(1)}"
      stroke="var(--line)" stroke-width="1"${i ? ' opacity="0.55"' : ""}/>`;
    ticks += `<text x="${x0 - 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="end"
        class="ax">${(LEFT_HI * i / BANDS).toFixed(0)}</text>` +
      (small ? "" : `<text x="${x1 + 6}" y="${(y + 3.5).toFixed(1)}" text-anchor="start"
        class="ax">${(RIGHT_HI * i / BANDS).toFixed(0)}</text>`);
  }
  // Time ticks: every 10s, or every 5s on a short shot.
  const step = [5, 10, 20, 30].find(n => span / n <= 8) || 60;
  for (let k = step; k <= span; k += step) {
    const px = X(t0 + k);
    grid += `<line x1="${px.toFixed(1)}" y1="${y0}" x2="${px.toFixed(1)}" y2="${y1}"
      stroke="var(--line)" stroke-width="1" opacity="0.45"/>`;
    ticks += `<text x="${px.toFixed(1)}" y="${y1 + 16}" text-anchor="middle" class="ax">${k}</text>`;
  }
  const axes = `<line x1="${x0}" y1="${y0}" x2="${x0}" y2="${y1}" stroke="var(--line)"/>` +
    (small ? "" : `<line x1="${x1}" y1="${y0}" x2="${x1}" y2="${y1}" stroke="var(--line)"/>`);
  const titles = `<text x="0" y="${y0 - 9}" class="ax">${small ? "bar · ml/s" : "bar · g/s"}</text>` +
    (small ? "" : `<text x="${W}" y="${y0 - 9}" text-anchor="end" class="ax">g</text>`) +
    `<text x="${((x0 + x1) / 2).toFixed(1)}" y="${H - 3}" text-anchor="middle" class="ax">seconds</text>`;

  return `<svg viewBox="0 0 ${W} ${H}" role="img"
      aria-label="Shot curve: pressure and flow against the left axis, weight against the right.">
      ${grid}${axes}${paths}${ticks}${titles}
    </svg><div class="legend">${legend}<span>${span.toFixed(1)}s total</span></div>`;
}

// ── power + settings ────────────────────────────────────────────────────
$("powerBtn").onclick = $("mPower").onclick = async e => {
  const b = e.currentTarget, turningOn = b.textContent.indexOf("start") === 0;
  b.disabled = true; b.textContent = "…";
  try {
    const j = await (await fetch("/api/power", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({on: turningOn})})).json();
    if (j.error) alert(j.error);
  } catch (e) { alert(String(e)); }
  finally { b.disabled = false; refresh(); }
};
$("machineHostBtn").onclick = async () => {
  const host = $("machineHost").value.trim();
  if (!host) return;
  await fetch("/api/machine-host", {method:"POST", headers:{"Content-Type":"application/json"},
    body: JSON.stringify({host})});
  frameLoaded = false;
  refresh();
};

loadSaved();
loadCanScan();
loadProfiles();
// Every second while a shot runs, else every two.
async function poll() {
  try { await refresh(); } finally { setTimeout(poll, capturing ? 1000 : 2000); }
}
poll();
// The machine is usually off when the page loads; pick its profiles up
// once it comes on, then stop asking.
const profilePoll = setInterval(async () => {
  if (profileNames.machine.length) { clearInterval(profilePoll); return; }
  await loadProfiles();
  await loadMachineProfiles();
}, 30000);
history.replaceState(null, "");   // a reload must not keep an old screen's entry
showView("shot");   // always start where the work is
</script>
</body>
</html>
"""


# Names a home network hands out. Anything else needs GPA_ALLOWED_HOSTS.
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localhost")


def _is_local_name(host: str) -> bool:
    """Is this a name only someone on this network would type?

    Guards against DNS rebinding: a website can point its own domain at this
    box, and then its requests look same-origin. They still carry that domain.
    """
    host = host.lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    allowed = {h.strip().lower() for h in os.environ.get("GPA_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return bool(host) and ("." not in host or host.endswith(_LOCAL_SUFFIXES) or host in allowed)


def refusal(headers) -> str | None:
    """Why a command or a data read must not run, or None if it may.

    There is no login: being on the network is the permission. But a browser on
    the network also runs other people's pages, and any of them can send a POST
    here. Without this, a web page could push a profile or switch a boiler on.
    A GET under /api/ is checked too: a domain rebound to this box could
    otherwise read the coffees and shots.

    A request with no Origin and no Sec-Fetch-Site didn't come from a browser
    page (curl, a script), so it is judged on Host alone.
    """
    host = (headers.get("Host") or "").strip().lower()
    try:
        name = urllib.parse.urlsplit(f"//{host}").hostname or ""
    except ValueError:
        name = ""
    if not _is_local_name(name):
        return (f"Refused: '{name}' isn't a local address. If it is yours, add it to "
                "GPA_ALLOWED_HOSTS.")
    origin = headers.get("Origin")
    if origin is not None:
        # Compared without the scheme so a TLS proxy in front still works.
        _, sep, rest = origin.strip().lower().partition("://")
        if not sep or rest != host:
            return "Refused: this request came from another website."
    elif (headers.get("Sec-Fetch-Site") or "same-origin").lower() not in ("same-origin", "none"):
        return "Refused: this request came from another website."
    return None


_GRIND_SOURCES = (None, "typed", "carried")


def _grind_updates(body: dict) -> dict:
    """The grind fields a request changes. Not sent: left alone. Empty: both go."""
    if body.get("grindSetting") is None:
        return {}
    grind = str(body["grindSetting"]).strip() or None
    updates = {"grindSetting": grind}
    if grind is None or body.get("grindSource"):
        updates["grindSource"] = body.get("grindSource") if grind else None
    return updates


def _coffee_from_form(form: dict) -> dict:
    """The coffee form as a coffee dict. Raises ValueError without a roast level."""
    return coffee_input.build_coffee(
        roast_level=form.get("roastLevel", ""),
        name=form.get("name", ""),
        roaster=form.get("roaster", ""),
        area=form.get("area", ""),
        altitude=coffee_input.parse_altitude(form.get("altitude", "")),
        variety=form.get("variety", ""),
        process=coffee_input.match_process(form.get("process", "")),
        roast_date=coffee_input.parse_roast_date(form.get("roastDate", "")),
        notes=form.get("notes", ""),
        is_blend=bool(form.get("isBlend")),
        robusta_percent=coffee_input.parse_percent(form.get("robustaPercent", "")),
    )


def _coffees(data_dir: pathlib.Path) -> list[dict]:
    """The saved coffees for the page, each with its days since roast: the page
    never does date arithmetic."""
    records = store.list_coffees(data_dir)
    for record in records:
        try:
            roasted = date.fromisoformat(record["bagRoastDate"])
        except (KeyError, TypeError, ValueError):
            continue
        record["daysSinceRoast"] = (clock.today() - roasted).days
    return records


class _Handler(BaseHTTPRequestHandler):
    data_dir: pathlib.Path
    machine_host: str
    watcher: "capture.Watcher | None" = None
    power: "power.PowerGuard | None" = None
    card_import: "card.AutoImport | None" = None

    def log_message(self, fmt, *args):  # quieter than the default
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, obj, status=200):
        # ensure_ascii=False keeps Hebrew/Unicode readable over the wire.
        payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not length:
            return {}
        if length > _MAX_BODY_BYTES:
            raise ValueError("Request body too large.")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def _refused(self) -> bool:
        """Answer 403 and say so when `refusal` objects."""
        why = refusal(self.headers)
        if why:
            log.warning("%s (%s from %s)", why, self.path, self.address_string())
            self.close_connection = True      # any body is left unread
            self._send_json({"error": why}, status=403)
        return bool(why)

    def do_GET(self):
        if self.path.startswith("/api/") and self._refused():
            return
        if self.path in ("/", "/index.html"):
            body = _PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            # No other site may frame this page and trick a click out of you.
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/font.woff2":
            self._send_font()
        elif self.path == "/api/coffees":
            self._send_json({"coffees": _coffees(self.data_dir)})
        elif self.path.partition("?")[0] == "/api/shots":
            self._handle_shots_page()
        elif self.path == "/api/profiles":
            self._handle_profiles()
        elif self.path == "/api/machine":
            self._handle_machine()
        elif self.path == "/api/calibration":
            self._send_json(calibrate.coefficients(self.data_dir, write=True))
        elif self.path == "/api/machine-profiles":
            self._handle_machine_profiles()
        elif self.path == "/api/prefs":
            self._send_json(self._prefs_payload())
        else:
            self.send_error(404)

    def _send_font(self):
        body = _FONT.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "font/woff2")
        self.send_header("Cache-Control", "max-age=604800")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self._refused():
            return
        try:
            if self.path == "/api/recommend":
                self._handle_recommend()
            elif self.path == "/api/apply":
                self._handle_apply()
            elif self.path == "/api/coffees/save":
                self._handle_coffee_save()
            elif self.path == "/api/coffees/delete":
                self._handle_coffee_delete()
            elif self.path == "/api/extract":
                self._handle_extract()
            elif self.path == "/api/active-coffee":
                self._handle_active_coffee()
            elif self.path == "/api/shots/assign":
                self._handle_shot_assign()
            elif self.path == "/api/machine-host":
                self._handle_machine_host()
            elif self.path == "/api/power":
                self._handle_power()
            elif self.path == "/api/shots/rate":
                self._handle_shot_rate()
            elif self.path == "/api/shots/verdict":
                self._handle_shot_verdict()
            elif self.path == "/api/shots/trace":
                self._handle_shot_trace()
            elif self.path == "/api/calibration":
                self._handle_calibration()
            elif self.path == "/api/simulate":
                self._handle_simulate()
            elif self.path == "/api/prefs":
                self._handle_prefs()
            else:
                self.send_error(404)
        except Exception as exc:  # never leak a stack trace to the browser
            log.exception("request failed")
            self._send_json({"error": f"Server error: {exc}"}, status=500)

    def _handle_shots_page(self):
        """One page of older shots. Read-only."""
        query = urllib.parse.parse_qs(self.path.partition("?")[2], keep_blank_values=True)
        try:
            page = shots.page(self.data_dir, query.get("before", [None])[0])
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        self._send_json(page)

    def _handle_recommend(self):
        self._touch_power()
        form = self._read_json()
        if form.get("coffeeId"):        # a saved coffee: read it, don't rewrite it
            self._recommend_saved(str(form["coffeeId"]))
            return
        try:
            coffee = _coffee_from_form(form)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        # Remember this bean for next time (no-op if it has no name).
        store.save_coffee(self.data_dir, coffee)
        saved_id = store.record_slug(coffee["name"], coffee.get("roaster", "")) if coffee.get("name") else None

        # The form has no boxes for these, so what was pinned to the bean earlier
        # has to come from the saved record.
        record = store.load_by_shot_id(self.data_dir, saved_id) or {}
        coffee.update({k: record[k] for k in store.PINNED_FIELDS if k in record})
        self._send_recommendation(coffee, saved_id)

    def _recommend_saved(self, file: str):
        """The coffee page's recommendation, from the record as saved and the roast
        date last given for it."""
        record = next((c for c in store.list_coffees(self.data_dir) if c["file"] == file), None)
        if record is None:
            self._send_json({"error": "That coffee isn't saved any more."}, status=404)
        elif record.get("roastLevel") not in coffee_input.VALID_ROAST_LEVELS:
            self._send_json({"error": "No roast level saved. Edit the coffee and pick one."},
                            status=400)
        else:
            self._send_recommendation(
                store.record_to_coffee(record, record.get("bagRoastDate")),
                record.get("id") or file)

    def _send_recommendation(self, coffee: dict, saved_id: str | None):
        profiles = engine.load_profiles(self.data_dir)
        rec = engine.recommend(coffee, profiles, self.data_dir)
        # Put the generated profile on disk under its own source, so pushing it
        # is the ordinary load-by-name path with the same preview, bounds check
        # and confirmation — there is no second way to reach the machine.
        if rec.get("generated"):
            machine.save_generated_profile(self.data_dir, rec["generated"]["profile"])
        self._send_json({"coffee": coffee, "recommendation": rec, "savedCoffeeId": saved_id})

    def _handle_coffee_save(self):
        """Add a coffee to the list, or merge into it, with no recommendation.

        `replace` with `id` is the edit screen: what the form shows becomes what
        is saved, so an emptied box is emptied on disk. Name and roaster stay."""
        form = self._read_json()
        old = None
        if form.get("replace"):
            old = next((c for c in store.list_coffees(self.data_dir)
                        if c["file"] == form.get("id")), None)
            if old is None:
                self._send_json({"error": "That coffee isn't saved any more."}, status=404)
                return
            form = {**form, "name": old.get("name", ""), "roaster": old.get("roaster", "")}
        error = None
        if not str(form.get("name") or "").strip():
            error = "Give the coffee a name."
        elif str(form.get("roastLevel") or "").strip().lower() not in coffee_input.VALID_ROAST_LEVELS:
            error = "Pick a roast level."
        else:
            # Saving something unreadable would silently drop it.
            for key, parse, what in (("roastDate", coffee_input.parse_roast_date, "roast date"),
                                     ("altitude", coffee_input.parse_altitude, "altitude")):
                text = str(form.get(key) or "").strip()
                if text and not parse(text):
                    error = f"I can't read that {what}."
        if error:
            self._send_json({"error": error}, status=400)
            return
        coffee = _coffee_from_form(form)
        slug = old["file"] if old else store.record_slug(coffee["name"], coffee.get("roaster", ""))
        there = next((c for c in store.list_coffees(self.data_dir) if c["file"] == slug), None)
        same = lambda c: [" ".join(str(c.get(k) or "").split()).lower() for k in ("name", "roaster")]
        # Two different pairs can make one file name ("Guji" + "Lot 5", "Guji Lot" + "5").
        if there and not old and same(there) != same(coffee):
            by = f" by {there['roaster']}" if there.get("roaster") else ""
            self._send_json({"error": f"'{there.get('name', '')}'{by} is already saved under almost "
                             "the same name. Change the name or roaster a little."}, status=400)
            return
        existed = there is not None
        store.save_coffee(self.data_dir, coffee, replace=bool(old), file=slug, new_bag=True)
        self._send_json({"id": slug, "existed": existed, "coffees": _coffees(self.data_dir)})

    def _handle_coffee_delete(self):
        body = self._read_json()
        # Say whether it worked. Swallowing the result is how a delete button
        # that never deleted anything looked like a working one for a week.
        deleted = store.delete_coffee(self.data_dir, body.get("id", ""), by_name=False)
        self._send_json({"deleted": deleted, "coffees": _coffees(self.data_dir)})

    def _handle_extract(self):
        body = self._read_json()
        image_b64 = body.get("imageBase64", "")
        media_type = body.get("mediaType", "image/jpeg")
        try:
            fields = vision.extract_coffee_from_image(image_b64, media_type)
        except (RuntimeError, ValueError) as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        self._send_json({"fields": fields})

    def _handle_machine(self):
        if self.watcher:
            snap = self.watcher.snapshot()
        else:
            snap = {"online": False, "capturing": False, "host": self.machine_host, "lastError": None}
        if self.card_import and (warning := self.card_import.warning()):
            snap["warnings"] = snap.get("warnings", []) + [warning]
        snap["recentShots"] = shots.recent_summaries(self.data_dir)
        snap["days"] = [str(clock.today()), str(clock.today() - timedelta(days=1))]
        # PowerGuard.snapshot() is redacted by construction — no local key here.
        snap["power"] = self.power.snapshot() if self.power else {"configured": False}
        # NOTE: deliberately no self.power.touch() — the page polls this every
        # 2s, so counting it as activity would disable the idle auto-off.
        self._send_json(snap)

    def _handle_profiles(self):
        """Profile names to choose between — the machine's, plus the local library.

        Read-only: a GET to /api/profiles/all, cached so this still answers with
        the machine switched off.
        """
        on_machine = machine.list_profiles(self.machine_host, self.data_dir)
        names = [p["name"] for p in on_machine]
        # Read the name out of each file rather than un-mangling the filename —
        # safe_filename is lossy ("IUIUIU_Classic__ZA_.json").
        library = set()
        for source in ("stock", "community"):
            d = self.data_dir / "profiles" / source
            for f in sorted(d.glob("*.json")) if d.exists() else []:
                try:
                    name = (json.loads(f.read_text()).get("name") or "").strip()
                except Exception:
                    continue
                if name:
                    library.add(name)
        self._send_json({"machine": on_machine, "names": names,
                         "library": sorted(library - set(names))})

    def _handle_shot_rate(self):
        """Attach a rating / notes / grind to a shot and diagnose it."""
        self._touch_power()
        body = self._read_json()
        ts = (body.get("timestamp") or "").strip()
        if not ts:
            self._send_json({"error": "No shot given."}, status=400)
            return
        updates = {}
        if body.get("rating") is not None:
            updates["rating"] = int(body["rating"])
        if body.get("notes") is not None:
            updates["notes"] = str(body["notes"]).strip() or None
        if body.get("grindSource") not in _GRIND_SOURCES:
            self._send_json({"error": "Unknown grind source."}, status=400)
            return
        updates.update(_grind_updates(body))
        if body.get("yieldGrams") is not None:
            raw_yield = str(body["yieldGrams"]).strip()
            try:
                updates["yieldGrams"] = round(float(raw_yield), 1) if raw_yield else None
            except ValueError:
                updates["yieldGrams"] = None
        # You may have brewed on a different profile than the one we suggested.
        # Correcting it here re-diagnoses against the profile that actually ran.
        chosen_profile = (body.get("profileName") or "").strip()
        if chosen_profile:
            updates["profileName"] = chosen_profile
            updates["profileSource"] = (
                machine.profile_source_of(self.data_dir, chosen_profile) or "machine"
            )
        shot = shots.annotate_shot(self.data_dir, ts, **updates)
        if shot is None:
            self._send_json({"error": "No shot with that timestamp."}, status=404)
            return

        reply, note = {}, shot.get("notes")
        if ("notes" in updates and note and not diagnose.taste_from_notes(note)
                and (shot.get("tasteRead") or {}).get("note") != note
                and vision.can_read_notes()):
            read = {}
            try:
                read["tasteRead"] = {"note": note, "tastes": vision.read_taste_note(note)}
            except Exception as exc:
                log.warning("Couldn't read a taste note: %s", type(exc).__name__)
                reply["tasteError"] = ("Saved. Gemini couldn't read the note just now, so this "
                                       "advice doesn't use it. Save again to retry.")
            # The shot may have been edited while Gemini was thinking.
            shot = shots.annotate_shot(self.data_dir, ts, **read) or shot

        result = diagnose.for_shot(self.data_dir, shot)
        shots.annotate_shot(self.data_dir, ts, diagnosis=diagnose.stored(result))
        self._send_json({**reply, "diagnosis": result})

    def _prefs_payload(self) -> dict:
        current = prefs.load(self.data_dir)
        return {
            **current,
            "maxTemperatureOffsetC": prefs.MAX_TEMPERATURE_OFFSET_C,
            "maxRatioOffset": prefs.MAX_RATIO_OFFSET,
            "summary": prefs.describe(self.data_dir),
            "canScan": vision.configured(),     # never the key itself
            # Which learned offsets your preference is currently standing in for.
            "supersedesCalibration": [
                field for field, offset in
                (("temperature", current["temperatureOffsetC"]), ("ratio", current["ratioOffset"]))
                if offset
            ],
        }

    def _handle_prefs(self):
        """Set the standing offsets. Bounded in prefs.py, never learned from."""
        body = self._read_json()
        if body.get("reset"):
            prefs.reset(self.data_dir)
        else:
            prefs.save(
                self.data_dir,
                temperatureOffsetC=body.get("temperatureOffsetC"),
                ratioOffset=body.get("ratioOffset"),
                enabled=body.get("enabled"),
            )
        self._send_json(self._prefs_payload())

    def _handle_simulate(self):
        """Every profile in the library, graded against one saved bean.

        Read-only, and it grades against exactly the target the recommendation is
        built from (engine.recipe_for) so the screen and the engine can't drift
        into answering different questions.
        """
        body = self._read_json()
        coffee = None
        if body.get("coffeeId"):
            record = store.load_by_shot_id(self.data_dir, body["coffeeId"])
            if record:
                # The stored record is used as-is rather than through
                # record_to_coffee, which re-tags the id with today's date. Shots
                # are filed under the bare slug, so the date-tagged form would
                # find no history at all.
                coffee = {k: v for k, v in record.items() if k not in ("savedAt", "file")}
        if coffee is None:
            try:
                coffee = coffee_input.build_coffee(
                    roast_level=body.get("roastLevel", ""),
                    name=body.get("name", ""),
                    roaster=body.get("roaster", ""),
                )
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
                return
        if not coffee.get("roastLevel"):
            self._send_json({"error": "That bean has no roast level saved, so it "
                                      "can't be graded."}, status=400)
            return

        profiles = engine.load_profiles(self.data_dir)
        result = preview.compare(
            coffee, profiles, self.data_dir,
            raw_lookup=lambda p: machine.load_raw_profile(
                self.data_dir, p.get("source", "stock"), p.get("name", "")),
            reference=(body.get("reference") or None),
        )
        result["coffee"] = {"id": coffee.get("id"), "name": coffee.get("name"),
                            "roastLevel": coffee.get("roastLevel")}
        self._send_json(result)

    def _handle_calibration(self):
        """Switch calibration on or off. Nothing else here is writable.

        There is no endpoint that sets a coefficient: they are a pure function
        of the shot log, so the only meaningful control is whether they are
        consulted at all.
        """
        body = self._read_json()
        calibrate.set_enabled(self.data_dir, bool(body.get("enabled")))
        self._send_json(calibrate.coefficients(self.data_dir, write=True))

    def _handle_shot_trace(self):
        """One shot's curve, thinned for plotting. Read-only, local data only."""
        ts = (self._read_json().get("timestamp") or "").strip()
        shot = next((s for s in shots.list_shots(self.data_dir) if s.get("timestamp") == ts), None)
        if shot is None:
            self._send_json({"error": "No shot with that timestamp."}, status=404)
            return
        trace = diagnose.downsample_trace(shot.get("trace") or {})
        self._send_json({
            "trace": trace,
            "flowDerived": bool(trace.pop("flowDerived", False)),
            "source": shot.get("source") or {},
        })

    def _touch_power(self):
        """Mark deliberate activity so the idle auto-off backs off.

        Only real actions call this. The 2-second /api/machine poll must not, or
        an open browser tab would keep a mains boiler energised indefinitely.
        """
        if self.power:
            self.power.touch()

    def _handle_power(self):
        """Switch mains power to the machine. One click, no confirm (user's call);
        the 45-minute idle auto-off in PowerGuard is the compensating safeguard."""
        if not self.power or not self.power.snapshot()["configured"]:
            self._send_json({"error": "No smart plug configured. Run `recommend power setup`."},
                            status=400)
            return
        want = bool(self._read_json().get("on"))
        try:
            state = self.power.set(want)
        except power.PlugUnavailable as exc:
            self._send_json({"error": str(exc)}, status=502)
            return
        self._send_json({"on": state, **self.power.snapshot()})

    def _handle_machine_host(self):
        """Repoint the watcher at a new address without restarting the server.

        mDNS isn't resolvable everywhere, so being able to fix this from the
        phone that's standing next to the machine matters more than tidiness.
        """
        host = (self._read_json().get("host") or "").strip()
        if not host:
            self._send_json({"error": "No address given."}, status=400)
            return
        shots.set_machine_host(self.data_dir, host)
        type(self).machine_host = host
        if self.watcher:
            self.watcher.set_host(host)
        log.info("Machine address set to %s", host)
        self._send_json({"host": host})

    def _handle_active_coffee(self):
        self._touch_power()
        body = self._read_json()
        state = shots.set_active_coffee(
            self.data_dir,
            body.get("coffeeId", ""),
            body.get("coffeeName", ""),
            body.get("profileName", ""),
            body.get("profileSource", ""),
        )
        reply = {"activeCoffee": state}
        switched = select_active(self.data_dir, self.machine_host)
        if switched:
            reply["machine"] = switched
        self._send_json(reply)

    def _handle_shot_verdict(self):
        """Save "better / same / worse than the last one". Null clears it."""
        self._touch_power()
        try:
            body = self._read_json()
        except ValueError:
            body = None
        if not (isinstance(body, dict)
                and isinstance(body.get("timestamp"), str) and body["timestamp"]
                and "verdict" in body and body["verdict"] in (None, "better", "same", "worse")
                and isinstance(body.get("comparedTo"), (str, type(None)))
                and isinstance(body.get("grindSetting"), (str, int, float, type(None)))
                and body.get("grindSource") in _GRIND_SOURCES):
            self._send_json({"error": "That isn't an answer I understand."}, status=400)
            return
        ts, verdict = body["timestamp"], body["verdict"]
        # One lock from reading to writing, so no new shot can land in between.
        with jsonfile.lock(self.data_dir / "shots"):
            records = shots.list_shots(self.data_dir)
            shot = next((s for s in records if s.get("timestamp") == ts), None)
            previous = shot and shots.previous_shot(records, shot)
            error = None
            if shot is None:
                error = 404, "No shot with that timestamp."
            elif verdict and previous is None:
                error = 400, "There's no earlier shot to compare this one with."
            elif verdict and previous["timestamp"] != body.get("comparedTo"):
                error = 409, "A newer shot came in. Check which one you're comparing."
            else:
                shots.annotate_shot(
                    self.data_dir, ts, verdict=verdict,
                    comparedTo=previous["timestamp"] if verdict else None,
                    **_grind_updates(body))
        if error:
            self._send_json({"error": error[1]}, status=error[0])
            return
        self._send_json({"ok": True, "recentShots": shots.recent_summaries(self.data_dir)})

    def _handle_shot_assign(self):
        self._touch_power()
        body = self._read_json()
        ok = shots.assign_shot(self.data_dir, body.get("timestamp", ""), body.get("coffeeId", ""))
        self._send_json({"ok": ok, "recentShots": shots.recent_summaries(self.data_dir)})

    def _handle_apply(self):
        self._touch_power()
        body = self._read_json()
        name = body.get("name", "")
        source = body.get("source", "")
        confirm = bool(body.get("confirm"))

        params = {
            "temperature": body.get("temperature"),
            "doseGrams": body.get("doseGrams"),
            "yieldGrams": body.get("yieldGrams"),
        }
        # Decided afresh on the confirming call too, rather than trusting what the
        # browser sends back: the machine may have changed since the preview.
        prepared = machine.prepare_push(
            self.machine_host, self.data_dir, source, name,
            machine.profile_name_for(body.get("coffeeName", ""), body.get("coffeeRoaster", "")),
            params)
        if prepared is None:
            self._send_json(
                {"error": f"Profile '{name}' ({source}) not found in the synced library."},
                status=404,
            )
            return

        if not confirm:
            action, changes = machine.push_lines(prepared)
            self._send_json(
                {
                    "profile": prepared["profile"],
                    "bounds": prepared["bounds"],
                    "boundsOk": prepared["boundsOk"],
                    "newName": prepared["newName"],
                    "canPush": prepared["raw"] is not None,
                    "action": action,
                    "changes": changes,
                }
            )
            return

        result = machine.push_prepared(prepared)

        # Only after the push actually succeeded: remembering numbers that never
        # reached the machine would leave the bean pinned to a shot you didn't pull.
        remember = (body.get("rememberFor") or "").strip()
        if remember and result.get("status") == "pushed":
            saved = self._remember_for_bean(remember, params)
            if saved:
                result["remembered"] = saved
        self._send_json(result)

    def _remember_for_bean(self, coffee_id: str, params: dict) -> dict | None:
        """Pin these numbers to a saved bean, so the next recommendation opens there.

        Additive: three optional properties on the coffee record and nothing else
        touched. `engine._apply_overrides` reads them back as Stage 2c.
        """
        record = store.load_by_shot_id(self.data_dir, coffee_id)
        if record is None:
            return None
        pinned = {}
        if params.get("temperature") is not None:
            record["preferredTemperatureC"] = params["temperature"]
            pinned["temperature"] = params["temperature"]
        dose, yield_g = params.get("doseGrams"), params.get("yieldGrams")
        if dose:
            record["preferredDoseGrams"] = dose
            pinned["doseGrams"] = dose
        if dose and yield_g:
            # Stored as the ratio, not the yield: the ratio is what survives a
            # change of dose, and it is the form the engine reasons in.
            record["preferredRatio"] = engine._format_ratio(yield_g / dose)
            pinned["ratio"] = record["preferredRatio"]
        if not pinned:
            return None
        store.save_coffee(self.data_dir, record)
        return pinned

    def _handle_machine_profiles(self):
        """Machine profiles grouped by bean, with what separates each version.

        The machine keeps a flat list of names and no history, so without this
        two profiles for the same bag are indistinguishable a month later.
        """
        fams: dict = {}
        for p in machine.list_profiles(self.machine_host, self.data_dir):
            base, version = machine.split_version(p["name"])
            fams.setdefault(base, []).append({**p, "version": version})

        out = []
        for base, members in sorted(fams.items()):
            members.sort(key=lambda m: (m["version"], m["id"]))
            versions, previous = [], None
            for m in members:
                body = machine.fetch_profile_body(self.machine_host, m["id"])
                entry = {"id": m["id"], "name": m["name"], "selected": m["selected"],
                         "version": m["version"], "diff": ""}
                if previous is not None and body is not None and previous[1] is not None:
                    entry["diff"] = machine.describe_diff(machine.diff_bodies(previous[1], body))
                    entry["diffFrom"] = previous[0]
                versions.append(entry)
                previous = (m["name"], body)
            duplicate = len({m["name"] for m in members}) < len(members)
            out.append({"base": base, "versions": versions, "duplicate": duplicate})
        self._send_json({"families": out})


def _fill_library(data_dir: pathlib.Path, watcher: "capture.Watcher",
                  stop: threading.Event, interval: float = 30.0) -> None:
    """Keep trying until both halves of the profile library have something in
    them. The machine may only be switched on tomorrow, so this waits for it."""
    next_community = 0.0
    while not stop.is_set():
        snap = watcher.snapshot()
        # Not during a shot: the machine has better things to do.
        reachable = snap["online"] and not snap["capturing"]
        skip = time.monotonic() < next_community
        if not skip:
            next_community = time.monotonic() + sync.COMMUNITY_RETRY_S
        ready = sync.fill_missing(data_dir, watcher.host if reachable else None, skip)
        if all(ready.values()):
            return
        stop.wait(interval)


def select_active(data_dir: pathlib.Path, host: str) -> dict | None:
    """Switch the machine to the saved active coffee's profile, if there is one."""
    state = shots.get_active_coffee(data_dir)
    record = state and store.load_by_shot_id(data_dir, state["coffeeId"])
    if not record:
        return None
    return machine.select_for_bean(
        host, data_dir,
        machine.profile_name_for(record.get("name", ""), record.get("roaster", "")),
        state.get("profileSource", ""), state.get("profileName", ""))


BOOT_RETRY_S = 10


def switch_on_boot(data_dir: pathlib.Path, host) -> dict | None:
    """The machine comes on with its own default profile: put the chosen coffee's
    back. `host` is a function, as the address can change between tries."""
    for attempt in range(3):
        if attempt:
            time.sleep(BOOT_RETRY_S)
        result = select_active(data_dir, host())
        if not result or result["status"] != "offline":
            break
    log.info("Machine turned on: %s", result["message"] if result else "no coffee chosen.")
    return result


def serve(host: str, port: int, data_dir: pathlib.Path, machine_host: str) -> None:
    """Start the local web UI (blocks until Ctrl-C)."""
    _Handler.data_dir = data_dir
    _Handler.machine_host = machine_host

    # Shot start/end/save and connection failures are logged at INFO; without
    # this the watcher runs completely silently and an unreachable machine looks
    # identical to an idle one. httpx logs every poll, so it stays at WARNING.
    logging.getLogger("advisor").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    # Background shot-capture watcher — records brews from the live machine.
    guard = power.build_guard(data_dir)
    watcher = capture.Watcher(
        data_dir, machine_host, on_shot=guard.touch,
        on_boot=lambda: switch_on_boot(data_dir, lambda: _Handler.machine_host))
    watcher.start()
    _Handler.watcher = watcher
    card_import = card.AutoImport(watcher)  # fills in shots live capture missed
    card_import.start()
    _Handler.card_import = card_import

    stopping = threading.Event()
    threading.Thread(target=_fill_library, args=(data_dir, watcher, stopping),
                     name="gaggiuino-library", daemon=True).start()

    # Mains power control via the smart plug, if one has been set up. The guard
    # cuts power after an idle period; it never switches anything at shutdown,
    # so restarting the service mid-session leaves the machine alone.
    guard.start()
    _Handler.power = guard
    if guard.snapshot()["configured"]:
        print(f"Smart plug configured ({guard.plug.name}); auto-off after "
              f"{guard.idle_timeout / 60:.0f} min idle.")

    httpd = ThreadingHTTPServer((host, port), _Handler)
    url = f"http://{host}:{port}"
    print(f"Gaggiuino Profile Advisor — web UI running at {url}")
    print(f"Watching {machine_host} for shots in the background.")
    print("Open that address in your browser. Press Ctrl-C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping.")
    finally:
        stopping.set()
        card_import.stop()
        watcher.stop()
        guard.stop()
        httpd.server_close()
