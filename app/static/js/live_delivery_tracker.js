/**
 * DroneDispatch - Realistic Software Drone Flight Simulator
 *
 * Extends the Live Drone Tracking Studio on /analytics/deliveries with:
 * - Full 9-state flight lifecycle (PRE-FLIGHT -> TAKEOFF -> ASCENDING -> CRUISE
 *   -> WAYPOINT NAVIGATION -> APPROACHING DESTINATION -> DESCENDING -> LANDING -> ARRIVED)
 * - Smooth acceleration/deceleration & vertical altitude profile
 * - Ordered saved RouteWaypoint management (W1, W2, ..., WN) with click-to-focus
 * - Battery consumption simulation (configurable start %, endurance estimate, alerts)
 * - Weather & safety status reusing WeatherSnapshot / WeatherService thresholds
 * - Developer-only route deviation test scenario with return-to-route recovery
 * - Optional Flight Corridor buffer, direction arrows, and layer toggles
 * - Strict single requestAnimationFrame loop & read-only integrity (NEVER mutates DB)
 */

(function () {
  'use strict';

  const SIM_BASE_TIME_SCALE = 12.0; // Visual clock acceleration for horizontal cruise
  const EARTH_RADIUS_KM = 6371.0;

  // Vertical lifecycle phase durations in real animation seconds at 1x speed
  const TAKEOFF_DUR_S = 2.0;
  const ASCEND_DUR_S = 2.6;
  const DESCEND_DUR_S = 2.6;
  const LAND_DUR_S = 2.0;
  const CORRIDOR_HALF_WIDTH_M = 120.0;
  const DEVIATION_OFFSET_M = 240.0;
  const DEVIATION_THRESHOLD_M = 80.0;
  const DEVIATION_DURATION_S = 5.5; // Total off-track + return-to-route maneuver

  function toRad(deg) { return (deg * Math.PI) / 180.0; }
  function toDeg(rad) { return (rad * 180.0) / Math.PI; }

  function haversineKm(lat1, lon1, lat2, lon2) {
    const phi1 = toRad(lat1);
    const phi2 = toRad(lat2);
    const dPhi = toRad(lat2 - lat1);
    const dLam = toRad(lon2 - lon1);
    const a =
      Math.sin(dPhi / 2.0) * Math.sin(dPhi / 2.0) +
      Math.cos(phi1) * Math.cos(phi2) * Math.sin(dLam / 2.0) * Math.sin(dLam / 2.0);
    return 2.0 * EARTH_RADIUS_KM * Math.atan2(Math.sqrt(a), Math.sqrt(Math.max(0.0, 1.0 - a)));
  }

  function computeBearing(lat1, lon1, lat2, lon2) {
    if (Math.abs(lat1 - lat2) < 1e-10 && Math.abs(lon1 - lon2) < 1e-10) return 0.0;
    const phi1 = toRad(lat1);
    const phi2 = toRad(lat2);
    const dLam = toRad(lon2 - lon1);
    const y = Math.sin(dLam) * Math.cos(phi2);
    const x = Math.cos(phi1) * Math.sin(phi2) - Math.sin(phi1) * Math.cos(phi2) * Math.cos(dLam);
    return (toDeg(Math.atan2(y, x)) + 360.0) % 360.0;
  }

  function offsetLatLon(lat, lon, bearingDeg, distanceMeters) {
    const brng = toRad(bearingDeg);
    const dR = (distanceMeters / 1000.0) / EARTH_RADIUS_KM;
    const phi1 = toRad(lat);
    const lam1 = toRad(lon);
    const sinPhi2 = Math.sin(phi1) * Math.cos(dR) + Math.cos(phi1) * Math.sin(dR) * Math.cos(brng);
    const phi2 = Math.asin(Math.max(-1, Math.min(1, sinPhi2)));
    const lam2 = lam1 + Math.atan2(
      Math.sin(brng) * Math.sin(dR) * Math.cos(phi1),
      Math.cos(dR) - Math.sin(phi1) * Math.sin(phi2)
    );
    return [toDeg(phi2), toDeg(lam2)];
  }

  function formatDuration(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return '--:--';
    const total = Math.max(0, Math.round(seconds));
    const hrs = Math.floor(total / 3600);
    const mins = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    if (hrs > 0) return `${hrs}h ${String(mins).padStart(2, '0')}m ${String(secs).padStart(2, '0')}s`;
    return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }

  function formatTimestamp(date) {
    return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  }

  function escapeHtml(str) {
    const div = document.createElement('div');
    div.textContent = str == null ? '' : String(str);
    return div.innerHTML;
  }

  function shortestAngleDelta(fromDeg, toDeg) {
    let diff = ((toDeg - fromDeg + 540) % 360) - 180;
    if (diff < -180) diff += 360;
    return diff;
  }

  function droneSvgMarkup() {
    // Sleek industrial-grade emergency delivery quadcopter (top-down 3D orthographic styling)
    // Nose oriented North (0°). Restrained matte-white composite + Berry Wine accents + micro red cross.
    return (
      '<svg class="lt-drone-svg" viewBox="0 0 120 120" width="64" height="64" aria-hidden="true">' +
      '  <defs>' +
      '    <linearGradient id="ltMatteShell" x1="15%" y1="0%" x2="85%" y2="100%">' +
      '      <stop offset="0%" stop-color="#FFFFFF"/>' +
      '      <stop offset="48%" stop-color="#F2EFF1"/>' +
      '      <stop offset="100%" stop-color="#CFC9CE"/>' +
      '    </linearGradient>' +
      '    <linearGradient id="ltShellEdge" x1="0%" y1="0%" x2="100%" y2="100%">' +
      '      <stop offset="0%" stop-color="#8B7C84"/>' +
      '      <stop offset="100%" stop-color="#3F3238"/>' +
      '    </linearGradient>' +
      '    <linearGradient id="ltCarbonArm" x1="0%" y1="0%" x2="100%" y2="100%">' +
      '      <stop offset="0%" stop-color="#374151"/>' +
      '      <stop offset="50%" stop-color="#1F2937"/>' +
      '      <stop offset="100%" stop-color="#111827"/>' +
      '    </linearGradient>' +
      '    <linearGradient id="ltWineTrim" x1="0%" y1="0%" x2="100%" y2="100%">' +
      '      <stop offset="0%" stop-color="#861B49"/>' +
      '      <stop offset="100%" stop-color="#4A0922"/>' +
      '    </linearGradient>' +
      '    <radialGradient id="ltMotorPod" cx="35%" cy="30%" r="70%">' +
      '      <stop offset="0%" stop-color="#4B5563"/>' +
      '      <stop offset="55%" stop-color="#1F2937"/>' +
      '      <stop offset="100%" stop-color="#0F172A"/>' +
      '    </radialGradient>' +
      '    <radialGradient id="ltRotorDisc" cx="50%" cy="50%" r="50%">' +
      '      <stop offset="0%" stop-color="rgba(17,24,39,0.03)"/>' +
      '      <stop offset="72%" stop-color="rgba(31,41,55,0.11)"/>' +
      '      <stop offset="93%" stop-color="rgba(89,13,43,0.18)"/>' +
      '      <stop offset="100%" stop-color="rgba(17,24,39,0)"/>' +
      '    </radialGradient>' +
      '    <linearGradient id="ltBladeGrad" x1="0%" y1="0%" x2="100%" y2="0%">' +
      '      <stop offset="0%" stop-color="#111827"/>' +
      '      <stop offset="50%" stop-color="#374151"/>' +
      '      <stop offset="100%" stop-color="#1F2937"/>' +
      '    </linearGradient>' +
      '    <radialGradient id="ltCapMetal" cx="35%" cy="30%" r="70%">' +
      '      <stop offset="0%" stop-color="#F8FAFC"/>' +
      '      <stop offset="55%" stop-color="#94A3B8"/>' +
      '      <stop offset="100%" stop-color="#334155"/>' +
      '    </radialGradient>' +
      '  </defs>' +

      '  <!-- Compact machined landing skids (tucked beneath fuselage for refined 3D depth) -->' +
      '  <g opacity="0.9">' +
      '    <line x1="46" y1="45" x2="39" y2="45" stroke="#475569" stroke-width="1.8" stroke-linecap="round"/>' +
      '    <line x1="46" y1="75" x2="39" y2="75" stroke="#475569" stroke-width="1.8" stroke-linecap="round"/>' +
      '    <line x1="74" y1="45" x2="81" y2="45" stroke="#475569" stroke-width="1.8" stroke-linecap="round"/>' +
      '    <line x1="74" y1="75" x2="81" y2="75" stroke="#475569" stroke-width="1.8" stroke-linecap="round"/>' +
      '    <line x1="38.5" y1="38" x2="38.5" y2="82" stroke="#1E293B" stroke-width="2.4" stroke-linecap="round"/>' +
      '    <line x1="81.5" y1="38" x2="81.5" y2="82" stroke="#1E293B" stroke-width="2.4" stroke-linecap="round"/>' +
      '  </g>' +

      '  <!-- Slender tapered carbon-fiber X-frame arms -->' +
      '  <g stroke-linecap="round">' +
      '    <polygon points="50,47 54,51 23,23 19,19" fill="url(#ltCarbonArm)"/>' +
      '    <line x1="51" y1="48" x2="22" y2="21" stroke="#64748B" stroke-width="0.7" opacity="0.65"/>' +
      '    <polygon points="70,47 66,51 97,23 101,19" fill="url(#ltCarbonArm)"/>' +
      '    <line x1="69" y1="48" x2="98" y2="21" stroke="#64748B" stroke-width="0.7" opacity="0.65"/>' +
      '    <polygon points="50,73 54,69 23,97 19,101" fill="url(#ltCarbonArm)"/>' +
      '    <line x1="51" y1="72" x2="22" y2="99" stroke="#64748B" stroke-width="0.7" opacity="0.45"/>' +
      '    <polygon points="70,73 66,69 97,97 101,101" fill="url(#ltCarbonArm)"/>' +
      '    <line x1="69" y1="72" x2="98" y2="99" stroke="#64748B" stroke-width="0.7" opacity="0.45"/>' +
      '    <!-- Restrained Berry Wine arm collar accents -->' +
      '    <line x1="41" y1="39" x2="36" y2="34" stroke="#710D37" stroke-width="3.2"/>' +
      '    <line x1="79" y1="39" x2="84" y2="34" stroke="#710D37" stroke-width="3.2"/>' +
      '    <line x1="41" y1="81" x2="36" y2="86" stroke="#710D37" stroke-width="3.2"/>' +
      '    <line x1="79" y1="81" x2="84" y2="86" stroke="#710D37" stroke-width="3.2"/>' +
      '  </g>' +

      '  <!-- Four symmetrical motor pods & slim aerodynamic rotors -->' +
      '  <g class="lt-rotor-assembly">' +
      '    <!-- Front-Left Rotor (Port, CW) -->' +
      '    <g transform="translate(21,21)">' +
      '      <circle r="19" class="lt-prop-blur" fill="url(#ltRotorDisc)"/>' +
      '      <circle r="6.2" fill="url(#ltMotorPod)" stroke="#475569" stroke-width="0.9"/>' +
      '      <g class="lt-prop-spin cw">' +
      '        <path d="M -18.5 -0.8 C -12 -2.3, -4 -1.6, 0 -1.2 C 4 -1.6, 12 -2.3, 18.5 -0.8 C 18.8 0.5, 18.2 1.2, 16.5 1.1 C 10 1.3, 4 1.2, 0 1.2 C -4 1.2, -10 1.3, -16.5 1.1 C -18.2 1.2, -18.8 0.5, -18.5 -0.8 Z" fill="url(#ltBladeGrad)" opacity="0.92"/>' +
      '        <line x1="-16.5" y1="-0.9" x2="16.5" y2="-0.9" stroke="#E2E8F0" stroke-width="0.55" opacity="0.65"/>' +
      '      </g>' +
      '      <circle r="2.7" fill="url(#ltCapMetal)" stroke="#0F172A" stroke-width="0.7"/>' +
      '      <circle cx="0" cy="5.0" r="1.2" fill="#EF4444" class="lt-nav-led"/>' +
      '    </g>' +

      '    <!-- Front-Right Rotor (Starboard, CCW) -->' +
      '    <g transform="translate(99,21)">' +
      '      <circle r="19" class="lt-prop-blur" fill="url(#ltRotorDisc)"/>' +
      '      <circle r="6.2" fill="url(#ltMotorPod)" stroke="#475569" stroke-width="0.9"/>' +
      '      <g class="lt-prop-spin ccw">' +
      '        <path d="M -18.5 -0.8 C -12 -2.3, -4 -1.6, 0 -1.2 C 4 -1.6, 12 -2.3, 18.5 -0.8 C 18.8 0.5, 18.2 1.2, 16.5 1.1 C 10 1.3, 4 1.2, 0 1.2 C -4 1.2, -10 1.3, -16.5 1.1 C -18.2 1.2, -18.8 0.5, -18.5 -0.8 Z" fill="url(#ltBladeGrad)" opacity="0.92"/>' +
      '        <line x1="-16.5" y1="-0.9" x2="16.5" y2="-0.9" stroke="#E2E8F0" stroke-width="0.55" opacity="0.65"/>' +
      '      </g>' +
      '      <circle r="2.7" fill="url(#ltCapMetal)" stroke="#0F172A" stroke-width="0.7"/>' +
      '      <circle cx="0" cy="5.0" r="1.2" fill="#10B981" class="lt-nav-led"/>' +
      '    </g>' +

      '    <!-- Rear-Left Rotor (CCW) -->' +
      '    <g transform="translate(21,99)">' +
      '      <circle r="19" class="lt-prop-blur" fill="url(#ltRotorDisc)"/>' +
      '      <circle r="6.2" fill="url(#ltMotorPod)" stroke="#475569" stroke-width="0.9"/>' +
      '      <g class="lt-prop-spin ccw">' +
      '        <path d="M -18.5 -0.8 C -12 -2.3, -4 -1.6, 0 -1.2 C 4 -1.6, 12 -2.3, 18.5 -0.8 C 18.8 0.5, 18.2 1.2, 16.5 1.1 C 10 1.3, 4 1.2, 0 1.2 C -4 1.2, -10 1.3, -16.5 1.1 C -18.2 1.2, -18.8 0.5, -18.5 -0.8 Z" fill="url(#ltBladeGrad)" opacity="0.92"/>' +
      '        <line x1="-16.5" y1="-0.9" x2="16.5" y2="-0.9" stroke="#E2E8F0" stroke-width="0.55" opacity="0.65"/>' +
      '      </g>' +
      '      <circle r="2.7" fill="url(#ltCapMetal)" stroke="#0F172A" stroke-width="0.7"/>' +
      '    </g>' +

      '    <!-- Rear-Right Rotor (CW) -->' +
      '    <g transform="translate(99,99)">' +
      '      <circle r="19" class="lt-prop-blur" fill="url(#ltRotorDisc)"/>' +
      '      <circle r="6.2" fill="url(#ltMotorPod)" stroke="#475569" stroke-width="0.9"/>' +
      '      <g class="lt-prop-spin cw">' +
      '        <path d="M -18.5 -0.8 C -12 -2.3, -4 -1.6, 0 -1.2 C 4 -1.6, 12 -2.3, 18.5 -0.8 C 18.8 0.5, 18.2 1.2, 16.5 1.1 C 10 1.3, 4 1.2, 0 1.2 C -4 1.2, -10 1.3, -16.5 1.1 C -18.2 1.2, -18.8 0.5, -18.5 -0.8 Z" fill="url(#ltBladeGrad)" opacity="0.92"/>' +
      '        <line x1="-16.5" y1="-0.9" x2="16.5" y2="-0.9" stroke="#E2E8F0" stroke-width="0.55" opacity="0.65"/>' +
      '      </g>' +
      '      <circle r="2.7" fill="url(#ltCapMetal)" stroke="#0F172A" stroke-width="0.7"/>' +
      '    </g>' +
      '  </g>' +

      '  <!-- Sleek matte-white aerodynamic composite fuselage -->' +
      '  <path d="M 60 25 C 68.5 25, 74.5 34, 75.5 46 L 75.5 72 C 74.5 84, 68.5 92, 60 92 C 51.5 92, 45.5 84, 44.5 72 L 44.5 46 C 45.5 34, 51.5 25, 60 25 Z" fill="url(#ltMatteShell)" stroke="url(#ltShellEdge)" stroke-width="1.3"/>' +

      '  <!-- Restrained chamfered shoulder accents (Berry Wine) -->' +
      '  <path d="M 46.8 44 L 49.6 46 L 49.6 74 L 46.8 76 C 45.6 73, 45.2 68, 45.2 60 C 45.2 52, 45.6 47, 46.8 44 Z" fill="url(#ltWineTrim)" opacity="0.88"/>' +
      '  <path d="M 73.2 44 L 70.4 46 L 70.4 74 L 73.2 76 C 74.4 73, 74.8 68, 74.8 60 C 74.8 52, 74.4 47, 73.2 44 Z" fill="url(#ltWineTrim)" opacity="0.88"/>' +

      '  <!-- Forward optical/LiDAR nose cone & orientation chevron -->' +
      '  <path d="M 60 27.5 L 66 36 L 54 36 Z" fill="url(#ltWineTrim)"/>' +
      '  <rect x="55.5" y="37" width="9" height="3.2" rx="1.6" fill="#0F172A" opacity="0.86"/>' +
      '  <circle cx="60" cy="27.2" r="1.4" fill="#FFFFFF" class="lt-nose-beacon"/>' +

      '  <!-- Recessed cargo compartment hatch with small sharp red medical cross -->' +
      '  <rect x="51" y="45" width="18" height="27" rx="4.5" fill="#FFFFFF" stroke="#CBD5E1" stroke-width="1"/>' +
      '  <rect x="52.6" y="46.6" width="14.8" height="23.8" rx="3.5" fill="#FAF8F9"/>' +
      '  <g class="lt-medical-cross">' +
      '    <rect x="58.3" y="53" width="3.4" height="11" rx="0.6" fill="#C41E3A"/>' +
      '    <rect x="54.5" y="56.8" width="11" height="3.4" rx="0.6" fill="#C41E3A"/>' +
      '  </g>' +

      '  <!-- Subtle top panel lighting highlight -->' +
      '  <path d="M 52 44 C 55 41.5, 65 41.5, 68 44" fill="none" stroke="#FFFFFF" stroke-width="1.2" opacity="0.9"/>' +

      '  <!-- Tail battery latch & micro strobe -->' +
      '  <rect x="54" y="77" width="12" height="8" rx="2.2" fill="#334155"/>' +
      '  <circle cx="60" cy="88.5" r="1.3" fill="#FDE68A" class="lt-rear-beacon"/>' +
      '</svg>'
    );
  }

  class LiveDeliveryTracker {
    constructor(options) {
      this.apiTemplate = options.apiTemplate || '/analytics/api/deliveries/__ID__/tracking';
      this.initialPayload = options.initialPayload || null;
      this.isDeveloper = Boolean(options.isDeveloper);

      // Leaflet layers
      this.map = null;
      this.corridorLayerGroup = null;
      this.routeLayerGroup = null;
      this.waypointLayerGroup = null;
      this.arrowLayerGroup = null;
      this.deviationLayerGroup = null;
      this.markerLayerGroup = null;

      this.completedGlow = null;
      this.completedLine = null;
      this.completedCasing = null;
      this.remainingLine = null;
      this.deviationLine = null;
      this.droneMarker = null;
      this.droneSceneEl = null;
      this.droneShadowEl = null;
      this.droneElevEl = null;
      this.droneRotatorEl = null;
      this.droneTiltEl = null;
      this.waypointMarkers = [];
      this.waypointDotEls = [];
      this.pinMarkers = [];

      // Loaded route & drone data
      this.payload = null;
      this.waypoints = [];
      this.cumDistances = [];
      this.totalDistanceKm = 0.0;
      this.cruiseSpeedKmh = 60.0;
      this.targetCruiseAltM = 60.0;
      this.batteryCapacityWh = 850.0;
      this.routeEstEnergyWh = 60.0;

      // Simulation-only state (never modifies DB)
      this.runState = 'IDLE'; // IDLE | RUNNING | PAUSED | COMPLETED | UNAVAILABLE
      this.flightPhase = 'PRE-FLIGHT';
      this._simHasStarted = false;
      this._wasRestarted = false;
      this.phaseTimerS = 0.0;
      this.flightElapsedS = 0.0;
      this.distanceTravelledKm = 0.0;
      this.currentLat = 0.0;
      this.currentLon = 0.0;
      this.currentAltM = 0.0;
      this.currentSpeedKmh = 0.0;
      this.currentHeadingDeg = 0.0;
      this.smoothHeadingDeg = null;
      this.currentPitchDeg = 0.0;
      this.currentBankDeg = 0.0;
      this.activeSegIdx = 0;

      // Battery simulation (purely local)
      this.startBatteryPct = 90.0;
      this.batteryPct = 90.0;
      this.batteryWh = 765.0;
      this.signalPct = 100;

      // Developer route deviation simulation state
      this.deviationActive = false;
      this.deviationElapsedS = 0.0;
      this.deviationOffsetM = 0.0;
      this.deviationTrail = [];

      // Controls & layer visibility
      this.speedMultiplier = 1;
      this.followDrone = false;
      this.showFullRoute = true;
      this.showWaypoints = true;
      this.showCorridor = true;

      // Alerts feed (deduplicated keys)
      this.alerts = [];
      this._alertKeys = new Set();

      // Single-loop rAF tracking
      this._rafId = null;
      this._lastFrameTs = null;
      this._lastUiUpdateTs = 0;
      this._fetchSeq = 0;

      this._resizeTimer = null;
      this._onResize = () => {
        if (this._resizeTimer) clearTimeout(this._resizeTimer);
        this._resizeTimer = setTimeout(() => {
          if (this.map) this.map.invalidateSize();
        }, 120);
      };
      this._onPageExit = () => {
        this.stopAnimationLoop();
        if (this._resizeTimer) clearTimeout(this._resizeTimer);
        window.removeEventListener('resize', this._onResize);
        window.removeEventListener('beforeunload', this._onPageExit);
        window.removeEventListener('pagehide', this._onPageExit);
      };
      window.addEventListener('resize', this._onResize);
      window.addEventListener('beforeunload', this._onPageExit);
      window.addEventListener('pagehide', this._onPageExit);

      this.cacheElements();
      this.initMap();
      this.bindEvents();

      if (this.initialPayload) {
        this.applyPayload(this.initialPayload);
      } else {
        this.renderEmptyState('Select a delivery above to load its assigned drone and saved route.');
      }
    }

    cacheElements() {
      const id = (s) => document.getElementById(s);
      this.elSelect = id('lt-delivery-select');
      this.elPhasePill = id('lt-sim-state-pill');
      this.elPhasePillText = id('lt-sim-state-text');
      this.elPhaseChip = id('lt-phase-chip');
      this.elPhaseDesc = id('lt-phase-desc');
      this.elBanner = id('lt-map-banner');
      this.elTileNotice = id('lt-tile-notice');
      this.elCompletedBadge = id('lt-completed-badge');

      // Battery config slider
      this.elStartBattSlider = id('lt-start-battery-slider');
      this.elStartBattLabel = id('lt-start-battery-label');

      // Buttons
      this.btnStart = id('lt-btn-start');
      this.btnPause = id('lt-btn-pause');
      this.btnResume = id('lt-btn-resume');
      this.btnRestart = id('lt-btn-restart');
      this.btnFollow = id('lt-btn-follow');
      this.btnFullRoute = id('lt-btn-full-route');
      this.btnWaypoints = id('lt-btn-waypoints');
      this.btnCorridor = id('lt-btn-corridor');
      this.btnFit = id('lt-btn-fit');
      this.btnDeviation = id('lt-btn-deviation');
      this.speedButtons = Array.from(document.querySelectorAll('.lt-speed-btn'));

      // Progress strip
      this.elProgressFill = id('lt-progress-fill');
      this.elProgressLabel = id('lt-progress-label');
      this.elDistSummary = id('lt-dist-summary');

      // Hero metrics
      this.elHeroAlt = id('lt-hero-alt');
      this.elHeroSpeed = id('lt-hero-speed');
      this.elHeroEta = id('lt-hero-eta');
      this.elHeroBatt = id('lt-hero-batt');

      // Battery meter
      this.elBattFill = id('lt-battery-fill');
      this.elBattPct = id('lt-battery-pct');
      this.elBattWh = id('lt-battery-wh');
      this.elBattEndurance = id('lt-battery-endurance');

      // Telemetry fields
      this.elDeliveryId = id('lt-info-delivery-id');
      this.elDrone = id('lt-info-drone');
      this.elOperator = id('lt-info-operator');
      this.elPickup = id('lt-info-pickup');
      this.elDestination = id('lt-info-destination');
      this.elDbStatus = id('lt-info-status');
      this.elRouteMeta = id('lt-info-route-meta');
      this.elRegionBadge = id('lt-region-badge');
      this.elLatLon = id('lt-info-latlon');
      this.elAltTarget = id('lt-info-altitude');
      this.elSpeedCruise = id('lt-info-speed');
      this.elCurrNextWp = id('lt-info-wp-nav');
      this.elHeading = id('lt-info-heading');
      this.elDistTravelled = id('lt-info-dist-travelled');
      this.elDistRemaining = id('lt-info-dist-remaining');
      this.elEta = id('lt-info-eta');
      this.elDuration = id('lt-info-duration');
      this.elSignal = id('lt-info-signal');
      this.elLastUpdated = id('lt-info-updated');

      // Subpanels
      this.elWpList = id('lt-waypoint-list');
      this.elWpCountBadge = id('lt-wp-count-badge');
      this.elWeatherSafety = id('lt-weather-safety');
      this.elWeatherSource = id('lt-weather-source');
      this.elWeatherSummary = id('lt-weather-summary');
      this.elWeatherWind = id('lt-weather-wind');
      this.elWeatherWindDir = id('lt-weather-wind-dir');
      this.elWeatherVis = id('lt-weather-vis');
      this.elWeatherPrecip = id('lt-weather-precip');
      this.elAlertFeed = id('lt-alert-feed');

      this.stageEls = Array.from(document.querySelectorAll('.lt-stage'));
    }

    initMap() {
      const container = document.getElementById('live-tracking-map');
      if (!container || typeof L === 'undefined') {
        this.showBanner('Map library failed to load. Check static Leaflet assets.', 'warning');
        return;
      }

      // Default map center: Visakhapatnam (Vizag), Andhra Pradesh
      this.map = L.map('live-tracking-map', { zoomControl: true, attributionControl: true })
        .setView([17.6868, 83.2185], 12);

      const tileLayer = L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors',
      }).addTo(this.map);

      tileLayer.on('tileerror', () => {
        if (this.elTileNotice) this.elTileNotice.style.display = 'block';
      });

      this.corridorLayerGroup = L.layerGroup().addTo(this.map);
      this.routeLayerGroup = L.layerGroup().addTo(this.map);
      this.arrowLayerGroup = L.layerGroup().addTo(this.map);
      this.deviationLayerGroup = L.layerGroup().addTo(this.map);
      this.waypointLayerGroup = L.layerGroup().addTo(this.map);
      this.markerLayerGroup = L.layerGroup().addTo(this.map);

      setTimeout(() => { if (this.map) this.map.invalidateSize(); }, 150);
    }

    bindEvents() {
      if (this.elSelect) {
        this.elSelect.addEventListener('change', () => {
          const id = parseInt(this.elSelect.value, 10);
          if (Number.isFinite(id)) this.loadDelivery(id);
        });
      }

      if (this.elStartBattSlider) {
        this.elStartBattSlider.addEventListener('input', () => {
          const v = parseInt(this.elStartBattSlider.value, 10);
          this.startBatteryPct = Number.isFinite(v) ? v : 90;
          if (this.elStartBattLabel) this.elStartBattLabel.textContent = `${this.startBatteryPct}%`;
          if (this.runState === 'IDLE' || this.runState === 'UNAVAILABLE') {
            this.batteryPct = this.startBatteryPct;
            this.batteryWh = (this.batteryCapacityWh * this.batteryPct) / 100.0;
            this.updateTelemetryDisplay(false);
          }
        });
      }

      if (this.btnStart) this.btnStart.addEventListener('click', () => this.start());
      if (this.btnPause) this.btnPause.addEventListener('click', () => this.pause());
      if (this.btnResume) this.btnResume.addEventListener('click', () => this.resume());
      if (this.btnRestart) this.btnRestart.addEventListener('click', () => this.restart());
      if (this.btnFit) this.btnFit.addEventListener('click', () => this.fitMapToRoute());

      if (this.btnFollow) {
        this.btnFollow.addEventListener('click', () => {
          this.followDrone = !this.followDrone;
          this.btnFollow.classList.toggle('is-on', this.followDrone);
          this.btnFollow.textContent = `Follow Drone: ${this.followDrone ? 'ON' : 'OFF'}`;
          if (this.followDrone && this.map && this.droneMarker) {
            this.map.panTo(this.droneMarker.getLatLng(), { animate: true, duration: 0.35 });
          }
        });
      }

      if (this.btnFullRoute) {
        this.btnFullRoute.addEventListener('click', () => {
          this.showFullRoute = !this.showFullRoute;
          this.btnFullRoute.classList.toggle('is-on', this.showFullRoute);
          this.btnFullRoute.textContent = `Show Full Route: ${this.showFullRoute ? 'ON' : 'OFF'}`;
          this.updateLayerVisibility();
        });
      }

      if (this.btnWaypoints) {
        this.btnWaypoints.addEventListener('click', () => {
          this.showWaypoints = !this.showWaypoints;
          this.btnWaypoints.classList.toggle('is-on', this.showWaypoints);
          this.btnWaypoints.textContent = `Waypoints: ${this.showWaypoints ? 'ON' : 'OFF'}`;
          this.updateLayerVisibility();
        });
      }

      if (this.btnCorridor) {
        this.btnCorridor.addEventListener('click', () => {
          this.showCorridor = !this.showCorridor;
          this.btnCorridor.classList.toggle('is-on', this.showCorridor);
          this.btnCorridor.textContent = `Corridor: ${this.showCorridor ? 'ON' : 'OFF'}`;
          this.updateLayerVisibility();
        });
      }

      if (this.btnDeviation) {
        this.btnDeviation.addEventListener('click', () => this.triggerRouteDeviation());
      }

      this.speedButtons.forEach((btn) => {
        btn.addEventListener('click', () => {
          const spd = parseFloat(btn.getAttribute('data-speed'));
          if (!Number.isFinite(spd) || spd <= 0) return;
          this.speedMultiplier = spd;
          this.speedButtons.forEach((b) => b.classList.toggle('active', b === btn));
          this.updateTelemetryDisplay(false);
        });
      });

      document.querySelectorAll('.lt-track-row-btn').forEach((btn) => {
        btn.addEventListener('click', (e) => {
          e.preventDefault();
          const reqId = parseInt(btn.getAttribute('data-delivery-id'), 10);
          if (!Number.isFinite(reqId)) return;
          if (this.elSelect) this.elSelect.value = String(reqId);
          this.loadDelivery(reqId);
          const studio = document.getElementById('live-tracking-studio');
          if (studio) studio.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
      });
    }

    async loadDelivery(requestId) {
      this.stopAnimationLoop();
      this.hideBanner();
      const seq = ++this._fetchSeq;
      const url = this.apiTemplate.replace('__ID__', String(requestId));

      try {
        const resp = await fetch(url, {
          method: 'GET',
          headers: { Accept: 'application/json' },
          credentials: 'same-origin',
        });
        const data = await resp.json();
        if (seq !== this._fetchSeq) return;
        if (!resp.ok || !data.success || !data.tracking) {
          this.renderEmptyState(data.error || `Unable to load tracking data for delivery #${requestId}.`);
          return;
        }
        this.applyPayload(data.tracking);
      } catch (err) {
        if (seq !== this._fetchSeq) return;
        this.renderEmptyState(`Network error while loading delivery #${requestId}.`);
      }
    }

    applyPayload(payload) {
      this.stopAnimationLoop();
      this.payload = payload;
      if (typeof payload.is_developer === 'boolean') {
        this.isDeveloper = payload.is_developer;
      }
      this.highlightTableRow(payload.delivery && payload.delivery.id);
      this.clearAllLayers();
      this.resetAlerts();

      // Saved waypoints ordered strictly by sequence_number:
      // Index 0 = Pickup (P), intermediate = W1, W2, ..., last = Destination (D)
      const rawWps = (payload.route && Array.isArray(payload.route.waypoints))
        ? [...payload.route.waypoints].sort((a, b) => a.sequence_number - b.sequence_number)
        : [];

      this.waypoints = rawWps.map((wp, idx) => {
        const isFirst = idx === 0;
        const isLast = rawWps.length > 1 && idx === rawWps.length - 1;
        const label = isFirst ? 'P' : (isLast ? 'D' : `W${idx}`);
        const defaultName = isFirst
          ? (payload.delivery && payload.delivery.pickup ? payload.delivery.pickup.label : 'Pickup')
          : (isLast
              ? (payload.delivery && payload.delivery.destination ? payload.delivery.destination.label : 'Destination')
              : `Waypoint ${idx}`);
        return {
          label,
          name: wp.name || defaultName,
          idx,
          seq: Number(wp.sequence_number),
          lat: Number(wp.latitude),
          lon: Number(wp.longitude),
          alt: Number(wp.altitude_m != null ? wp.altitude_m : 60.0),
        };
      });

      this.cumDistances = [];
      let total = 0.0;
      if (this.waypoints.length >= 1) {
        this.cumDistances.push(0.0);
        for (let i = 1; i < this.waypoints.length; i++) {
          total += haversineKm(
            this.waypoints[i - 1].lat, this.waypoints[i - 1].lon,
            this.waypoints[i].lat, this.waypoints[i].lon
          );
          this.cumDistances.push(total);
        }
      }
      this.totalDistanceKm = total;

      const drone = payload.drone;
      this.cruiseSpeedKmh = (drone && Number(drone.cruise_speed_kmh) > 0)
        ? Number(drone.cruise_speed_kmh)
        : Number(payload.effective_speed_kmh || 60.0);

      this.batteryCapacityWh = (drone && Number(drone.battery_capacity_wh) > 0)
        ? Number(drone.battery_capacity_wh)
        : 850.0;
      this.routeEstEnergyWh = (payload.route && Number(payload.route.estimated_energy_wh) > 0)
        ? Number(payload.route.estimated_energy_wh)
        : Math.max(25.0, this.totalDistanceKm * 12.0);

      // Compute cruise target altitude from saved waypoints
      if (this.waypoints.length > 0) {
        const maxAlt = Math.max(...this.waypoints.map((w) => w.alt));
        this.targetCruiseAltM = Math.max(40.0, maxAlt);
      } else {
        this.targetCruiseAltM = 60.0;
      }

      // Default battery slider to real drone battery percentage (read-only copy!)
      const defaultBatt = (drone && Number.isFinite(Number(drone.battery_percentage)))
        ? Math.max(20, Math.min(100, Math.round(Number(drone.battery_percentage))))
        : 90;
      this.startBatteryPct = defaultBatt;
      if (this.elStartBattSlider) this.elStartBattSlider.value = String(defaultBatt);
      if (this.elStartBattLabel) this.elStartBattLabel.textContent = `${defaultBatt}%`;

      this.resetFlightStateVariables();

      const canSim = Boolean(payload.can_simulate && this.waypoints.length >= 2 && this.totalDistanceKm > 0.001);
      this.runState = canSim ? 'IDLE' : 'UNAVAILABLE';
      this.flightPhase = canSim ? 'PRE-FLIGHT' : 'UNAVAILABLE';
      this._simHasStarted = false;
      this._wasRestarted = false;

      if (this.map) {
        this.renderMapEntities(payload, canSim);
        this.fitMapToRoute();
      }

      this.renderWeatherPanel(payload.weather || null);
      this.renderWaypointList();
      this.seedInitialSafetyAlerts(payload.weather || null);

      if (!canSim) {
        this.showBanner(
          payload.trackable_message || 'Simulation unavailable: missing drone assignment or valid route waypoints.',
          'warning'
        );
      } else {
        this.hideBanner();
      }

      this.updateControlButtons();
      this.syncPhasePill();
      this.updateTelemetryDisplay(true);
      this.updateTimeline();
      this.updateWaypointStatuses();
    }

    resetFlightStateVariables() {
      this.phaseTimerS = 0.0;
      this.flightElapsedS = 0.0;
      this.distanceTravelledKm = 0.0;
      this.currentAltM = 0.0;
      this.currentSpeedKmh = 0.0;
      this.currentPitchDeg = 0.0;
      this.currentBankDeg = 0.0;
      this.smoothHeadingDeg = null;
      this.activeSegIdx = 0;
      this.batteryPct = this.startBatteryPct;
      this.batteryWh = (this.batteryCapacityWh * this.batteryPct) / 100.0;
      this.signalPct = 100;
      this.deviationActive = false;
      this.deviationElapsedS = 0.0;
      this.deviationOffsetM = 0.0;
      this.deviationTrail = [];
      if (this.deviationLayerGroup) this.deviationLayerGroup.clearLayers();
      this.deviationLine = null;
    }

    clearAllLayers() {
      [
        this.corridorLayerGroup,
        this.routeLayerGroup,
        this.arrowLayerGroup,
        this.deviationLayerGroup,
        this.waypointLayerGroup,
        this.markerLayerGroup,
      ].forEach((grp) => { if (grp) grp.clearLayers(); });
      this.completedGlow = null;
      this.completedLine = null;
      this.completedCasing = null;
      this.remainingLine = null;
      this.deviationLine = null;
      this.droneMarker = null;
      this.droneSceneEl = null;
      this.droneShadowEl = null;
      this.droneElevEl = null;
      this.droneRotatorEl = null;
      this.droneTiltEl = null;
      this.waypointMarkers = [];
      this.waypointDotEls = [];
      this.pinMarkers = [];
    }

    renderMapEntities(payload, canSim) {
      const del = payload.delivery;
      const pickup = del.pickup;
      const dest = del.destination;

      // Compute centroid to push permanent labels cleanly outward from route center
      const allPtsForCenter = this.waypoints.length >= 2
        ? this.waypoints
        : [
            { lat: pickup.latitude, lon: pickup.longitude },
            { lat: dest.latitude, lon: dest.longitude },
          ];
      const avgLat = allPtsForCenter.reduce((s, p) => s + p.lat, 0) / allPtsForCenter.length;
      const avgLon = allPtsForCenter.reduce((s, p) => s + p.lon, 0) / allPtsForCenter.length;

      const shortLabel = (name) => {
        if (!name) return '';
        const clean = String(name).split(',')[0].trim();
        return clean.length > 36 ? `${clean.slice(0, 34)}…` : clean;
      };

      const pickLabelPlacement = (lat, lon, idx, total) => {
        const dy = lat - avgLat;
        const dx = lon - avgLon;
        // Keep endpoint labels tucked cleanly inward from map frame edges
        if (idx === 0) {
          return dx >= 0
            ? { dir: 'left', offset: [-16, -12] }
            : { dir: 'right', offset: [16, -12] };
        }
        if (idx === total - 1) {
          return { dir: 'top', offset: [0, -30] };
        }
        if (Math.abs(dy) >= Math.abs(dx)) {
          return dy >= 0
            ? { dir: 'top', offset: [0, -16] }
            : { dir: 'bottom', offset: [0, 15] };
        }
        return dx >= 0
          ? { dir: 'right', offset: [16, 0] }
          : { dir: 'left', offset: [-16, 0] };
      };

      // Pickup marker + compact permanent label
      const pickupPlace = pickLabelPlacement(pickup.latitude, pickup.longitude, 0, Math.max(2, this.waypoints.length));
      const pickupPin = L.divIcon({
        className: 'lt-pin-wrapper',
        html: '<div class="lt-pin lt-pin-pickup" title="Pickup"><span>P</span></div>',
        iconSize: [30, 30],
        iconAnchor: [15, 29],
      });
      const pickupMarker = L.marker([pickup.latitude, pickup.longitude], { icon: pickupPin, zIndexOffset: 650 })
        .addTo(this.markerLayerGroup)
        .bindPopup(`<strong>Pickup: ${escapeHtml(pickup.label)}</strong><br>${pickup.latitude.toFixed(6)}, ${pickup.longitude.toFixed(6)}`)
        .bindTooltip(`<span class="lt-wp-tip-code is-p">P</span> ${escapeHtml(shortLabel(pickup.label))}`, {
          permanent: true,
          direction: pickupPlace.dir,
          offset: pickupPlace.offset,
          className: 'lt-wp-label lt-wp-label-pickup',
        });
      this.pinMarkers.push(pickupMarker);

      // Destination marker + compact permanent label
      const destPlace = pickLabelPlacement(dest.latitude, dest.longitude, Math.max(1, this.waypoints.length - 1), Math.max(2, this.waypoints.length));
      const destPin = L.divIcon({
        className: 'lt-pin-wrapper',
        html: '<div class="lt-pin lt-pin-dest" title="Destination"><span>D</span></div>',
        iconSize: [30, 30],
        iconAnchor: [15, 29],
      });
      const destMarker = L.marker([dest.latitude, dest.longitude], { icon: destPin, zIndexOffset: 650 })
        .addTo(this.markerLayerGroup)
        .bindPopup(`<strong>Destination: ${escapeHtml(dest.label)}</strong><br>${dest.latitude.toFixed(6)}, ${dest.longitude.toFixed(6)}`)
        .bindTooltip(`<span class="lt-wp-tip-code is-d">D</span> ${escapeHtml(shortLabel(dest.label))}`, {
          permanent: true,
          direction: destPlace.dir,
          offset: destPlace.offset,
          className: 'lt-wp-label lt-wp-label-dest',
        });
      this.pinMarkers.push(destMarker);

      if (this.waypoints.length >= 2) {
        const allCoords = this.waypoints.map((w) => [w.lat, w.lon]);

        // Optional Flight Corridor buffer around the planned route
        const corridorPts = this.buildCorridorPolygon(this.waypoints, CORRIDOR_HALF_WIDTH_M);
        if (corridorPts.length >= 4) {
          L.polygon(corridorPts, {
            color: '#A52255',
            weight: 1.5,
            opacity: 0.45,
            dashArray: '4, 5',
            fillColor: '#F8DCE5',
            fillOpacity: 0.25,
            interactive: false,
          }).addTo(this.corridorLayerGroup);
        }

        // Remaining route (bright teal animated dashed line)
        this.remainingLine = L.polyline(allCoords, {
          color: '#0891B2',
          weight: 4,
          opacity: 0.95,
          dashArray: '10, 10',
          lineCap: 'round',
          lineJoin: 'round',
          className: 'lt-remaining-route-animated',
        }).addTo(this.routeLayerGroup);

        // Completed route: glowing Berry Wine aura + Blush halo + solid Berry Wine core
        this.completedGlow = L.polyline([allCoords[0]], {
          color: '#C2185B',
          weight: 13,
          opacity: 0.28,
          lineCap: 'round',
          lineJoin: 'round',
          className: 'lt-completed-glow',
        }).addTo(this.routeLayerGroup);

        this.completedCasing = L.polyline([allCoords[0]], {
          color: '#F8DCE5',
          weight: 7.5,
          opacity: 0.88,
          lineCap: 'round',
          lineJoin: 'round',
        }).addTo(this.routeLayerGroup);

        this.completedLine = L.polyline([allCoords[0]], {
          color: '#710D37',
          weight: 4.5,
          opacity: 0.98,
          lineCap: 'round',
          lineJoin: 'round',
          className: 'lt-completed-core',
        }).addTo(this.routeLayerGroup);

        // Direction arrows along each segment midpoint
        for (let i = 0; i < this.waypoints.length - 1; i++) {
          const a = this.waypoints[i];
          const b = this.waypoints[i + 1];
          const midLat = (a.lat + b.lat) / 2.0;
          const midLon = (a.lon + b.lon) / 2.0;
          const brng = computeBearing(a.lat, a.lon, b.lat, b.lon);
          const arrowIcon = L.divIcon({
            className: 'lt-arrow-wrapper',
            html: `<div class="lt-dir-arrow" style="transform: rotate(${brng.toFixed(1)}deg);">▲</div>`,
            iconSize: [18, 18],
            iconAnchor: [9, 9],
          });
          L.marker([midLat, midLon], { icon: arrowIcon, interactive: false, zIndexOffset: 200 })
            .addTo(this.arrowLayerGroup);
        }

        // Ordered waypoint markers (W1..WN) with permanent readable landmark labels for intermediates
        this.waypoints.forEach((wp) => {
          const isEndpoint = wp.idx === 0 || wp.idx === this.waypoints.length - 1;
          const wpIcon = L.divIcon({
            className: 'lt-pin-wrapper',
            html: `<div class="lt-wp-dot" data-wp-idx="${wp.idx}">${wp.label}</div>`,
            iconSize: [24, 24],
            iconAnchor: [12, 12],
          });
          const m = L.marker([wp.lat, wp.lon], {
            icon: wpIcon,
            zIndexOffset: isEndpoint ? 500 : 420,
          })
            .addTo(this.waypointLayerGroup)
            .bindPopup(
              `<strong>${wp.label} — ${escapeHtml(wp.name)}</strong> (Seq #${wp.seq})<br>` +
              `Lat: ${wp.lat.toFixed(6)}, Lon: ${wp.lon.toFixed(6)}<br>` +
              `Target Altitude: ${wp.alt.toFixed(1)} m AGL`
            );

          if (!isEndpoint) {
            const wpPlace = pickLabelPlacement(wp.lat, wp.lon, wp.idx, this.waypoints.length);
            m.bindTooltip(`<span class="lt-wp-tip-code">${escapeHtml(wp.label)}</span> ${escapeHtml(shortLabel(wp.name))}`, {
              permanent: true,
              direction: wpPlace.dir,
              offset: wpPlace.offset,
              className: 'lt-wp-label lt-wp-label-mid',
            });
          }

          this.waypointMarkers.push(m);
          const el = m.getElement();
          this.waypointDotEls.push(el ? el.querySelector('.lt-wp-dot') : null);
        });
      }

      // Initialize realistic 3D quadcopter marker at pickup start
      if (this.waypoints.length >= 1) {
        const init = this.interpolateAtDistance(0.0);
        this.currentLat = init.lat;
        this.currentLon = init.lon;
        this.currentHeadingDeg = init.bearing;
        this.smoothHeadingDeg = init.bearing;
      } else {
        this.currentLat = pickup.latitude;
        this.currentLon = pickup.longitude;
        this.currentHeadingDeg = computeBearing(pickup.latitude, pickup.longitude, dest.latitude, dest.longitude);
        this.smoothHeadingDeg = this.currentHeadingDeg;
      }

      if (canSim || payload.drone) {
        const droneLabel = payload.drone ? `${payload.drone.drone_code} (${payload.drone.model_name})` : 'Unassigned';
        const droneIcon = L.divIcon({
          className: 'lt-drone-wrapper',
          html:
            '<div class="lt-drone-scene is-preflight">' +
            '  <div class="lt-ground-proj"></div>' +
            '  <div class="lt-drone-shadow"></div>' +
            '  <div class="lt-drone-elev">' +
            '    <div class="lt-drone-hover">' +
            `      <div class="lt-drone-rotator" style="transform: rotate(${this.currentHeadingDeg.toFixed(1)}deg);">` +
            '        <div class="lt-drone-tilt">' +
            droneSvgMarkup() +
            '        </div>' +
            '      </div>' +
            '    </div>' +
            '  </div>' +
            '</div>',
          iconSize: [88, 88],
          iconAnchor: [44, 44],
        });

        this.droneMarker = L.marker([this.currentLat, this.currentLon], {
          icon: droneIcon,
          zIndexOffset: 1000,
        })
          .addTo(this.markerLayerGroup)
          .bindPopup(
            `<strong>${escapeHtml(droneLabel)}</strong><br>` +
            `Cruise Speed: ${this.cruiseSpeedKmh.toFixed(1)} km/h<br>` +
            `<em>Simulated 3D Telemetry — Hardware Not Engaged</em>`
          );

        this.bindDroneElements();
        this.applyDroneVisualState(this.currentHeadingDeg, 0, 0, 0);
      }

      this.updateLayerVisibility();
    }

    bindDroneElements() {
      if (!this.droneMarker) return;
      const el = this.droneMarker.getElement();
      if (!el) return;
      this.droneSceneEl = el.querySelector('.lt-drone-scene');
      this.droneShadowEl = el.querySelector('.lt-drone-shadow');
      this.droneElevEl = el.querySelector('.lt-drone-elev');
      this.droneRotatorEl = el.querySelector('.lt-drone-rotator');
      this.droneTiltEl = el.querySelector('.lt-drone-tilt');
    }

    applyDroneVisualState(headingDeg, altM, pitchDeg, bankDeg) {
      if (!this.droneSceneEl) this.bindDroneElements();
      if (!this.droneSceneEl) return;

      const isFlying = this.runState === 'RUNNING';
      const isPaused = this.runState === 'PAUSED';
      const isLanded = this.flightPhase === 'ARRIVED' || this.runState === 'COMPLETED';
      const isPreflight = this.runState === 'IDLE' || this.flightPhase === 'PRE-FLIGHT';
      const isLanding = this.flightPhase === 'DESCENDING' || this.flightPhase === 'LANDING';

      this.droneSceneEl.classList.toggle('is-flying', isFlying);
      this.droneSceneEl.classList.toggle('is-hovering', isPaused || (isFlying && (this.flightPhase === 'TAKEOFF' || isLanding)));
      this.droneSceneEl.classList.toggle('is-landing', isFlying && isLanding);
      this.droneSceneEl.classList.toggle('is-landed', isLanded);
      this.droneSceneEl.classList.toggle('is-preflight', isPreflight);
      this.droneSceneEl.classList.toggle('is-deviating', this.deviationActive);

      const altNorm = this.targetCruiseAltM > 0
        ? Math.max(0.0, Math.min(1.0, altM / this.targetCruiseAltM))
        : 0.0;

      // Subtle 3D altitude lift (drone separates cleanly above its cast shadow)
      if (this.droneElevEl) {
        const liftY = -altNorm * 13.0;
        const scale = 0.84 + altNorm * 0.22;
        this.droneElevEl.style.transform = `translate3d(0, ${liftY.toFixed(1)}px, 0) scale(${scale.toFixed(3)})`;
      }

      // Altitude-responsive ground shadow (sharp & close at 0 m, softer & offset at cruise)
      if (this.droneShadowEl) {
        const sx = 2.0 + altNorm * 8.0;
        const sy = 5.0 + altNorm * 12.0;
        const sScale = 0.94 - altNorm * 0.24;
        const sOpacity = 0.44 - altNorm * 0.18;
        this.droneShadowEl.style.transform = `translate3d(${sx.toFixed(1)}px, ${sy.toFixed(1)}px, 0) scale(${sScale.toFixed(3)})`;
        this.droneShadowEl.style.opacity = sOpacity.toFixed(2);
      }

      if (this.droneRotatorEl) {
        this.droneRotatorEl.style.transform = `rotate(${headingDeg.toFixed(2)}deg)`;
      }

      if (this.droneTiltEl) {
        this.droneTiltEl.style.transform =
          `perspective(240px) rotateX(${pitchDeg.toFixed(1)}deg) rotateY(${bankDeg.toFixed(1)}deg)`;
      }
    }

    buildCorridorPolygon(waypoints, halfWidthMeters) {
      if (waypoints.length < 2) return [];
      const leftPts = [];
      const rightPts = [];
      for (let i = 0; i < waypoints.length; i++) {
        const prev = waypoints[Math.max(0, i - 1)];
        const next = waypoints[Math.min(waypoints.length - 1, i + 1)];
        const brng = computeBearing(prev.lat, prev.lon, next.lat, next.lon);
        leftPts.push(offsetLatLon(waypoints[i].lat, waypoints[i].lon, (brng + 270) % 360, halfWidthMeters));
        rightPts.push(offsetLatLon(waypoints[i].lat, waypoints[i].lon, (brng + 90) % 360, halfWidthMeters));
      }
      return leftPts.concat(rightPts.reverse());
    }

    updateLayerVisibility() {
      if (!this.map) return;
      if (this.map) {
        const mapEl = this.map.getContainer();
        if (mapEl) mapEl.classList.toggle('lt-map-flying', this.runState === 'RUNNING');
      }
      if (this.routeLayerGroup) {
        if (this.remainingLine) {
          this.remainingLine.setStyle({ opacity: this.showFullRoute ? 0.95 : 0.0 });
        }
      }
      if (this.arrowLayerGroup) {
        if (this.showFullRoute) {
          if (!this.map.hasLayer(this.arrowLayerGroup)) this.map.addLayer(this.arrowLayerGroup);
        } else if (this.map.hasLayer(this.arrowLayerGroup)) {
          this.map.removeLayer(this.arrowLayerGroup);
        }
      }
      if (this.waypointLayerGroup) {
        if (this.showWaypoints) {
          if (!this.map.hasLayer(this.waypointLayerGroup)) this.map.addLayer(this.waypointLayerGroup);
        } else if (this.map.hasLayer(this.waypointLayerGroup)) {
          this.map.removeLayer(this.waypointLayerGroup);
        }
      }
      if (this.corridorLayerGroup) {
        if (this.showCorridor) {
          if (!this.map.hasLayer(this.corridorLayerGroup)) this.map.addLayer(this.corridorLayerGroup);
        } else if (this.map.hasLayer(this.corridorLayerGroup)) {
          this.map.removeLayer(this.corridorLayerGroup);
        }
      }
    }

    fitMapToRoute() {
      if (!this.map || !this.payload) return;
      const pts = this.waypoints.length >= 2
        ? this.waypoints.map((w) => [w.lat, w.lon])
        : [
            [this.payload.delivery.pickup.latitude, this.payload.delivery.pickup.longitude],
            [this.payload.delivery.destination.latitude, this.payload.delivery.destination.longitude],
          ];
      if (pts.length >= 2) {
        // Reserve extra bottom space so W2 & labels always clear the floating map legend,
        // and comfortable side padding so endpoint labels never clip at map edges.
        this.map.fitBounds(L.latLngBounds(pts), {
          paddingTopLeft: [76, 62],
          paddingBottomRight: [76, 122],
          maxZoom: 16,
        });
      }
    }

    interpolateAtDistance(distKm) {
      if (this.waypoints.length === 0) return { lat: 0, lon: 0, alt: 0, bearing: 0, segIdx: 0 };
      if (this.waypoints.length === 1 || this.totalDistanceKm <= 1e-9) {
        const w0 = this.waypoints[0];
        return { lat: w0.lat, lon: w0.lon, alt: w0.alt, bearing: 0, segIdx: 0 };
      }

      const d = Math.max(0.0, Math.min(distKm, this.totalDistanceKm));
      if (d >= this.totalDistanceKm - 1e-9) {
        const last = this.waypoints[this.waypoints.length - 1];
        const prev = this.waypoints[this.waypoints.length - 2];
        return {
          lat: last.lat, lon: last.lon, alt: last.alt,
          bearing: computeBearing(prev.lat, prev.lon, last.lat, last.lon),
          segIdx: this.waypoints.length - 2,
        };
      }

      let segIdx = 0;
      for (let i = 0; i < this.cumDistances.length - 1; i++) {
        if (d >= this.cumDistances[i] && d <= this.cumDistances[i + 1]) {
          segIdx = i;
          break;
        }
      }
      const segStart = this.cumDistances[segIdx];
      const segEnd = this.cumDistances[segIdx + 1];
      const t = (segEnd - segStart) > 1e-9 ? (d - segStart) / (segEnd - segStart) : 0.0;
      const wA = this.waypoints[segIdx];
      const wB = this.waypoints[segIdx + 1];
      return {
        lat: wA.lat + (wB.lat - wA.lat) * t,
        lon: wA.lon + (wB.lon - wA.lon) * t,
        alt: wA.alt + (wB.alt - wA.alt) * t,
        bearing: computeBearing(wA.lat, wA.lon, wB.lat, wB.lon),
        segIdx,
      };
    }

    // -------------------------------------------------------------------------
    // Controls (Single-loop requestAnimationFrame)
    // -------------------------------------------------------------------------

    start() {
      if (this.runState === 'UNAVAILABLE' || !this.payload || !this.payload.can_simulate) return;
      if (this.runState === 'RUNNING') return;
      if (this.runState === 'COMPLETED') {
        this.resetFlightStateVariables();
        this.resetAlerts();
        this.seedInitialSafetyAlerts(this.payload.weather || null);
      }
      this.hideBanner();
      this.runState = 'RUNNING';
      this.flightPhase = 'TAKEOFF';
      this._simHasStarted = true;
      this._wasRestarted = false;
      this.phaseTimerS = 0.0;
      this.addAlert('flight_start', 'SIMULATED', 'Takeoff initiated — ascending to safe cruise altitude.', 'ok');
      this.syncPhasePill();
      this.updateControlButtons();
      this.updateLayerVisibility();
      this.applyDroneVisualState(this.currentHeadingDeg, this.currentAltM, this.currentPitchDeg, this.currentBankDeg);
      this.startAnimationLoop();
    }

    pause() {
      if (this.runState !== 'RUNNING') return;
      this.stopAnimationLoop();
      this.runState = 'PAUSED';
      this.updateLayerVisibility();
      this.applyDroneVisualState(this.currentHeadingDeg, this.currentAltM, 0, 0);
      this.syncPhasePill();
      this.updateControlButtons();
      this.updateTelemetryDisplay(false);
    }

    resume() {
      if (this.runState !== 'PAUSED') return;
      this.runState = 'RUNNING';
      this.updateLayerVisibility();
      this.syncPhasePill();
      this.updateControlButtons();
      this.startAnimationLoop();
    }

    restart() {
      if (this.runState === 'UNAVAILABLE' || !this.payload || !this.payload.can_simulate) return;
      this.stopAnimationLoop();
      this.hideBanner();
      this.resetFlightStateVariables();
      this.resetAlerts();
      this.seedInitialSafetyAlerts(this.payload.weather || null);
      this.runState = 'IDLE';
      this.flightPhase = 'PRE-FLIGHT';
      this._simHasStarted = false;
      this._wasRestarted = true;
      const startPos = this.interpolateAtDistance(0.0);
      this.smoothHeadingDeg = startPos.bearing;
      this.updateMapPosition(startPos, startPos.lat, startPos.lon, startPos.bearing);
      this.updateLayerVisibility();
      this.fitMapToRoute();
      this.syncPhasePill();
      this.updateControlButtons();
      this.updateTelemetryDisplay(true);
      this.updateTimeline();
      this.updateWaypointStatuses();
    }

    triggerRouteDeviation() {
      if (!this.isDeveloper) return;
      const airborne = ['CRUISE', 'WAYPOINT NAVIGATION', 'APPROACHING DESTINATION'].includes(this.flightPhase);
      if (this.runState !== 'RUNNING' || !airborne || this.deviationActive) return;

      this.deviationActive = true;
      this.deviationElapsedS = 0.0;
      this.deviationOffsetM = 0.0;
      this.deviationTrail = [[this.currentLat, this.currentLon]];
      if (this.deviationLayerGroup) this.deviationLayerGroup.clearLayers();
      this.deviationLine = L.polyline(this.deviationTrail, {
        color: '#D58A27',
        weight: 3.5,
        dashArray: '6, 6',
        opacity: 0.95,
      }).addTo(this.deviationLayerGroup);

      this.addAlert(
        `dev_test_${Math.round(this.flightElapsedS)}`,
        'SIMULATED',
        'Developer test scenario started: injecting lateral route deviation.',
        'warning'
      );
      this.updateControlButtons();
    }

    startAnimationLoop() {
      this.stopAnimationLoop();
      this._lastFrameTs = null;

      const tick = (ts) => {
        if (this.runState !== 'RUNNING') {
          this._rafId = null;
          return;
        }
        if (this._lastFrameTs === null) this._lastFrameTs = ts;
        const dtReal = Math.min(0.1, Math.max(0.0, (ts - this._lastFrameTs) / 1000.0));
        this._lastFrameTs = ts;

        const dtPhase = dtReal * Math.max(1, Math.min(5, this.speedMultiplier * 0.65 + 0.35));
        this.flightElapsedS += dtReal * this.speedMultiplier;
        const prevSpeed = this.currentSpeedKmh;

        let pos = this.interpolateAtDistance(this.distanceTravelledKm);
        let drawLat = pos.lat;
        let drawLon = pos.lon;
        let drawBearing = pos.bearing;
        let phasePowerFactor = 1.0;

        if (this.flightPhase === 'TAKEOFF') {
          this.phaseTimerS += dtPhase;
          const u = Math.min(1.0, this.phaseTimerS / TAKEOFF_DUR_S);
          this.currentAltM = 10.0 * u;
          this.currentSpeedKmh = 0.0;
          phasePowerFactor = 1.45;
          if (u >= 1.0) {
            this.flightPhase = 'ASCENDING';
            this.phaseTimerS = 0.0;
          }
        } else if (this.flightPhase === 'ASCENDING') {
          this.phaseTimerS += dtPhase;
          const u = Math.min(1.0, this.phaseTimerS / ASCEND_DUR_S);
          const smooth = u * u * (3 - 2 * u);
          this.currentAltM = 10.0 + (this.targetCruiseAltM - 10.0) * smooth;
          this.currentSpeedKmh = this.cruiseSpeedKmh * 0.45 * smooth;
          const dKm = (this.currentSpeedKmh / 3600.0) * SIM_BASE_TIME_SCALE * this.speedMultiplier * dtReal;
          this.distanceTravelledKm = Math.min(this.totalDistanceKm * 0.15, this.distanceTravelledKm + dKm);
          pos = this.interpolateAtDistance(this.distanceTravelledKm);
          drawLat = pos.lat; drawLon = pos.lon; drawBearing = pos.bearing;
          phasePowerFactor = 1.55;
          if (u >= 1.0) {
            this.flightPhase = 'CRUISE';
            this.phaseTimerS = 0.0;
          }
        } else if (
          this.flightPhase === 'CRUISE' ||
          this.flightPhase === 'WAYPOINT NAVIGATION' ||
          this.flightPhase === 'APPROACHING DESTINATION'
        ) {
          const pct = this.totalDistanceKm > 0 ? this.distanceTravelledKm / this.totalDistanceKm : 0;

          // Smooth speed profile (ramp-up -> cruise -> slight turn modulation -> approach decel)
          let speedFactor = 1.0;
          if (pct < 0.08) {
            speedFactor = 0.45 + 0.55 * (pct / 0.08);
          } else if (pct > 0.82) {
            const decelU = Math.min(1.0, (pct - 0.82) / 0.18);
            speedFactor = 1.0 - 0.78 * (decelU * decelU * (3 - 2 * decelU));
          } else if (this.waypoints.length >= 3) {
            const nextWpDist = this.cumDistances[Math.min(pos.segIdx + 1, this.cumDistances.length - 1)];
            const distToWp = Math.abs(nextWpDist - this.distanceTravelledKm);
            if (distToWp < 0.25 && pos.segIdx + 1 < this.waypoints.length - 1) {
              speedFactor = 0.86;
            }
          }

          this.currentSpeedKmh = this.cruiseSpeedKmh * speedFactor;
          const dKm = (this.currentSpeedKmh / 3600.0) * SIM_BASE_TIME_SCALE * this.speedMultiplier * dtReal;
          this.distanceTravelledKm = Math.min(this.totalDistanceKm, this.distanceTravelledKm + dKm);
          pos = this.interpolateAtDistance(this.distanceTravelledKm);
          this.currentAltM = pos.alt;
          drawLat = pos.lat; drawLon = pos.lon; drawBearing = pos.bearing;
          phasePowerFactor = 1.0;

          const newPct = this.totalDistanceKm > 0 ? this.distanceTravelledKm / this.totalDistanceKm : 0;
          if (newPct >= 0.82) {
            this.flightPhase = 'APPROACHING DESTINATION';
          } else if (this.waypoints.length >= 3 && newPct >= 0.22) {
            this.flightPhase = 'WAYPOINT NAVIGATION';
          } else {
            this.flightPhase = 'CRUISE';
          }

          // Developer-only route deviation & return-to-route maneuver
          if (this.deviationActive) {
            this.deviationElapsedS += dtReal * Math.min(2.0, this.speedMultiplier * 0.5 + 0.5);
            const u = Math.min(1.0, this.deviationElapsedS / DEVIATION_DURATION_S);
            // Smooth bell curve: depart -> peak off-track -> return to corridor
            this.deviationOffsetM = DEVIATION_OFFSET_M * Math.sin(u * Math.PI);
            const perpBearing = (pos.bearing + 90.0) % 360.0;
            const [dLat, dLon] = offsetLatLon(pos.lat, pos.lon, perpBearing, this.deviationOffsetM);
            drawLat = dLat; drawLon = dLon;
            drawBearing = u < 0.5 ? (pos.bearing + 28.0) % 360.0 : (pos.bearing - 28.0 + 360.0) % 360.0;

            this.deviationTrail.push([drawLat, drawLon]);
            if (this.deviationLine) this.deviationLine.setLatLngs(this.deviationTrail);

            if (this.deviationOffsetM > DEVIATION_THRESHOLD_M && !this._alertKeys.has('dev_active')) {
              this.addAlert(
                'dev_active',
                'SIMULATED',
                `ROUTE DEVIATION DETECTED (${Math.round(this.deviationOffsetM)} m off planned corridor). Executing return-to-route correction.`,
                'danger'
              );
              this.showBanner(`⚠️ Route Deviation Detected (${Math.round(this.deviationOffsetM)} m) — Returning to corridor`, 'danger');
            }
            if (u >= 1.0) {
              this.deviationActive = false;
              this.deviationOffsetM = 0.0;
              this._alertKeys.delete('dev_active');
              this.addAlert(
                `dev_recovered_${Math.round(this.flightElapsedS)}`,
                'SIMULATED',
                'Returned to planned flight corridor (within safety tolerance).',
                'ok'
              );
              this.hideBanner();
              this.updateControlButtons();
            }
          }

          if (this.distanceTravelledKm >= this.totalDistanceKm - 1e-6) {
            this.distanceTravelledKm = this.totalDistanceKm;
            this.flightPhase = 'DESCENDING';
            this.phaseTimerS = 0.0;
            this.deviationActive = false;
            this.deviationOffsetM = 0.0;
          }
        } else if (this.flightPhase === 'DESCENDING') {
          this.phaseTimerS += dtPhase;
          const u = Math.min(1.0, this.phaseTimerS / DESCEND_DUR_S);
          const smooth = u * u * (3 - 2 * u);
          this.currentAltM = this.targetCruiseAltM * (1 - smooth) + 8.0 * smooth;
          this.currentSpeedKmh = this.cruiseSpeedKmh * 0.22 * (1 - smooth);
          pos = this.interpolateAtDistance(this.totalDistanceKm);
          drawLat = pos.lat; drawLon = pos.lon; drawBearing = pos.bearing;
          phasePowerFactor = 0.7;
          if (u >= 1.0) {
            this.flightPhase = 'LANDING';
            this.phaseTimerS = 0.0;
          }
        } else if (this.flightPhase === 'LANDING') {
          this.phaseTimerS += dtPhase;
          const u = Math.min(1.0, this.phaseTimerS / LAND_DUR_S);
          this.currentAltM = 8.0 * (1 - u);
          this.currentSpeedKmh = 0.0;
          pos = this.interpolateAtDistance(this.totalDistanceKm);
          drawLat = pos.lat; drawLon = pos.lon; drawBearing = pos.bearing;
          phasePowerFactor = 0.55;
          if (u >= 1.0) {
            // Complete ARRIVED ONLY after full landing touchdown!
            this.stopAnimationLoop();
            this.currentAltM = 0.0;
            this.currentSpeedKmh = 0.0;
            this.currentPitchDeg = 0.0;
            this.currentBankDeg = 0.0;
            this.runState = 'COMPLETED';
            this.flightPhase = 'ARRIVED';
            this.updateMapPosition(pos, drawLat, drawLon, drawBearing);
            this.updateLayerVisibility();
            this.addAlert('arrived', 'SIMULATED', 'Touchdown confirmed at destination. Real delivery record was NOT modified.', 'ok');
            this.showBanner('Simulation Completed — Drone landed at destination. Actual delivery record was NOT modified.', 'success');
            this.syncPhasePill();
            this.updateControlButtons();
            this.updateTelemetryDisplay(true);
            this.updateTimeline();
            this.updateWaypointStatuses();
            return;
          }
        }

        // Gradual battery simulation drain (strictly local, never modifies DB)
        const estFlightSecReal = this.totalDistanceKm > 0
          ? (this.totalDistanceKm / this.cruiseSpeedKmh) * 3600.0
          : 120.0;
        const drainRateWhPerSimSec = (this.routeEstEnergyWh / Math.max(30.0, estFlightSecReal)) * phasePowerFactor;
        const drainedWh = drainRateWhPerSimSec * dtReal * SIM_BASE_TIME_SCALE * this.speedMultiplier * 0.45;
        this.batteryWh = Math.max(0.0, this.batteryWh - drainedWh);
        this.batteryPct = Math.max(0.0, (this.batteryWh / this.batteryCapacityWh) * 100.0);

        if (this.batteryPct <= 30.0 && this.batteryPct > 15.0) {
          this.addAlert('low_batt', 'SIMULATED', `Low battery warning (${this.batteryPct.toFixed(1)}% remaining). Monitor endurance closely.`, 'warning');
        } else if (this.batteryPct <= 15.0) {
          this.addAlert('crit_batt', 'SIMULATED', `CRITICAL battery level (${this.batteryPct.toFixed(1)}% remaining). Immediate landing advised.`, 'danger');
        }

        // Simulated signal strength attenuation with distance from pickup + altitude bonus
        const linkBase = 99 - Math.min(34, this.distanceTravelledKm * 3.1);
        const altBonus = Math.min(5, this.currentAltM / 18.0);
        const devPenalty = this.deviationActive ? 14 : 0;
        this.signalPct = Math.max(32, Math.min(100, Math.round(linkBase + altBonus - devPenalty)));
        if (this.signalPct < 55) {
          this.addAlert('weak_sig', 'SIMULATED', `Signal attenuation warning (${this.signalPct}% link quality).`, 'warning');
        }

        // Smooth bearing transition + dynamic 3D pitch & bank tilt
        if (this.smoothHeadingDeg === null) this.smoothHeadingDeg = drawBearing;
        const turnDelta = shortestAngleDelta(this.smoothHeadingDeg, drawBearing);
        const turnRate = Math.min(1.0, dtReal * (4.8 + this.speedMultiplier * 0.9));
        this.smoothHeadingDeg = (this.smoothHeadingDeg + turnDelta * turnRate + 360.0) % 360.0;

        // Compute target pitch (forward tilt on accel/cruise, nose-up on decel/approach)
        let targetPitch = 0.0;
        if (this.flightPhase === 'ASCENDING') targetPitch = 10.0;
        else if (this.flightPhase === 'CRUISE' || this.flightPhase === 'WAYPOINT NAVIGATION') targetPitch = 13.0;
        else if (this.flightPhase === 'APPROACHING DESTINATION') targetPitch = -7.0;
        else if (this.flightPhase === 'DESCENDING') targetPitch = -4.0;
        if (this.currentSpeedKmh > prevSpeed + 0.1) targetPitch = Math.min(17.0, targetPitch + 2.5);
        this.currentPitchDeg += (targetPitch - this.currentPitchDeg) * Math.min(1.0, dtReal * 6.0);

        // Compute target bank roll proportional to heading turn delta
        const targetBank = Math.max(-18.0, Math.min(18.0, turnDelta * 0.42));
        this.currentBankDeg += (targetBank - this.currentBankDeg) * Math.min(1.0, dtReal * 7.0);

        this.activeSegIdx = pos.segIdx;
        this.updateMapPosition(pos, drawLat, drawLon, this.smoothHeadingDeg);

        if (ts - this._lastUiUpdateTs >= 80) {
          this.syncPhasePill();
          this.updateControlButtons();
          this.updateTelemetryDisplay(false);
          this.updateTimeline();
          this.updateWaypointStatuses();
          this._lastUiUpdateTs = ts;
        }

        this._rafId = window.requestAnimationFrame(tick);
      };

      this._rafId = window.requestAnimationFrame(tick);
    }

    stopAnimationLoop() {
      if (this._rafId !== null) {
        window.cancelAnimationFrame(this._rafId);
        this._rafId = null;
      }
      this._lastFrameTs = null;
    }

    updateMapPosition(routePos, drawLat, drawLon, drawBearing) {
      const lat = drawLat != null ? drawLat : routePos.lat;
      const lon = drawLon != null ? drawLon : routePos.lon;
      const bearing = drawBearing != null ? drawBearing : routePos.bearing;

      this.currentLat = lat;
      this.currentLon = lon;
      this.currentHeadingDeg = bearing;

      if (this.droneMarker) {
        this.droneMarker.setLatLng([lat, lon]);
        this.applyDroneVisualState(bearing, this.currentAltM, this.currentPitchDeg, this.currentBankDeg);
      }

      if (this.waypoints.length >= 2 && this.completedLine && this.remainingLine) {
        const completedPts = [];
        for (let i = 0; i <= routePos.segIdx; i++) {
          completedPts.push([this.waypoints[i].lat, this.waypoints[i].lon]);
        }
        completedPts.push([routePos.lat, routePos.lon]);

        const remainingPts = [[routePos.lat, routePos.lon]];
        for (let i = routePos.segIdx + 1; i < this.waypoints.length; i++) {
          remainingPts.push([this.waypoints[i].lat, this.waypoints[i].lon]);
        }
        if (this.completedGlow) this.completedGlow.setLatLngs(completedPts);
        if (this.completedCasing) this.completedCasing.setLatLngs(completedPts);
        this.completedLine.setLatLngs(completedPts);
        this.remainingLine.setLatLngs(remainingPts);
      }

      if (this.followDrone && this.map && this.runState === 'RUNNING') {
        this.map.panTo([lat, lon], { animate: false });
      }
    }

    // -------------------------------------------------------------------------
    // UI Updaters
    // -------------------------------------------------------------------------

    syncPhasePill() {
      const phaseLabels = {
        'PRE-FLIGHT': ['Ready for pre-flight checks and takeoff.', ''],
        'TAKEOFF': ['Vertical liftoff from pickup pad (0 → 10 m AGL).', 'is-flying'],
        'ASCENDING': ['Climbing to safe corridor cruise altitude.', 'is-flying'],
        'CRUISE': ['Cruising along planned corridor at nominal speed.', 'is-flying'],
        'WAYPOINT NAVIGATION': ['Navigating ordered intermediate route waypoints.', 'is-flying'],
        'APPROACHING DESTINATION': ['Decelerating smoothly for destination approach.', 'is-flying'],
        'DESCENDING': ['Vertical descent toward landing pad.', 'is-caution'],
        'LANDING': ['Final touchdown sequence (8 → 0 m AGL).', 'is-caution'],
        'ARRIVED': ['Touchdown complete — Simulated delivery arrived.', 'is-complete'],
        'UNAVAILABLE': ['No drone assignment or valid saved route.', 'is-unavailable'],
      };
      const [desc, cls] = phaseLabels[this.flightPhase] || ['', ''];

      // Determine assignment label strictly separate from flight simulation phase
      let assignmentLabel = 'UNASSIGNED';
      if (this.payload && this.payload.assignment && this.payload.drone) {
        assignmentLabel = 'DRONE ASSIGNED';
      } else if (this.payload && this.payload.delivery && this.payload.delivery.status) {
        assignmentLabel = String(this.payload.delivery.status).replace(/_/g, ' ').toUpperCase();
      }

      // Topbar pill rules:
      // - Before simulation starts (initial load): show delivery assignment status (e.g. DRONE ASSIGNED)
      // - When restarted: show PRE-FLIGHT
      // - When running: show live simulation phase (e.g. TAKEOFF, CRUISE, APPROACHING, LANDING)
      // - When paused: show PAUSED
      // - When completed/arrived: show LANDED
      let pillText = assignmentLabel;
      let pillClass = 'sim-phase-pill';
      if (this.runState === 'UNAVAILABLE') {
        pillText = 'UNAVAILABLE';
        pillClass += ' is-unavailable';
      } else if (this.runState === 'PAUSED') {
        pillText = 'PAUSED';
        pillClass += ' is-caution';
      } else if (this.runState === 'COMPLETED' || this.flightPhase === 'ARRIVED') {
        pillText = 'LANDED';
        pillClass += ' is-complete';
      } else if (this.runState === 'RUNNING') {
        pillText = this.flightPhase === 'APPROACHING DESTINATION' ? 'APPROACHING' : this.flightPhase;
        if (cls) pillClass += ` ${cls}`;
      } else if (this._wasRestarted) {
        pillText = 'PRE-FLIGHT';
      } else {
        pillText = assignmentLabel;
        pillClass += this.payload && this.payload.assignment ? ' is-assignment' : ' is-unavailable';
      }

      if (this.elPhasePill) this.elPhasePill.className = pillClass;
      if (this.elPhasePillText) this.elPhasePillText.textContent = pillText;
      if (this.elPhaseChip) this.elPhaseChip.textContent = this.runState === 'PAUSED' ? 'PAUSED' : (this.flightPhase === 'ARRIVED' ? 'LANDED' : this.flightPhase);
      if (this.elPhaseDesc) this.elPhaseDesc.textContent = desc;
    }

    updateControlButtons() {
      const canSim = this.runState !== 'UNAVAILABLE';
      if (this.btnStart) {
        this.btnStart.disabled = !canSim;
        this.btnStart.style.display = this.runState === 'IDLE' || this.runState === 'UNAVAILABLE' ? 'inline-flex' : 'none';
      }
      if (this.btnPause) {
        this.btnPause.disabled = this.runState !== 'RUNNING';
        this.btnPause.style.display = this.runState === 'RUNNING' ? 'inline-flex' : 'none';
      }
      if (this.btnResume) {
        this.btnResume.disabled = this.runState !== 'PAUSED';
        this.btnResume.style.display = this.runState === 'PAUSED' ? 'inline-flex' : 'none';
      }
      if (this.btnRestart) {
        this.btnRestart.disabled = !canSim;
      }
      if (this.elCompletedBadge) {
        this.elCompletedBadge.style.display = this.runState === 'COMPLETED' ? 'inline-flex' : 'none';
      }
      if (this.btnDeviation) {
        const airborne = ['CRUISE', 'WAYPOINT NAVIGATION', 'APPROACHING DESTINATION'].includes(this.flightPhase);
        this.btnDeviation.disabled = !(this.isDeveloper && this.runState === 'RUNNING' && airborne && !this.deviationActive);
      }
      if (this.elStartBattSlider) {
        this.elStartBattSlider.disabled = (this.runState === 'RUNNING' || this.runState === 'PAUSED');
      }
    }

    updateTelemetryDisplay(force) {
      if (!this.payload) return;
      const del = this.payload.delivery;
      const drone = this.payload.drone;
      const asgn = this.payload.assignment;
      const route = this.payload.route;

      const remainingKm = Math.max(0.0, this.totalDistanceKm - this.distanceTravelledKm);
      const horizPct = this.totalDistanceKm > 0.001
        ? Math.min(100.0, (this.distanceTravelledKm / this.totalDistanceKm) * 100.0)
        : 0.0;
      const progressPct = this.flightPhase === 'ARRIVED' ? 100.0 : Math.min(99.5, horizPct);

      const etaRealSec = this.cruiseSpeedKmh > 0 ? (remainingKm / this.cruiseSpeedKmh) * 3600.0 : 0.0;
      const etaText = this.flightPhase === 'ARRIVED'
        ? '00:00 (Arrived)'
        : (this.totalDistanceKm > 0.001 ? formatDuration(etaRealSec) : '--:--');

      // Endurance estimate based on simulated battery % and route energy ratio
      const enduranceMin = this.totalDistanceKm > 0.001 && this.routeEstEnergyWh > 0
        ? ((this.batteryWh / (this.routeEstEnergyWh / ((this.totalDistanceKm / this.cruiseSpeedKmh) * 60.0))))
        : 0;

      // Hero tiles
      if (this.elHeroAlt) this.elHeroAlt.textContent = `${this.currentAltM.toFixed(0)} m`;
      if (this.elHeroSpeed) this.elHeroSpeed.textContent = `${this.currentSpeedKmh.toFixed(0)} km/h`;
      if (this.elHeroEta) this.elHeroEta.textContent = this.flightPhase === 'ARRIVED' ? '00:00' : (this.totalDistanceKm > 0.001 ? formatDuration(etaRealSec) : '--:--');
      if (this.elHeroBatt) this.elHeroBatt.textContent = `${this.batteryPct.toFixed(0)}%`;

      // Progress strip
      if (this.elProgressFill) this.elProgressFill.style.width = `${progressPct.toFixed(1)}%`;
      if (this.elProgressLabel) this.elProgressLabel.textContent = `${progressPct.toFixed(1)}%`;
      if (this.elDistSummary) {
        this.elDistSummary.textContent =
          `${this.distanceTravelledKm.toFixed(2)} km flown • ${remainingKm.toFixed(2)} km left • ${this.totalDistanceKm.toFixed(2)} km total`;
      }

      // Battery meter
      if (this.elBattFill) {
        this.elBattFill.style.width = `${this.batteryPct.toFixed(1)}%`;
        this.elBattFill.classList.toggle('is-low', this.batteryPct <= 30 && this.batteryPct > 15);
        this.elBattFill.classList.toggle('is-critical', this.batteryPct <= 15);
      }
      if (this.elBattPct) this.elBattPct.textContent = `${this.batteryPct.toFixed(1)}%`;
      if (this.elBattWh) this.elBattWh.textContent = `${this.batteryWh.toFixed(0)} / ${this.batteryCapacityWh.toFixed(0)} Wh`;
      if (this.elBattEndurance) this.elBattEndurance.textContent = `Est. endurance: ${formatDuration(enduranceMin * 60)}`;

      if (force) {
        if (this.elDeliveryId) this.elDeliveryId.textContent = `#${del.id} (${del.reference})`;
        if (this.elDrone) this.elDrone.textContent = drone ? `${drone.drone_code} — ${drone.model_name}` : 'Unassigned';
        if (this.elOperator) this.elOperator.textContent = asgn ? asgn.operator_name : 'Unassigned';
        if (this.elPickup) this.elPickup.textContent = del.pickup.label;
        if (this.elDestination) this.elDestination.textContent = del.destination.label;
        if (this.elDbStatus) {
          this.elDbStatus.textContent = del.status;
          this.elDbStatus.className = `badge badge-${String(del.status).toLowerCase()}`;
        }
        if (this.elRouteMeta) {
          this.elRouteMeta.textContent = route
            ? `${route.waypoint_count} points • ${route.algorithm_name}`
            : 'No saved route';
        }
        if (this.elRegionBadge) {
          this.elRegionBadge.textContent = this.payload.region_label || 'Visakhapatnam, Andhra Pradesh';
        }
      }

      // Waypoint current -> next
      const curWp = this.waypoints[this.activeSegIdx];
      const nextWp = this.waypoints[Math.min(this.activeSegIdx + 1, Math.max(0, this.waypoints.length - 1))];
      const wpNavText = this.waypoints.length >= 2
        ? (this.flightPhase === 'ARRIVED' ? `${nextWp.label} (Arrived)` : `${curWp.label} → ${nextWp.label}`)
        : '--';

      if (this.elLatLon) this.elLatLon.textContent = `${this.currentLat.toFixed(6)}, ${this.currentLon.toFixed(6)}`;
      if (this.elAltTarget) this.elAltTarget.textContent = `${this.currentAltM.toFixed(1)} m / ${this.targetCruiseAltM.toFixed(0)} m`;
      if (this.elSpeedCruise) this.elSpeedCruise.textContent = `${this.currentSpeedKmh.toFixed(1)} / ${this.cruiseSpeedKmh.toFixed(0)} km/h (${this.speedMultiplier}x)`;
      if (this.elCurrNextWp) this.elCurrNextWp.textContent = wpNavText;
      if (this.elHeading) this.elHeading.textContent = `${this.currentHeadingDeg.toFixed(1)}°`;
      if (this.elDistTravelled) this.elDistTravelled.textContent = `${this.distanceTravelledKm.toFixed(3)} km`;
      if (this.elDistRemaining) this.elDistRemaining.textContent = `${remainingKm.toFixed(3)} km`;
      if (this.elEta) this.elEta.textContent = etaText;
      if (this.elDuration) this.elDuration.textContent = formatDuration(this.flightElapsedS);
      if (this.elSignal) this.elSignal.textContent = `${this.signalPct}% (SIM)`;
      if (this.elLastUpdated) this.elLastUpdated.textContent = formatTimestamp(new Date());
    }

    renderWaypointList() {
      if (!this.elWpList) return;
      if (this.elWpCountBadge) this.elWpCountBadge.textContent = `${this.waypoints.length} waypoints`;

      if (!this.waypoints.length) {
        this.elWpList.innerHTML = '<div style="font-size:0.76rem;color:#806775;padding:6px;">No saved RouteWaypoint records found for this delivery.</div>';
        return;
      }

      this.elWpList.innerHTML = this.waypoints.map((wp) => {
        const roleTag = wp.idx === 0 ? 'Pickup' : (wp.idx === this.waypoints.length - 1 ? 'Destination' : `Waypoint ${wp.idx}`);
        return (
          `<button type="button" class="lt-wp-item" data-wp-row-idx="${wp.idx}">` +
          `  <span class="lt-wp-left">` +
          `    <span class="lt-wp-code">${wp.label}</span>` +
          `    <span>` +
          `      <div class="lt-wp-coords" style="font-family:inherit;">${escapeHtml(wp.name)}</div>` +
          `      <div class="lt-wp-sub">${wp.lat.toFixed(5)}, ${wp.lon.toFixed(5)} • ${roleTag} • ${wp.alt.toFixed(0)} m AGL</div>` +
          `    </span>` +
          `  </span>` +
          `  <span class="lt-wp-status" data-wp-status-idx="${wp.idx}">Upcoming</span>` +
          `</button>`
        );
      }).join('');

      this.elWpList.querySelectorAll('.lt-wp-item').forEach((btn) => {
        btn.addEventListener('click', () => {
          const idx = parseInt(btn.getAttribute('data-wp-row-idx'), 10);
          const wp = this.waypoints[idx];
          const marker = this.waypointMarkers[idx];
          if (this.map && wp) {
            this.map.setView([wp.lat, wp.lon], Math.max(this.map.getZoom(), 14), { animate: true });
            if (marker && this.showWaypoints) marker.openPopup();
          }
        });
      });
    }

    updateWaypointStatuses() {
      if (!this.waypoints.length) return;
      const reachedIdx = this.flightPhase === 'ARRIVED'
        ? this.waypoints.length
        : this.waypoints.filter((_, idx) => idx === 0 && this.runState !== 'IDLE' || (idx > 0 && this.distanceTravelledKm >= this.cumDistances[idx] - 1e-4)).length;

      this.waypoints.forEach((wp) => {
        const isDone = this.flightPhase === 'ARRIVED' || wp.idx < reachedIdx;
        const isCurrent = this.flightPhase !== 'ARRIVED' && wp.idx === Math.min(reachedIdx, this.waypoints.length - 1);
        const isNext = this.flightPhase !== 'ARRIVED' && wp.idx === Math.min(reachedIdx + 1, this.waypoints.length - 1) && wp.idx !== Math.min(reachedIdx, this.waypoints.length - 1);

        const row = this.elWpList ? this.elWpList.querySelector(`[data-wp-row-idx="${wp.idx}"]`) : null;
        const badge = this.elWpList ? this.elWpList.querySelector(`[data-wp-status-idx="${wp.idx}"]`) : null;
        if (row) {
          row.classList.toggle('is-done', isDone);
          row.classList.toggle('is-current', isCurrent);
          row.classList.toggle('is-next', isNext);
        }
        if (badge) {
          badge.textContent = isDone ? 'Arrived' : (isCurrent ? 'Current' : (isNext ? 'Next' : 'Upcoming'));
        }

        const marker = this.waypointMarkers[wp.idx];
        const dotEl = marker && marker.getElement() ? marker.getElement().querySelector('.lt-wp-dot') : null;
        if (dotEl) {
          dotEl.classList.toggle('is-done', isDone);
          dotEl.classList.toggle('is-current', isCurrent);
          dotEl.classList.toggle('is-next', isNext);
        }
        const tip = marker && typeof marker.getTooltip === 'function' ? marker.getTooltip() : null;
        const tipEl = tip && typeof tip.getElement === 'function' ? tip.getElement() : null;
        if (tipEl) {
          tipEl.classList.toggle('is-done', isDone);
          tipEl.classList.toggle('is-current', isCurrent);
          tipEl.classList.toggle('is-next', isNext);
        }
      });
    }

    renderWeatherPanel(weather) {
      if (!weather) {
        if (this.elWeatherSource) this.elWeatherSource.textContent = 'Unavailable';
        return;
      }
      if (this.elWeatherSafety) {
        const st = String(weather.safety_status || 'SAFE').toLowerCase();
        this.elWeatherSafety.className = `lt-safety-pill ${st}`;
        this.elWeatherSafety.textContent = weather.safety_status || 'SAFE';
      }
      if (this.elWeatherSource) this.elWeatherSource.textContent = weather.source_label || 'SIMULATED';
      if (this.elWeatherSummary) this.elWeatherSummary.textContent = weather.summary || '--';
      if (this.elWeatherWind) {
        this.elWeatherWind.textContent = `${weather.wind_speed_mps} m/s (${weather.wind_speed_kmh} km/h)`;
      }
      if (this.elWeatherWindDir) {
        this.elWeatherWindDir.textContent = weather.wind_direction ? String(weather.wind_direction) : 'Not recorded (SIM)';
      }
      if (this.elWeatherVis) this.elWeatherVis.textContent = `${weather.visibility_km} km`;
      if (this.elWeatherPrecip) this.elWeatherPrecip.textContent = `${weather.precipitation_mmh} mm/h`;
    }

    seedInitialSafetyAlerts(weather) {
      if (!weather) return;
      if (weather.safety_status === 'HAZARD') {
        this.addAlert(
          'wx_hazard',
          weather.has_saved_snapshot ? 'WEATHER SNAPSHOT' : 'SIMULATED',
          `Weather hazard threshold exceeded (wind ${weather.wind_speed_mps} m/s, vis ${weather.visibility_km} km).`,
          'danger'
        );
      } else if (weather.safety_status === 'CAUTION') {
        this.addAlert(
          'wx_caution',
          weather.has_saved_snapshot ? 'WEATHER SNAPSHOT' : 'SIMULATED',
          `Weather caution: elevated wind or reduced visibility (${weather.wind_speed_mps} m/s).`,
          'warning'
        );
      } else {
        this.addAlert(
          'wx_safe',
          weather.has_saved_snapshot ? 'WEATHER SNAPSHOT' : 'SIMULATED',
          weather.has_saved_snapshot
            ? 'Saved weather snapshot within nominal drone safety thresholds.'
            : 'No live weather observation stored — using simulation baseline (within safety limits).',
          'ok'
        );
      }

      if (this.batteryPct <= 30) {
        this.addAlert('low_batt_init', 'SIMULATED', `Starting battery is low (${this.batteryPct.toFixed(0)}%).`, 'warning');
      }
    }

    resetAlerts() {
      this.alerts = [];
      this._alertKeys.clear();
      if (this.elAlertFeed) this.elAlertFeed.innerHTML = '';
    }

    addAlert(key, sourceTag, message, tone) {
      if (this._alertKeys.has(key)) return;
      this._alertKeys.add(key);
      this.alerts.unshift({ sourceTag, message, tone, time: formatTimestamp(new Date()) });
      if (!this.elAlertFeed) return;
      const cls = tone === 'danger' ? 'is-danger' : (tone === 'warning' ? 'is-warning' : (tone === 'ok' ? 'is-ok' : ''));
      this.elAlertFeed.innerHTML = this.alerts.slice(0, 8).map((a) => (
        `<div class="lt-alert-item ${cls}">` +
        `  <span class="lt-alert-tag">[${escapeHtml(a.sourceTag)}]</span>` +
        `  <span>${escapeHtml(a.message)}</span>` +
        `  <div style="font-size:0.64rem;color:#806775;margin-top:2px;">${a.time}</div>` +
        `</div>`
      )).join('');
    }

    updateTimeline() {
      if (!this.stageEls.length || !this.payload) return;
      const hasAssignment = Boolean(this.payload.assignment && this.payload.drone);
      // 10 stages (0..9):
      // 0: Booking confirmed | 1: Drone assigned | 2: Pre-flight checks
      // 3: Takeoff | 4: Ascending | 5: Cruise | 6: Waypoint navigation
      // 7: Destination approach | 8: Landing | 9: Simulated arrival
      const map = {
        'PRE-FLIGHT': 2,
        'TAKEOFF': 3,
        'ASCENDING': 4,
        'CRUISE': 5,
        'WAYPOINT NAVIGATION': 6,
        'APPROACHING DESTINATION': 7,
        'DESCENDING': 8,
        'LANDING': 8,
        'ARRIVED': 10, // All 10 done!
      };
      const curIdx = !hasAssignment ? 1 : (map[this.flightPhase] != null ? map[this.flightPhase] : 0);

      this.stageEls.forEach((el, idx) => {
        el.classList.remove('is-done', 'is-current');
        if (idx < curIdx) el.classList.add('is-done');
        else if (idx === curIdx) el.classList.add('is-current');
      });
    }

    renderEmptyState(message) {
      this.payload = null;
      this.waypoints = [];
      this.totalDistanceKm = 0.0;
      this.runState = 'UNAVAILABLE';
      this.flightPhase = 'UNAVAILABLE';
      this.clearAllLayers();
      this.showBanner(message, 'warning');
      this.syncPhasePill();
      this.updateControlButtons();
      this.stageEls.forEach((el) => el.classList.remove('is-done', 'is-current'));
    }

    highlightTableRow(deliveryId) {
      document.querySelectorAll('tr[data-delivery-row-id]').forEach((row) => {
        row.classList.toggle('lt-row-selected', parseInt(row.getAttribute('data-delivery-row-id'), 10) === deliveryId);
      });
    }

    showBanner(message, tone) {
      if (!this.elBanner) return;
      this.elBanner.textContent = message;
      this.elBanner.className = 'live-map-banner';
      if (tone === 'success') this.elBanner.classList.add('is-success');
      if (tone === 'warning') this.elBanner.classList.add('is-warning');
      if (tone === 'danger') this.elBanner.classList.add('is-danger');
      this.elBanner.style.display = 'block';
    }

    hideBanner() {
      if (this.elBanner) this.elBanner.style.display = 'none';
    }
  }

  window.LiveDeliveryTracker = LiveDeliveryTracker;
})();
