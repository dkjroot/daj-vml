(async function () {
  "use strict";

  let catalogue = null;
  let state = null;
  let wasm = {};
  let reqSeq = 1;
  const sessionPrefix = "trd-" + Math.random().toString(36).slice(2, 10) + "-";

  function nextToken() {
    reqSeq += 1;
    return sessionPrefix + String(reqSeq).padStart(6, "0");
  }

  function fmtUsd(cents) {
    const sign = cents < 0 ? "-" : "";
    const abs = Math.abs(Number(cents)) / 100;
    return sign + "$" + abs.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  }

  function presentationMode() {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches ? 3 : 0;
  }

  function pricingAdt(mode, val) {
    if (mode === "limit") {
      return { tag: 1, limit_px_limit_cents: Math.max(1, Math.min(10000000, val)), pegged_bps_offset_bps: 0 };
    }
    if (mode === "pegged") {
      return { tag: 2, limit_px_limit_cents: 1, pegged_bps_offset_bps: Math.max(0, Math.min(1000, val)) };
    }
    return { tag: 0, limit_px_limit_cents: 1, pegged_bps_offset_bps: 0 };
  }

  async function apiPost(action, body) {
    const headers = { "Content-Type": "application/json" };
    if (action !== "configure") {
      headers["X-Request-ID"] = nextToken();
    }
    const res = await fetch("/" + action, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    const payload = await res.json();
    if (!res.ok) {
      throw new Error(payload.error || "Trading request rejected.");
    }
    return payload;
  }

  function updateCollarUi(bps) {
    const clamped = Math.max(0, Math.min(1000, Number(bps)));
    const slider = document.getElementById("collar-slider");
    const fill = document.getElementById("collar-fill");
    const label = document.getElementById("collar-label");
    const scene = wasm.trading_ui_scene({ stage: 0, mode: presentationMode() });
    slider.setAttribute("data-motion", scene.anim_ms === 0 ? "reduced" : "full");
    slider.setAttribute("aria-valuenow", String(clamped));
    slider.setAttribute("aria-valuetext", clamped + " bps collar");
    fill.style.width = (clamped / 10).toFixed(1) + "%";
    label.textContent = clamped + " bps (" + (clamped / 100).toFixed(2) + "%)";
  }

  function updatePreview() {
    if (!state || !wasm.resolve_exec_price) return;
    const inst = Number(document.getElementById("instrument").value || 0);
    const side = Number(document.getElementById("side").value || 0);
    const qty = Math.max(1, Math.min(200, Number(document.getElementById("qty").value || 1)));
    const pmode = document.getElementById("pricing-mode").value;
    const pval = Number(document.getElementById("price-value").value || 1);
    const mark = Number(state.marks_cents[inst] || 10000);
    try {
      const execPx = wasm.resolve_exec_price({
        side,
        pricing: pricingAdt(pmode, pval),
        mark_cents: mark,
      });
      const notional = execPx * qty;
      document.getElementById("wasm-preview").textContent =
        "Wasm execution price: " + fmtUsd(execPx) + " · Mark: " + fmtUsd(mark) + " · Ticket notional: " + fmtUsd(notional);
    } catch (err) {
      document.getElementById("wasm-preview").textContent = "Check ticket parameters.";
    }
  }

  function renderState(nextState) {
    state = nextState;
    updateCollarUi(state.risk.collar_bps);
    document.getElementById("metric-exposure").textContent =
      fmtUsd(state.risk.open_exposure_cents) + " / " + fmtUsd(state.risk.max_notional_cents);
    document.getElementById("metric-pnl").textContent = fmtUsd(state.risk.unrealized_pnl_cents);
    document.getElementById("metric-unknown").textContent = String(state.risk.outcome_unknown_count);
    document.getElementById("metric-broker").textContent =
      state.broker.fill_count + " fills · " + state.broker.request_count + " calls";
    document.getElementById("broker-mode").value = state.broker.mode;
    document.getElementById("live-acl").checked = Boolean(state.risk.live_trade_acl_active);
    document.getElementById("btc-mark").value = String(state.marks_cents[0]);

    const tbody = document.getElementById("orders-body");
    tbody.innerHTML = "";
    if (!state.orders.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 9;
      td.className = "empty";
      td.textContent = "No staged or executed tickets yet.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      updatePreview();
      return;
    }

    const mode = presentationMode();
    for (const order of state.orders) {
      const scene = wasm.trading_ui_scene({ stage: order.stage, mode });
      const canSend = wasm.can_submit_to_broker({ stage: order.stage }) && scene.can_send;
      const wasmPnl = order.stage === 2
        ? wasm.position_pnl_cents({
            side: order.side,
            entry_cents: order.exec_cents,
            mark_cents: order.mark_cents,
            qty: order.qty,
          })
        : 0;

      const tr = document.createElement("tr");
      const cells = [
        "#" + order.id,
        order.symbol,
        order.side_label,
        String(order.qty),
        fmtUsd(order.exec_cents),
        fmtUsd(order.notional),
        order.stage === 2 ? fmtUsd(wasmPnl) : "—",
      ];
      for (const text of cells) {
        const td = document.createElement("td");
        td.textContent = text;
        tr.appendChild(td);
      }

      const statusTd = document.createElement("td");
      const pill = document.createElement("span");
      if (scene.visual_unknown) {
        pill.className = "status-pill status-unknown";
        pill.textContent = "Outcome unknown · reply lost";
        pill.setAttribute("aria-label", "Outcome unknown, reconcile with broker");
      } else if (scene.confirmed_badge) {
        pill.className = "status-pill status-filled";
        pill.textContent = "Filled · #" + order.fill_id;
      } else if (order.stage === 0) {
        pill.className = "status-pill status-staged";
        pill.textContent = "Staged";
      } else {
        pill.className = "status-pill status-cancelled";
        pill.textContent = "Cancelled";
      }
      statusTd.appendChild(pill);
      tr.appendChild(statusTd);

      const actTd = document.createElement("td");
      const rowActions = document.createElement("div");
      rowActions.className = "row-actions";
      if (canSend) {
        const sendBtn = document.createElement("button");
        sendBtn.type = "button";
        sendBtn.className = "primary";
        sendBtn.textContent = "Send to broker";
        sendBtn.addEventListener("click", () => runOrderAction("submit", { id: order.id }));
        rowActions.appendChild(sendBtn);

        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.textContent = "Cancel";
        cancelBtn.addEventListener("click", () => runOrderAction("cancel", { id: order.id }));
        rowActions.appendChild(cancelBtn);
      }
      if (scene.can_reconcile) {
        const recBtn = document.createElement("button");
        recBtn.type = "button";
        recBtn.className = "warn";
        recBtn.textContent = "Reconcile with broker";
        recBtn.addEventListener("click", () => runOrderAction("reconcile", { id: order.id }));
        rowActions.appendChild(recBtn);
      }
      actTd.appendChild(rowActions);
      tr.appendChild(actTd);
      tbody.appendChild(tr);
    }
    updatePreview();
  }

  async function runOrderAction(action, payload) {
    const fb = document.getElementById("feedback");
    fb.textContent = "";
    try {
      const out = await apiPost(action, payload);
      renderState(out.state || out);
    } catch (err) {
      fb.textContent = err.message;
    }
  }

  async function setCollar(nextBps) {
    const clamped = Math.max(0, Math.min(1000, Math.round(nextBps)));
    updateCollarUi(clamped);
    try {
      const next = await apiPost("configure", { collar_bps: clamped });
      renderState(next);
    } catch (err) {
      document.getElementById("feedback").textContent = err.message;
    }
  }

  async function boot() {
    const catRes = await fetch("/catalogue");
    catalogue = await catRes.json();
    document.getElementById("snapshot-badge").textContent = "snapshot " + catalogue.snapshot.slice(0, 12);

    const instSel = document.getElementById("instrument");
    for (const item of catalogue.instruments) {
      const opt = document.createElement("option");
      opt.value = String(item.id);
      opt.textContent = item.symbol + " (" + fmtUsd(item.default_mark_cents) + ")";
      instSel.appendChild(opt);
    }

    const names = ["resolve_exec_price", "position_pnl_cents", "can_submit_to_broker", "trading_ui_scene"];
    await Promise.all(
      names.map(async (name) => {
        const res = await fetch("/" + name + ".wasm");
        const bytes = await res.arrayBuffer();
        wasm[name] = await loadOne(bytes, name, catalogue.snapshot);
      })
    );

    const stateRes = await fetch("/state");
    renderState(await stateRes.json());

    const conn = document.getElementById("connection");
    conn.textContent = "Verified Wasm Live";
    conn.classList.add("live");

    for (const id of ["instrument", "side", "qty", "pricing-mode", "price-value"]) {
      document.getElementById(id).addEventListener("input", updatePreview);
      document.getElementById(id).addEventListener("change", updatePreview);
    }

    document.getElementById("stage-btn").addEventListener("click", () => {
      runOrderAction("stage", {
        instrument: Number(document.getElementById("instrument").value),
        side: Number(document.getElementById("side").value),
        qty: Number(document.getElementById("qty").value),
        pricing_mode: document.getElementById("pricing-mode").value,
        price_value: Number(document.getElementById("price-value").value),
      });
    });

    document.getElementById("broker-mode").addEventListener("change", async (ev) => {
      const next = await apiPost("configure", { broker_mode: ev.target.value });
      renderState(next);
    });

    document.getElementById("live-acl").addEventListener("change", async (ev) => {
      const next = await apiPost("configure", { live_trade_acl_active: Boolean(ev.target.checked) });
      renderState(next);
    });

    document.getElementById("update-mark-btn").addEventListener("click", async () => {
      const px = Number(document.getElementById("btc-mark").value);
      const next = await apiPost("configure", { mark_update: { instrument: 0, mark_cents: px } });
      renderState(next);
    });

    const slider = document.getElementById("collar-slider");
    slider.addEventListener("keydown", (ev) => {
      const cur = Number(slider.getAttribute("aria-valuenow") || 200);
      const steps = {
        ArrowRight: cur + 50,
        ArrowUp: cur + 10,
        ArrowLeft: cur - 50,
        ArrowDown: cur - 10,
        Home: 0,
        End: 1000,
      };
      if (Object.hasOwn(steps, ev.key)) {
        ev.preventDefault();
        setCollar(steps[ev.key]);
      }
    });

    slider.addEventListener("click", (ev) => {
      const rect = slider.getBoundingClientRect();
      if (rect.width > 0) {
        const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
        setCollar(Math.round(ratio * 1000));
      }
    });

    window.matchMedia("(prefers-reduced-motion: reduce)").addEventListener("change", () => {
      if (state) renderState(state);
    });
  }

  boot().catch((err) => {
    document.getElementById("feedback").textContent = "Startup error: " + err.message;
  });
})();
