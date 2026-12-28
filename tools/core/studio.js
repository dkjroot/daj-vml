(() => {
  const surface = document.getElementById("marker-surface");
  const marker = document.getElementById("order-marker");
  const markerPct = document.getElementById("marker-pct");
  const committedLine = document.getElementById("committed-line");
  const committedLabel = document.getElementById("committed-label");
  const orderStatus = document.getElementById("order-status");
  const releaseSelect = document.getElementById("release-mode");
  const modeSelect = document.getElementById("presentation-mode");
  const latencyBadge = document.getElementById("latency-badge");
  const mcpBadge = document.getElementById("mcp-badge");
  const readyBadge = document.getElementById("studio-ready");
  const tokenBadge = document.getElementById("token-badge");
  const ifaceBox = document.getElementById("interface-view");
  const specEditor = document.getElementById("spec-editor");
  const implEditor = document.getElementById("impl-editor");
  const verdictBox = document.getElementById("studio-verdict");
  const approvalBadge = document.getElementById("approval-badge");
  const bootExpr = document.getElementById("boot-expr");
  const bootOutput = document.getElementById("boot-output");

  let state = null;
  let pointerDragging = false;

  async function postJson(url, payload) {
    const t0 = performance.now();
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    data._roundtrip_ms = (performance.now() - t0).toFixed(1);
    return data;
  }

  function applyState(snap) {
    state = snap;
    const m = snap.model;
    const s = snap.scene;

    marker.style.left = `${s.visual_pct}%`;
    markerPct.textContent = `${s.visual_pct}%`;
    committedLine.style.left = `${m.committed_pct}%`;
    committedLabel.textContent = `${m.committed_pct}%`;

    marker.classList.toggle("no-motion", s.anim_ms === 0);
    marker.classList.toggle("pending", Boolean(s.visual_pending));
    marker.classList.toggle("accepted", Boolean(s.accepted_badge));

    surface.setAttribute("aria-valuenow", String(s.a11y_pct));
    let statusText = "Drafting proposal (not submitted)";
    orderStatus.className = "status-pill";
    if (s.a11y_pending) {
      statusText = "Pending broker confirmation";
      orderStatus.classList.add("pending");
    } else if (s.accepted_badge) {
      statusText = `Accepted by broker at ${m.committed_pct}%`;
      orderStatus.classList.add("accepted");
    }
    orderStatus.textContent = statusText;
    surface.setAttribute(
      "aria-valuetext",
      `${s.a11y_pct}% proposed discount, committed ${m.committed_pct}%, ${statusText}`
    );

    releaseSelect.value = String(m.release_mode);
    modeSelect.value = String(snap.presentation_mode);

    document.getElementById("parity-pct").textContent = `${s.visual_pct}% / ${s.a11y_pct}%`;
    document.getElementById("parity-pending").textContent = `${s.visual_pending} == ${s.a11y_pending}`;
    document.getElementById("parity-accepted").textContent = String(s.accepted_badge);
    document.getElementById("parity-anim").textContent = `${s.anim_ms} ms`;
    document.getElementById("submit-count").textContent = String(snap.submit_count);
    latencyBadge.textContent = `Wasm: ${snap.wasm_ms} ms`;
  }

  function pctFromClientX(clientX) {
    const rect = surface.getBoundingClientRect();
    if (rect.width <= 0) return 0;
    const raw = Math.round(((clientX - rect.left) / rect.width) * 100);
    return Math.max(0, Math.min(100, raw));
  }

  surface.addEventListener("pointerdown", async (ev) => {
    pointerDragging = true;
    if (surface.setPointerCapture) {
      try { surface.setPointerCapture(ev.pointerId); } catch (_) {}
    }
    const pct = pctFromClientX(ev.clientX);
    const snap = await postJson("/api/event", { kind: 0, target_pct: pct });
    applyState(snap);
  });

  surface.addEventListener("pointermove", async (ev) => {
    if (!pointerDragging) return;
    const pct = pctFromClientX(ev.clientX);
    const snap = await postJson("/api/event", { kind: 0, target_pct: pct });
    applyState(snap);
  });

  surface.addEventListener("pointerup", async (ev) => {
    if (!pointerDragging) return;
    pointerDragging = false;
    const pct = pctFromClientX(ev.clientX);
    const snap = await postJson("/api/event", { kind: 1, target_pct: pct });
    applyState(snap);
  });

  surface.addEventListener("keydown", async (ev) => {
    if (!state) return;
    const cur = state.model.proposed_pct;
    let next = null;
    if (ev.key === "ArrowRight") next = Math.min(100, cur + 5);
    else if (ev.key === "ArrowLeft") next = Math.max(0, cur - 5);
    else if (ev.key === "ArrowUp") next = Math.min(100, cur + 1);
    else if (ev.key === "ArrowDown") next = Math.max(0, cur - 1);
    else if (ev.key === "Home") next = 0;
    else if (ev.key === "End") next = 100;
    else if (ev.key === "Enter") {
      ev.preventDefault();
      applyState(await postJson("/api/event", { kind: 2, target_pct: cur }));
      return;
    } else if (ev.key === "Escape") {
      ev.preventDefault();
      applyState(await postJson("/api/cancel", {}));
      return;
    }
    if (next !== null) {
      ev.preventDefault();
      const rm = state.presentation_mode >= 2 ? state.presentation_mode : 1;
      await postJson("/api/event", { kind: 0, target_pct: next, presentation_mode: rm });
      const released = await postJson("/api/event", { kind: 1, target_pct: next, presentation_mode: rm });
      applyState(released);
    }
  });

  releaseSelect.addEventListener("change", async () => {
    applyState(await postJson("/api/release_mode", { release_mode: Number(releaseSelect.value) }));
  });

  modeSelect.addEventListener("change", async () => {
    applyState(await postJson("/api/presentation_mode", { mode: Number(modeSelect.value) }));
  });

  document.getElementById("confirm-submit").addEventListener("click", async () => {
    if (!state) return;
    applyState(await postJson("/api/event", { kind: 2, target_pct: state.model.proposed_pct }));
  });

  document.getElementById("broker-ack").addEventListener("click", async () => {
    if (!state) return;
    applyState(await postJson("/api/event", { kind: 3, target_pct: state.model.proposed_pct }));
  });

  document.getElementById("cancel-proposal").addEventListener("click", async () => {
    applyState(await postJson("/api/cancel", {}));
  });

  document.getElementById("btn-explain").addEventListener("click", async () => {
    const rep = await postJson("/api/explain", {
      spec: specEditor.value,
      impl: implEditor.value,
    });
    if (rep.error) {
      verdictBox.className = "verdict-box err";
      verdictBox.textContent = `Error: ${rep.message}`;
      return;
    }
    const planeInfo = rep.planes && rep.planes[0]
      ? `@${rep.planes[0].effective_plane} (kernel_eligible=${rep.planes[0].kernel_eligible})`
      : "n/a";
    verdictBox.className = "verdict-box ok";
    verdictBox.textContent = `Plane: ${planeInfo}\nCanonical lint clean: ${rep.canonical.ok}\n\n${rep.english}`;
  });

  document.getElementById("btn-certify").addEventListener("click", async () => {
    const rep = await postJson("/api/certify", {
      spec: specEditor.value,
      impl: implEditor.value,
    });
    if (rep.status === "certified") {
      verdictBox.className = "verdict-box ok";
      verdictBox.textContent =
        `CERTIFIED ${rep.function} (solver_used=${rep.solver_used})\n` +
        `Obligations checked: ${rep.obligations_checked} · Farkas/split steps: ${rep.proof_steps_checked}\n` +
        `Contract rev: ${rep.contract_revision.slice(0, 16)}… · Body rev: ${rep.body_revision.slice(0, 16)}…`;
    } else {
      verdictBox.className = "verdict-box err";
      verdictBox.textContent = `REJECTED (${rep.code || rep.error}): ${rep.message}`;
    }
  });

  document.getElementById("btn-approve").addEventListener("click", async () => {
    const rep = await postJson("/api/approve", {
      spec: specEditor.value,
      note: "Approved in Designer-LLM Spec Studio",
    });
    if (rep.spec_revision) {
      approvalBadge.textContent = `Approved spec_revision: ${rep.spec_revision.slice(0, 24)}…`;
      verdictBox.className = "verdict-box ok";
      verdictBox.textContent = `Pinned designer approval for ${rep.name} (${rep.spec_revision}).`;
    } else {
      verdictBox.className = "verdict-box err";
      verdictBox.textContent = `Approval failed: ${rep.message || JSON.stringify(rep)}`;
    }
  });

  document.getElementById("btn-bootstrap").addEventListener("click", async () => {
    const rep = await postJson("/api/bootstrap", {
      expr: bootExpr.value,
      params: ["x:u32"],
      cases: [{ x: 5 }, { x: 20 }],
    });
    bootOutput.textContent = JSON.stringify(rep, null, 2);
  });

  async function init() {
    const prefersReduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const res = await fetch("/api/init");
    const snap = await res.json();
    mcpBadge.textContent = `MCP: ${snap.mcp_tool_count} tools`;
    const pctRatio = (snap.interface_view.token_ratio * 100).toFixed(1);
    tokenBadge.textContent = `Interface: ${pctRatio}% (<=25%: ${snap.interface_view.meets_quarter_target})`;
    ifaceBox.textContent = snap.interface_view.interface;
    specEditor.value = snap.starter.spec;
    implEditor.value = snap.starter.impl;
    applyState(snap);
    if (prefersReduced) {
      applyState(await postJson("/api/presentation_mode", { mode: 3 }));
    }
    readyBadge.textContent = "Studio Live";
    readyBadge.classList.add("live");
  }

  init();
})();
