// The collar's own web page (http://<collar ip>/): live readings for any phone or laptop on the same
// Wi-Fi, no backend needed. It asks /data once a second; nothing is smoothed or filled in.
#pragma once
#include <Arduino.h>

static const char WEB_PAGE[] PROGMEM = R"HTML(<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LMS belt</title>
<style>
:root{--bg:#f4f5f2;--card:#fff;--ink:#1c2320;--dim:#65706a;--line:#dde1dc;--ok:#1f7a4d;--bad:#b3382c}
@media(prefers-color-scheme:dark){:root{--bg:#141816;--card:#1e2421;--ink:#eaf0ec;--dim:#98a59e;--line:#303835;--ok:#58c08c;--bad:#f08475}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.4 system-ui,sans-serif}
main{max-width:640px;margin:0 auto;padding:20px 16px 32px}
h1{font-size:22px;margin:0}
#state{margin:2px 0 16px;color:var(--ok)}
#state.bad{color:var(--bad)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.card span{color:var(--dim);font-size:14px}
.card b{display:block;font-size:30px;font-weight:600;font-variant-numeric:tabular-nums}
.card i{font-style:normal;color:var(--dim);font-size:13px}
canvas{width:100%;height:90px;display:block}
.wide{grid-column:1/-1}
dl{display:grid;grid-template-columns:auto 1fr;gap:4px 16px;margin:16px 2px 0;font-size:14px}
dt{color:var(--dim)}dd{margin:0}
</style></head><body><main>
<h1>LMS belt <span id="id"></span></h1>
<p id="state">Connecting...</p>
<div class="grid">
<div class="card"><span>Heart rate</span><b id="hr">--</b><i id="hrn">bpm</i></div>
<div class="card"><span>Oxygen (SpO2)</span><b id="spo2">--</b><i id="spn">%</i></div>
<div class="card wide"><span>Body temperature</span><b id="bt">--</b><i id="btn">&deg;C</i></div>
<div class="card"><span>Air temperature</span><b id="t">--</b><i id="tn">&deg;C</i></div>
<div class="card"><span>Humidity</span><b id="h">--</b><i id="hn">%</i></div>
<div class="card"><span>Steps since power-on</span><b id="st">--</b><i id="stn">steps</i></div>
<div class="card"><span>Movement</span><b id="act">--</b><i id="actn">g, last 5 s</i></div>
<div class="card wide"><span>Movement, last 2 minutes</span><canvas id="c"></canvas></div>
</div>
<dl><dt>Saving to laptop</dt><dd id="lap">--</dd>
<dt>Wi-Fi signal</dt><dd id="rs">--</dd>
<dt>Running for</dt><dd id="up">--</dd></dl>
</main><script>
var $=function(i){return document.getElementById(i)},hist=[],last=0;
function put(id,v,note,unit,why){$(id).textContent=v==null?"--":v;$(note).textContent=v==null&&why?why:unit}
function state(t,bad){$("state").textContent=t;$("state").className=bad?"bad":""}
function draw(){var c=$("c"),r=window.devicePixelRatio||1,w=c.width=c.clientWidth*r,h=c.height=c.clientHeight*r,x=c.getContext("2d");
var m=0.1;hist.forEach(function(v){if(v!=null)m=Math.max(m,v)});
x.strokeStyle=getComputedStyle(document.documentElement).getPropertyValue("--ok");x.lineWidth=2*r;x.beginPath();var on=false;
hist.forEach(function(v,i){if(v==null){on=false;return}var px=(i+120-hist.length)/119*w,py=h-4*r-v/m*(h-8*r);on?x.lineTo(px,py):x.moveTo(px,py);on=true});x.stroke()}
function show(d){$("id").textContent=d.id;
var p=!d.pulse_sensor?"sensor not found":!d.contact?"no skin contact":"measuring, keep still";
put("hr",d.hr,"hrn","bpm",p);put("spo2",d.spo2,"spn","%",p);
put("bt",d.body_temp,"btn","\u00b0C",d.temp_probe?"probe not on skin":"no body probe fitted");put("t",d.air_temp,"tn","°C","no reading");put("h",d.humidity,"hn","%","no reading");
put("st",d.steps,"stn","steps","sensor not found");put("act",d.activity,"actn","g, last 5 s","sensor not found");
$("lap").textContent=d.laptop_connected?(d.waiting>20?"yes, sending "+d.waiting+" stored readings":"yes"):"no laptop found; "+d.waiting+" readings kept in the belt";
$("rs").textContent=d.rssi+" dBm"+(d.rssi>-67?" (good)":d.rssi>-78?" (fair)":" (weak)");
var u=d.uptime_s;$("up").textContent=(u>=3600?Math.floor(u/3600)+" h ":"")+Math.floor(u%3600/60)+" min "+u%60+" s";
hist.push(d.g==null?null:Math.abs(d.g-1));if(hist.length>120)hist.shift();draw()}
function tick(){var a=new AbortController(),k=setTimeout(function(){a.abort()},4000);
fetch("/data",{signal:a.signal,cache:"no-store"}).then(function(r){return r.json()}).then(function(d){last=Date.now();state("Live over Wi-Fi");show(d)})
.catch(function(){if(Date.now()-last>5000)state(last?"Lost the belt "+Math.round((Date.now()-last)/1000)+" s ago. Values below are old.":"Can't reach the belt",true)})
.finally(function(){clearTimeout(k);setTimeout(tick,1000)})}
tick();
</script></body></html>
)HTML";
