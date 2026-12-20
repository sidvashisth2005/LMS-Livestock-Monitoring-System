// The belt's own little web page. Open the address shown on the display on any phone in the same
// Wi-Fi: it shows the readings live, even when the laptop is off. It asks the belt for /data every second.
#pragma once
#include <Arduino.h>

static const char WEB_PAGE[] PROGMEM = R"HTML(<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>LMS belt</title>
<style>
:root{color-scheme:light dark}
body{max-width:520px;margin:0 auto;padding:20px 16px;font:17px/1.5 system-ui,sans-serif}
h1{font-size:22px;margin:0}
table{width:100%;border-collapse:collapse;margin-top:12px}
td{padding:10px 0;border-bottom:1px solid #8884}
td:last-child{text-align:right;font-size:22px;font-weight:600}
</style></head><body>
<h1>LMS belt <span id="id"></span></h1>
<p id="state">Connecting...</p>
<table id="table"></table>
<script>
const ROWS = [["heart_rate","Heart rate"," bpm"],["oxygen","Oxygen"," %"],["body_temp","Body temperature"," \u00b0C"],
  ["air_temp","Air temperature"," \u00b0C"],["humidity","Humidity"," %"],["movement","Movement"," g"],
  ["steps","Steps since power-on",""]];
const $ = id => document.getElementById(id);
for (const [name, label] of ROWS) {
  const row = $("table").insertRow();
  row.insertCell().textContent = label;
  row.insertCell().id = name;
}
async function refresh() {
  try {
    const data = await (await fetch("/data", {cache: "no-store"})).json();
    $("id").textContent = data.id;
    for (const [name, , unit] of ROWS) $(name).textContent = data[name] == null ? "\u2013" : data[name] + unit;
    $("state").textContent = data.laptop ? "Live. The laptop saves everything."
      : "Live. Laptop not found, " + data.waiting + " readings are waiting in the belt.";
  } catch (error) {
    $("state").textContent = "Can't reach the belt. The values below are old.";
  }
  setTimeout(refresh, 1000);
}
refresh();
</script></body></html>
)HTML";
