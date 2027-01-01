/* Emergency Management & Safety Intelligence Console JS */
(function () {
  "use strict";

  const dataEl = document.getElementById("em-initial-data");
  if (!dataEl) return;

  let state = JSON.parse(dataEl.textContent || "{}");
  const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";

  let map = null;
  let routeGroup = null;
  let siteGroup = null;
  let animMarker = null;
  let animFrameId = null;
  let currentMapData = state.map_data || null;

  function escHtml(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function badgeClass(level) {
    const u = String(level || "").toUpperCase();
    if (["SAFE", "NORMAL", "NOMINAL", "APPROVED", "OK"].includes(u)) return "em-badge-ok";
    if (["CAUTION", "LOW BATTERY WARNING", "HIGH RISK", "DEGRADED", "HIGH", "RETURN TO BASE", "RETURN_TO_BASE"].includes(u)) return "em-badge-warn";
    if ([
      "UNSAFE", "CRITICAL BATTERY", "INSUFFICIENT ENERGY", "FAULT", "CRITICAL",
      "CRITICAL OPERATOR INTERVENTION", "CRITICAL_OPERATOR_INTERVENTION",
      "DISPATCH BLOCKED", "DISPATCH_BLOCKED", "EMERGENCY LANDING", "EMERGENCY_LANDING",
    ].includes(u)) return "em-badge-bad";
    return "em-badge-info";
  }

  function stopAnimation() {
    if (animFrameId !== null) {
      cancelAnimationFrame(animFrameId);
      animFrameId = null;
    }
    const statusEl = document.getElementById("em-anim-status");
    if (statusEl) statusEl.textContent = "";
  }

  function initMap() {
    const container = document.getElementById("em-diversion-map");
    if (!container || typeof L === "undefined") return;

    map = L.map("em-diversion-map", { zoomControl: true }).setView([17.6868, 83.2185], 11);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
      maxZoom: 19,
    }).addTo(map);

    routeGroup = L.layerGroup().addTo(map);
    siteGroup = L.layerGroup().addTo(map);

    if (currentMapData) {
      renderMapData(currentMapData, true);
    }
  }

  function renderMapData(md, shouldFitRoute) {
    currentMapData = md;
    if (!map || !md) return;
    stopAnimation();
    routeGroup.clearLayers();
    siteGroup.clearLayers();
    if (animMarker) {
      map.removeLayer(animMarker);
      animMarker = null;
    }

    const opts = md.options || {};
    const scenarioKey = md.active_scenario_key || null;
    const wps = Array.isArray(md.route_waypoints) ? md.route_waypoints : [];

    // Planned corridor route (red dashed if blocked!)
    if (wps.length >= 2) {
      L.polyline(wps, {
        color: md.route_blocked ? "#C43E54" : "#861B49",
        weight: 4,
        opacity: md.route_blocked ? 0.78 : 0.9,
        dashArray: md.route_blocked ? "8,8" : null,
      }).bindTooltip(md.route_blocked ? "BLOCKED Planned Corridor (Simulated Restriction)" : "Planned Route").addTo(routeGroup);
    }

    // Alternate simulated detour route when Route Blockage is active
    if (Array.isArray(opts.detour_route) && opts.detour_route.length >= 2) {
      L.polyline(opts.detour_route, {
        color: "#D58A27",
        weight: 4,
        dashArray: "7,5",
        opacity: 0.95,
      }).bindTooltip("Simulated Alternate Detour Route (Preview)").addTo(routeGroup);
    }

    // Blocked corridor marker
    if (md.route_blocked && md.blocked_point) {
      L.marker(md.blocked_point, {
        icon: L.divIcon({
          className: "",
          html: '<div style="background:#C43E54;color:#fff;font-weight:900;font-size:11px;padding:3px 7px;border-radius:9999px;border:2px solid #fff;white-space:nowrap;box-shadow:0 2px 8px rgba(0,0,0,0.3);">✖ BLOCKED</div>',
          iconSize: [84, 24],
          iconAnchor: [42, 12],
        }),
      }).addTo(routeGroup);
    }

    // Pickup (P) & Destination (D)
    if (md.pickup) {
      L.circleMarker(md.pickup, {
        radius: 9, color: "#FFFFFF", weight: 2, fillColor: "#16845B", fillOpacity: 1,
      }).bindTooltip(md.payload?.overloaded ? "P: Held at Origin (PAYLOAD OVERLOAD)" : "P: Pickup / Base").addTo(routeGroup);
    }
    if (md.destination) {
      L.circleMarker(md.destination, {
        radius: 9, color: "#FFFFFF", weight: 2, fillColor: "#590D2B", fillOpacity: 1,
      }).bindTooltip("D: Destination").addTo(routeGroup);
    }

    // Scenario-specific hazard overlay rings around active drone position
    if (md.current_position) {
      const pos = md.current_position;
      if (scenarioKey === "heavy_rainfall" || (md.weather && (md.weather.precipitation_mmh > 8.0 || md.weather.visibility_km < 3.0))) {
        L.circle(pos, {
          radius: 1900, color: "#2D6CB4", weight: 2.5, dashArray: "6,5", fillColor: "#567DBB", fillOpacity: 0.2,
        }).bindTooltip(`Heavy Rain & Low Visibility (${md.weather.precipitation_mmh} mm/h, ${md.weather.visibility_km} km vis)`).addTo(routeGroup);
      } else if (scenarioKey === "strong_wind" || (md.weather && ["HIGH RISK", "UNSAFE"].includes(md.weather.risk_level))) {
        L.circle(pos, {
          radius: 1850, color: "#C43E54", weight: 2.5, dashArray: "6,5", fillColor: "#C43E54", fillOpacity: 0.16,
        }).bindTooltip(`High Wind Hazard (${md.weather.wind_speed_mps} m/s, gusts ${md.weather.wind_gust_mps} m/s)`).addTo(routeGroup);
      } else if (scenarioKey === "excessive_payload" || md.payload?.overloaded) {
        L.circle(pos, {
          radius: 650, color: "#A61C34", weight: 2.5, dashArray: "4,4", fillColor: "#C43E54", fillOpacity: 0.22,
        }).bindTooltip(`PAYLOAD OVERLOAD: ${md.payload?.effective_kg} kg > ${md.payload?.max_capacity_kg} kg max`).addTo(routeGroup);
      } else if (scenarioKey === "motor_failure" || (md.health?.faults || []).includes("MOTOR_FAILURE")) {
        L.circle(pos, {
          radius: 900, color: "#A61C34", weight: 3, fillColor: "#C43E54", fillOpacity: 0.24,
        }).bindTooltip(`MOTOR FAILURE: Motor ${md.health.motor_health_pct}% / Stability ${md.health.flight_stability_pct}%`).addTo(routeGroup);
      } else if (scenarioKey === "excessive_vibration" || (md.health?.faults || []).includes("EXCESSIVE_VIBRATION")) {
        L.circle(pos, {
          radius: 950, color: "#D58A27", weight: 3, dashArray: "5,4", fillColor: "#D58A27", fillOpacity: 0.2,
        }).bindTooltip(`EXCESSIVE VIBRATION: ${md.health.vibration_g}g / Prop ${md.health.propeller_condition_pct}%`).addTo(routeGroup);
      } else if (scenarioKey === "gps_loss" || (md.health?.faults || []).includes("GPS_SIGNAL_LOST")) {
        L.circle(pos, {
          radius: 1300, color: "#D58A27", weight: 2.5, dashArray: "8,6", fillColor: "#FEF5E7", fillOpacity: 0.35,
        }).bindTooltip(`GPS DEGRADED (${md.health.navigation_signal_pct}%) — Dead-Reckoning Uncertainty Zone`).addTo(routeGroup);
      } else if (scenarioKey === "communication_failure" || (md.health?.faults || []).includes("COMMUNICATION_LOST")) {
        L.circle(pos, {
          radius: 1600, color: "#590D2B", weight: 2.5, dashArray: "5,7", fillColor: "#861B49", fillOpacity: 0.16,
        }).bindTooltip(`UPLINK LOST (${md.health.communication_signal_pct}%) — Autonomous Failsafe Zone`).addTo(routeGroup);
      } else if (scenarioKey === "sudden_battery_drop" || ["INSUFFICIENT ENERGY", "CRITICAL BATTERY"].includes(md.battery?.status)) {
        L.circle(pos, {
          radius: 950, color: "#C43E54", weight: 2.5, dashArray: "4,4", fillColor: "#C43E54", fillOpacity: 0.18,
        }).bindTooltip(`CRITICAL BATTERY (${md.battery?.initial_battery_pct}%) — Emergency Descent Zone`).addTo(routeGroup);
      }
    }

    // RTB dashed line
    if (md.current_position && opts.rtb_option) {
      const rtbTarget = [opts.rtb_option.target_lat, opts.rtb_option.target_lon];
      const distSq = Math.pow(md.current_position[0] - rtbTarget[0], 2) + Math.pow(md.current_position[1] - rtbTarget[1], 2);
      if (distSq > 1e-10) {
        L.polyline([md.current_position, rtbTarget], {
          color: opts.rtb_option.feasible ? "#567DBB" : "#C43E54",
          weight: 3, dashArray: "8,6", opacity: 0.88,
        }).bindTooltip(`RTB: ${opts.rtb_option.distance_km} km (${opts.rtb_option.feasible ? "Feasible" : opts.rtb_option.reason})`).addTo(routeGroup);
      }
    }

    // Verified SafeDiversionLocation sites
    const divSites = Array.isArray(opts.diversion_options) ? opts.diversion_options : [];
    let anyFar = false;
    divSites.forEach((s) => {
      const pt = [s.target_lat, s.target_lon];
      const color = s.feasible ? "#16845B" : "#C43E54";
      if (s.distance_km > 100) anyFar = true;
      L.circleMarker(pt, {
        radius: 8, color: "#FFFFFF", weight: 2, fillColor: color, fillOpacity: 0.92,
      })
        .bindPopup(
          `<strong>${escHtml(s.name)}</strong> (${escHtml(s.code)})<br>` +
          `Distance: ${s.distance_km} km<br>` +
          `Req Energy: ${s.required_energy_wh} Wh<br>` +
          `Feasible: <strong style="color:${color}">${s.feasible ? "YES" : "NO"}</strong><br>` +
          `<small>Source: VERIFIED_DB_SITE</small>`
        )
        .addTo(siteGroup);

      if (md.current_position && s.feasible) {
        L.polyline([md.current_position, pt], {
          color: "#D58A27", weight: 2.5, dashArray: "5,5",
        }).addTo(siteGroup);
      }
    });

    // Current simulated drone position marker
    if (md.current_position) {
      animMarker = L.marker(md.current_position, {
        icon: L.divIcon({
          className: "",
          html: '<div class="em-drone-icon" title="Simulated Drone Position">✈</div>',
          iconSize: [28, 28],
          iconAnchor: [14, 14],
        }),
      }).addTo(map);
    }

    // Decision badge & rationale
    const decBadge = document.getElementById("em-decision-badge");
    if (decBadge && opts.decision) {
      decBadge.textContent = opts.decision.replace(/_/g, " ");
      decBadge.className = "em-status-badge " + badgeClass(opts.decision);
    }
    const ratEl = document.getElementById("em-decision-rationale");
    if (ratEl && opts.rationale) {
      ratEl.innerHTML = `<strong>Decision Rationale:</strong> ${escHtml(opts.rationale)}`;
    }

    // Verified sites strip
    const wrap = document.getElementById("em-sites-table-wrap");
    if (wrap) {
      if (!divSites.length) {
        wrap.innerHTML = `<div style="color:#A61C34;font-weight:700;">No verified landing sites exist in database.</div>`;
      } else {
        const rows = divSites.map((s) =>
          `<span style="display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:9999px;border:1px solid #EBCBD7;background:${s.feasible ? "#E6F5EE" : "#FFF5F7"};color:${s.feasible ? "#16845B" : "#710D37"};font-weight:700;margin:2px 4px 2px 0;">` +
          `${escHtml(s.code)}: ${s.distance_km} km (${s.feasible ? "Reachable" : "Out of range"})</span>`
        ).join("");
        wrap.innerHTML =
          `<div style="margin-bottom:4px;font-weight:800;color:#590D2B;">Verified DB Diversion Sites (${divSites.length}):</div>` +
          `<div>${rows}</div>` +
          (anyFar ? `<div style="margin-top:4px;color:#806775;"><em>Note:</em> Registered helipads are in Bengaluru (~800 km from Visakhapatnam route); the engine honestly reports them out-of-range rather than inventing fake landing sites.</div>` : "");
      }
    }

    if (shouldFitRoute) fitRouteBounds();
  }

  function renderScenarioEvaluationPanel(se) {
    const panel = document.getElementById("em-scenario-eval-panel");
    if (!panel) return;
    if (!se) {
      panel.style.display = "none";
      return;
    }
    panel.style.display = "block";
    setText("em-se-title", se.title || se.scenario_key || "Active Scenario");
    const decEl = document.getElementById("em-se-decision");
    if (decEl) {
      decEl.textContent = (se.decision || "").replace(/_/g, " ");
      decEl.className = "em-status-badge " + badgeClass(se.decision);
    }
    setText("em-se-strategy", `Response Strategy: ${se.strategy || "Review required"}`);
    setText("em-se-rationale", se.rationale || "");
    const fWrap = document.getElementById("em-se-findings");
    if (fWrap) {
      fWrap.innerHTML = (se.findings || []).map((f) =>
        `<div class="em-kv-item" style="background:#FFFFFF;border-color:#EBCBD7;">` +
        `<div class="em-kv-label">${escHtml(f.metric)}</div>` +
        `<div class="em-kv-val" style="font-size:0.84rem;">${escHtml(f.value)}</div>` +
        `</div>`
      ).join("");
    }
  }

  function fitRouteBounds() {
    if (!map || !currentMapData) return;
    const pts = (currentMapData.route_waypoints || []).slice();
    if (currentMapData.options?.detour_route) {
      currentMapData.options.detour_route.forEach((p) => pts.push(p));
    }
    if (currentMapData.pickup) pts.push(currentMapData.pickup);
    if (currentMapData.destination) pts.push(currentMapData.destination);
    if (pts.length >= 2) {
      map.fitBounds(L.latLngBounds(pts), { padding: [44, 44] });
    } else if (pts.length === 1) {
      map.setView(pts[0], 13);
    }
  }

  function fitAllSitesBounds() {
    if (!map || !currentMapData) return;
    const pts = [];
    if (currentMapData.current_position) pts.push(currentMapData.current_position);
    (currentMapData.options?.diversion_options || []).forEach((s) => pts.push([s.target_lat, s.target_lon]));
    if (pts.length >= 2) {
      map.fitBounds(L.latLngBounds(pts), { padding: [45, 45] });
    }
  }

  function animateAlternativePath() {
    if (!map || !currentMapData || !animMarker) return;
    stopAnimation();
    const md = currentMapData;
    const opts = md.options || {};
    const statusEl = document.getElementById("em-anim-status");

    // If Route Blockage has a simulated detour polyline, animate along that full polyline!
    if (Array.isArray(opts.detour_route) && opts.detour_route.length >= 2) {
      const path = opts.detour_route;
      const durationMs = 4800;
      const t0 = performance.now();
      if (statusEl) statusEl.textContent = "Animating SIMULATED lateral detour around blocked corridor...";
      function stepDetour(now) {
        const p = Math.min(1, (now - t0) / durationMs);
        const segFloat = p * (path.length - 1);
        const idx = Math.min(path.length - 2, Math.floor(segFloat));
        const localT = segFloat - idx;
        const lat = path[idx][0] + (path[idx + 1][0] - path[idx][0]) * localT;
        const lng = path[idx][1] + (path[idx + 1][1] - path[idx][1]) * localT;
        animMarker.setLatLng([lat, lng]);
        if (p < 1) {
          animFrameId = requestAnimationFrame(stepDetour);
        } else {
          animFrameId = null;
          if (statusEl) statusEl.textContent = "Completed SIMULATED detour preview.";
        }
      }
      animFrameId = requestAnimationFrame(stepDetour);
      return;
    }

    let target = null;
    let label = "";
    if (opts.selected_site && opts.selected_site.target_lat != null) {
      target = [opts.selected_site.target_lat, opts.selected_site.target_lon];
      label = opts.selected_site.name || opts.decision;
    } else if (opts.rtb_option) {
      target = [opts.rtb_option.target_lat, opts.rtb_option.target_lon];
      label = "RTB (Preview)";
    }
    if (!target || !md.current_position) return;

    const start = md.current_position;
    if (Math.abs(start[0] - target[0]) < 1e-6 && Math.abs(start[1] - target[1]) < 1e-6) {
      if (statusEl) statusEl.textContent = `Held / Controlled landing in place (${label}).`;
      return;
    }

    const durationMs = 4500;
    const t0 = performance.now();
    if (statusEl) statusEl.textContent = `Animating SIMULATED transit to ${label}...`;

    function step(now) {
      const p = Math.min(1, (now - t0) / durationMs);
      const lat = start[0] + (target[0] - start[0]) * p;
      const lng = start[1] + (target[1] - start[1]) * p;
      animMarker.setLatLng([lat, lng]);
      if (p < 1) {
        animFrameId = requestAnimationFrame(step);
      } else {
        animFrameId = null;
        if (statusEl) statusEl.textContent = `Arrived (SIMULATED) at ${label}.`;
      }
    }
    animFrameId = requestAnimationFrame(step);
  }

  function updateTelemetryCards(md, pf) {
    renderScenarioEvaluationPanel(md ? md.scenario_evaluation : null);

    if (md && md.battery) {
      const b = md.battery;
      const st = document.getElementById("em-batt-status");
      if (st) { st.textContent = b.status; st.className = "em-status-badge " + badgeClass(b.status); }
      const rtb = document.getElementById("em-batt-rtb");
      if (rtb) {
        rtb.textContent = `Safe Return: ${b.can_safely_return ? "YES" : "NO"}`;
        rtb.className = "em-status-badge " + (b.can_safely_return ? "em-badge-ok" : "em-badge-bad");
      }
      setText("em-b-pct", `${b.initial_battery_pct}%`);
      setText("em-b-wh", `${b.available_wh} / ${b.capacity_wh} Wh`);
      setText("em-b-out", `${b.outbound_energy_wh} Wh`);
      setText("em-b-res", `${(b.return_or_diversion_energy_wh + b.mandatory_reserve_wh).toFixed(1)} Wh`);
      setText("em-b-req", `${b.total_required_wh} Wh`);
      setText("em-b-dur", `${b.estimated_flight_duration_min} min`);
    }

    if (md && md.weather) {
      const w = md.weather;
      const srcEl = document.getElementById("em-wx-source");
      if (srcEl) {
        srcEl.textContent = w.source;
        srcEl.className = w.is_simulated ? "em-sim-pill" : "em-obs-pill";
      }
      const lvlEl = document.getElementById("em-wx-level");
      if (lvlEl) { lvlEl.textContent = w.risk_level; lvlEl.className = "em-status-badge " + badgeClass(w.risk_level); }
      setText("em-wx-summary", w.summary || "");
      setText("em-w-wind", `${w.wind_speed_mps} m/s`);
      setText("em-w-gust", `${w.wind_gust_mps} m/s`);
      setText("em-w-rain", `${w.precipitation_mmh} mm/h`);
      setText("em-w-vis", `${w.visibility_km} km`);
    }

    if (md && md.health) {
      const h = md.health;
      const hEl = document.getElementById("em-health-status");
      if (hEl) { hEl.textContent = h.status; hEl.className = "em-status-badge " + badgeClass(h.status); }
      setText("em-health-drone", h.drone_code || "UNASSIGNED");
      setText("em-h-motor", `${h.motor_health_pct}%`);
      setText("em-h-prop", `${h.propeller_condition_pct}%`);
      setText("em-h-vib", `${h.vibration_g} g`);
      setText("em-h-temp", `${h.temperature_c} °C`);
      setText("em-h-gps", `${h.navigation_signal_pct}%`);
      setText("em-h-comms", `${h.communication_signal_pct}% / ${h.flight_stability_pct}%`);
      const fltEl = document.getElementById("em-health-faults");
      if (fltEl) {
        fltEl.textContent = (h.faults && h.faults.length) ? `Faults: ${h.faults.join(", ")}` : "";
      }
    }

    if (pf) {
      const pfBadge = document.getElementById("em-pf-badge");
      if (pfBadge) {
        pfBadge.textContent = pf.approved ? "APPROVED" : "DISPATCH BLOCKED";
        pfBadge.className = "em-status-badge " + (pf.approved ? "em-badge-ok" : "em-badge-bad");
      }
      const pfBody = document.getElementById("em-pf-body");
      if (pfBody) {
        let html = "";
        if (pf.blocking_reasons && pf.blocking_reasons.length) {
          html += `<strong style="color:#C43E54;">Blocking Reasons:</strong><ul class="em-list">` +
            pf.blocking_reasons.map((r) => `<li>${escHtml(r)}</li>`).join("") + `</ul>`;
        }
        if (pf.warnings && pf.warnings.length) {
          html += `<strong style="color:#8A5400;">Warnings:</strong><ul class="em-list">` +
            pf.warnings.map((w) => `<li>${escHtml(w)}</li>`).join("") + `</ul>`;
        }
        if (pf.approved && (!pf.warnings || !pf.warnings.length)) {
          html += `<div style="color:#16845B;font-weight:700;">All mandatory pre-flight checks passed (simulated telemetry).</div>`;
        }
        if (pf.payload && pf.payload.max_capacity_kg != null) {
          html += `<div style="margin-top:6px;color:${pf.payload.overloaded ? "#A61C34" : "#806775"};font-weight:${pf.payload.overloaded ? "800" : "600"};">Payload: ${pf.payload.effective_kg} kg / ${pf.payload.max_capacity_kg} kg max</div>`;
        }
        html += `<div style="margin-top:4px;color:#806775;">Verified landing sites in DB: <strong>${pf.verified_landing_sites_count}</strong></div>`;
        pfBody.innerHTML = html;
      }
    }
  }

  function renderActiveScenarios(activeList) {
    const bar = document.getElementById("em-active-scenarios-bar");
    const activeKeys = new Set((activeList || []).map((s) => s.key));
    document.querySelectorAll(".em-scenario-item").forEach((el) => {
      el.classList.toggle("is-active", activeKeys.has(el.getAttribute("data-scenario-key")));
    });
    if (!bar) return;
    if (!activeList || !activeList.length) {
      bar.innerHTML = `<span style="color:#806775;">No active simulated stress scenarios. Baseline conditions apply.</span>`;
    } else {
      bar.innerHTML = `<strong>Active SIMULATED Scenario:</strong> ` +
        activeList.map((s) => `<span class="em-status-badge em-badge-bad" style="margin-right:5px;">${escHtml(s.label)}</span>`).join("");
    }
  }

  function setText(id, text) {
    const el = document.getElementById(id);
    if (el) el.textContent = text;
  }

  async function refreshSelectedDelivery(reqId, fitRoute) {
    if (!reqId) return;
    try {
      const res = await fetch(`/api/emergencies/map-data/${reqId}`);
      const json = await res.json();
      if (json.status === "success") {
        state.selected_delivery_id = reqId;
        renderMapData(json.map_data, fitRoute);
        updateTelemetryCards(json.map_data, json.preflight);
      }
    } catch (err) {
      console.error("Failed to fetch emergency map data:", err);
    }
  }

  async function refreshSummaryAndTable() {
    const params = new URLSearchParams(window.location.search);
    const res = await fetch(`/api/emergencies/summary?${params.toString()}`);
    const json = await res.json();
    if (json.status !== "success") return;

    const s = json.summary || {};
    setText("em-kpi-active", s.active_emergencies ?? 0);
    setText("em-kpi-critical", s.critical_alerts ?? 0);
    setText("em-kpi-drones", s.drones_attention ?? 0);
    setText("em-kpi-battery", s.battery_risk ?? 0);
    setText("em-kpi-weather", s.weather_risk ?? 0);
    setText("em-kpi-diversions", s.diversions ?? 0);
    setText("em-kpi-landings", s.emergency_landings ?? 0);
    setText("em-kpi-rtb", s.rtb_events ?? 0);
    setText("em-kpi-resolved", s.resolved_incidents ?? 0);
    setText("em-kpi-total", s.total_incidents ?? 0);
    renderActiveScenarios(json.active_scenarios || []);

    const tbody = document.getElementById("em-incidents-tbody");
    if (!tbody) return;
    const rows = json.incidents || [];
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="11" style="text-align:center;padding:24px;color:#806775;">No emergency incidents recorded for the selected filters.</td></tr>`;
      return;
    }
    tbody.innerHTML = rows.map((inc) => {
      const sevCls = inc.severity === "CRITICAL" ? "em-badge-bad" : inc.severity === "HIGH" ? "em-badge-warn" : "em-badge-info";
      const origPill = inc.is_simulated ? `<span class="em-sim-pill">SIMULATED</span>` : `<span class="em-status-badge em-badge-bad">OPERATIONAL</span>`;
      const statusPill = inc.resolved ? `<span class="em-status-badge em-badge-ok">RESOLVED</span>` : `<span class="em-status-badge em-badge-warn">ACTIVE</span>`;
      const reassignBtn = (state.can_operate || state.can_dev_test)
        ? `<button type="button" class="btn btn-secondary btn-sm em-btn-reassign" data-delivery-id="${inc.delivery_request_id}">Reassign Plan</button> `
        : "";
      const resolveBtn = (state.can_operate && !inc.resolved)
        ? `<button type="button" class="btn btn-primary btn-sm em-btn-resolve" data-id="${inc.id}">Resolve</button>`
        : "";
      const label = inc.scenario_label || inc.emergency_type.replace(/_/g, " ");
      return `<tr>
        <td><strong>#${inc.id}</strong></td>
        <td><a href="/analytics/deliveries?delivery_id=${inc.delivery_request_id}" style="color:#590D2B;font-weight:700;">DR#${inc.delivery_request_id}</a></td>
        <td><strong>${escHtml(label)}</strong></td>
        <td><span class="em-status-badge ${sevCls}">${escHtml(inc.severity)}</span></td>
        <td><strong>${escHtml(inc.decision.replace(/_/g, " "))}</strong></td>
        <td>${escHtml(inc.drone_code)}</td>
        <td style="max-width:260px;">${escHtml(inc.rationale)}</td>
        <td>${origPill}</td>
        <td>${statusPill}</td>
        <td style="white-space:nowrap;">${escHtml(inc.created_at)}</td>
        <td style="white-space:nowrap;">${reassignBtn}${resolveBtn}</td>
      </tr>`;
    }).join("");
  }

  async function postJson(url, body) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken },
      body: JSON.stringify(body || {}),
    });
    return res.json();
  }

  async function resetAllScenarios() {
    const reqId = deliverySel ? Number(deliverySel.value) : state.selected_delivery_id;
    const res = await postJson("/api/emergencies/sim-scenario/reset", {});
    if (res.status === "success") {
      renderActiveScenarios([]);
      await refreshSelectedDelivery(reqId, true);
      await refreshSummaryAndTable();
    }
  }

  // Event bindings
  const deliverySel = document.getElementById("em-delivery-selector");
  if (deliverySel) {
    deliverySel.addEventListener("change", () => {
      refreshSelectedDelivery(Number(deliverySel.value), true);
    });
  }

  document.getElementById("em-btn-animate")?.addEventListener("click", animateAlternativePath);
  document.getElementById("em-btn-stop")?.addEventListener("click", stopAnimation);
  document.getElementById("em-btn-fit-route")?.addEventListener("click", fitRouteBounds);
  document.getElementById("em-btn-fit-sites")?.addEventListener("click", fitAllSitesBounds);
  document.getElementById("em-btn-reset-all")?.addEventListener("click", resetAllScenarios);
  document.getElementById("em-se-reset-btn")?.addEventListener("click", resetAllScenarios);

  document.querySelectorAll(".em-btn-sim-run").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const key = btn.getAttribute("data-key");
      const reqId = deliverySel ? Number(deliverySel.value) : state.selected_delivery_id;
      btn.disabled = true;
      try {
        const res = await postJson("/api/emergencies/sim-scenario", {
          scenario_key: key,
          delivery_request_id: reqId,
          trigger_event: true,
          exclusive: true,
          deduplicate: false,
        });
        if (res.status === "success") {
          renderActiveScenarios(res.active_scenarios);
          if (res.map_data) {
            renderMapData(res.map_data, true);
            updateTelemetryCards(res.map_data, res.preflight);
          } else {
            await refreshSelectedDelivery(reqId, true);
          }
          await refreshSummaryAndTable();
        } else {
          alert(res.error || "Failed to activate scenario.");
        }
      } finally {
        btn.disabled = false;
      }
    });
  });

  document.querySelectorAll(".em-btn-sim-reset").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const key = btn.getAttribute("data-key");
      const reqId = deliverySel ? Number(deliverySel.value) : state.selected_delivery_id;
      const res = await postJson("/api/emergencies/sim-scenario/reset", { scenario_key: key });
      if (res.status === "success") {
        renderActiveScenarios(res.active_scenarios);
        await refreshSelectedDelivery(reqId, true);
        await refreshSummaryAndTable();
      }
    });
  });

  // Delegated handlers for Reassignment Plan & Resolve
  const modal = document.getElementById("em-reassign-modal");
  const modalBody = document.getElementById("em-modal-body");
  document.getElementById("em-modal-close")?.addEventListener("click", () => modal?.classList.remove("is-open"));
  modal?.addEventListener("click", (e) => { if (e.target === modal) modal.classList.remove("is-open"); });

  document.getElementById("em-incidents-tbody")?.addEventListener("click", async (e) => {
    const reassignBtn = e.target.closest(".em-btn-reassign");
    if (reassignBtn) {
      const did = reassignBtn.getAttribute("data-delivery-id");
      if (modal && modalBody) {
        modalBody.innerHTML = "Evaluating available replacement drones...";
        modal.classList.add("is-open");
      }
      const res = await postJson(`/api/emergencies/${did}/reassign-plan`, {});
      if (res.status === "success" && modalBody) {
        const p = res.plan;
        const rows = (p.candidates || []).map((c) =>
          `<tr><td><strong>${escHtml(c.drone_code)}</strong></td><td>${escHtml(c.model_name)}</td><td>${c.max_payload_kg} kg</td><td>${c.battery_pct}%</td>` +
          `<td><span class="em-status-badge ${c.approved ? "em-badge-ok" : "em-badge-bad"}">${c.approved ? "SAFE" : "BLOCKED"}</span></td>` +
          `<td>${escHtml((c.blocking_reasons || []).join("; ") || "Passed all checks")}</td></tr>`
        ).join("");
        modalBody.innerHTML =
          `<p><strong>Delivery:</strong> DR#${p.delivery_request_id} (${escHtml(p.current_status)})</p>` +
          `<p><strong>Recommendation:</strong> ${p.can_reassign ? `<span style="color:#16845B;font-weight:800;">Reassign to ${escHtml(p.recommended_drone_code)}</span>` : `<span style="color:#C43E54;font-weight:800;">No safe replacement drone available</span>`} &mdash; ${escHtml(p.reason)}</p>` +
          `<div class="em-table-wrap"><table class="em-table"><thead><tr><th>Drone</th><th>Model</th><th>Payload</th><th>Battery</th><th>Gate</th><th>Notes</th></tr></thead><tbody>${rows || '<tr><td colspan="6">No available drones found.</td></tr>'}</tbody></table></div>` +
          `<p style="margin-top:10px;color:#806775;font-size:0.78rem;"><em>Note:</em> Operator reassignment preserves the original incident history and never marks an emergency-landed delivery as DELIVERED.</p>`;
      } else if (modalBody) {
        modalBody.innerHTML = `<div style="color:#C43E54;">${escHtml(res.error || "Unable to compute reassignment plan.")}</div>`;
      }
      return;
    }

    const resolveBtn = e.target.closest(".em-btn-resolve");
    if (resolveBtn) {
      const id = resolveBtn.getAttribute("data-id");
      const res = await postJson(`/api/emergencies/${id}/resolve`, { note: "Reviewed and resolved via Emergency Management console." });
      if (res.status === "success") {
        await refreshSummaryAndTable();
      } else {
        alert(res.error || "Unable to resolve incident.");
      }
    }
  });

  // Boot
  updateTelemetryCards(state.map_data, state.preflight);
  renderActiveScenarios(state.active_scenarios || []);
  initMap();
})();
