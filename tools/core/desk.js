"use strict";
const $ = id => document.getElementById(id);
const money = n => {
  const pence = Number(n);
  if (!Number.isSafeInteger(pence)) throw Error("Amount outside the display range");
  return (pence / 100).toLocaleString("en-GB", {style:"currency", currency:"GBP"});
};
const states = ["Received","Packed","Dispatched","Cancelled"];
const date = new Intl.DateTimeFormat("en-GB", {day:"numeric",month:"short",year:"numeric"});
const rows = () => Array.from($("lines").children);
const info = (msg, error=false) => {
  $("notice").textContent = msg;
  $("notice").className = error ? "error" : "";
};
const el = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  node.textContent = text;
  return node;
};
let catalogue, quote, summarise, capacity, savings, gpu, workflow, stock;
let uiBegin, uiControls, uiSettle, uiScrub;
let orders = [], preview, draftID, uiPhase = 0, revision = 0, pending = null, activeLine = 0, scrubbing = false;
const number = n => "#" + String(n).padStart(4,"0");
const reducedMotion = () => Boolean(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
const syncMotionMode = () => { $("chart").dataset.motion = reducedMotion() ? "reduced" : "full"; };

async function request(url, options) {
  const response = await fetch(url, options);
  if (!response.ok) {
    const reason = await response.json().catch(() => ({}));
    const failure = Error(reason.error || "The order desk is unavailable.");
    failure.rejected = response.status === 400 || response.status === 403;
    throw failure;
  }
  return response.json();
}

function draw(net, discounts, engine) {
  const canvas = $("chart");
  syncMotionMode();
  const ctx = canvas.getContext("2d");
  const w = canvas.width, h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  const max = Math.max(1,...net.map((v,i) => v+discounts[i]));
  const stride = h / Math.max(3,net.length);
  const selected = net.length ? Math.min(net.length - 1, Math.max(0, activeLine)) : -1;
  for (let i=0; i<net.length; i++) {
    const y = i*stride, height = stride*.72;
    ctx.fillStyle = i === selected ? "#3b5f65" : "#304e53";
    ctx.fillRect(0,y,w,height);
    ctx.fillStyle = "#99d9c2";
    const width = net[i]/max*w;
    ctx.fillRect(0,y,width,height);
    ctx.fillStyle = "#ff9165";
    ctx.fillRect(width,y,discounts[i]/max*w,height);
    if (i === selected) {
      ctx.fillStyle = "#fffdf4";
      ctx.fillRect(0, y, 4, height);
    }
  }
  $("engine").textContent = engine;
}

function clampActiveLine() {
  const list = rows();
  if (!list.length) { activeLine = 0; return null; }
  activeLine = Math.min(list.length - 1, Math.max(0, activeLine));
  return list[activeLine];
}

function lineDiscountValue(row) {
  const raw = row.querySelectorAll("input")[1].valueAsNumber;
  return Number.isInteger(raw) && raw >= 0 && raw <= 100 ? raw : 0;
}

function syncChartAria() {
  const canvas = $("chart"), status = $("chart-status");
  syncMotionMode();
  const row = clampActiveLine();
  if (!row) {
    canvas.setAttribute("aria-valuenow", "0");
    canvas.removeAttribute("aria-valuetext");
    status.textContent = "";
    return;
  }
  const select = row.querySelector("select");
  const [, name] = catalogue.products[select.selectedIndex] || [0, "Item"];
  const pct = lineDiscountValue(row);
  const label = "Line " + (activeLine + 1) + " · " + name + " · " + pct + "% discount";
  canvas.setAttribute("aria-valuenow", String(pct));
  canvas.setAttribute("aria-valuetext", label);
  status.textContent = label;
}

function applyChartScrub(opts) {
  if (!uiScrub || syncControls().view.locked) return;
  const row = clampActiveLine();
  if (!row) return;
  const nextPct = uiScrub({
    current: lineDiscountValue(row),
    key_code: opts.keyCode || 0,
    pointer_pct: opts.pointerPct || 0,
    use_pointer: Boolean(opts.usePointer)
  });
  row.querySelectorAll("input")[1].value = String(nextPct);
  calculate();
}

function scrubFromPointer(event, pickLine=false) {
  const list = rows();
  if (!list.length) return;
  const rect = $("chart").getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return;
  if (pickLine) {
    const stride = rect.height / Math.max(3, list.length);
    const hit = Math.floor((event.clientY - rect.top) / stride);
    if (hit >= 0 && hit < list.length) activeLine = hit;
  }
  const pct = Math.max(0, Math.min(200, Math.round(((event.clientX - rect.left) / rect.width) * 100)));
  applyChartScrub({pointerPct: pct, usePointer: true});
}

async function chart(quotes, token) {
  const net = quotes.map(x => x.total), gross = quotes.map(x => x.gross);
  const expected = savings({gross,net});
  if (gpu && net.length) {
    try {
      const result = await gpu.dispatch("savings", [gross,net]);
      if (token !== revision) return;
      if (result.values.length !== net.length || result.values.some((v,i)=>v!==expected[i]))
        throw Error("Graph mismatch");
      draw(net, result.values, "WebGPU");
      return;
    } catch {
      if (token !== revision) return;
      gpu.close();
      gpu = null;
    }
  }
  draw(net, expected, net.length ? "CPU chart" : "");
}

function add(item={sku:105, quantity:1, discount:0}) {
  const row = $("line").content.firstElementChild.cloneNode(true);
  const select = row.querySelector("select");
  for (const [id,name] of catalogue.products) select.add(new Option(name,id));
  select.value = item.sku;
  const [qty, discount] = row.querySelectorAll("input");
  qty.value = item.quantity;
  discount.value = item.discount;
  row.onfocusin = () => {
    const idx = rows().indexOf(row);
    if (idx >= 0 && idx !== activeLine) { activeLine = idx; syncChartAria(); }
  };
  row.querySelector("button").onclick = () => { row.remove(); clampActiveLine(); calculate(); };
  $("lines").append(row);
  activeLine = rows().length - 1;
  return select;
}

function availability(sku) {
  if (!stock) return "";
  const count = stock[sku];
  return " · " + (count == null ? "Unavailable" : count ? count+" left" : "Sold out");
}

function describeLine(row) {
  const product = row.querySelector("select").selectedIndex;
  const [sku,,unit] = catalogue.products[product] || [];
  row.querySelector("small").textContent = sku ? sku+" · "+money(unit)+" each"+availability(sku) : "Unavailable";
}

function syncControls() {
  const policy = capacity({count:rows().length});
  const view = uiControls({
    phase: uiPhase,
    has_preview: Boolean(preview),
    line_count: rows().length,
    can_add: policy.can_add
  });
  $("builder").inert = $("orders").inert = view.locked;
  $("place").disabled = view.disable_place;
  $("add").disabled = view.disable_add;
  $("reset").disabled = view.disable_reset;
  $("retry").hidden = !view.show_retry;
  return {policy, view};
}

function calculate() {
  const token = ++revision;
  preview = null;
  const {policy, view} = syncControls();
  if (view.rotate_token) draftID = crypto.randomUUID();
  $("gross").textContent = $("saved").textContent = $("total").textContent = "—";
  $("units").textContent = "";
  draw([],[],"");
  const lines = [], items = [];
  rows().forEach((row, i) => {
    const [select,qty,discount,remove] = row.querySelectorAll("select,input,button");
    [select,qty,discount,remove].forEach((node,j) =>
      node.setAttribute("aria-label", ["Product","Quantity","Discount percent","Remove line"][j]+" "+(i+1)));
    const [sku,,unit] = catalogue.products[select.selectedIndex] || [];
    describeLine(row);
    row.querySelector("strong").textContent = "—";
    const values = {quantity:qty.valueAsNumber, discount:discount.valueAsNumber};
    items.push({sku,...values});
    lines.push({unit,...values});
  });
  const hint = $("hint");
  syncChartAria();
  if (!lines.length) { hint.textContent = "Add a product to start."; return; }
  if (!policy.allowed) { hint.textContent = "Check the number of lines."; return; }
  if (!$("builder").checkValidity()) { hint.textContent = "Check the quantities and discounts."; return; }
  let answer;
  try { answer = quote({lines}); }
  catch { hint.textContent = "Check each line before continuing."; return; }
  if (answer.err) { hint.textContent = "Amount too large. Reduce the quantity."; return; }
  const {gross,total,saved,units} = summarise({lines,quotes:answer.ok});
  rows().forEach((row,i) => row.querySelector("strong").textContent = money(answer.ok[i].total));
  $("units").textContent = units + (units===1n ? " item" : " items");
  $("gross").textContent = money(gross);
  $("saved").textContent = money(saved);
  $("total").textContent = money(total);
  chart(answer.ok,token);
  preview = {items,expected:answer.ok,reference:$("reference").value,snapshot:catalogue.snapshot};
  hint.textContent = (stock ? "Prices and stock" : "Prices")+" checked again when you place the order.";
  syncControls();
}

function fill(lines, ref="") {
  $("reference").value = ref;
  $("lines").replaceChildren();
  lines.forEach(add);
  calculate();
}

function transition(stage, cancel) {
  const next = workflow({stage,cancel});
  if (next.err && next.err !== "closed") throw Error("Unknown transition");
  return next.ok ?? null;
}

function render() {
  $("orders").replaceChildren();
  const filter = $("filter").value;
  const visible = orders.filter(o => filter==="all" || filter===states[o.stage]);
  $("count").textContent = visible.length;
  if (!visible.length) {
    $("orders").append(el("div", orders.length ? "No orders match this filter." :
      "Placed orders will appear here for packing and dispatch.", "empty"));
  }
  visible.forEach(o => {
    const entry = document.createElement("details"), summary = document.createElement("summary");
    const detail = el("div","","detail"), actions = el("div","","row actions");
    summary.append(el("span",number(o.id)), el("span",o.reference||"Counter sale"),
      el("span",date.format(new Date(o.created.replace(" ","T")+"Z"))),
      el("span",states[o.stage],"stage s"+o.stage), el("span",money(o.total)));
    if (o.courier && o.courier.needs_reconcile) entry.open = true;
    entry.append(summary,detail);
    if (o.courier && (o.courier.status === "outcome_unknown" || o.courier.status === "booked")) {
      const cRow = el("div", "", "row courier-row");
      const badge = o.courier.status === "outcome_unknown"
        ? el("span", "Dispatch unconfirmed", "stage courier-unknown")
        : el("span", "Courier booked · #" + o.courier.tracking, "stage courier-booked");
      badge.setAttribute("role", "status");
      cRow.append(badge);
      detail.append(cRow);
    }
    for (const line of o.lines) {
      const pair = el("p","","row");
      pair.append(el("span",line.quantity+" × "+line.name+" · "+line.discount+"% off"),
        el("strong",money(line.total)));
      detail.append(pair);
    }
    function button(text,fn) {
      const b = el("button",text);
      b.onclick = fn;
      actions.append(b);
    }
    button("Copy to draft", () => {
      if (syncControls().view.locked || (rows().length && !confirm("Replace the draft with this order at current prices?"))) return;
      fill(o.lines,o.reference);
      $("reference").focus();
    });
    const next = cancel => send("change",{id:o.id,version:o.version,cancel},crypto.randomUUID());
    if (transition(o.stage,true) === 3) {
      button("Cancel order", () => { if (confirm("Cancel order "+number(o.id)+"?")) next(true); });
    }
    const stage = transition(o.stage,false);
    const holdDispatch = Boolean(o.courier && o.courier.needs_reconcile);
    if (o.courier) {
      if (o.courier.needs_reconcile) {
        button("Check courier", () => send("courier_reconcile", {id: o.id}, crypto.randomUUID()));
      } else if (o.courier.can_book) {
        button("Book courier", () => send("courier_book", {id: o.id}, crypto.randomUUID()));
      }
    }
    if (stage !== null && !(stage === 2 && holdDispatch)) {
      button(stage===1 ? "Mark packed" : "Dispatch", () => next(false));
    }
    detail.append(actions);
    $("orders").append(entry);
  });
}

async function refresh() {
  const snapshot = await request("/desk");
  orders = snapshot.orders;
  stock = snapshot.stock;
  if (stock) {
    for (const [sku,,unit] of catalogue.products) {
      $("stock-"+sku).textContent = money(unit)+availability(sku);
    }
    rows().forEach(describeLine);
  }
  render();
}

async function send(action, data, id) {
  const step = uiBegin({phase: uiPhase, retry: false, has_payload: Boolean(data) && !pending});
  if (!step.accepted) return;
  pending = {action,id,body:JSON.stringify(data)};
  uiPhase = step.phase;
  await dispatchPending();
}

async function retryPending() {
  const step = uiBegin({phase: uiPhase, retry: true, has_payload: Boolean(pending)});
  if (!step.accepted) return;
  uiPhase = step.phase;
  await dispatchPending();
}

async function dispatchPending() {
  if (!pending) return;
  const {action,id,body} = pending;
  syncControls();
  info("Saving…");
  let reply;
  try {
    reply = await request("/"+action,{method:"POST", headers:{"Content-Type":"application/json",
      "X-Request-ID":id},body});
  } catch (error) {
    const outcome = error.rejected ? 1 : 2;
    const settled = uiSettle({outcome, is_place: action==="place", has_stock: Boolean(stock)});
    uiPhase = settled.phase;
    if (!settled.keep_token) pending = null;
    syncControls();
    if (outcome === 1) {
      info(error.message,true);
      if (settled.refresh_book) await refresh().catch(() => info(error.message+" Refresh to check stock.",true));
    } else {
      info("No confirmation yet. Retry here to check or finish this request without duplicating it.",true);
      $("retry").focus();
    }
    return;
  }
  const settled = uiSettle({outcome: 0, is_place: action==="place", has_stock: Boolean(stock)});
  uiPhase = settled.phase;
  if (!settled.keep_token) pending = null;
  if (settled.clear_draft) fill([]);
  syncControls();
  if (settled.reset_filter) $("filter").value = "all";
  try {
    if (settled.refresh_book) await refresh();
    if (reply.courier) {
      if (reply.courier.status === "outcome_unknown") {
        info("Order "+number(reply.id)+" courier reply lost — Dispatch unconfirmed. Check courier before sending again.", true);
      } else if (reply.courier.status === "booked") {
        info("Order "+number(reply.id)+" courier confirmed · #"+reply.courier.tracking+".");
      } else {
        info("Order "+number(reply.id)+" courier checked: no booking recorded.");
      }
    } else {
      info("Order "+number(reply.id)+(action==="place" ? " received." : " updated."));
    }
    const current = orders.findIndex(o=>o.id===reply.id);
    if (current>=0) $("orders").children[current].open = true;
  } catch {
    info("Saved. Refresh to see the updated order book.",true);
  }
}

async function start() {
  $("today").textContent = date.format(new Date());
  catalogue = await request("/catalogue");
  const load = async (name, snap=catalogue.snapshot) =>
    loadOne(await (await fetch("/"+name+".wasm")).arrayBuffer(), name, snap);
  [savings,workflow,quote,summarise,capacity,uiBegin,uiControls,uiSettle,uiScrub] = await Promise.all([
    ...["savings","advance","quote_lines","summarise","capacity"].map(n => load(n)),
    ...["ui_begin","ui_controls","ui_settle","ui_scrub"].map(n => load(n, catalogue.ui_snapshot))
  ]);
  const canvas = $("chart");
  syncMotionMode();
  if (window.matchMedia) {
    window.matchMedia("(prefers-reduced-motion: reduce)").addEventListener("change", syncMotionMode);
  }
  canvas.addEventListener("pointerdown", e => {
    if (!rows().length || syncControls().view.locked) return;
    scrubbing = true;
    if (canvas.setPointerCapture) { try { canvas.setPointerCapture(e.pointerId); } catch {} }
    canvas.focus();
    scrubFromPointer(e, true);
  });
  canvas.addEventListener("pointermove", e => { if (scrubbing) scrubFromPointer(e, false); });
  const stopScrub = () => { scrubbing = false; };
  canvas.addEventListener("pointerup", stopScrub);
  canvas.addEventListener("pointercancel", stopScrub);
  canvas.addEventListener("keydown", e => {
    if (!rows().length || syncControls().view.locked) return;
    const keyMap = {ArrowLeft:1, ArrowRight:2, ArrowDown:3, ArrowUp:4, Home:5, End:6};
    if (keyMap[e.key]) {
      e.preventDefault();
      applyChartScrub({keyCode: keyMap[e.key], usePointer: false});
    } else if ((e.key === "PageUp" || e.key === "PageDown") && rows().length > 1) {
      e.preventDefault();
      activeLine = (activeLine + (e.key === "PageDown" ? 1 : rows().length - 1)) % rows().length;
      syncChartAria();
      if (preview) chart(preview.expected, revision);
    }
  });
  $("builder").oninput = calculate;
  $("builder").onsubmit = e => { e.preventDefault(); send("place", preview, draftID); };
  $("add").onclick = () => { add().focus(); calculate(); };
  $("reset").onclick = () => fill([], $("reference").value);
  for (const [sku,name,unit] of catalogue.products) {
    const pick = el("button","");
    pick.type = "button";
    const caption = el("span",name);
    const price = el("small",money(unit));
    price.id = "stock-"+sku;
    caption.append(price);
    pick.append(caption);
    pick.onclick = () => { add({sku,quantity:1,discount:0}).focus(); calculate(); };
    $("products").append(pick);
  }
  await refresh();
  $("connection").textContent = "Local · DAJ";
  $("connection").className = "live";
  $("filter").onchange = render;
  $("retry").onclick = retryPending;
  $("refresh").onclick = () => { if (!syncControls().view.locked) info(""); refresh().catch(e=>info(e.message,true)); };
  fill([]);
  try {
    gpu = await gpuExecutor({savings:catalogue.shader},{limit:catalogue.max_items,width:catalogue.width});
    if (preview) chart(preview.expected,revision);
  } catch { gpu = null; }
}
start().catch(() => {
  $("hint").textContent = "Unable to start. Check the local server and reload.";
  $("connection").textContent = "Offline";
});
