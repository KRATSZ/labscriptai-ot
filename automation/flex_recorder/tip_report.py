"""Write a file:// viewer for recorded, unlabeled tip-rack image features."""

import itertools
import json
import math
import re
from pathlib import Path


def _number(x):
    return type(x) in (int, float) and math.isfinite(x)


def _matrix(data, check):
    return (
        isinstance(data, list)
        and len(data) == 8
        and all(
            isinstance(row, list) and len(row) == 12 and all(map(check, row))
            for row in data
        )
    )


def _rack(folder, item):
    rack = {
        k: item[k] for k in ("id", "slot", "model", "crop", "grid", "states", "scores")
    }
    crop = rack["crop"]
    if not isinstance(crop, str) or not re.fullmatch(
        r"crops/[A-Za-z0-9_-]+\.png", crop
    ):
        raise ValueError("Expected a local crop PNG")
    path = folder / crop
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Linked crop")
    if not path.is_file():
        rack["crop"] = None
    if (
        type(rack["id"]) is not int
        or not isinstance(rack["model"], str)
        or (rack["slot"] is not None and not isinstance(rack["slot"], str))
        or not _matrix(rack["states"], lambda s: s in ("ring", "dark", "unknown"))
        or not _matrix(rack["scores"], lambda s: _number(s) and 0 <= s <= 1)
        or not _matrix(
            rack["grid"],
            lambda p: isinstance(p, list) and len(p) == 2 and all(map(_number, p)),
        )
    ):
        raise ValueError("Invalid rack or 8 × 12 evidence")
    return rack


def write_report(folder: Path):
    """Embed only display fields. Keep PNGs beside the page, with no file:// fetch."""
    folder = Path(folder)
    records = []
    with (folder / "tips.jsonl").open(encoding="utf8") as stream:
        for line in stream:
            item = json.loads(line)
            row = {k: item[k] for k in ("seq", "time_ms", "tracking_epoch")}
            if (
                type(row["seq"]) is not int
                or type(row["tracking_epoch"]) is not int
                or not _number(row["time_ms"])
            ):
                raise ValueError("Invalid sample order or time")
            racks = [_rack(folder, r) for r in item["racks"]]
            if len({r["id"] for r in racks}) != len(racks):
                raise ValueError("Ambiguous track within sample")
            if type(item.get("skipped")) is int:
                row["skipped"] = item["skipped"]
            row["racks"] = racks
            row["rejected"] = [
                {k: r[k] for k in ("slot", "model", "reason")} for r in item["rejected"]
            ]
            records.append(row)
    if not records:
        raise ValueError("No samples to review")
    records.sort(key=lambda r: r["seq"])
    for a, b in itertools.pairwise(records):
        if (
            a["seq"] == b["seq"]
            or b["tracking_epoch"] < a["tracking_epoch"]
            or (
                a["tracking_epoch"] == b["tracking_epoch"]
                and b["time_ms"] < a["time_ms"]
            )
        ):
            raise ValueError("Invalid sample order or time")
    payload = json.dumps(records, allow_nan=False, separators=(",", ":")).replace(
        "<", r"\u003c"
    )
    target = folder / "index.html"
    if target.is_symlink() or (target.exists() and target.stat().st_nlink != 1):
        raise ValueError("Linked report")
    target.write_text(_PAGE.replace("__SAMPLES__", payload), encoding="utf8")
    return target


_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src 'self' file:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Rack evidence · Flex</title>
<style>
*{box-sizing:border-box}
:root{--ink:#122e4b;--muted:#526780;--blue:#095fc4;--line:#d6e1ef;--wash:#f2f6fb;--gold:#e79300}
body{background:var(--wash);color:var(--ink);font:17px/1.45 system-ui,sans-serif;margin:0;font-variant-numeric:tabular-nums}
main,footer{width:min(1220px,94%);margin:auto}
header,.row,.controls,.legend,.readout{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
header{margin:24px 0 16px;justify-content:space-between}
h1,h2,p,figure{margin:0}
h1{font-size:clamp(26px,3vw,36px);letter-spacing:-.035em;line-height:1.15}
h1 span{color:var(--blue)}
h2{font-size:21px;line-height:1.35;letter-spacing:-.015em}
p,footer{color:var(--muted)}
p{margin-top:5px}
a{color:var(--blue);text-underline-offset:3px}
header small{font-weight:650;background:#e2edfc;color:#134f99;border-radius:20px;padding:6px 14px}
.panel{background:white;border:1px solid var(--line);border-radius:16px;padding:18px 22px}
label,b{font-weight:650}
button,select,input{font:inherit;min-width:0;cursor:pointer;accent-color:var(--blue)}
button,select{color:var(--ink);background:white;border-radius:9px;border:1px solid #bacbdf;padding:6px 12px;min-height:42px}
button{font-weight:600}
button:hover:not(:disabled),select:hover:not(:disabled){background:#eef6ff;border-color:var(--blue)}
:focus-visible{outline:3px solid var(--blue);outline-offset:2px}
:disabled{cursor:default;opacity:.58}
.controls{flex-wrap:nowrap;gap:10px}
#slider{flex:1;margin:0 6px;height:36px}
#clock{font-size:23px;font-weight:690;color:var(--blue)}
#sample,#meta,.muted{color:var(--muted)}
#sample{min-width:128px;text-align:right}
#prev,#next{font-size:24px;line-height:1;padding:0 14px}
#next{color:white;background:var(--blue);border-color:var(--blue)}
#next:hover:not(:disabled){background:#004da5}
.tools{display:grid;grid-template-columns:1fr 1fr;gap:24px;margin-top:12px;border-top:1px solid var(--line);padding-top:14px}
.tools select{flex:1;max-width:100%;text-overflow:ellipsis}
.tools .row{flex-wrap:nowrap;min-width:0}.tools select{width:0}
#meta,#rejected,#detail{overflow-wrap:anywhere}
#meta,#rejected{font-size:16px;margin-top:10px}
#gap{color:#815100;font-weight:650;margin-top:9px}
#rejected{background:#f3f6fa;color:#42556e;border-radius:9px;padding:9px 12px}
.compare{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-top:16px}
.compare>*{min-width:0}
.heading{justify-content:space-between;margin-bottom:12px;min-height:32px;gap:8px}
.heading label{display:flex;align-items:center;gap:7px;font-size:15px;color:var(--muted)}
.heading input{width:18px;height:18px}
#picture{position:relative;background:#ecf2f9;border-radius:10px;aspect-ratio:1.46;overflow:hidden;display:grid;place-items:center}
#picture img,#mark{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
#mark{cursor:crosshair}
#empty{text-align:center;color:var(--muted);padding:10px 28px;max-width:400px}
#empty b{display:block;color:var(--ink);font-size:22px;margin-bottom:5px}
#pick{fill:none;stroke:#ffc928;stroke-width:3;vector-effect:non-scaling-stroke}
#outline{fill:none;stroke:#122238;stroke-width:5;vector-effect:non-scaling-stroke}
#matrix{display:grid;grid-template-columns:.78fr repeat(12,minmax(0,1fr));gap:4px;align-items:center;font-weight:620;text-align:center;color:var(--muted);font-size:15px}
#matrix button{display:grid;place-items:center;aspect-ratio:1;width:100%;min-height:0;padding:0;border-radius:20%;background:#f1f4f8;border:1px solid transparent}
#matrix .ring{background:#e5f1ff}
#matrix .dark{background:#e4eaf2}
#matrix [aria-pressed="true"]{box-shadow:inset 0 0 0 3px var(--gold);background:#fff6d9}
#matrix button:hover{border-color:var(--blue)}
:is(button,i):is(.ring,.dark,.unknown)::before{content:"";display:block;width:48%;aspect-ratio:1;border-radius:100%;box-sizing:border-box}
:is(button,i).ring::before{border:clamp(2px,.26vw,4px) solid var(--blue)}
:is(button,i).dark::before{background:#17324e}
:is(button,i).unknown::before{height:2px;width:35%;border-radius:2px;background:#8496ac}
.legend{justify-content:space-between;font-size:15px;gap:6px;margin-top:12px}
.legend span{display:flex;gap:5px;align-items:center}
.legend i{width:20px;height:20px;display:grid;place-items:center}
.legend i::before{width:72%;border-width:3px}
.readout{border-radius:10px;margin-top:14px;padding:10px 14px;background:#ecf4ff;color:#0c4c94;justify-content:space-between;gap:6px}
figcaption,.explain,footer{font-size:15px;line-height:1.5}
figcaption{margin-top:12px;color:var(--muted)}
.explain,footer{margin:16px auto}
footer{padding:14px 0 26px;border-top:1px solid #cfdaea;overflow-wrap:anywhere}
[hidden]{display:none!important}
@media(max-width:960px){
 .panel{padding:14px}.tools{grid-template-columns:1fr;gap:10px}
 #matrix{gap:3px}.compare{gap:10px}.legend{font-size:14px}
}
@media(max-width:760px){
 .compare{grid-template-columns:1fr}
 body{font-size:16px}.controls{flex-wrap:wrap;gap:8px}
 #slider{order:4;flex-basis:100%;margin:0;height:26px}
 #clock{font-size:20px}#sample{margin-left:auto;min-width:0;font-size:14px}
 header{margin:15px 0 12px}header small{display:none}
 #picture{max-height:300px;width:100%}
 #matrix{font-size:13px;gap:2px}
 .legend span{gap:3px}.row{gap:7px}
 #matrix [aria-pressed="true"]{box-shadow:inset 0 0 0 2px var(--gold)}
 button,select{padding:5px 8px}.panel{padding:12px}h2{font-size:19px}
}
@media(max-width:390px){
 #prev,#next{padding:0 10px}#clock{font-size:17px}
 #matrix{gap:1px;font-size:12px}.legend{font-size:13px}
}
</style>
</head>
<body>
<main>
<header>
 <div><h1><span>Flex</span> rack evidence</h1>
 <p>Review recorded image features. Tip presence and prior use remain unknown.</p></div>
 <small>Offline review</small>
</header>
<section class="panel" aria-label="Recording">
 <div class="controls">
  <button id="prev" aria-label="Previous sample">‹</button><button id="next" aria-label="Next sample">›</button>
  <output id="clock" aria-label="Time since first sample of this epoch"></output>
  <input id="slider" aria-label="Sample" type="range" min="0" value="0">
  <span id="sample"></span>
 </div>
 <div class="tools">
  <div class="row"><label for="track">Track</label><select id="track"></select></div>
  <div class="row"><label for="changes">Changes</label><select id="changes"></select>
   <button id="back" aria-label="Previous change">←</button><button id="forward" aria-label="Next change">→</button>
  </div>
 </div>
 <p id="meta"></p>
 <p id="gap" role="status" hidden></p>
 <p id="rejected" hidden></p>
</section>
<div class="compare">
 <figure class="panel">
  <div class="heading row"><h2>Camera crop</h2><label><input type="checkbox" id="marker" checked> Show marker</label></div>
  <div id="picture">
   <div id="empty"><b>Unknown</b><span id="reason"></span></div>
   <svg id="mark" hidden aria-hidden="true"><circle id="outline"/><circle id="pick"/></svg>
  </div>
  <figcaption>Choose a point on the image or a cell on the grid to compare the same position. The yellow circle marks your selection.</figcaption>
 </figure>
 <section class="panel">
  <div class="heading row"><h2>Visual evidence</h2><span class="muted">8 × 12</span></div>
  <div id="matrix" role="group" aria-label="Image positions"></div>
  <div class="legend">
   <span><i class="ring"></i><b id="ring"></b> Persistent ring</span>
   <span><i class="dark"></i><b id="dark"></b> Dark hole candidate</span>
   <span><i class="unknown"></i><b id="unknown"></b> Unknown</span>
  </div>
  <div class="readout" aria-live="polite"><b id="position"></b><span id="detail"></span></div>
 </section>
</div>
<p class="explain">Rows and columns describe image positions starting at 1. Physical orientation is unverified. The timer starts over at each tracking epoch.
Scores describe one image. A high score can still have an unknown label because labels require repeated evidence over five samples. Changes compare adjacent samples of one track, including gaps in visibility.
Occlusion, lighting and alignment can change the evidence.</p>
</main>
<footer>LabscriptAI Research Citation License v1.0 · Gao, Yuan et al. “Autonomous Liquid-handling Robotics Scripting for Accessible and Responsible Protein Engineering.”
bioRxiv, 2025. <a href="https://doi.org/10.1101/2025.09.30.679666" rel="noreferrer">DOI 10.1101/2025.09.30.679666</a>
 · Model reference <a href="https://github.com/bioinfo-tsukuba/ot2eye" rel="noreferrer">OT2Eye</a></footer>
<script type="application/json" id="samples">__SAMPLES__</script>
<script>
'use strict'
const $=id=>document.getElementById(id), samples=JSON.parse($('samples').textContent)
const keys=new Map(), cells=[], names={ring:'Persistent ring',dark:'Dark hole candidate',unknown:'Unknown'}
const key=(s,r)=>s.tracking_epoch+'/'+r.id
const slot=s=>s && s!=='跨区'?'Slot '+s:'Off grid'
const origins=new Map()
for(const s of samples) if(!origins.has(s.tracking_epoch)) origins.set(s.tracking_epoch,s.time_ms)
for(const s of samples) for(const r of s.racks) {
  const id=key(s,r)
  if(!keys.has(id)) keys.set(id,new Option('#'+r.id+' · Epoch '+s.tracking_epoch,id))
}
$('track').replaceChildren(...keys.values())
if(!keys.size) $('track').add(new Option('No tracks',''))
$('track').disabled=keys.size<2
$('slider').max=samples.length-1
$('slider').disabled=samples.length<2
let current=0, selected=0, rack, view, changes=[], timeline=[]
const pad=n=>String(n).padStart(2,'0')
function stamp(i){
  const ms=Math.round(samples[i].time_ms-origins.get(samples[i].tracking_epoch))
  return pad(Math.floor(ms/60000))+':'+pad(Math.floor(ms/1000)%60)+'.'+String(ms%1000).padStart(3,'0')
}
function setTrack(){
  timeline=samples.map(s=>s.racks.find(r=>key(s,r)===$('track').value))
  changes=[]
  for(let i=1;i<timeline.length;i++){
    const a=timeline[i-1], b=timeline[i]
    const labels=[], changed=[]
    if(Boolean(a?.crop)!==Boolean(b?.crop)) labels.push(b?.crop?'View available':'View unavailable')
    if(a?.crop && b?.crop){
      if(a.slot!==b.slot) labels.push(slot(a.slot)+' → '+slot(b.slot))
      const before=a.states.flat()
      b.states.flat().forEach((state,n)=>{if(before[n]!==state) changed.push(n)})
      if(changed.length) labels.push(before.every(state=>state==='unknown')?'Evidence available':changed.length+' cell'+(changed.length===1?'':'s'))
    }
    if(labels.length) changes.push({i,first:changed[0],label:(origins.size>1?'Epoch '+samples[i].tracking_epoch+' · ':'')+stamp(i)+' · '+labels.join(' · ')})
  }
  $('changes').replaceChildren(new Option(changes.length?changes.length+(changes.length===1?' change':' changes'):'No changes',''),
    ...changes.map(c=>new Option(c.label,c.i)))
  $('changes').disabled=!changes.length
  show(current)
}
function jump(change){
  if(!change) return
  selected=change.first??selected
  show(change.i)
}
function point(n){return view.grid[Math.floor(n/12)][n%12]}
function choose(n){
  selected=n
  const row=Math.floor(n/12), col=n%12
  cells.forEach((cell,i)=>{
    cell.setAttribute('aria-pressed',String(i===n))
    cell.tabIndex=i===n?0:-1
  })
  $('position').textContent='Row '+(row+1)+' · Column '+(col+1)
  $('detail').textContent=view?names[view.states[row][col]]+' · Image score '+view.scores[row][col].toFixed(2):names.unknown
  if(!view) return
  const [x,y]=point(n)
  const pitch=Math.min(...[col===11?n-1:n+1,row===7?n-12:n+12].map(i=>Math.hypot(point(i)[0]-x,point(i)[1]-y)))
  for(const id of ['outline','pick']){
    const circle=$(id)
    circle.setAttribute('cx',x+.5)
    circle.setAttribute('cy',y+.5)
    circle.setAttribute('r',Math.max(1,pitch*.44))
    circle.style.display=$('marker').checked?'':'none'
  }
}
function paint(data,reason){
  view=data
  $('mark').toggleAttribute('hidden',!view)
  $('empty').hidden=Boolean(view)
  $('marker').disabled=!view
  $('reason').textContent=reason||''
  const total={ring:0,dark:0,unknown:0}
  cells.forEach((cell,i)=>{
    const r=Math.floor(i/12), c=i%12, state=view?.states[r][c]||'unknown'
    total[state]++
    cell.className=state
    cell.setAttribute('aria-label','Row '+(r+1)+', column '+(c+1)+', '+names[state])
  })
  for(const k of Object.keys(total)) $(k).textContent=total[k]
  choose(selected)
}
function show(i){
  current=i
  const s=samples[i]
  rack=timeline[i]
  $('prev').disabled=i===0
  $('next').disabled=i===samples.length-1
  $('slider').value=i
  $('clock').textContent=stamp(i)
  $('sample').textContent='Sample '+(i+1)+' / '+samples.length
  $('changes').value=changes.some(c=>c.i===i)?String(i):''
  $('back').disabled=!changes.some(c=>c.i<i)
  $('forward').disabled=!changes.some(c=>c.i>i)
  for(const [id,opt] of keys){
    const seen=s.racks.find(r=>key(s,r)===id)
    const [epoch,num]=id.split('/')
    opt.textContent='#'+num+' · Epoch '+epoch+' · '+(seen?slot(seen.slot):'No view')
  }
  $('meta').textContent='Frame '+s.seq+' · Epoch '+s.tracking_epoch+(rack?' · '+slot(rack.slot)+' · Estimated model '+rack.model:' · Selected track unavailable')
  const skipped=i?s.seq-samples[i-1].seq-1:0
  $('gap').hidden=!skipped
  // Older sparse recordings do not say whether the evidence window reset.
  $('gap').textContent=skipped?skipped+(skipped===1?' sample':' samples')+' skipped · '+
    (s.skipped===skipped?'Evidence reset':'No observations in the gap'):''
  $('rejected').hidden=!s.rejected.length
  $('rejected').textContent='Unresolved views · '+s.rejected.map(r=>[slot(r.slot),r.model,r.reason.replaceAll('_',' ')].filter(Boolean).join(' · ')).join(' / ')
  $('picture').querySelector('img')?.remove()
  if(!rack) return paint(null,s.racks.length?'No view of this track in this sample.':'No usable rack view in this sample.')
  if(!rack.crop) return paint(null,'Image file unavailable.')
  paint(null,'Loading image…')
  const img=new Image()
  img.alt='Recorded camera crop, '+slot(rack.slot)+', frame '+s.seq
  img.hidden=true
  $('picture').prepend(img)
  img.onload=()=>{
    if(!img.isConnected) return
    const w=img.naturalWidth,h=img.naturalHeight
    if(rack.grid.flat().some(([x,y])=>x<0||y<0||x>=w||y>=h)) return paint(null,'Grid outside this crop.')
    img.hidden=false
    $('mark').setAttribute('viewBox','0 0 '+w+' '+h)
    paint(rack)
  }
  img.onerror=()=>{if(img.isConnected) paint(null,'Image unavailable.')}
  img.src=rack.crop
}
function heading(n){
  const tag=document.createElement('span')
  tag.textContent=n
  tag.setAttribute('aria-hidden','true')
  $('matrix').append(tag)
}
heading('')
for(let c=1;c<=12;c++) heading(c)
for(let n=0;n<96;n++){
  if(n%12===0) heading(n/12+1)
  const cell=document.createElement('button')
  cell.onclick=()=>{if(view) $('marker').checked=true; choose(n)}
  cell.onkeydown=event=>{
    const next=n+({ArrowLeft:-1,ArrowRight:1,ArrowDown:12,ArrowUp:-12}[event.key]??0)
    if(next===n) return
    event.preventDefault()
    if(next>=0&&next<96){choose(next);cells[next].focus()}
  }
  cells.push(cell)
  $('matrix').append(cell)
}
$('mark').onclick=event=>{
  if(!view) return
  const cursor=new DOMPoint(event.clientX,event.clientY).matrixTransform($('mark').getScreenCTM().inverse())
  const d=view.grid.flat().map(([x,y])=>Math.hypot(cursor.x-.5-x,cursor.y-.5-y))
  cells[d.indexOf(Math.min(...d))].click()
}
$('marker').onchange=()=>choose(selected)
$('track').onchange=setTrack
$('changes').onchange=event=>jump(changes.find(c=>c.i===Number(event.target.value)))
$('back').onclick=()=>jump(changes.filter(c=>c.i<current).pop())
$('forward').onclick=()=>jump(changes.find(c=>c.i>current))
$('prev').onclick=()=>show(current-1)
$('next').onclick=()=>show(current+1)
$('slider').oninput=event=>show(Number(event.target.value))
// Consensus emits a non-unknown label only after its five-sample warm-up.
const stable=r=>r.crop && r.states.some(row=>row.some(label=>label!=='unknown'))
const initial=samples.findIndex(s=>s.racks.some(stable))
if(initial>=0){
  current=initial
  $('track').value=key(samples[initial],samples[initial].racks.find(stable))
}
setTrack()
</script>
</body></html>"""
