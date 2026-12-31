// Minimal chart kit: pixel-true SVG rendered at container width, shared tooltip, sortable tables, and one
// declarative entry point: every div.chart[data-kind][data-chart] is drawn from its JSON (drawCharts).
const NS="http://www.w3.org/2000/svg";
function S(tag,attrs={},parent){const e=document.createElementNS(NS,tag);for(const k in attrs){if(k==="text")e.textContent=attrs[k];else e.setAttribute(k,attrs[k]);}if(parent)parent.appendChild(e);return e;}
function H(tag,attrs={},html){const e=document.createElement(tag);for(const k in attrs)e.setAttribute(k,attrs[k]);if(html!=null)e.innerHTML=html;return e;}
const css=v=>getComputedStyle(document.documentElement).getPropertyValue(v).trim();
function lin(d0,d1,r0,r1){const f=x=>r0+(x-d0)/(d1-d0)*(r1-r0);f.inv=y=>d0+(y-r0)/(r1-r0)*(d1-d0);f.d=[d0,d1];return f;}
function logs(d0,d1,r0,r1){const a=Math.log10(d0),b=Math.log10(d1);const f=x=>r0+(Math.log10(x)-a)/(b-a)*(r1-r0);f.d=[d0,d1];return f;}
function ticks(a,b,n=5){if(n>1){let k=n,t=ticksRaw(a,b,k);while(t.length>n+1&&k>1){k--;t=ticksRaw(a,b,k);}return t;}return ticksRaw(a,b,n);}
function ticksRaw(a,b,n=5){const step=Math.pow(10,Math.floor(Math.log10((b-a)/n)));const err=(b-a)/n/step;const m=err>=7.5?10:err>=3.5?5:err>=1.5?2:1;const s=m*step;const out=[];for(let v=Math.ceil(a/s)*s;v<=b+1e-9;v+=s)out.push(+v.toFixed(10));return out;}
// ticks, each label once: one whose label repeats the label before it names no second position, so it is dropped
function kOnce(vals,f){return vals.filter((v,i)=>!i||f(v)!==f(vals[i-1]));}
// nice ticks whose labels are all distinct: a format that rounds (an integer count) would otherwise print
// "1" at 0.5 and at 1, so the step widens until each label names one position
function kFmtTicks(a,b,n,f){for(let k=n;k>1;k--){const t=ticks(a,b,k),L=t.map(f);if(new Set(L).size===L.length)return t;}return kOnce(ticks(a,b,2),f);}
// explicit tick values, thinned left to right so no two labels touch at the drawn width
function kThinTicks(vals,x,f){const out=[];let last=-1e9;for(const v of kOnce(vals,f)){const half=f(v).length*3.2;if(x(v)-half<last+6)continue;out.push(v);last=x(v)+half;}return out;}
// computed ticks, at most n, fewer until no two neighbours' labels touch at the drawn scale x (kThinTicks's measure):
// a nice step can land closer than the count asked for implies
function kFitTicks(a,b,n,f,x){for(let k=Math.max(2,n);k>1;k--){const t=kFmtTicks(a,b,k,f);if(t.every((v,i)=>!i||x(v)-x(t[i-1])>=(f(v).length+f(t[i-1]).length)*3.2+6))return t;}
  return kThinTicks(kFmtTicks(a,b,2,f),x,f);}
const kClamp=(v,a,b)=>Math.max(Math.min(a,b),Math.min(Math.max(a,b),v));
const fmt={
  pct:(v,d=1)=>v.toFixed(d)+"%",
  // money by its one rule (numbers.spell_dollars): cents under $100, whole dollars from it, by what an amount reads as
  // once rounded; one cents would write as nothing reads "under $0.01"; grouped, the sign before the dollar sign
  usd:v=>{const a=+Math.abs(v).toFixed(9),n=v<0?"-":"",d=a<99.995?2:0;if(+v===0)return "$0";if(a<.005)return n+"under $0.01";
    return n+"$"+a.toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d});},
  s:v=>v.toFixed(v<10?1:0)+"s", ms:v=>Math.round(v)+" ms", x:v=>v.toFixed(1)+"×"
};
// named formats for chart data: "name" or "name:digits", with a leading "+" to sign positive values.
// Without digits a value prints as many decimals as it needs, up to two (usd and ms keep their own rounding, usd whatever its digits).
const kShort=(v,d)=>d==null?String(+(+v).toFixed(2)):(+v).toFixed(d);
const K_FMTS={
  num:kShort, int:v=>Math.round(v).toLocaleString("en-US"), pct:(v,d)=>kShort(v,d)+"%", pts:(v,d)=>kShort(v,d)+" pts",
  usd:fmt.usd,
  usdk:v=>Math.abs(v)>=1000?"$"+(v/1000).toFixed(1)+"k":fmt.usd(v),
  ms:(v,d)=>(d==null?String(Math.round(v)):v.toFixed(d))+" ms", s:(v,d)=>kShort(v,d)+" s",
  dur:v=>v>=1000?kShort(v/1000)+"s":kShort(v)+"ms", x:(v,d)=>v.toFixed(d==null?1:d)+"×", k:(v,d)=>(v/1000).toFixed(d==null?1:d)+"k"
};
// an axis's tick labels in a value format's name without its digits ("pct:3" ticks as "pct"), which places them
const kTickFmt=spec=>namedFmt(typeof spec==="string"?spec.replace(/:\d$/,""):spec);
// then the labels of the ticks placed, every one at the decimals the axis's step needs (0.0%,
// 0.5%, 1.0%; 0%, 50%, 100%), so one axis reads at one precision, never at the decimals a value is stated to; a format
// whose digits mean something else (int, a count in thousands), or that has a rule of its own (usd), keeps its own
const K_STEP_FMTS=new Set(["num","pct","pts","ms","s","x"]);
function kTickLabels(spec,ticks){const m=typeof spec==="string"&&/^(\+?)([a-z]+)(?::\d)?$/.exec(spec);if(!m||!K_STEP_FMTS.has(m[2]))return kTickFmt(spec);
  const st=ticks.length<2?1:Math.min(...ticks.slice(1).map((v,i)=>v-ticks[i]));let d=0;while(d<6&&Math.abs(Math.round(st*10**d)-st*10**d)>1e-6*10**d)d++;
  return namedFmt(`${m[1]}${m[2]}:${d}`);}
function namedFmt(spec){const m=typeof spec==="string"&&/^(\+?)([a-z]+)(?::(\d))?$/.exec(spec);
  if(!m||!Object.hasOwn(K_FMTS,m[2]))throw new Error(`fmt ${JSON.stringify(spec)} is not one of ${Object.keys(K_FMTS).join(", ")} (optionally "+name" or "name:digits")`);
  const f=K_FMTS[m[2]],d=m[3]==null?null:+m[3],signed=m[1]==="+";return v=>{const t=f(v,d);return signed&&v>0?"+"+t:t;};}
// a drawn value as printed: the text its chart carries for it (value_text, lo_text, …: decided where the chart was
// made), else the value in the chart's format, which only a chart carrying no text (a host's own) still reaches
const kAs=(t,f,v)=>t!=null?t:f(v);
// chart data is untrusted text: escape everything that lands in markup, and accept colors only as token names
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[c]);
function kTok(c,fallback){if(c==null)return fallback;if(typeof c!=="string"||!/^--[a-z][a-z0-9-]*$/.test(c))throw new Error(`color ${JSON.stringify(c)} is not a token name such as "--s1"`);return c;}
// a number that reaches a style or a size: finite, or refused, so data can never write CSS of its own
function kNum(v,dflt,what){if(v==null)return dflt;if(typeof v!=="number"||!Number.isFinite(v))throw new Error(`${what} ${JSON.stringify(v)} is not a finite number`);return v;}
// the kit reads a null field as one not set, as the package's models do: nulls are dropped from every object
function kNoNulls(v){if(Array.isArray(v))return v.map(kNoNulls);if(v&&typeof v==="object")return Object.fromEntries(Object.entries(v).filter(([,x])=>x!=null).map(([k,x])=>[k,kNoNulls(x)]));return v;}
const K_STATUS=["good","warn","bad","neutral"];
function kStatus(k){if(!K_STATUS.includes(k))throw new Error(`status ${JSON.stringify(k)} is not one of ${K_STATUS.join(", ")}`);return k;}
// a tooltip is a list of text lines; the first is set in bold
function tipHTML(t){if(t==null)return null;return (Array.isArray(t)?t:[t]).map((l,i)=>i?esc(l):`<b>${esc(l)}</b>`).join("<br>");}
// text width in the chart font, measured; charts redraw once web fonts load, so widths match what is drawn
let kCanvas;function textW(t,size=12,weight=400){kCanvas=kCanvas||document.createElement("canvas").getContext("2d");
  kCanvas.font=`${weight} ${size}px ${css("--f-body")||"sans-serif"}`;return kCanvas.measureText(String(t)).width;}
// tooltip
const tip=H("div",{id:"tip",role:"tooltip"});document.addEventListener("DOMContentLoaded",()=>document.body.appendChild(tip));
function showTip(html,x,y){tip.innerHTML=html;tip.classList.add("on");const w=tip.offsetWidth,h=tip.offsetHeight;
  let L=x+14,T=y+14;if(L+w>innerWidth-8)L=x-w-14;if(T+h>innerHeight-8)T=y-h-14;tip.style.left=Math.max(8,L)+"px";tip.style.top=Math.max(8,T)+"px";}
function hideTip(){tip.classList.remove("on");}
document.addEventListener("pointermove",e=>{const t=e.target.closest&&e.target.closest("[data-tip]");if(t)showTip(t.getAttribute("data-tip"),e.clientX,e.clientY);else hideTip();});
document.addEventListener("focusin",e=>{const t=e.target.closest&&e.target.closest("[data-tip]");if(t){const r=t.getBoundingClientRect();showTip(t.getAttribute("data-tip"),r.right,r.top);}});
document.addEventListener("focusout",hideTip);
// responsive render: fn(el,width) called on resize and once fonts load; the returned redraw() carries its observer as .ro
function chart(el,fn){const go=()=>{const w=Math.max(180,Math.floor(el.clientWidth));if(el._w===w)return;el._w=w;el.innerHTML="";fn(el,w);};
  go();const ro=new ResizeObserver(go);ro.observe(el);const redraw=()=>{el._w=0;go();};redraw.ro=ro;kRedraws.add(redraw);return redraw;}
const kRedraws=new Set();if(document.fonts)document.fonts.ready.then(()=>{for(const r of kRedraws)r();});
function svgIn(el,w,h){return S("svg",{width:w,height:h,viewBox:`0 0 ${w} ${h}`,role:"img"},el);}
// hit target helper: transparent rect larger than mark; html is already-escaped tooltip markup
function hit(g,x,y,w,h,html){const r=S("rect",{x,y,width:w,height:h,fill:"transparent","data-tip":html,tabindex:0},g);return r;}
// sortable tables: th.sort[data-k], rows rendered by fn(sortedRows)
function sortable(tableEl,rows,render,defKey,defDir=-1){let key=defKey,dir=defDir;
  const ths=tableEl.querySelectorAll("th.sort");
  const draw=()=>{ths.forEach(th=>{th.removeAttribute("aria-sort");if(th.dataset.k===key)th.setAttribute("aria-sort",dir<0?"descending":"ascending");});
    const s=[...rows].sort((a,b)=>{const A=a[key],B=b[key];return (A>B?1:A<B?-1:0)*dir;});render(s);};
  ths.forEach(th=>{th.tabIndex=0;const f=()=>{if(key===th.dataset.k)dir=-dir;else{key=th.dataset.k;dir=-1;}draw();};th.onclick=f;th.onkeydown=e=>{if(e.key==="Enter")f();};});draw();}
function pill(kind,text){const ic={good:"✓",warn:"!",bad:"✕",neutral:"–"}[kind];return `<span class="pill ${kind}"><span aria-hidden="true">${ic}</span>${text}</span>`;}
// colors are applied via style="fill:var(--token)" so theme changes need no re-render
// label placement: try right, left, above, below, then nudges up and down; avoids other labels and obstacle boxes [x0,y0,x1,y1].
// A label's box is its measured 12px text plus a little air, so two placed labels never touch; above and below clear
// the label's own mark (radius it.r, default 5.5). An obstacle may carry a fifth number, its cost (default 10): a
// reference line costs 1, so crossing it beats colliding with a label. A spot costs more the further its box is from
// its own mark, and a spot nearer another mark than its own costs 3, so a label strays from its mark only to avoid a
// collision and never sits beside another arm's mark. marks: [[x,y]] of every mark drawn (default: the items').
function placeLabels(items,bounds,obstacles=[],marks){const W=(t,strong)=>textW(t,12,strong?600:400)+3;const placed=[...obstacles];
  const pts=marks||items.map(it=>[it.px,it.py]);const near=(b,x,y)=>Math.hypot(Math.max(b[0]-x,0,x-b[2]),Math.max(b[1]-y,0,y-b[3]));
  for(const it of items){const w=W(it.text,it.strong),g=(it.r==null?5.5:it.r)+2,R=it.px+g+1.5,L=it.px-g-1.5,up=it.py-g-4.5,dn=it.py+g+13;
    const opts=[[R,it.py+4,"start"],[L,it.py+4,"end"],[it.px,up,"middle"],[it.px,dn,"middle"]];
    for(const d of [-6,6,12,-12,24,-24,36,-36])opts.push([R,it.py+4+d,"start"],[L,it.py+4+d,"end"]);
    opts.push([it.px,up-14,"middle"],[it.px,dn+14,"middle"]);
    const box=o=>{const x0=o[2]==="end"?o[0]-w:o[2]==="middle"?o[0]-w/2:o[0];return [x0,o[1]-12.5,x0+w,o[1]+4];};
    const score=b=>{let s=b[0]<bounds[0]||b[2]>bounds[2]||b[1]<bounds[1]||b[3]>bounds[3]?100:0;
      for(const p of placed)if(b[0]<p[2]&&b[2]>p[0]&&b[1]<p[3]&&b[3]>p[1])s+=p[4]==null?10:p[4];
      const own=near(b,it.px,it.py);s+=own*.06;
      if(pts.some(([x,y])=>(x!==it.px||y!==it.py)&&near(b,x,y)<Math.max(own,4)))s+=3;return s;};
    let pick=opts[0],bs=1e9;opts.forEach((o,i)=>{const sc=score(box(o))+i*.08;if(sc<bs){bs=sc;pick=o;}});
    it.x=pick[0];it.y=pick[1];it.anchor=pick[2];placed.push(box(pick));}
  return items;}
// the room a 12 px label set in figures of one width (.tick) takes: 8% over what textW measures, since a canvas measures
// figures of their own widths, and many faces draw digits, signs and brackets wider where they line up
const kTickW=t=>textW(t,12)*1.08;
// a chart's head (kHead) in rows no wider than room: whole where it fits, else broken after a dot or before a bracket,
// a row still too wide broken at its spaces, so a phone's chart loses none of its head past its own edge; none for no
// head. Its widest row (kHeadW), what it takes past its one row (kHeadMore), and its text ending at x, the rows 13 px
// apart, the last at baseline y (kHeadText)
const kHeadW=head=>Math.max(0,...head.map(kTickW)),kHeadMore=head=>Math.max(0,head.length-1)*13;
function kHeadLines(head,room){if(!head)return [];
  const fill=runs=>runs.slice(1).reduce((rows,run)=>{const nx=rows.at(-1)+" "+run;if(kHeadW([nx])<=room)rows[rows.length-1]=nx;else rows.push(run);return rows;},[runs[0]]);
  return fill(head.split(/(?<= ·) | (?=\()/)).flatMap(row=>kHeadW([row])<=room?[row]:fill(row.split(" ")));}
function kHeadText(s,head,x,y){if(!head.length)return null;if(head.length===1)return S("text",{x,y,"text-anchor":"end",class:"tick",text:head[0]},s);
  return kRefText(s,{x,anchor:"end",lines:head},y,true);}
// a reference line's label (a gate, a budget, a margin), beside its line at rx and inside [x0,x1] (x1 short of
// anything else in its band, such as the level): on one line to the right of the line where it fits, else to its left,
// else, where a chart's head is what leaves it too little room, in the chart's full width a row above the head
// (raised), else wrapped at its spaces to the wider side's width (a line still wider than that side sits against x1).
// To the left of its line it is allowed what its figures may take (kTickW), so it starts inside the chart. Returns its
// lines, where they start (x, anchor) and the widest (w).
// how far a raised label sits above the head: a row and its leading
const K_RAISED=17;
// where a reference label on the head's row has to stop: a gap short of the head, which ends at hx, since with less the
// two read as one line
const kHeadRoom=(hx,head)=>hx-kHeadW(head)-24;
// how far above the head's last row a reference's label sits: over every row of the head where it was raised, else beside it
const kRefRise=(rl,head)=>rl.raised?K_RAISED+kHeadMore(head):0;
function kRefLabel(rx,text,x0,x1,full){const W=t=>textW(t,12),tw=W(text),lx=Math.min(rx-4,x1),R=x1-rx-4,L=lx-x0;
  if(tw<=R)return {x:rx+4,anchor:"start",lines:[text],w:tw};if(kTickW(text)<=L)return {x:lx,anchor:"end",lines:[text],w:tw};
  if(full!=null&&full>x1)return {...kRefLabel(rx,text,x0,full),raised:1};
  const room=Math.max(R,L),V=R>=L?W:kTickW,lines=[];let cur="";
  for(const wd of text.split(" ")){const nx=cur?cur+" "+wd:wd;if(cur&&V(nx)>room){lines.push(cur);cur=wd;}else cur=nx;}lines.push(cur);
  const w=Math.max(...lines.map(W));
  if(w>room)return {x:x1,anchor:"end",lines,w};
  return R>=L?{x:rx+4,anchor:"start",lines,w}:{x:lx,anchor:"end",lines,w};}
// the label drawn as one text, its lines 13px apart: stacked up to baseline y (up), else down from it
function kRefText(s,o,y,up){const n=o.lines.length,t=S("text",{x:o.x,y:up?y-(n-1)*13:y,"text-anchor":o.anchor,class:"tick"},s);
  o.lines.forEach((l,i)=>S("tspan",{x:o.x,dy:i?13:0,text:i<n-1?l+" ":l},t));return t;}
// its box [x0,y0,x1,y1] for placeLabels, its first baseline at y
const kRefBox=(o,y)=>{const a=o.anchor==="end"?o.x-o.w:o.x;return [a,y-10,a+o.w,y+3+(o.lines.length-1)*13];};
// a change chart's zero line carried up to its label at the top (what zero is: no change against the control, and its
// level where the rows share one), placed and wrapped as a reference label is, inside the chart's width; returns the
// label, whose lines push the plot down 13 px each after the first; where neither side of the line holds it on one line
// but the chart's width does, it sits on one line centred over the line, kept inside the chart, the line starting under it
function kZeroPlace(z,text,w){const o=kRefLabel(z,text,0,w);if(o.lines.length===1)return o;const tw=kTickW(text);if(tw>w)return o;
  return {x:Math.max(0,Math.min(z-textW(text,12)/2,w-tw)),anchor:"start",lines:[text],w:tw,over:true};}
function kZeroDraw(s,z,o,bottom,style,clear=[]){kVLine(s,z,o.over?16:4,bottom,clear,{class:"axis",...(style?{style}:{})});kRefText(s,o,12,false);}
// a vertical line (an axis, the zero line, a reference line, a grid line) from y1 down to y2 at x, stopping short of
// every label in clear ([x0,y0,x1,y1]) it would cross and going on past it: a chart's head, a reference label and a
// group's heading sit clear of every drawn line at any width, so no line strikes a word through
const K_CLEAR=3;
function kVLine(s,x,y1,y2,clear,attrs){const cuts=clear.filter(b=>b[0]-K_CLEAR<=x&&x<=b[2]+K_CLEAR&&b[1]<y2&&b[3]>y1).map(b=>[b[1]-K_CLEAR/2,b[3]+K_CLEAR/2]).sort((a,b)=>a[0]-b[0]);
  let at=y1;for(const [t,b] of cuts){if(t-at>=1)S("line",{x1:x,x2:x,y1:at,y2:t,...attrs},s);at=Math.max(at,b);}
  if(y2-at>=1)S("line",{x1:x,x2:x,y1:at,y2,...attrs},s);}
// a horizontal line (a scatter's reference line) from x1 to x2 at y, stopping short of every label in clear it would
// cross, as kVLine does
function kHLine(s,x1,x2,y,clear,attrs){const cuts=clear.filter(b=>b[1]-K_CLEAR/2<=y&&y<=b[3]+K_CLEAR/2&&b[0]<x2&&b[2]>x1).map(b=>[b[0]-K_CLEAR,b[2]+K_CLEAR]).sort((a,b)=>a[0]-b[0]);
  let at=x1;for(const [l,r] of cuts){if(l-at>=1)S("line",{x1:at,x2:l,y1:y,y2:y,...attrs},s);at=Math.max(at,r);}
  if(x2-at>=1)S("line",{x1:at,x2,y1:y,y2:y,...attrs},s);}
// a 12 px label's box from its anchor and baseline, measured in the chart's face
const kTextBox=(x,y,t,anchor,strong)=>{const w=textW(t,12,strong?600:400),a=anchor==="end"?x-w:anchor==="middle"?x-w/2:x;return [a,y-10,a+w,y+3];};
// where a chart's head (its level) ends: over the plot's right end, else, where it is wider than everything left of
// that, as far right as it must go to start inside the chart, never past its edge
// (left of the zero line z where it would lie across it and there is room, so the line is whole)
const kLevelX=(w,r,head,z)=>{if(!head.length)return w-r;const tw=kHeadW(head),e=Math.min(w,Math.max(w-r,tw));return z!=null&&e-tw-6<z&&z<e+6&&z-8>=tw?z-8:e;};
// the labels in a chart's head row a vertical line keeps clear of: the interval level, ending at lx, and the
// reference's label, on the row above the plot (mt)
function kHeadClear(lx,mt,head,rl){const c=head.map((l,i)=>kTextBox(lx,mt-8-13*(head.length-1-i),l,"end"));
  if(rl){const y=mt-8-kRefRise(rl,head);c.push(kRefBox(rl,y-(rl.lines.length-1)*13));}return c;}
// each group's heading, by the row it opens, wrapped at its spaces to the chart's width w, so a heading wider than a
// phone's chart takes a second line rather than running off its edge (a word wider than the chart is a line of its own,
// never cut). A heading opens each row whose group differs from the row before: where every, any such row once some row
// is grouped (barsH's rule, an ungrouped row's heading empty); else only a row naming a group (forest's)
function kGroupHeads(rows,w,every){const grouped=every?rows.some(r=>r.group!=null):rows.some(r=>r.group),heads={};
  rows.forEach((r,i)=>{if((r.group||every)&&grouped&&(i===0||r.group!==rows[i-1].group))heads[i]=kWrapPx(r.group==null?"":r.group,w);});return heads;}
function kWrapPx(t,room){const W=x=>textW(x,12,600),lines=[];let cur="";
  for(const wd of String(t).split(" ")){const nx=cur?cur+" "+wd:wd;if(cur&&W(nx)>room){lines.push(cur);cur=wd;}else cur=nx;}lines.push(cur);return lines;}
// what the headings add past their one line each: 13 px for each line after a heading's first
const kHeadsH=heads=>Object.values(heads).reduce((a,l)=>a+(l.length-1)*13,0);
// a group's heading at the left edge, its last line's baseline 4 px over the group's first row (y0)
function kGroupHead(s,lines,y0){if(lines.length===1)return S("text",{x:0,y:y0-4,class:"lbl-strong",text:lines[0]},s);
  const t=S("text",{x:0,y:y0-4-(lines.length-1)*13,class:"lbl-strong"},s);lines.forEach((l,i)=>S("tspan",{x:0,dy:i?13:0,text:l},t));return t;}
// each group's heading a vertical line keeps clear of, where the rows lay their headings out: the first 14 px above
// the first row, each next one 14 px into the gap before its group, a heading's later lines pushing its rows down
function kGroupClear(heads,n,mt,rowH){const c=[];if(!Object.keys(heads).length)return c;let y0=mt+14;
  for(let i=0;i<n;i++){if(i in heads){const l=heads[i];if(i)y0+=14;y0+=(l.length-1)*13;
    c.push([0,y0-4-(l.length-1)*13-10,Math.max(...l.map(x=>textW(x,12,600))),y0-1]);}y0+=rowH;}return c;}
// which way is better, under the axis: "right", "left" or the two ends' own words, the left's first. The two words sit
// at the plot's ends, 16 px under the ticks, on one line where both fit, else the right one a line lower; returns the
// px they take
const kBetterWords=b=>{if(b==null)return null;if(b==="right")return ["worse","better"];if(b==="left")return ["better","worse"];
  if(Array.isArray(b)&&b.length===2&&b.every(t=>typeof t==="string"))return b;throw new Error(`better ${JSON.stringify(b)} is not "right", "left" or two words`);};
const kBetterH=(words,x0,x1)=>!words?0:(words[0].length+words[1].length+4)*6.4+12<=x1-x0?16:32;
function kBetter(s,words,x0,x1,y){if(!words)return;const two=kBetterH(words,x0,x1)>16;
  S("text",{x:x0,y:two?y-16:y,"text-anchor":"start",class:"tick",text:"← "+words[0]},s);S("text",{x:x1,y,"text-anchor":"end",class:"tick",text:words[1]+" →"},s);}
// a note's unbreakable runs: its " · " parts where it has them, each but the last keeping its " ·", so a count stays
// with its denominator ("96 of 456") and the note breaks at the dot or not at all; else its words
function kNoteWords(t){const s=String(t);if(!s.includes(" · "))return s.split(" ");const p=s.split(" · ");
  return p.map((x,i)=>i<p.length-1?x+" ·":x);}
// a row's end note wrapped between its runs (kNoteWords) to room px, two lines at most: the figure with its unit, then
// the words
function kWrapNote(t,room){const lines=[],wds=kNoteWords(t);let cur="";for(const wd of wds){const nx=cur?cur+" "+wd:wd;
  if(cur&&nx.length*6.4>room){lines.push(cur);cur=wd;}else cur=nx;}lines.push(cur);
  if(lines.length>2){const first=String(t).includes(" · ")?1:2;let at=first,best=Infinity;
    // two lines at most, split where the longer is shortest, the figure with its unit kept on the first: its first two
    // words, or a note's first run, which holds them already
    for(let i=first;i<wds.length;i++){const lg=Math.max(wds.slice(0,i).join(" ").length,wds.slice(i).join(" ").length);if(lg<best){best=lg;at=i;}}
    return [wds.slice(0,at).join(" "),wds.slice(at).join(" ")];}return lines;}
// a row label in its column of maxC characters: whole, else wrapped at its spaces onto two lines, else its short label
// so, else wrapped onto as many lines as it takes; never cut, so no two rows read alike that their labels tell apart.
// A strip draws every row in one form: whole where every label fits, else each its short label
function kWrap2(t,maxC){if(t.length<=maxC)return [t];const ws=t.split(" ");let a="",i=0;
  while(i<ws.length){const nx=a?a+" "+ws[i]:ws[i];if(nx.length>maxC)break;a=nx;i++;}
  if(!a)return null;const b=ws.slice(i).join(" ");return b.length<=maxC?[a,b]:null;}
function kWrapAll(t,maxC){const out=[];let cur="";for(const wd of t.split(" ")){const nx=cur?cur+" "+wd:wd;if(cur&&nx.length>maxC){out.push(cur);cur=wd;}else cur=nx;}out.push(cur);return out;}
function kFitLabel(label,sl,maxC){return kWrap2(label,maxC)||(sl&&kWrap2(sl,maxC))||kWrapAll(sl||label,maxC);}
// one label form per chart, so rows read alike: every label whole on one line or two where all fit, else each row its
// short label (kFitLabel); returns a row's lines
function kRowLines(rows,maxC){const whole=rows.every(r=>kWrap2(r.label,maxC));return r=>whole?kWrap2(r.label,maxC):kFitLabel(r.sl||r.label,null,maxC);}
// the row pitch: base (the chart's own where it sets one) where every label takes one line, else room for the most
// lines a label takes, 13 px each, so a wrapped label never runs into the next row
// (and, given the room its notes wrap to, 38 px where a note takes two lines, so two rows' notes stay apart)
const K_NOTE2=38,kRowH=(rows,lines,base,room)=>{const n=Math.max(...rows.map(r=>lines(r).length)),h=n>1?Math.max(base,13*n+8):base;
  return room!=null&&rows.some(r=>r.note!=null&&kWrapNote(r.note,room).length>1)?Math.max(h,K_NOTE2):h;};
// a row's label lines, right-aligned at x and centred on cy, 13 px apart
function kLabelText(g,lines,x,cy,strong){const t=S("text",{x,y:cy+4-6.5*(lines.length-1),"text-anchor":"end",class:strong?"lbl-strong":"lbl"},g);
  lines.forEach((l,j)=>S("tspan",{x,dy:j?13:0,text:l},t));return t;}
// the label column, col wide as the labels' letters are counted, widened where the reader's face draws a line wider than
// that count, so no label starts past the chart's left edge; pad is what stands between a label and the plot. It widens to
// a fifth over col, or to half the chart's width w where that is more: room for every line within the count in a wide
// face, while one word too long to break leaves the plot its room and runs past that edge itself
const kLabelCol=(rows,lines,col,pad,w)=>Math.max(col,Math.min(Math.max(w*.5,col*1.2),Math.ceil(Math.max(0,...rows.flatMap(r=>lines(r).map(l=>textW(l,12,r.strong?600:400)))))+pad));
// a dot strip's label column: the longest label on one line up to 42% of the width, else on two up to half of it
const kDotLabelW=(rows,w)=>{const n=Math.max(...rows.map(r=>r.label.length)),one=n*6.6+18;return one<=w*.42?one:Math.max(w*.42,Math.min((Math.ceil(n/2)+4)*6.6+18,w*.5));};
// the right margin that holds every row's note at the right edge, each wrapped at its spaces to 30% of the width
// each row with the note it prints at width w: its short one below 480 px, where a whole one would leave the plot no width
const kNoted=(rows,w)=>w<480?rows.map(r=>r.short_note!=null?{...r,note:r.short_note}:r):rows;
const kNoteMargin=(rows,w)=>Math.max(...rows.map(r=>Math.max(...kWrapNote(r.note||"",w*.3-10).map(l=>l.length*6.4))))+16;
// a dot row: its interval, its mark (hollow where asked), and its note at the right edge (nx), wrapped to room. The
// interval is drawn in its arm's colour at full strength, thinner than the mark, so it reads at the 3:1 a graphical
// mark takes in either theme (WCAG 1.4.11; at .35 opacity it read 1.6:1 in light and 1.5:1 in dark)
function kDotRow(g,x,d0,d1,r,cy,c,shape,hollow,nx,room,strong){
  if(r.lo!=null&&r.hi!=null)S("line",{x1:x(kClamp(r.lo,d0,d1)),x2:x(kClamp(r.hi,d0,d1)),y1:cy,y2:cy,style:`stroke:var(${c});stroke-width:2;stroke-linecap:round`},g);
  const mk=mark(g,shape,x(kClamp(r.value,d0,d1)),cy,5,c,hollow);
  if(r.note!=null){const nl=kWrapNote(r.note,room),nt=S("text",{x:nx,y:cy+4-6*(nl.length-1),class:strong?"lbl-strong":"tick"},g);nl.forEach((l,j)=>S("tspan",{x:nx,dy:j?12:0,text:l},nt));}
  return mk;}
// a log axis's ticks where the data names none: the decades, else 1 and 3 of each, else 1, 2 and 5, the first of those
// with three ticks at least in the range whose labels do not touch at the drawn scale x; 1, 2, 3, 5 and 7 where no set
// gives three. A log axis is never left with a stretch it does not label, and never takes a linear step's ticks.
function kLogTicks(a,b,f,x){const at=st=>{const t=[];for(let k=Math.floor(Math.log10(a));k<=Math.ceil(Math.log10(b));k++)for(const s of st){const v=+(s*10**k).toPrecision(12);if(v>=a*(1-1e-9)&&v<=b*(1+1e-9))t.push(v);}return t;};
  const fits=t=>kOnce(t,f).length===t.length&&t.every((v,i)=>!i||x(v)-x(t[i-1])>=(f(v).length+f(t[i-1]).length)*3.2+6);
  const sets=[[1],[1,3],[1,2,5]].map(at).filter(t=>t.length>=3);
  return sets.find(fits)||kThinTicks(sets.length?sets[0]:at([1,2,3,5,7]),x,f);}
// an interval level as a chart's head prints it: "95% intervals"; a level glossed in parentheses keeps its gloss last,
// "99.7% intervals (95% across 16 comparisons)"
const kLevelHead=l=>{const m=/^(\S+) (\(.+\))$/.exec(l);return m?`${m[1]} intervals ${m[2]}`:`${l} intervals`;};
// what a chart's head prints: what its values are in (unit_head), then its level: what its page decided (level_head: empty for nothing, a later chart at the
// page's main level; or the head marking another level), else its level's own head (#1128), or what the chart calls
// its intervals where it names them (range_name: "Likely range (adjusted for 16 comparisons)")
const kHead=d=>[d.unit_head,d.level_head!=null?d.level_head:d.range_name||(d.level?kLevelHead(d.level):"")].filter(Boolean).join(" · ");
// marks: one shape per arm where color alone would carry identity; hollow marks a failure or an absent setting
function mark(g,shape,x,y,r,color,hollow){const st=hollow?`fill:var(--surface);stroke:var(${color});stroke-width:2`:`fill:var(${color});stroke:var(--surface);stroke-width:2`;
  if(shape==="square")return S("rect",{x:x-r*.88,y:y-r*.88,width:r*1.76,height:r*1.76,rx:1.5,style:st},g);
  if(shape==="triangle")return S("path",{d:`M${x},${y-r*1.1}L${x+r*1.05},${y+r*.8}L${x-r*1.05},${y+r*.8}Z`,style:st},g);
  if(shape==="diamond")return S("path",{d:`M${x},${y-r*1.15}L${x+r*1.1},${y}L${x},${y+r*1.15}L${x-r*1.1},${y}Z`,style:st},g);
  return S("circle",{cx:x,cy:y,r,style:st},g);}
const K_SHAPES=["circle","square","triangle","diamond"];
function kShape(s){if(s==null)return "circle";if(!K_SHAPES.includes(s))throw new Error(`shape ${JSON.stringify(s)} is not one of ${K_SHAPES.join(", ")}`);return s;}
// patterns: a fill told apart by its texture, not its color alone (one status hue, several causes). The box is
// washed in its token and the texture drawn over it in the token as plain lines and dots, clipped to the box by
// geometry, so a pattern references nothing outside its own marks. The texture is sparse (12 px apart), so a light
// tint carries it and a bar of failures never reads as a block of ink.
const K_PATTERNS=["hatch","cross","dots","rows","cols","grid"];
function kPatternName(name){if(!K_PATTERNS.includes(name))throw new Error(`pattern ${JSON.stringify(name)} is not one of ${K_PATTERNS.join(", ")}`);return name;}
function kTexture(g,name,x,y,w,h,color,opacity=1){kPatternName(name);const t=S("g",{style:`opacity:${opacity}`},g),P=12;
  S("rect",{x,y,width:w,height:h,rx:2,style:`fill:color-mix(in oklab, var(${color}) 22%, var(--surface));stroke:var(${color});stroke-width:1`},t);
  if(w<=0||h<=0)return t;const d=[];
  // a diagonal from (sx,sy) along (1,dir) for h, cut to the box's x range
  const diag=(sx,sy,dir)=>{const a=Math.max(0,x-sx),b=Math.min(h,x+w-sx);if(b>a)d.push(`M${sx+a},${sy+dir*a}L${sx+b},${sy+dir*b}`);};
  if(name==="hatch"||name==="cross")for(let k=-h;k<w;k+=P)diag(x+k,y+h,-1);
  if(name==="cross")for(let k=-h;k<w;k+=P)diag(x+k,y,1);
  if(name==="rows"||name==="grid")for(let v=y+P/2;v<y+h;v+=P)d.push(`M${x},${v}H${x+w}`);
  if(name==="cols"||name==="grid")for(let v=x+P/2;v<x+w;v+=P)d.push(`M${v},${y}V${y+h}`);
  if(d.length)S("path",{d:d.join(""),style:`fill:none;stroke:var(${color});stroke-width:${name==="cross"?1:1.4}`},t);
  if(name==="dots")for(let i=x+P/2;i<x+w;i+=P)for(let j=y+P/2;j<y+h;j+=P)S("circle",{cx:i,cy:j,r:1.4,style:`fill:var(${color})`},t);
  return t;}

// ---------- arm naming ----------
// arms: [{id, role:'control'|'challenger', alias?, spec:{model, ...}}]; attrs: [{k, fmt(v)}] in display order
// short = alias, else only the attributes that differ from control (model trimmed of the shared prefix); tag = A, B, C…
// (AA after Z), never P, which is the control's alone
const kCandidateTag=n=>{let t="";for(n++;n;n=Math.floor((n-1)/26))t=String.fromCharCode(65+(n-1)%26)+t;return t;};
function armLabels(arms,attrs,controlName="Production"){
  const ctl=arms.find(a=>a.role==="control");const fmtA=(k,v)=>{const a=attrs.find(x=>x.k===k);return a&&a.fmt?a.fmt(v):String(v);};
  const trimModel=(m,base)=>{if(!base||m===base)return m;let i=0;while(i<m.length&&i<base.length&&m[i]===base[i])i++;
    if(!(i===base.length&&/[-_ .]/.test(m[i]||"")))while(i>0&&!/[-_ .]/.test(m[i-1]))i--;const rest=m.slice(i).replace(/^[-_ .]+/,"");return i>=4&&rest?rest:m;};
  let n=0;
  for(const a of arms){a.long=attrs.map(x=>fmtA(x.k,a.spec[x.k])).join(" · ");
    if(a===ctl){a.short=a.alias||controlName;a.tag="P";continue;}
    do a.tag=kCandidateTag(n++);while(a.tag==="P");
    if(a.alias){a.short=a.alias;continue;}
    const diffs=attrs.filter(x=>a.spec[x.k]!==ctl.spec[x.k]);
    a.short=diffs.map(x=>x.k==="model"?trimModel(a.spec.model,ctl.spec.model):(x.sfmt?x.sfmt(a.spec[x.k]):fmtA(x.k,a.spec[x.k]))).join(" · ")||a.long;}
  // collisions: append the next attribute that separates them
  const seen={};for(const a of arms){(seen[a.short]=seen[a.short]||[]).push(a);}
  for(const k in seen)if(seen[k].length>1)for(const a of seen[k]){const extra=attrs.find(x=>seen[k].some(b=>b!==a&&b.spec[x.k]!==a.spec[x.k]));if(extra)a.short+=" · "+fmtA(extra.k,a.spec[extra.k]);}
  return arms;}
// Colour as the reader sees it, in the theme the page is shown in: a token's sRGB (resolved by the browser, read as
// rgb() or color(srgb), else from a 1 px canvas), an oklab mix as color-mix draws one, and the ink of those offered
// that reads best on a fill (WCAG contrast), the first where two read alike. chart_svg's kit_colours.ink_on makes
// the same choice for a static page, in whichever of the kit's themes reads worse.
let kProbe,kPx;function kRGB(t){if(!kProbe){kProbe=document.createElement("span");kProbe.style.display="none";document.body.appendChild(kProbe);}
  kProbe.style.color=`var(${t})`;const c=getComputedStyle(kProbe).color;let m=c.match(/^rgba?\(([^)]+)\)$/);
  if(m)return m[1].split(/[\s,\/]+/).slice(0,3).map(v=>+v/255);m=c.match(/^color\(srgb ([^)]+)\)$/);if(m)return m[1].split(/[\s\/]+/).slice(0,3).map(Number);
  kPx=kPx||Object.assign(document.createElement("canvas"),{width:1,height:1}).getContext("2d",{willReadFrequently:true});
  kPx.clearRect(0,0,1,1);kPx.fillStyle=c;kPx.fillRect(0,0,1,1);const d=kPx.getImageData(0,0,1,1).data;return [d[0]/255,d[1]/255,d[2]/255];}
const kLin=v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4,kGam=v=>Math.min(1,Math.max(0,v<=.0031308?12.92*v:1.055*v**(1/2.4)-.055));
function kOk(c){const [r,g,b]=c.map(kLin),l=Math.cbrt(.4122214708*r+.5363325363*g+.0514459929*b),m=Math.cbrt(.2119034982*r+.6806995451*g+.1073969566*b),s=Math.cbrt(.0883024619*r+.2817188376*g+.6299787005*b);
  return [.2104542553*l+.793617785*m-.0040720468*s,1.9779984951*l-2.428592205*m+.4505937099*s,.0259040371*l+.7827717662*m-.808675766*s];}
function kOkMix(a,b,share){const A=kOk(a),B=kOk(b),[L,x,y]=A.map((v,i)=>v*share+B[i]*(1-share));
  const l=(L+.3963377774*x+.2158037573*y)**3,m=(L-.1055613458*x-.0638541728*y)**3,s=(L-.0894841775*x-1.291485548*y)**3;
  return [4.0767416621*l-3.3077115913*m+.2309699292*s,-1.2684380046*l+2.6097574011*m-.3413193965*s,-.0041960863*l-.7034186147*m+1.707614701*s].map(kGam);}
const kLum=c=>{const [r,g,b]=c.map(kLin);return .2126*r+.7152*g+.0722*b;};
const kContrast=(a,b)=>{const x=kLum(a),y=kLum(b);return (Math.max(x,y)+.05)/(Math.min(x,y)+.05);};
const kInk=(fill,inks)=>inks.reduce((best,t)=>kContrast(kRGB(t),fill)>kContrast(kRGB(best),fill)?t:best);
// a tag's letter on its arm's color: the surface or on-fill, whichever reads better there; the surface where they tie,
// as they do in light, since it follows the theme should that change on an open page
const kOnTag=c=>kInk(kRGB(c),["--surface","--on-fill"]);
function armChip(a,color){return `<span class="armchip"><span class="tag" style="background:var(${color});color:var(${kOnTag(color)})">${a.tag}</span>${a.short}</span>`;}
function kArmChip(tag,label,color){const s=H("span",{class:"armchip"});const t=H("span",{class:"tag"}),c=kTok(color,"--ink-2");t.style.background=`var(${c})`;t.style.color=`var(${kOnTag(c)})`;t.textContent=tag;s.append(t,document.createTextNode(label));return s;}

// ---------- horizontal bars (optionally diverging, stacked, grouped, with whiskers and a reference line) ----------
// rows:[{label, sl?, value | segments:[{value,color}], lo?, hi?, color, strong?, muted?, note?, tip?, group?}]; lo without hi
// is an interval open above
// opt:{domain:[a,b], fmt, tickFmt?, ticks?, log?, ref?:{value,label}, origin?, originLabel?, zeroLabel?, better?, dots?, head?, labelW?, rowH?}
function barsH(el,w,rows,opt){const narrow=w<480,tagW=rows.some(r=>r.tag!=null)?22:0;
  // a log axis draws each row as a dot, never a bar: a bar's length from a log axis's low end measures nothing
  const dots=!!(opt.dots||opt.log);
  // a dot strip's column, and room for the tags beside its labels
  const lw=opt.labelW||(dots?kDotLabelW(rows,w)+tagW:narrow?Math.min(130,w*.36):Math.min(220,w*.3));
  // one label form for the chart, every label whole on one line or two, else every row its short label, never a tag alone
  const lines=kRowLines(rows,Math.floor((lw-14-tagW)/6.6));
  const head=kHeadLines(opt.head,w),m={l:kLabelCol(rows,lines,lw,10+tagW,w),r:narrow?52:70,t:(opt.ref||opt.head||opt.originLabel?20:6)+kHeadMore(head),b:22};const [d0,d1]=opt.domain;
  // every note whole, wrapped at its spaces to two lines at most, the margin as wide as its widest line: a dot's note
  // at the right edge, a bar's past its bar's end
  if(rows.some(r=>r.note!=null))m.r=dots?kNoteMargin(rows,w):Math.max(m.r,kNoteMargin(rows,w));
  const x=opt.log?logs(d0,d1,m.l,w-m.r):lin(d0,d1,m.l,w-m.r);
  // what zero is on a change chart (the control), on lines of its own above every other label
  const zl=opt.zeroLabel&&d0<=0&&0<=d1?kZeroPlace(x(0),opt.zeroLabel,w):null;if(zl)m.t+=16+(zl.lines.length-1)*13;
  const bw=kBetterWords(opt.better),bh=kBetterH(bw,m.l,w-m.r);m.b+=bh;
  const rl=opt.ref&&opt.ref.label?kRefLabel(x(opt.ref.value),opt.ref.label,0,opt.head?kHeadRoom(w,head):w,w):null;if(rl)m.t+=(rl.lines.length-1)*13+(rl.raised||0)*K_RAISED;
  // rows apart by the lines a label takes, so it clears a group's heading
  const rowH=kRowH(rows,lines,opt.rowH||28,dots?m.r-10:w*.3-10);
  const grouped=rows.some(r=>r.group!=null);let gaps=0;rows.forEach((r,i)=>{if(i&&r.group!==rows[i-1].group)gaps++;});
  const heads=kGroupHeads(rows,w,true),h=m.t+m.b+rowH*rows.length+gaps*14+(grouped?14:0)+kHeadsH(heads);const s=svgIn(el,w,h);
  // every label a vertical line would cross: the chart's head, the reference's label and each group's heading
  const clear=[...kHeadClear(w,m.t,head,rl),...kGroupClear(heads,rows.length,m.t,rowH)];
  // each bar's note, past its bar's end, which the reference line drawn after the rows keeps clear of
  const notes=[];
  const tf=opt.tickFmt||opt.fmt;const tw=Math.max(...[d0,d1,(d0+d1)/2].map(v=>tf(v).length))*6.4+14;
  const tv=opt.ticks?kThinTicks(opt.ticks,x,tf):opt.log?kLogTicks(d0,d1,tf,x):kFitTicks(d0,d1,Math.floor((w-m.l-m.r)/tw),tf,x);
  for(const v of tv){kVLine(s,x(v),m.t,h-m.b,clear,{class:"grid"});S("text",{x:x(v),y:h-6-bh,"text-anchor":"middle",class:"tick",text:tf(v)},s);}
  const o=opt.origin||0;const z=x(kClamp(o,d0,d1));kVLine(s,z,m.t-2,h-m.b,clear,{class:"axis"});
  if(opt.originLabel)S("text",{x:z+4,y:m.t-8,class:"tick",text:opt.originLabel},s);
  if(zl)kZeroDraw(s,z,zl,m.t-2,null,clear);kBetter(s,bw,m.l,w-m.r,h-6);
  let y0=m.t+(grouped?14:0);
  rows.forEach((r,i)=>{if(i in heads){if(i)y0+=14;y0+=(heads[i].length-1)*13;kGroupHead(s,heads[i],y0);}
    const cy=y0+rowH/2;y0+=rowH;const g=S("g",{},s);const val=r.segments?r.segments.reduce((a,sg)=>a+sg.value,0):r.value;const v=kClamp(val,d0,d1);
    kLabelText(g,lines(r),m.l-10-tagW,cy,r.strong);
    if(r.tag!=null){const tc=r.color||"--ink-2";S("rect",{x:m.l-26,y:cy-8,width:16,height:16,rx:3,style:`fill:var(${tc})`},g);
      S("text",{x:m.l-18,y:cy+3.5,"text-anchor":"middle",class:"tag",style:`fill:var(${kOnTag(tc)});font-size:12px;font-weight:600`,text:r.tag},g);}
    if(dots){// a dot at the value and its interval; an open mark where the row has no interval, never a solid one
      const mk=kDotRow(g,x,d0,d1,{...r,value:val},cy,r.color||"--s1","circle",r.lo==null,w-m.r+8,m.r-10,r.strong);if(r.muted)mk.style.opacity=.45;
      hit(g,0,cy-rowH/2,w,rowH,tipHTML(r.tip||[r.label,kAs(r.value_text,opt.fmt,val)+(r.lo==null||r.hi==null?"":` (${kAs(r.lo_text,opt.fmt,r.lo)} to ${kAs(r.hi_text,opt.fmt,r.hi)})`)]));return;}
    if(r.segments){let acc=o;r.segments.forEach((sg,j)=>{const a=x(kClamp(acc,d0,d1)),b=x(kClamp(acc+sg.value,d0,d1));const c=sg.color||r.color||"--s1";
        const sx=Math.min(a,b)+(j?1:0),sw=Math.max(0,Math.abs(b-a)-(j?1:0)),sy=cy-(rowH*.28),sh=rowH*.56;
        if(sg.pattern!=null)kTexture(g,sg.pattern,sx,sy,sw,sh,c,r.muted?.45:1);
        else S("rect",{x:sx,y:sy,width:sw,height:sh,rx:2,style:`fill:var(${c});opacity:${r.muted?.45:1}`},g);acc+=sg.value;});}
    else{const x0=Math.min(z,x(v)),bw=Math.max(1.5,Math.abs(x(v)-z));
      S("rect",{x:x0,y:cy-(rowH*.28),width:bw,height:rowH*.56,rx:3,style:`fill:var(${r.color||"--s1"});opacity:${r.muted?.45:1}`},g);}
    // a low end with no high end is an interval open above: its whisker runs on to the axis's end, capped only at
    // the low end and opening into a chevron there, never read as a point
    const open=r.lo!=null&&r.hi==null,hi=open?d1:r.hi;
    if(r.lo!=null){S("line",{x1:x(Math.max(d0,r.lo)),x2:x(Math.min(d1,hi)),y1:cy,y2:cy,style:"stroke:var(--ink);stroke-width:1.25"},g);
      for(const e of open?[r.lo]:[r.lo,r.hi])S("line",{x1:x(kClamp(e,d0,d1)),x2:x(kClamp(e,d0,d1)),y1:cy-4,y2:cy+4,style:"stroke:var(--ink);stroke-width:1.25"},g);
      if(open){const ex=x(d1);S("path",{d:`M${ex-5},${cy-4}L${ex},${cy}L${ex-5},${cy+4}`,style:"fill:none;stroke:var(--ink);stroke-width:1.25"},g);}}
    // the note past the bar's end, whole, in the very lines the margin was sized on (kNoteMargin), so it fits past any
    // bar's end, or past zero where it does not fit before a bar running left; never swapped for a rounded value
    const right=val>=o;const edge=r.lo!=null?(right?x(Math.min(d1,hi)):x(Math.max(d0,r.lo))):x(v);
    const nl=r.note!=null?kWrapNote(r.note,w*.3-10):[kAs(r.value_text,opt.fmt,val)],nw=Math.max(...nl.map(l=>l.length*6.4));
    const flip=!right&&edge-6-nw<m.l+4;
    const past=Math.max(z,x(Math.min(d1,hi!=null?hi:o)));
    const nx=right?edge+6:flip?past+6:edge-6,ny=cy+4-6*(nl.length-1),na=right||flip?"start":"end",nt=S("text",{x:nx,y:ny,"text-anchor":na,class:r.strong?"lbl-strong":"tick"},g);
    nl.forEach((l,j)=>S("tspan",{x:nx,dy:j?12:0,text:l},nt));
    const nb=nl.map((l,j)=>kTextBox(nx,ny+12*j,l,na,r.strong));notes.push([Math.min(...nb.map(b=>b[0])),nb[0][1],Math.max(...nb.map(b=>b[2])),nb.at(-1)[3]]);
    const lo=r.lo==null?"":kAs(r.lo_text,opt.fmt,r.lo);
    hit(g,0,cy-rowH/2,w,rowH,tipHTML(r.tip||[r.label,kAs(r.value_text,opt.fmt,val)+(r.lo==null?"":open?` (from ${lo} up, no upper bound)`:` (${lo} to ${kAs(r.hi_text,opt.fmt,r.hi)})`)]));});
  if(opt.ref){const rx=x(opt.ref.value);kVLine(s,rx,m.t-6,h-m.b,[...clear,...notes],{class:"floor"});if(rl)kRefText(s,rl,m.t-8-kRefRise(rl,head),true);}
  kHeadText(s,head,w,m.t-8);
  return s;}

// ---------- line chart over ordered categories ----------
// cats:[label], series:[{name, color, values:[...], lo?:[], hi?:[], strong?, dash?, endLabel?}], opt:{domain, fmt, xTitle?, h?, head?}
function lineChart(el,w,cats,series,opt){const narrow=w<480;const h=opt.h||(narrow?260:300);const m={l:44,r:narrow?92:130,b:opt.xTitle?44:28},head=kHeadLines(opt.head,w-m.r);m.t=(opt.head?24:14)+kHeadMore(head);const s=svgIn(el,w,h);
  const x=i=>m.l+(cats.length===1?0:i/(cats.length-1))*(w-m.l-m.r),[d0,d1]=opt.domain,y=lin(d0,d1,h-m.b,m.t);
  for(const v of kFmtTicks(d0,d1,5,opt.fmt)){S("line",{x1:m.l,x2:w-m.r,y1:y(v),y2:y(v),class:"grid"},s);if(v>d0)S("text",{x:m.l-8,y:y(v)+4,"text-anchor":"end",class:"tick",text:opt.fmt(v)},s);}
  cats.forEach((c,i)=>S("text",{x:x(i),y:h-m.b+16,"text-anchor":"middle",class:"tick",text:c},s));
  if(opt.xTitle)S("text",{x:(m.l+w-m.r)/2,y:h-6,"text-anchor":"middle",class:"tick",text:opt.xTitle},s);
  kHeadText(s,head,w-m.r,12+kHeadMore(head));
  const ends=[];const obs=[];
  for(const se of series){if(se.lo)S("path",{d:"M"+se.hi.map((v,i)=>`${x(i)},${y(v)}`).join("L")+"L"+se.lo.map((v,i)=>[i,v]).reverse().map(([i,v])=>`${x(i)},${y(v)}`).join("L")+"Z",style:`fill:var(${se.color});opacity:.12`},s);}
  for(const se of series){S("path",{d:"M"+se.values.map((v,i)=>`${x(i)},${y(v)}`).join("L"),style:`fill:none;stroke:var(${se.color});stroke-width:${se.strong?2.5:2};${se.dash?"stroke-dasharray:5 4;":""}`},s);
    se.values.forEach((v,i)=>{const g=S("g",{},s);S("circle",{cx:x(i),cy:y(v),r:se.strong?4.5:3.5,style:`fill:var(${se.color});stroke:var(--surface);stroke-width:2`},g);obs.push([x(i)-5,y(v)-5,x(i)+5,y(v)+5]);
      const at=t=>t&&t[i];
      hit(g,x(i)-10,y(v)-10,20,20,tipHTML([`${se.name} · ${cats[i]}`,`${kAs(at(se.values_text),opt.fmt,v)}${se.lo?` (${kAs(at(se.lo_text),opt.fmt,se.lo[i])} to ${kAs(at(se.hi_text),opt.fmt,se.hi[i])})`:""}`]));});
    ends.push({px:x(cats.length-1),py:y(se.values.at(-1)),text:se.endLabel||se.name,strong:se.strong});}
  // end labels stacked to avoid collisions, to the right of the last point
  // each wrapped at its spaces to the margin, never cut, its lines 13 px apart, the next label below its last line
  const maxE=Math.floor((m.r-12)/6.6);ends.sort((a,b)=>a.py-b.py);let last=-1e9;
  for(const e of ends){e.lines=kWrapAll(e.text,maxE);e.y=Math.max(e.py+4,last+16);last=e.y+(e.lines.length-1)*13;}
  for(const e of ends){const t=S("text",{x:e.px+10,y:e.y,class:e.strong?"lbl-strong":"lbl"},s);e.lines.forEach((l,j)=>S("tspan",{x:e.px+10,dy:j?13:0,text:l},t));}
  // the drawing grows (its plot as it is) until the last end label's last line sits inside it, so none is lost
  const H=Math.ceil(Math.max(h,last+4));if(H>h){s.setAttribute("height",H);s.setAttribute("viewBox",`0 0 ${w} ${H}`);}
  return s;}

// ---------- forest plot: change against a control, with interval and an optional margin ----------
// rows:[{label, value, lo, hi, color, strong?, note?, group?, tip?}] opt:{domain:[a,b], fmt, ref?:{value,label} (margin band from value up), head?, zeroLabel?, better?}
// every row's end label is its note where every row has one, else its value, so the labels read alike; a note too wide
// for the margin wraps at its spaces, never cut to a coarser number than it states
function forest(el,w,rows,opt){const narrow=w<480,need=Math.max(...rows.map(r=>r.label.length))*6.6+18,lw=opt.labelW||Math.min(need,narrow?w*.42:Math.min(230,w*.32));
  // one label form for the chart: every label whole on one line or two, else every row its short label, never cut
  // while a whole form fits
  const lines=kRowLines(rows,Math.floor((lw-14)/6.6)),m={l:kLabelCol(rows,lines,lw,10,w),r:narrow?60:96,t:opt.zeroLabel?36:22,b:24};
  // every row's end label is its note where every row has one: wrapped at its spaces, two lines at most (the figure
  // with its unit, then the words), the margin widened to its widest line up to a third of the chart, never a coarser
  // number than the note states
  const noted=rows.every(r=>r.note!=null);const kWrap=kWrapNote;
  if(noted){const widest=Math.max(...rows.map(r=>Math.max(...kWrap(r.note,m.r-10).map(l=>l.length*6.4))));if(widest>m.r-10)m.r=Math.min(w*.32,widest+14);}
  let gaps=0;rows.forEach((r,i)=>{if(i&&r.group!==rows[i-1].group)gaps++;});const [d0,d1]=opt.domain;const x=lin(d0,d1,m.l,w-m.r);
  const zl=opt.zeroLabel&&d0<=0&&0<=d1?kZeroPlace(x(0),opt.zeroLabel,w):null;if(opt.zeroLabel&&!zl)m.t-=14;if(zl)m.t+=(zl.lines.length-1)*13;
  const bw=kBetterWords(opt.better),bh=kBetterH(bw,m.l,w-m.r);m.b+=bh;
  const head=kHeadLines(opt.head,w);m.t+=kHeadMore(head);const hx=kLevelX(w,m.r,head,zl?x(0):null);
  const rl=opt.ref&&opt.ref.label?kRefLabel(x(Math.max(d0,opt.ref.value)),opt.ref.label,0,opt.head?kHeadRoom(hx,head):w,w):null;if(rl)m.t+=(rl.lines.length-1)*13+(rl.raised||0)*K_RAISED;
  const rowH=kRowH(rows,lines,opt.rowH||30,noted?m.r-10:null);
  const heads=kGroupHeads(rows,w,false),h=m.t+m.b+rowH*rows.length+gaps*14+(rows.some(r=>r.group)?14:0)+kHeadsH(heads);const s=svgIn(el,w,h);
  // every label a vertical line would cross: the chart's head, the margin's label and each group's heading
  const clear=[...kHeadClear(hx,m.t,head,rl),...kGroupClear(heads,rows.length,m.t,rowH)];
  if(opt.ref){const mx=x(Math.max(d0,opt.ref.value));S("rect",{x:mx,y:m.t,width:x(d1)-mx,height:h-m.t-m.b,style:"fill:var(--good-wash);opacity:.6"},s);
    kVLine(s,mx,m.t-4,h-m.b,clear,{class:"floor"});if(rl)kRefText(s,rl,m.t-8-kRefRise(rl,head),true);}
  for(const v of kFitTicks(d0,d1,Math.floor((w-m.l-m.r)/(Math.max(opt.fmt(d0).length,opt.fmt(d1).length)*6.4+16)),opt.fmt,x)){kVLine(s,x(v),m.t,h-m.b,clear,{class:"grid"});S("text",{x:x(v),y:h-6-bh,"text-anchor":"middle",class:"tick",text:opt.fmt(v)},s);}
  kVLine(s,x(0),m.t-4,h-m.b,clear,{class:"axis",style:"stroke-width:1.5"});
  kHeadText(s,head,hx,m.t-8);
  if(zl)kZeroDraw(s,x(0),zl,m.t-4,"stroke-width:1.5",clear);kBetter(s,bw,m.l,w-m.r,h-6);
  let y0=m.t+(rows.some(r=>r.group)?14:0);
  rows.forEach((r,i)=>{if(i in heads){if(i)y0+=14;y0+=(heads[i].length-1)*13;kGroupHead(s,heads[i],y0);}
    const cy=y0+rowH/2;y0+=rowH;const g=S("g",{},s);const cl=v=>x(Math.max(d0,Math.min(d1,v)));
    kLabelText(g,lines(r),m.l-10,cy,r.strong);
    if(r.lo!=null&&r.hi!=null)S("line",{x1:cl(r.lo),x2:cl(r.hi),y1:cy,y2:cy,style:`stroke:var(${r.color||"--s1"});stroke-width:3;stroke-linecap:round`},g);
    S("rect",{x:cl(r.value)-5,y:cy-5,width:10,height:10,rx:2,style:`fill:var(${r.color||"--s1"});stroke:var(--surface);stroke-width:2`},g);
    const nl=noted?kWrap(r.note,m.r-10):[kAs(r.value_text,opt.fmt,r.value)];const nt=S("text",{x:w-m.r+8,y:cy+4-6*(nl.length-1),class:r.strong?"lbl-strong":"tick"},g);
    nl.forEach((l,i)=>S("tspan",{x:w-m.r+8,dy:i?12:0,text:l},nt));
    hit(g,0,cy-rowH/2,w,rowH,tipHTML(r.tip||[r.label,kAs(r.value_text,opt.fmt,r.value)+(r.lo!=null&&r.hi!=null?` (${kAs(r.lo_text,opt.fmt,r.lo)} to ${kAs(r.hi_text,opt.fmt,r.hi)})`:"")]));});
  return s;}

// ---------- declarative renderers: each takes the chart's JSON (kit/API.md "Chart data") ----------
function kNeed(d,keys){for(const k of keys)if(d[k]==null)throw new Error(`"${k}" is required`);}
function kList(d,k){if(!Array.isArray(d[k]))throw new Error(`"${k}" must be a list`);return d[k];}
// GENERATOR §5.2: an interval-bearing chart prints its level, so a chart drawing intervals without one is refused
function kNeedLevel(d,rows){if(!d.level&&rows.some(r=>r.lo!=null||r.hi!=null))throw new Error(`rows carry intervals, so "level" is required`);}
const kLabelW=(d,w)=>(w<480?d.label_width_narrow:d.label_width)||null;
const kIsEm=(d,id)=>d.emphasis!=null&&id!=null&&id===d.emphasis;

function kBars(el,w,d){kNeed(d,["domain","fmt"]);const rows=kList(d,"rows");kNeedLevel(d,rows);const f=namedFmt(d.fmt);
  const ref=d.reference;const pref=ref&&ref.kind==="no_preference";
  barsH(el,w,kNoted(rows,w).map(r=>({...r,sl:r.short_label,color:kTok(r.color,"--s1"),strong:r.strong||kIsEm(d,r.id),
      segments:r.segments&&r.segments.map(sg=>({value:sg.value,color:kTok(sg.color,null),pattern:sg.pattern}))})),
    {domain:d.domain,fmt:f,tickFmt:d.tick_fmt?namedFmt(d.tick_fmt):null,ticks:d.ticks,ref:ref&&!pref?ref:null,origin:pref?ref.value:0,originLabel:pref?ref.label:null,zeroLabel:pref?null:d.zero_label||null,
     better:d.better,dots:!!d.dots,head:kHead(d),labelW:kLabelW(d,w),rowH:d.row_height,log:d.log});}

function kForest(el,w,d){kNeed(d,["domain","fmt","level"]);const rows=kList(d,"rows");
  forest(el,w,kNoted(rows,w).map(r=>({...r,sl:r.short_label,color:kTok(r.color,"--s1"),strong:r.strong||kIsEm(d,r.id)})),
    {domain:d.domain,fmt:namedFmt(d.fmt),ref:d.reference||null,head:kHead(d),zeroLabel:d.zero_label||null,better:d.better,labelW:kLabelW(d,w),rowH:d.row_height});}

function kLines(el,w,d){kNeed(d,["domain","fmt"]);const series=kList(d,"series");const cats=kList(d,"categories");
  if(!d.level&&series.some(se=>se.lo||se.hi))throw new Error(`series carry bands, so "level" is required`);
  lineChart(el,w,cats,series.map(se=>({...se,color:kTok(se.color,"--s1"),endLabel:se.end_label})),{domain:d.domain,fmt:namedFmt(d.fmt),xTitle:d.x_title,h:d.height,head:kHead(d)});}

// scatter: two measures that trade off. gate=true shades where both references pass (gate_scatter).
function kScatter(el,w,d,gate){kNeed(d,["x_domain","y_domain","x_fmt","y_fmt"]);const pts=kList(d,"points");
  if(!d.level&&pts.some(p=>p.x_lo!=null||p.x_hi!=null||p.y_lo!=null||p.y_hi!=null))throw new Error(`points carry intervals, so "level" is required`);
  if(gate&&(!d.reference||!d.x_reference))throw new Error(`gate_scatter needs "reference" (y) and "x_reference" (x)`);
  const xf=namedFmt(d.x_fmt),yf=namedFmt(d.y_fmt),narrow=w<560;const [x0,x1]=d.x_domain,[y0,y1]=d.y_domain;
  const yt=d.y_ticks?kOnce(d.y_ticks,yf):kFmtTicks(y0,y1,5,yf);const h=d.height||Math.round(Math.min(380,Math.max(300,w*.45)));
  // a y title takes a line of its own above the plot, top left, so no mark is ever drawn over it
  const m={l:Math.max(30,Math.max(...yt.map(v=>yf(v).length))*6.6+16),r:18,b:40},head=kHeadLines(kHead(d),w-m.r);m.t=(head.length?22:16)+(d.y_title?16:0)+kHeadMore(head);const s=svgIn(el,w,h);
  const x=d.x_log?logs(x0,x1,m.l,w-m.r):lin(x0,x1,m.l,w-m.r),y=lin(y0,y1,h-m.b,m.t);const obs=[],refs=[];
  const passSide=(r,lo,hi,dflt)=>((r.kind||dflt)==="budget"?[lo,r.value]:[r.value,hi]);
  if(gate){const [ax,bx]=passSide(d.x_reference,x0,x1,"budget"),[ay,by]=passSide(d.reference,y0,y1,"floor");
    S("rect",{x:x(ax),y:y(by),width:x(bx)-x(ax),height:y(ay)-y(by),style:"fill:var(--good-wash)"},s);
    // the region's label inside it: wrapped at its spaces where the region is narrower than its measured text, and
    // moved under the budget's label where their boxes would share a row; the budget's label keeps its own row
    if(d.region_label){const lx=x(ax)+8,RW=t=>textW(t,12,600),room=x(bx)-x(ax)-16,ls=[];let cur="";
      for(const wd of d.region_label.split(" ")){const nx=cur?cur+" "+wd:wd;if(cur&&RW(nx)>room){ls.push(cur);cur=wd;}else cur=nx;}ls.push(cur);
      const lw=Math.max(...ls.map(RW)),xr=d.x_reference.label?kRefBox(kRefLabel(x(d.x_reference.value),d.x_reference.label,m.l,w-m.r),m.t+12):null;
      let ly=y(by)+16;if(xr&&lx<xr[2]&&lx+lw>xr[0]&&ly-10<xr[3]&&ly+3+(ls.length-1)*14>xr[1])ly=xr[3]+14;
      const st="fill:var(--good);font-weight:600";
      if(ls.length===1)S("text",{x:lx,y:ly,class:"lbl",style:st,text:ls[0]},s);
      else{const t=S("text",{x:lx,y:ly,class:"lbl",style:st},s);ls.forEach((l,i)=>S("tspan",{x:lx,dy:i?14:0,text:l},t));}
      obs.push([lx,ly-10,lx+lw,ly+3+(ls.length-1)*14]);refs.push(obs.at(-1));}}
  if(d.price_line){const p=d.price_line.value,yAt=v=>-(v/Math.max(1e-9,p)),lx=Math.min(x1,p*-y0);
    // the price line and its region in ink: green is a status's colour alone, and this region is a price's reading
    S("path",{d:`M${x(0)},${y(0)}L${x(x1)},${y(0)}L${x(x1)},${y(Math.max(y0,yAt(x1)))}L${x(lx)},${y(Math.max(y0,yAt(lx)))}Z`,style:"fill:var(--sunk)"},s);}
  for(const v of yt){S("line",{x1:m.l,x2:w-m.r,y1:y(v),y2:y(v),class:"grid"},s);if(v>y0)S("text",{x:m.l-8,y:y(v)+4,"text-anchor":"end",class:"tick",text:yf(v)},s);}
  // a log x axis takes its ticks where its scale puts them (kLogTicks), never a linear step's, which leaves the low
  // decades unlabelled
  for(const v of d.x_ticks?kThinTicks(d.x_ticks,x,xf):d.x_log?kLogTicks(x0,x1,xf,x):kThinTicks(kFmtTicks(x0,x1,5,xf),x,xf)){S("line",{x1:x(v),x2:x(v),y1:m.t,y2:h-m.b,class:"grid"},s);S("text",{x:x(v),y:h-m.b+16,"text-anchor":"middle",class:"tick",text:xf(v)},s);}
  if(d.x_title)S("text",{x:(m.l+w-m.r)/2,y:h-6,"text-anchor":"middle",class:"tick",text:d.x_title},s);
  if(d.y_title)S("text",{x:0,y:m.t-20-kHeadMore(head),class:"tick",text:d.y_title},s);
  // each reference line is drawn where it stands in the drawing's order (its group), once the points' labels are
  // placed, so it stops short of any label placed across it (a crossing the placement allows over colliding with one)
  const xg=d.x_reference?S("g",{},s):null;
  if(d.x_reference){const rx=x(d.x_reference.value);obs.push([rx-2,m.t,rx+2,h-m.b,1]);
    if(d.x_reference.label){const rl=kRefLabel(rx,d.x_reference.label,m.l,w-m.r);kRefText(s,rl,m.t+12,false);obs.push(kRefBox(rl,m.t+12));refs.push(obs.at(-1));}}
  const yg=d.reference?S("g",{},s):null;
  if(d.reference){const ry=y(d.reference.value);obs.push([m.l,ry-2,w-m.r,ry+2,1]);
    if(d.reference.label){const rl=kRefLabel(w-m.r+4,d.reference.label,m.l,w-m.r);kRefText(s,rl,ry+13,false);obs.push(kRefBox(rl,ry+13));refs.push(obs.at(-1));}}
  if(d.price_line){const p=d.price_line.value,yAt=v=>-(v/Math.max(1e-9,p)),lx=Math.min(x1,p*-y0);
    S("line",{x1:x(0),y1:y(0),x2:x(lx),y2:y(Math.max(y0,yAt(lx))),style:"stroke:var(--ink-2);stroke-width:1.5;stroke-dasharray:5 4"},s);
    if(d.price_line.label){const mx=lx*.55,t=d.price_line.label,tx=x(mx)+8,ty=y(Math.max(y0,yAt(mx)))+16;S("text",{x:tx,y:ty,class:"lbl",text:t},s);obs.push([tx,ty-10,tx+t.length*6.4,ty+3]);}
    if(d.price_line.region_label){const t=d.price_line.region_label;S("text",{x:w-m.r-8,y:m.t+16,"text-anchor":"end",class:"lbl-strong",text:t},s);obs.push([w-m.r-8-t.length*6.6,m.t+6,w-m.r-8,m.t+19]);}}
  const at=p=>[x(kClamp(p.x,x0,x1)),y(kClamp(p.y,y0+(y1-y0)*.025,y1))];const byId=Object.fromEntries(pts.filter(p=>p.id!=null).map(p=>[p.id,p]));
  if(d.frontier){let best=-Infinity;const fr=[];for(const p of [...pts].sort((a,b)=>a.x-b.x))if(p.y>best){fr.push(p);best=p.y;}
    S("path",{d:"M"+fr.map(p=>at(p).join(",")).join("L"),style:"fill:none;stroke:var(--base);stroke-width:1.5"},s);}
  for(const pa of d.paths||[]){const ps=kList(pa,"ids").map(id=>{if(!byId[id])throw new Error(`path names point "${id}", which is not in "points"`);return byId[id];});
    S("path",{d:"M"+ps.map(p=>at(p).join(",")).join("L"),style:`fill:none;stroke:var(${kTok(pa.color,"--base")});stroke-width:${kNum(pa.width,2,"path width")};opacity:${kNum(pa.opacity,1,"path opacity")}`},s);}
  // each point's intervals, where it carries them, as thin whiskers in its colour under the marks, cut to the axes
  const cx=v=>x(kClamp(v,x0,x1)),cy=v=>y(kClamp(v,y0,y1));let whiskered=false;
  for(const p of pts){const [px,py]=at(p),c=kTok(p.color,"--s1"),st=`stroke:var(${c});stroke-width:1.5;stroke-linecap:round`;
    if(p.x_lo!=null&&p.x_hi!=null){S("line",{x1:cx(p.x_lo),x2:cx(p.x_hi),y1:py,y2:py,style:st},s);obs.push([cx(p.x_lo),py-2,cx(p.x_hi),py+2,1]);whiskered=true;}
    if(p.y_lo!=null&&p.y_hi!=null){S("line",{x1:px,x2:px,y1:cy(p.y_hi),y2:cy(p.y_lo),style:st},s);obs.push([px-2,cy(p.y_hi),px+2,cy(p.y_lo),1]);whiskered=true;}}
  if(whiskered)kHeadText(s,head,w-m.r,m.t-4);
  for(const p of pts){const [px,py]=at(p),r=kNum(p.size,5.5,"point size"),g=S("g",{},s);const c=kTok(p.color,"--s1");const mk=mark(g,kShape(p.shape),px,py,r,c,p.hollow);if(p.muted)mk.style.opacity=.45;
    if(kIsEm(d,p.id))S("circle",{cx:px,cy:py,r:r+4.5,style:"fill:none;stroke:var(--ink);stroke-width:1.5"},g);obs.push([px-r-2,py-r-2,px+r+2,py+r+2]);
    hit(g,px-12,py-12,24,24,tipHTML(p.tip||[p.label||p.id||"",`${kAs(p.x_text,xf,p.x)} · ${kAs(p.y_text,yf,p.y)}`]));}
  // the emphasized point is labelled first, then left to right, so it gets the best spot; a point with no label of
  // its own is labelled by its tag, so colour is never the only thing that names a mark
  const labs=pts.map(p=>({p,text:(narrow?p.narrow_label:p.label)||p.tag})).filter(l=>l.text).map(l=>{const [px,py]=at(l.p);return {...l,px,py,r:kNum(l.p.size,5.5,"point size")};})
    .map(l=>({...l,strong:kIsEm(d,l.p.id)})).sort((a,b)=>(b.strong?1:0)-(a.strong?1:0)||a.px-b.px);
  const placed=placeLabels(labs,[m.l,0,w,h-m.b],obs,pts.map(at)).map(l=>{S("text",{x:l.x,y:l.y,"text-anchor":l.anchor,class:kIsEm(d,l.p.id)?"lbl-strong":"lbl",text:l.text},s);
    return kTextBox(l.x,l.y,l.text,l.anchor,kIsEm(d,l.p.id));}).concat(refs);
  if(xg)kVLine(xg,x(d.x_reference.value),m.t,h-m.b,placed,{class:"floor"});
  if(yg)kHLine(yg,m.l,w-m.r,y(d.reference.value),placed,{class:"floor"});
  return s;}

// one rate per candidate against a floor, or one change per row about zero: dot, interval, floor dashed. A change
// chart (zero_label) draws its zero line and names it at the top; a row with no interval is an open mark. Labels wrap
// to two lines before they take their short label; notes print at the right edge, the margin widened to the widest.
// Its column, margin, label form and rows are the dots barsH draws (kDotLabelW, kNoteMargin, kRowLines, kDotRow).
function kDotInterval(el,w,d){kNeed(d,["domain","fmt"]);const rows=kNoted(kList(d,"rows"),w).map(r=>({...r,sl:r.short_label}));kNeedLevel(d,rows);const f=namedFmt(d.fmt),tf=kTickFmt(d.fmt);const [d0,d1]=d.domain;
  const col=kLabelW(d,w)||kDotLabelW(rows,w),lines=kRowLines(rows,Math.floor((col-12)/6.6)),noted=rows.some(r=>r.note!=null);
  const m={l:kLabelCol(rows.map(r=>({...r,strong:r.strong||kIsEm(d,r.id)})),lines,col,8,w),r:14,t:22,b:22};
  if(noted)m.r=kNoteMargin(rows,w);
  const rowH=kRowH(rows,lines,d.row_height||28,noted?m.r-10:null);
  const x=lin(d0,d1,m.l,w-m.r);const head=kHeadLines(kHead(d),w);m.t+=kHeadMore(head);const hx=kLevelX(w,m.r,head,d.zero_label&&d0<=0&&0<=d1?x(0):null);const rl=d.reference&&d.reference.label?kRefLabel(x(d.reference.value),d.reference.label,0,head.length?kHeadRoom(hx,head):w,w):null;if(rl)m.t+=(rl.lines.length-1)*13+(rl.raised||0)*K_RAISED;
  const zl=d.zero_label&&d0<=0&&0<=d1?kZeroPlace(x(0),d.zero_label,w):null;if(zl)m.t+=14+(zl.lines.length-1)*13;
  const bw=kBetterWords(d.better),bh=kBetterH(bw,m.l,w-m.r);m.b+=bh;
  const h=m.t+m.b+rowH*rows.length;const s=svgIn(el,w,h);
  // every label a vertical line would cross: the chart's head and the reference's label
  const clear=kHeadClear(hx,m.t,head,rl);
  const tw=Math.max(tf(d0).length,tf(d1).length)*6.4+16;
  const tv=d.ticks?kThinTicks(d.ticks,x,tf):kFitTicks(d0,d1,Math.floor((w-m.l-m.r)/tw),tf,x),tl=kTickLabels(d.fmt,tv);
  for(const v of tv){kVLine(s,x(v),m.t,h-m.b,clear,{class:"grid"});S("text",{x:x(v),y:h-6-bh,"text-anchor":"middle",class:"tick",text:tl(v)},s);}
  if(zl){kVLine(s,x(0),m.t-4,h-m.b,clear,{class:"axis",style:"stroke-width:1.5"});kZeroDraw(s,x(0),zl,m.t-4,"stroke-width:1.5",clear);}
  rows.forEach((r,i)=>{const cy=m.t+rowH*i+rowH/2,c=kTok(r.color,"--s1"),g=S("g",{},s),st=r.strong||kIsEm(d,r.id);
    kLabelText(g,lines(r),m.l-8,cy,st);kDotRow(g,x,d0,d1,r,cy,c,kShape(r.shape),r.hollow,w-m.r+8,m.r-10,st);
    hit(g,m.l,cy-rowH/2,w-m.l-m.r,rowH,tipHTML(r.tip||[r.label,kAs(r.value_text,f,r.value)+(r.lo!=null&&r.hi!=null?` (${kAs(r.lo_text,f,r.lo)} to ${kAs(r.hi_text,f,r.hi)})`:"")]));});
  if(d.reference){const rx=x(d.reference.value);kVLine(s,rx,m.t-4,h-m.b,clear,{class:"floor"});if(rl)kRefText(s,rl,m.t-8-kRefRise(rl,head),true);}
  kHeadText(s,head,hx,m.t-8);
  kBetter(s,bw,m.l,w-m.r,h-6);
  return s;}

// latency distributions: one bar per row from "from" to "to", p50 to p95 as the chart's head says, a heading per group
// over its rows, each row labelled beside its bar (no legend to decode), with a budget line
const K_RANGE_HEAD="p50 to p95";
function kRangeBars(el,w,d){kNeed(d,["domain","fmt"]);const groups=kList(d,"groups");const f=namedFmt(d.fmt);const [d0,d1]=d.domain;
  const rows=groups.flatMap(g=>kList(g,"rows")),narrow=w<480,col=kDotLabelW(rows,w);
  const lines=kRowLines(rows,Math.floor((col-14)/6.6)),rowH=kRowH(rows,lines,18),m={l:kLabelCol(rows,lines,col,10,w),r:16,t:20,b:26};
  const band=g=>g.rows.length*rowH+(g.label?18:0)+6,x=lin(d0,d1,m.l,w-m.r),head=[K_RANGE_HEAD];
  const rl=d.reference&&d.reference.label?kRefLabel(x(d.reference.value),d.reference.label,0,kHeadRoom(w,head),w):null;if(rl)m.t+=(rl.lines.length-1)*13+(rl.raised||0)*K_RAISED;
  const h=m.t+m.b+groups.reduce((a,g)=>a+band(g),0);const s=svgIn(el,w,h);
  const tw=Math.max(f(d0).length,f(d1).length)*6.4+16;
  for(const v of d.ticks?kThinTicks(d.ticks,x,f):kFitTicks(d0,d1,Math.floor((w-m.l-m.r)/tw),f,x)){S("line",{x1:x(v),x2:x(v),y1:m.t,y2:h-m.b,class:"grid"},s);S("text",{x:x(v),y:h-8,"text-anchor":"middle",class:"tick",text:f(v)},s);}
  let top=m.t;for(const gr of groups){let y0=top+6;top+=band(gr);
    if(gr.label){S("text",{x:0,y:y0+12,class:"lbl-strong",text:narrow&&gr.short_label?gr.short_label:gr.label},s);y0+=18;}
    gr.rows.forEach((r,i)=>{const cy=y0+i*rowH+rowH/2,c=kTok(r.color,"--s1"),g=S("g",{},s);kLabelText(g,lines(r),m.l-10,cy,false);
      S("line",{x1:x(kClamp(r.from,d0,d1)),x2:x(kClamp(r.to,d0,d1)),y1:cy,y2:cy,style:`stroke:var(${c});stroke-width:6;stroke-linecap:round`},g);
      mark(g,kShape(r.shape),x(kClamp(r.to,d0,d1)),cy,4,c,r.hollow);
      hit(g,0,cy-rowH/2,w,rowH,tipHTML(r.tip||[`${r.label} · ${gr.label}`,`${kAs(r.from_text,f,r.from)} to ${kAs(r.to_text,f,r.to)}`]));});}
  if(d.reference){const rx=x(d.reference.value);S("line",{x1:rx,x2:rx,y1:m.t-6,y2:h-m.b,class:"floor"},s);if(rl)kRefText(s,rl,m.t-8-kRefRise(rl,head),true);}
  kHeadText(s,head,w,m.t-8);
  return s;}

// HTML renderers: drawn once, sized by CSS
function kTxt(tag,cls,t){const e=H(tag,cls?{class:cls}:{});e.textContent=t==null?"":t;return e;}
function kPill(kind,text){const s=H("span",{},pill(kStatus(kind),esc(text)));return s.firstChild;}
function kWithTip(e,t){if(t!=null){e.setAttribute("data-tip",tipHTML(t));e.tabIndex=0;}return e;}
const kGridCols=n=>`auto repeat(${n},minmax(0,1fr))`;

// pass/fail per candidate × task: pill, the binding reasons, cost; the cheapest passing cell highlighted
function kGateMatrix(el,d){const cols=kList(d,"columns"),rows=kList(d,"rows");const cf=d.cost_fmt?namedFmt(d.cost_fmt):null;
  const wrap=H("div",{class:"tbl"}),t=H("table",{class:"gate"}),hr=H("tr");hr.appendChild(kTxt("th","",d.row_header||""));for(const c of cols)hr.appendChild(kTxt("th","",c.label));
  const th=H("thead");th.appendChild(hr);const tb=H("tbody");
  for(const r of rows){const tr=H("tr"),td=H("td",{class:"task"});td.append(kTxt("b","",r.label));if(r.detail)td.append(kTxt("span","",r.detail));if(r.flag)td.append(kTxt("span","xc",r.flag));tr.appendChild(td);
    const cells=kList(r,"cells");if(cells.length!==cols.length)throw new Error(`row "${r.label}" has ${cells.length} cells for ${cols.length} columns`);
    for(const c of cells){const cd=H("td",{class:c.pick?"cell pick":"cell"});if(c.label)cd.appendChild(kPill(c.status,c.label));
      if(c.reasons&&c.reasons.length)cd.appendChild(kTxt("span","why",c.reasons.join("; ")));
      if(c.cost!=null){if(!cf)throw new Error(`cells carry "cost", so "cost_fmt" is required`);cd.appendChild(kTxt("span","cost",c.cost_text!=null?c.cost_text:cf(c.cost)+(d.cost_unit?" "+d.cost_unit:"")));}
      if(c.pick&&d.pick_label)cd.appendChild(kTxt("span","pickmark",d.pick_label));tr.appendChild(cd);}
    tb.appendChild(tr);}
  t.append(th,tb);wrap.appendChild(t);el.appendChild(wrap);}

// two crossed factors: a tile per cell with the metric, a bar, cost and latency, and a status pill
function kLattice(el,d){kNeed(d,["fmt"]);const cols=kList(d,"columns"),rows=kList(d,"rows");const f=namedFmt(d.fmt),cf=d.cost_fmt?namedFmt(d.cost_fmt):null,lf=d.latency_fmt?namedFmt(d.latency_fmt):null;
  const bd=d.bar_domain||null;const box=H("div",{class:"lattice"});box.style.gridTemplateColumns=`auto repeat(${cols.length},minmax(6.5rem,1fr))`;box.appendChild(kTxt("div","hd",""));
  for(const c of cols)box.appendChild(kTxt("div","hd",c.label));
  for(const r of rows){const rh=H("div",{class:"rh"});if(r.color){const sw=H("span",{class:"sw"});sw.style.background=`var(${kTok(r.color)})`;rh.appendChild(sw);}rh.append(document.createTextNode(r.label));box.appendChild(rh);
    const cells=kList(r,"cells");if(cells.length!==cols.length)throw new Error(`row "${r.label}" has ${cells.length} cells for ${cols.length} columns`);
    for(const c of cells){const cell=kWithTip(H("div",{class:kIsEm(d,c.id)?"cell rec":"cell"}),c.tip);cell.appendChild(kTxt("span","acc",kAs(c.value_text,f,c.value)));
      if(bd){const bar=H("div",{class:"bar"}),i=H("i");i.style.width=kClamp((c.value-bd[0])/(bd[1]-bd[0])*100,0,100)+"%";bar.appendChild(i);cell.appendChild(bar);}
      const meta=[c.cost_text!=null?c.cost_text:c.cost!=null&&cf?cf(c.cost)+(d.cost_unit?" "+d.cost_unit:""):null,
        c.latency_text!=null?c.latency_text:c.latency!=null&&lf?lf(c.latency):null].filter(Boolean);
      if(meta.length)cell.appendChild(kTxt("span","meta",meta.join(" · ")));if(c.status)cell.appendChild(kPill(c.status,c.status_label||""));box.appendChild(cell);}}
  // tiles keep a legible width; where the columns do not fit, the lattice scrolls inside its own frame, as a table does
  const wrap=H("div",{class:"tbl"});wrap.appendChild(box);el.appendChild(wrap);}

// grids of cells (heatmap, difference heatmap, confusion) share the .mx layout
function kMxGrid(cols,rows,cell){const box=H("div",{class:"mx"});box.style.gridTemplateColumns=kGridCols(cols.length);box.appendChild(H("div"));
  for(const c of cols)box.appendChild(kTxt("div","h",c));
  rows.forEach((r,i)=>{box.appendChild(kTxt("div","rl",r.label));const cells=kList(r,"cells");if(cells.length!==cols.length)throw new Error(`row "${r.label}" has ${cells.length} cells for ${cols.length} columns`);
    cells.forEach((c,j)=>box.appendChild(cell(c,i,j)));});return box;}
function kMxCell(bg,fg,main,sub,t){const e=kWithTip(H("div",{class:"c"}),t);e.style.background=bg;e.style.color=fg;e.appendChild(kTxt("b","",main));if(sub!=null)e.appendChild(kTxt("span","",sub));return e;}

// target matrix of cells: sequential shading in six steps over the domain, n per cell, outline below the floor
function kHeatmap(el,d){kNeed(d,["domain","fmt"]);const f=namedFmt(d.fmt),nf=d.n_fmt?namedFmt(d.n_fmt):null,[d0,d1]=d.domain;const cols=kList(d,"columns").map(c=>c.label);
  el.appendChild(kMxGrid(cols,kList(d,"rows"),(c,i,j)=>{const k=kClamp(Math.floor((c.value-d0)/(d1-d0)*6),0,5),t=kAs(c.value_text,f,c.value);
    const e=kMxCell(`var(--seq-${k})`,`var(--seq-t${k})`,t,c.n!=null&&nf?nf(c.n):null,c.tip||[`${d.rows[i].label} · ${cols[j]}`,t+(c.n!=null?` · n = ${c.n.toLocaleString("en-US")}`:"")]);
    if(d.reference&&c.value<d.reference.value)e.classList.add("low");return e;}));}

// difference between two configs: diverging shading, gray within ±neutral, full color at ±saturate
function kDiffHeatmap(el,d){kNeed(d,["fmt"]);const f=namedFmt(d.fmt),df=d.detail_fmt?namedFmt(d.detail_fmt):null,nu=d.neutral==null?.5:d.neutral,sat=d.saturate||8;const cols=kList(d,"columns").map(c=>c.label);
  el.appendChild(kMxGrid(cols,kList(d,"rows"),(c,i,j)=>{const v=c.value,mag=Math.min(1,Math.abs(v)/sat),flat=Math.abs(v)<nu;
    const bg=flat?"var(--div-mid)":`color-mix(in oklab, var(${v>0?"--div-pos":"--div-neg"}) ${Math.round(18+mag*72)}%, var(--surface))`;
    const ink=flat?"--ink":kInk(kOkMix(kRGB(v>0?"--div-pos":"--div-neg"),kRGB("--surface"),Math.round(18+mag*72)/100),["--ink","--surface"]);
    const t=kAs(c.value_text,f,v),sub=c.detail_text!=null?c.detail_text:c.detail!=null&&df?df(c.detail):null;
    return kMxCell(bg,`var(${ink})`,t,sub,c.tip||[`${d.rows[i].label} · ${cols[j]}`,t]);}));}

// errors between classes, rows normalized to 100: the diagonal tinted, off-diagonal cells warn and bad by share
function kConfusion(el,d){const labels=kList(d,"labels"),M=kList(d,"matrix");const f=namedFmt(d.fmt||"pct:1"),warnAt=d.warn_at==null?1:d.warn_at,badAt=d.bad_at==null?3:d.bad_at;
  if(M.length!==labels.length)throw new Error(`"matrix" has ${M.length} rows for ${labels.length} labels`);
  const rows=M.map((r,i)=>{if(!Array.isArray(r))throw new Error(`"matrix" row ${i} must be a list`);const tot=r.reduce((a,v)=>a+v,0);return {label:labels[i],cells:d.normalized===false?r.map(v=>tot?v/tot*100:0):r};});
  const T=d.matrix_text;
  el.appendChild(kMxGrid(labels,rows,(v,i,j)=>{const bg=i===j?"var(--seq-1)":v>=badAt?"var(--bad-wash)":v>=warnAt?"var(--warn-wash)":"var(--sunk)";
    const t=kAs(T&&T[i]&&T[i][j],f,v);return kMxCell(bg,"var(--ink)",t,null,[`${labels[i]} → ${labels[j]}`,`${t} of the row`]);}));}

// what failures look like: cards with a meta line, then the question, fields, judge reason, excerpt and a note
function kExamples(el,d){const cards=kList(d,"cards");const box=H("div",{class:"ex"});if(d.card_min_rem!=null)box.style.gridTemplateColumns=`repeat(auto-fit,minmax(min(100%,${kNum(d.card_min_rem,0,"card_min_rem")}rem),1fr))`;
  for(const c of cards){const card=H("div",{class:"excard"}),top=H("div",{class:"top"});
    for(const it of c.meta||[])top.appendChild(it.status?kPill(it.status,it.label):it.tag?kArmChip(it.tag,it.label,it.color):kTxt("span",it.mono?"mono":"",it.text));card.appendChild(top);
    if(c.question!=null)card.appendChild(kTxt("div","q",c.question));
    if(c.fields&&c.fields.length){const dl=H("dl");for(const fl of c.fields){dl.appendChild(kTxt("dt","",fl.term));dl.appendChild(kTxt("dd",fl.tone==="bad"?"bad":"",fl.text));}card.appendChild(dl);}
    if(c.reason!=null)card.appendChild(kTxt("div","reason",c.reason));if(c.excerpt!=null)card.appendChild(kTxt("pre","",c.excerpt));if(c.note!=null)card.appendChild(kTxt("div","note",c.note));
    box.appendChild(card);}
  el.appendChild(box);}

// legend: [{label, color?, mark?: dot|square|line|circle|triangle|diamond, hollow?, opacity?, pattern?}]
function kLegend(items){if(!Array.isArray(items))throw new Error(`"legend" must be a list`);const box=H("div",{class:"legend"});
  for(const it of items){const sp=H("span"),c=kTok(it.color,"--ink-2"),mk=it.mark||"dot";
    if(it.pattern!=null){const sv=S("svg",{width:12,height:12,style:"vertical-align:-1px;margin-right:.4rem"});kTexture(sv,it.pattern,.5,.5,11,11,c);sp.appendChild(sv);}
    else if(mk==="dot"||mk==="square"){const i=H("i",mk==="square"?{class:"sq"}:{});i.style.background=it.hollow?"var(--surface)":`var(${c})`;if(it.hollow)i.style.boxShadow=`inset 0 0 0 2px var(${c})`;sp.appendChild(i);}
    else if(mk==="line"){const sv=S("svg",{width:22,height:10,style:"vertical-align:0;margin-right:.35rem"});S("line",{x1:1,x2:21,y1:5,y2:5,style:`stroke:var(${c});stroke-width:2;opacity:${kNum(it.opacity,1,"legend opacity")}`},sv);sp.appendChild(sv);}
    else{const sv=S("svg",{width:14,height:14,style:"vertical-align:-2px;margin-right:.35rem"});mark(sv,kShape(mk),7,7,5,c,it.hollow);sp.appendChild(sv);}
    sp.append(document.createTextNode(it.label));box.appendChild(sp);}
  return box;}

// ---------- dispatcher ----------
const K_KINDS={bars:{draw:kBars},diverging_bars:{draw:kBars},forest:{draw:kForest},lines:{draw:kLines},
  scatter_frontier:{draw:(el,w,d)=>kScatter(el,w,d,false)},gate_scatter:{draw:(el,w,d)=>kScatter(el,w,d,true)},
  dot_interval:{draw:kDotInterval},range_bars:{draw:kRangeBars},
  gate_matrix:{html:kGateMatrix},lattice:{html:kLattice},heatmap:{html:kHeatmap},diff_heatmap:{html:kDiffHeatmap},confusion:{html:kConfusion},examples:{html:kExamples}};
const K_NOT_DRAWN={table:"a table is written as an HTML table (sortable() adds sorting); the kit does not draw it"};
const K_PANEL_TEXT=["title","subtitle","tag","color"];
function kUnmount(st){for(const r of st.ro){r.ro.disconnect();kRedraws.delete(r);}st.ro=[];}
function kMount(host){const st=host._kit;kUnmount(st);host.innerHTML="";const kind=host.getAttribute("data-kind");
  try{if(!Object.hasOwn(K_KINDS,kind))throw new Error(Object.hasOwn(K_NOT_DRAWN,kind)?K_NOT_DRAWN[kind]:`unknown kind; the kit draws ${Object.keys(K_KINDS).join(", ")}`);const R=K_KINDS[kind];
    let d;try{d=JSON.parse(host.getAttribute("data-chart"));}catch(e){throw new Error(`data-chart is not JSON (${e.message})`);}
    if(!d||typeof d!=="object"||Array.isArray(d))throw new Error("data-chart must be a JSON object");d=kNoNulls(d);
    if(d.legend)host.appendChild(kLegend(d.legend));
    const one=(box,data)=>{if(R.html)R.html(box,data);else st.ro.push(chart(box,(e,w)=>R.draw(e,w,data)));};
    if(d.panels==null){const box=H("div");host.appendChild(box);one(box,d);return;}
    // small multiples: each panel is the chart's own fields overlaid with the panel's
    kList(d,"panels");const {panels,legend,panel_min_rem,...shared}=d;const grid=H("div",{class:"mult"});
    if(panel_min_rem!=null)grid.style.gridTemplateColumns=`repeat(auto-fit,minmax(min(100%,${kNum(panel_min_rem,0,"panel_min_rem")}rem),1fr))`;host.appendChild(grid);
    for(const p of panels){const fig=H("div",{class:"fig"});grid.appendChild(fig);const h4=H("h4");if(p.tag)h4.appendChild(kArmChip(p.tag,p.title||"",p.color));else h4.textContent=p.title||"";fig.appendChild(h4);
      if(p.subtitle)fig.appendChild(kTxt("div","sub",p.subtitle));
      if(Object.keys(p).some(k=>!K_PANEL_TEXT.includes(k))){const box=H("div",{class:"chart"});fig.appendChild(box);one(box,{...shared,...p});}}}
  catch(e){kUnmount(st);host.innerHTML="";console.error(`kit: chart "${kind}"${host.id?" #"+host.id:""}: ${e.message}`);}}
// draws every div.chart[data-kind][data-chart] under root, once; a later change to data-chart redraws that chart
function drawCharts(root=document){const sel="div.chart[data-kind][data-chart]";const els=[...root.querySelectorAll(sel)];if(root.matches&&root.matches(sel))els.unshift(root);
  for(const el of els){if(el._kit)continue;el._kit={ro:[]};new MutationObserver(()=>kMount(el)).observe(el,{attributes:true,attributeFilter:["data-chart","data-kind"]});kMount(el);}}
// a page script that builds chart data from its own input sets it with setChart(); the JSON is pure data
function setChart(el,data){el.setAttribute("data-chart",JSON.stringify(data));}
if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",()=>drawCharts());else setTimeout(()=>drawCharts());
