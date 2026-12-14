'use strict';
// ============================================================================
// city3d.worker.js — the entire 3D city backdrop, running OFF the main thread.
// A tiny DOM/window shim lets the (otherwise unmodified) backdrop code run in a
// DedicatedWorker with an OffscreenCanvas. Everything the code used to read from
// the page (innerWidth, devicePixelRatio, getComputedStyle('--dread'),
// document.body.classList('night'), window.__boardGeo, document.hidden) is fed
// in from the main thread via postMessage. See initCityWorker() in the page.
// ============================================================================
var __env = { w: 300, h: 300, dpr: 1, night: 0, dread: 0, boardGeo: null, hidden: false, bloom: true, fps: 30 };
var __canvas = null;
self.window = self;
Object.defineProperty(self, 'innerWidth',       { get: function () { return __env.w; } });
Object.defineProperty(self, 'innerHeight',      { get: function () { return __env.h; } });
Object.defineProperty(self, 'devicePixelRatio', { get: function () { return __env.dpr; } });
Object.defineProperty(self, '__boardGeo', { configurable: true,
  get: function () { return __env.boardGeo; }, set: function (v) { __env.boardGeo = v; } });
self.getComputedStyle = function () {
  return { getPropertyValue: function (n) { return (n === '--dread') ? String(__env.dread) : ''; } };
};
// No reduced-motion query in a worker — default to full motion (matches:false).
self.matchMedia = function (q) {
  return { matches: false, media: q, onchange: null,
           addEventListener: function () {}, removeEventListener: function () {},
           addListener: function () {}, removeListener: function () {} };
};
if (typeof self.localStorage === 'undefined') {
  self.localStorage = { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} };
}
var __nightCL = { contains: function (c) { return c === 'night' ? !!__env.night : false; },
                  add: function () {}, remove: function () {}, toggle: function () {} };
self.document = {
  getElementById: function (id) { return id === 'city' ? __canvas : null; },
  createElement: function (tag) {
    if (String(tag).toLowerCase() === 'canvas') { var c = new OffscreenCanvas(1, 1); try { c.style = {}; } catch (e) {} return c; }
    return { style: {}, getContext: function () { return null; } };
  },
  documentElement: {},
  body: { classList: __nightCL }
};
Object.defineProperty(self.document, 'hidden', { get: function () { return __env.hidden; } });
if (typeof requestAnimationFrame === 'undefined') {   // Chrome workers have it; polyfill just in case
  self.requestAnimationFrame = function (cb) { return setTimeout(function () { cb(performance.now()); }, 1000 / 60); };
  self.cancelAnimationFrame = function (id) { clearTimeout(id); };
}
// Forward + buffer worker console.error + uncaught errors for debugging from the main thread.
var __logs = [];
(function () {
  var _ce = (self.console && self.console.error) ? self.console.error.bind(self.console) : function () {};
  self.console = self.console || {};
  self.console.error = function () {
    var text = Array.prototype.map.call(arguments, function (a) { return (a && a.stack) || String(a); }).join(' ');
    __logs.push({ level: 'error', text: text });
    try { self.postMessage({ type: 'log', level: 'error', text: text }); } catch (e) {}
    _ce.apply(null, arguments);
  };
  self.onerror = function (msg, src, line, col, err) {
    var text = String((err && err.stack) || msg) + ' @' + line + ':' + col;
    __logs.push({ level: 'uncaught', text: text });
    try { self.postMessage({ type: 'log', level: 'uncaught', text: text }); } catch (e) {}
  };
})();
importScripts('/assets/three.min.js');

// ==== 3D CITY BACKDROP (assembled from five subsystem modules + shell) ====
// ============================================================================
// Subsystem [1] — buildCityPlan(ctx) + buildGround(ctx)
// ----------------------------------------------------------------------------
// City layout data (blocks, avenues, highway ring, river + bridges, parks,
// districts, lots, landmark spots, plaza) and the single painted ground plane
// whose 2048-px canvas texture is drawn FROM that plan.
//
// NOTE ON THE CTX CONTRACT (the design brief path was not delivered to this
// agent, so the contract below is defensive and documented — every field is
// optional and has a sane fallback):
//
//   ctx.THREE        three.js module (r159). Falls back to global THREE.
//   ctx.scene        THREE.Scene — ground mesh is added if present.
//   ctx.renderer     used only to query max anisotropy (optional).
//   ctx.seed         integer seed for the deterministic RNG (default 20260720).
//   ctx.rng          () => [0,1) — used instead of the internal RNG if given.
//   ctx.worldSize    ground extent in world units (default 2000, plane is
//                    worldSize x worldSize centred on the origin, y = 0).
//   ctx.world        shared bag; buildCityPlan stores ctx.world.plan and
//                    buildGround stores ctx.world.ground = { mesh, texture }.
//
// Everything here is function definitions ONLY — no top-level execution.
// r159 notes honoured: texture.colorSpace = THREE.SRGBColorSpace (sRGBEncoding
// is gone), geometry.rotateX for the plane lie-down, CanvasTexture marked
// needsUpdate. The whole ground is ONE mesh / ONE draw call.
//
// World axes: ground lies in the XZ plane. Canvas u = world x, canvas v =
// world z (so north = -z is the top of the texture). Sun is low in the
// west-south-west (golden hour); baked shadows streak east-north-east.
// ============================================================================

// ---------------------------------------------------------------------------
// RNG — deterministic mulberry32 so the plan and the painted ground agree
// across runs and across subsystems that re-derive from the same seed.
// ---------------------------------------------------------------------------
function _cityMulberry32(seed) {
  var a = seed >>> 0;
  return function () {
    a |= 0;
    a = (a + 0x6d2b79f5) | 0;
    var t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

function _cityRng(ctx, salt) {
  if (ctx && typeof ctx.rng === 'function') return ctx.rng;
  var seed = (ctx && ctx.seed) ? ctx.seed : 20260720;
  return _cityMulberry32((seed ^ (salt || 0)) >>> 0);
}

function _clamp(v, lo, hi) { return v < lo ? lo : (v > hi ? hi : v); }

// ---------------------------------------------------------------------------
// River analytic centreline: mostly north-south, meandering, on the east side
// of downtown. Returns { x, w } for a given z. Kept analytic so any subsystem
// (boats, bridges, riverside props) can re-derive the exact same course.
// ---------------------------------------------------------------------------
function _riverXW(z) {
  var x = 330 +
    150 * Math.sin(z * 0.0038 + 1.2) +
    70 * Math.sin(z * 0.0013 - 0.6) +
    22 * Math.sin(z * 0.0092);
  var w = 80 + 18 * Math.sin(z * 0.0021 + 0.5);
  return { x: x, w: w };
}

// Shoreline: the z of the coast at a given x (ocean is everything to the south,
// z < this). Gently wavy so the coast isn't a ruled line. Shared by the building
// placement (drops sea lots) and the environs subsystem (lays the water).
function _oceanShoreZ(plan, x) {
  var o = (plan && plan.ocean) || { shoreZ0: -1140, amp: 110, freq: 0.0018, phase: 0.4, beachW: 95 };
  return o.shoreZ0 + o.amp * Math.sin(x * o.freq + o.phase);
}
// North edge of the sandy beach: everything north of this is city, the strip
// between here and the waterline is beach, south of the waterline is sea.
function _beachTopZ(plan, x) {
  var o = (plan && plan.ocean) || {};
  return _oceanShoreZ(plan, x) + (o.beachW || 95);
}

// ---------------------------------------------------------------------------
// One axis of the street grid. Returns sorted line records { pos, avenue,
// width }. A guaranteed avenue sits at pos 0 (the two central avenues form
// the main crossroads). Spacing wobbles so the grid reads as grown-not-CAD.
// ---------------------------------------------------------------------------
function _axisRoadLines(rand, extent, avenueWidth, streetWidth) {
  var lines = [{ pos: 0, avenue: true, width: avenueWidth }];
  var dir, p, n;
  for (dir = -1; dir <= 1; dir += 2) {
    p = 0; n = 0;
    for (;;) {
      n += 1;
      p += 100 + rand() * 58;
      if (p > extent) break;
      var isAve = (n % 3 === 0);
      lines.push({
        pos: dir * p,
        avenue: isAve,
        width: isAve ? avenueWidth : streetWidth
      });
    }
  }
  lines.sort(function (a, b) { return a.pos - b.pos; });
  return lines;
}

// ---------------------------------------------------------------------------
// Subdivide one block into lots. Returns lot rects { x, z, w, d, district,
// height, landmark } (x,z = min corner; w along x; d along z).
// ---------------------------------------------------------------------------
function _subdivideBlock(rand, b, district, rCenter) {
  var nx = 1, nz = 1;
  if (district === 'downtown') {
    nx = rand() < 0.45 ? 2 : 1;
    nz = rand() < 0.45 ? 2 : 1;
  } else if (district === 'midtown' || district === 'commercial') {
    nx = 1 + ((rand() * 2) | 0);
    nz = 1 + ((rand() * 2) | 0);
  } else if (district === 'residential') {
    nx = 2 + ((rand() * 2) | 0);
    nz = 2 + ((rand() * 2) | 0);
  } else { // industrial
    nx = rand() < 0.3 ? 2 : 1;
    nz = rand() < 0.3 ? 2 : 1;
  }
  if (b.w < 46) nx = 1;
  if (b.d < 46) nz = 1;

  var inset = 4;   // sidewalk ring
  var gap = 2.5;   // gap between lots
  var iw = b.w - inset * 2, id = b.d - inset * 2;
  if (iw < 12 || id < 12) return [];
  var lw = (iw - gap * (nx - 1)) / nx;
  var ld = (id - gap * (nz - 1)) / nz;
  var lots = [];
  var falloff = _clamp(1 - rCenter / 950, 0.25, 1);
  for (var i = 0; i < nx; i++) {
    for (var j = 0; j < nz; j++) {
      var h;
      if (district === 'downtown')       h = (90 + rand() * 140) * falloff + 30;
      else if (district === 'midtown')   h = (40 + rand() * 70) * falloff + 12;
      else if (district === 'commercial')h = (30 + rand() * 55) * falloff + 10;
      else if (district === 'industrial')h = 12 + rand() * 16;
      else                               h = 9 + rand() * 18;
      lots.push({
        x: b.x + inset + i * (lw + gap),
        z: b.z + inset + j * (ld + gap),
        w: lw, d: ld,
        district: district,
        height: Math.round(h),
        landmark: false
      });
    }
  }
  return lots;
}

// ---------------------------------------------------------------------------
// buildCityPlan(ctx) — the whole layout, as data. Stored on ctx.world.plan
// and returned. Pure data + two helper closures (riverXW, districtAt) so the
// other subsystems can query the plan without duplicating logic.
// ---------------------------------------------------------------------------
function buildCityPlan(ctx) {
  var rand = _cityRng(ctx, 0x51ab);
  var worldSize = (ctx && ctx.worldSize) || 2000;
  var half = worldSize / 2;

  var gridExtent = half * 0.86;           // street grid reaches +-860 @ 2000 (denser sprawl)
  var avenueWidth = 22, streetWidth = 10;

  // --- Sun (late afternoon, WSW). dir points TOWARD the sun. --------------
  // 26 deg elevation. The camera is zoomed in tight (the dial must sit exactly
  // behind the 2D board, which fills most of the frame), so clear sky exists
  // only in the top strip and upper corners. A sweep of the full orbit showed
  // clear-sky visibility peaks around 26-27 deg — low enough to stay under the
  // camera's ~+28 deg sky-band ceiling, high enough to ride ABOVE the board
  // dial into the corners rather than hiding behind it (15 deg sat behind the
  // board ~90% of the orbit). Baked ground shadows key off azimuth only.
  var sunAz = 2.75; // radians in the XZ plane, measured from +x toward +z
  var sun = {
    azimuthRad: sunAz,
    elevationDeg: 26,
    dir: { x: Math.cos(sunAz), z: Math.sin(sunAz) },          // ~(-0.92, 0.38)
    shadowDir: { x: -Math.cos(sunAz), z: -Math.sin(sunAz) }   // ~( 0.92,-0.38)
  };

  // --- Street grid ----------------------------------------------------------
  var ns = _axisRoadLines(rand, gridExtent, avenueWidth, streetWidth); // x=pos
  var ew = _axisRoadLines(rand, gridExtent, avenueWidth, streetWidth); // z=pos

  // --- Highway ring (rounded rectangle) -------------------------------------
  var highway = { halfX: half * 0.88, halfZ: half * 0.88, corner: 190, width: 34 };

  // --- River samples (analytic course, pre-sampled for painters) ------------
  var riverSamples = [];
  for (var zz = -half; zz <= half; zz += 25) {
    var rs = _riverXW(zz);
    riverSamples.push({ x: rs.x, z: zz, w: rs.w });
  }
  var river = { samples: riverSamples, meanWidth: 80 };

  // --- Blocks from grid cells ------------------------------------------------
  var blocks = [];
  var i, j;
  for (i = 0; i < ns.length - 1; i++) {
    for (j = 0; j < ew.length - 1; j++) {
      var x0 = ns[i].pos + ns[i].width / 2;
      var x1 = ns[i + 1].pos - ns[i + 1].width / 2;
      var z0 = ew[j].pos + ew[j].width / 2;
      var z1 = ew[j + 1].pos - ew[j + 1].width / 2;
      if (x1 - x0 < 22 || z1 - z0 < 22) continue;
      blocks.push({ x: x0, z: z0, w: x1 - x0, d: z1 - z0, kind: 'lots', district: null });
    }
  }

  // --- Classify blocks: water / greenway / park / plaza / districts ---------
  var centralPark = { x: -330, z: -160, w: 205, d: 330 };
  var plazaTarget = { x: 112, z: -74 };
  var plazaBlock = null, plazaBest = 1e9;
  var b, cx, cz, r, rv, dToRiver;

  for (i = 0; i < blocks.length; i++) {
    b = blocks[i];
    cx = b.x + b.w / 2; cz = b.z + b.d / 2;
    r = Math.sqrt(cx * cx + cz * cz);
    rv = _riverXW(cz);
    dToRiver = Math.abs(cx - rv.x);

    if (dToRiver < rv.w / 2 + 16) { b.kind = 'water'; continue; }
    if (dToRiver < rv.w / 2 + 66) { b.kind = 'park'; b.greenway = true; continue; }
    if (cx > centralPark.x && cx < centralPark.x + centralPark.w &&
        cz > centralPark.z && cz < centralPark.z + centralPark.d) {
      b.kind = 'park'; b.central = true; continue;
    }
    // District assignment
    if (r < 380) b.district = 'downtown';   // 235 -> 380: a wider core of tall towers
    else if (cx > rv.x + 40 && r > 330) b.district = 'industrial';
    else if ((Math.abs(cx) < 42 || Math.abs(cz) < 42) && r < 660) b.district = 'commercial';
    else if (r < 520) b.district = 'midtown';
    else b.district = 'residential';

    // Plaza candidate: downtown block nearest the plaza target point
    if (b.district === 'downtown') {
      var dd = (cx - plazaTarget.x) * (cx - plazaTarget.x) + (cz - plazaTarget.z) * (cz - plazaTarget.z);
      if (dd < plazaBest) { plazaBest = dd; plazaBlock = b; }
    }
  }
  if (plazaBlock) { plazaBlock.kind = 'plaza'; }

  // Scatter a handful of neighbourhood pocket parks
  var pocketParks = 0;
  for (i = 0; i < blocks.length && pocketParks < 5; i++) {
    b = blocks[i];
    if (b.kind === 'lots' && (b.district === 'residential' || b.district === 'midtown') && rand() < 0.045) {
      b.kind = 'park'; b.pocket = true; pocketParks += 1;
    }
  }

  // --- Lots -------------------------------------------------------------------
  var lots = [];
  for (i = 0; i < blocks.length; i++) {
    b = blocks[i];
    if (b.kind !== 'lots') continue;
    cx = b.x + b.w / 2; cz = b.z + b.d / 2;
    r = Math.sqrt(cx * cx + cz * cz);
    var sub = _subdivideBlock(rand, b, b.district, r);
    for (j = 0; j < sub.length; j++) lots.push(sub[j]);
  }

  // --- Landmark spots: five big downtown lots nearest the origin --------------
  var names = ['spire', 'glassSlab', 'domeHall', 'clockTower', 'antennaTower'];
  var candidates = [];
  for (i = 0; i < lots.length; i++) {
    var L = lots[i];
    if (L.district !== 'downtown') continue;
    if (L.w * L.d < 2100) continue;
    cx = L.x + L.w / 2; cz = L.z + L.d / 2;
    candidates.push({ lot: L, r: Math.sqrt(cx * cx + cz * cz) });
  }
  candidates.sort(function (a, c) { return a.r - c.r; });
  var landmarkSpots = [];
  for (i = 0; i < candidates.length && landmarkSpots.length < names.length; i++) {
    var lot = candidates[i].lot;
    lot.landmark = true;
    lot.height = Math.round(190 + rand() * 80);
    landmarkSpots.push({
      name: names[landmarkSpots.length],
      x: lot.x, z: lot.z, w: lot.w, d: lot.d, height: lot.height
    });
  }

  // --- Spokes: central avenues that run out from the grid to the ring ---------
  var spokes = [];
  for (i = 0; i < ns.length; i++) {
    if (ns[i].avenue && Math.abs(ns[i].pos) < 420) spokes.push({ axis: 'ns', pos: ns[i].pos });
  }
  for (i = 0; i < ew.length; i++) {
    if (ew[i].avenue && Math.abs(ew[i].pos) < 420) spokes.push({ axis: 'ew', pos: ew[i].pos });
  }

  // --- Bridges: three EW avenues cross the river ------------------------------
  var bridges = [];
  var aveZ = [];
  for (i = 0; i < ew.length; i++) {
    if (ew[i].avenue && Math.abs(ew[i].pos) < 520) aveZ.push(ew[i].pos);
  }
  aveZ.sort(function (a, c) { return Math.abs(a) - Math.abs(c); });
  for (i = 0; i < aveZ.length && bridges.length < 3; i++) {
    // keep bridges at least 220 apart
    var ok = true;
    for (j = 0; j < bridges.length; j++) {
      if (Math.abs(bridges[j].z - aveZ[i]) < 220) { ok = false; break; }
    }
    if (!ok) continue;
    rv = _riverXW(aveZ[i]);
    bridges.push({ z: aveZ[i], xCenter: rv.x, span: rv.w + 84, width: avenueWidth + 4 });
  }

  // --- Fringe lots between grid edge and highway ring (skyline depth) ---------
  // Fringe lots pack the ring between the grid edge and the highway (skyline
  // depth). Far more of them now (a sprawling metropolis has no empty ring),
  // and a second FAR ring of low background blocks spills past the highway out
  // toward the world edge so the horizon reads as continuous city, not void.
  var fringeLots = [];
  var tries = 0;
  while (fringeLots.length < 340 && tries < 6000) {
    tries += 1;
    var ang = rand() * Math.PI * 2;
    var rad = gridExtent + 20 + rand() * (highway.halfX - gridExtent - 50);
    var fx = Math.cos(ang) * rad, fz = Math.sin(ang) * rad;
    if (Math.abs(fx) > highway.halfX - 26 || Math.abs(fz) > highway.halfZ - 26) continue;
    rv = _riverXW(fz);
    if (Math.abs(fx - rv.x) < rv.w / 2 + 40) continue;
    var nearSpoke = false;
    for (i = 0; i < spokes.length; i++) {
      var s = spokes[i];
      if ((s.axis === 'ns' && Math.abs(fx - s.pos) < 26) ||
          (s.axis === 'ew' && Math.abs(fz - s.pos) < 26)) { nearSpoke = true; break; }
    }
    if (nearSpoke) continue;
    // District by radius: the inner fringe keeps some midtown mid-rise, the
    // outer edge falls to low residential/industrial — so the outskirts taper.
    var fd_dist = rand() < 0.28 ? 'midtown' : (rand() < 0.5 ? 'residential' : 'industrial');
    var fw = 22 + rand() * 40, fd = 22 + rand() * 40;
    fringeLots.push({
      x: fx - fw / 2, z: fz - fd / 2, w: fw, d: fd,
      district: fd_dist,
      height: Math.round((fd_dist === 'midtown' ? 24 + rand() * 46 : 8 + rand() * 16)),
      landmark: false, fringe: true
    });
  }
  // Far background ring: low, dense blocks from the highway out toward the world
  // edge. RADIAL fill (not a square clamp — that left an empty ring in the
  // cardinal directions between downtown and the suburbs) so the skyline is even
  // all the way around, meeting the environs sprawl belt with no gap.
  var farRing = worldSize * 0.74;                       // ~2072, meets the sprawl belt
  tries = 0;
  while (fringeLots.length < 340 + 2200 && tries < 22000) {
    tries += 1;
    var fang = rand() * Math.PI * 2;
    var frad = highway.halfX + 30 + rand() * (farRing - highway.halfX - 30);
    var gx = Math.cos(fang) * frad, gz = Math.sin(fang) * frad;
    var gw = 24 + rand() * 46, gd = 24 + rand() * 46;
    fringeLots.push({
      x: gx - gw / 2, z: gz - gd / 2, w: gw, d: gd,
      district: rand() < 0.35 ? 'midtown' : 'residential',
      height: Math.round(10 + rand() * 40),
      landmark: false, fringe: true
    });
  }

  // --- Districts summary (for other subsystems and debugging) -----------------
  var districts = [
    { name: 'downtown',    hint: 'r < 380, tall towers, landmark spots' },
    { name: 'commercial',  hint: 'along the two central avenues out to r 660' },
    { name: 'midtown',     hint: '235 < r < 520' },
    { name: 'industrial',  hint: 'east bank of the river, low wide sheds' },
    { name: 'residential', hint: 'everything else inside the grid + fringe' }
  ];

  var plan = {
    worldSize: worldSize,
    half: half,
    gridExtent: gridExtent,
    sun: sun,
    roads: { ns: ns, ew: ew, avenueWidth: avenueWidth, streetWidth: streetWidth },
    spokes: spokes,
    highway: highway,
    river: river,
    riverXW: _riverXW,
    bridges: bridges,
    centralPark: centralPark,
    plaza: plazaBlock ? { x: plazaBlock.x, z: plazaBlock.z, w: plazaBlock.w, d: plazaBlock.d } : null,
    blocks: blocks,
    lots: lots,
    fringeLots: fringeLots,
    landmarkSpots: landmarkSpots,
    districts: districts,
    // Ocean to the SOUTH: everything with z < the (gently wavy) shoreline is sea.
    // The N-S river runs down into it. Shore sits past downtown so the core stays
    // on land; buildings in the sea are dropped, the environs subsystem lays the
    // water + reflections. Kept as plain params so every subsystem agrees.
    ocean: { shoreZ0: -1140, amp: 110, freq: 0.0018, phase: 0.4, beachW: 95 }
  };

  if (ctx) {
    ctx.world = ctx.world || {};
    ctx.world.plan = plan;
  }
  return plan;
}

// ===========================================================================
// Painting helpers (canvas). All take the 2d context g, the plan, and u —
// the world->pixel transform { px, pz, s }.
// ===========================================================================
function _hexRgb(hex) {
  var h = hex.charAt(0) === '#' ? hex.substring(1) : hex;
  return {
    r: parseInt(h.substring(0, 2), 16),
    g: parseInt(h.substring(2, 4), 16),
    b: parseInt(h.substring(4, 6), 16)
  };
}

function _rgba(hex, a, lighten) {
  var c = _hexRgb(hex);
  var k = lighten || 0;
  var r = _clamp(Math.round(c.r + k), 0, 255);
  var g = _clamp(Math.round(c.g + k), 0, 255);
  var b = _clamp(Math.round(c.b + k * 0.8), 0, 255);
  return 'rgba(' + r + ',' + g + ',' + b + ',' + a + ')';
}

function _paintBase(g, plan, u, rand) {
  var size = u.size;
  // Warm dusty earth base with a faint sunward gradient
  var lg = g.createLinearGradient(0, 0, size, size * 0.4);
  lg.addColorStop(0, __CITY_FUTURE ? '#262b34' : '#3a332a');   // sun side (west) slightly warmer (FUTURE: cool graphite)
  lg.addColorStop(0.55, __CITY_FUTURE ? '#22262f' : '#332e28');
  lg.addColorStop(1, __CITY_FUTURE ? '#1e222a' : '#2c2a26');
  g.fillStyle = lg;
  g.fillRect(0, 0, size, size);

  // Large soft mottling blobs — breaks up flatness at distance
  var i;
  for (i = 0; i < 42; i++) {
    var bx = rand() * size, by = rand() * size, br = 120 + rand() * 340;
    var warm = rand() < 0.5;
    var rg = g.createRadialGradient(bx, by, 0, bx, by, br);
    rg.addColorStop(0, warm ? 'rgba(96,80,58,0.05)' : 'rgba(40,44,38,0.06)');
    rg.addColorStop(1, 'rgba(0,0,0,0)');
    g.fillStyle = rg;
    g.fillRect(bx - br, by - br, br * 2, br * 2);
  }
}

function _districtFill(district) {
  if (district === 'downtown') return '#59524b';
  if (district === 'commercial') return '#5a5148';
  if (district === 'midtown') return '#544d45';
  if (district === 'industrial') return '#494540';
  return '#4e483d'; // residential
}

function _paintBlocks(g, plan, u, rand) {
  var i, b;
  for (i = 0; i < plan.blocks.length; i++) {
    b = plan.blocks[i];
    if (b.kind === 'water' || b.kind === 'park') continue;
    var jit = (rand() - 0.5) * 16;
    g.fillStyle = _rgba(b.kind === 'plaza' ? '#8a7a62' : _districtFill(b.district), 1, jit);
    g.fillRect(u.px(b.x), u.pz(b.z), u.s(b.w), u.s(b.d));
    // faint sidewalk edge highlight on the sun side
    g.fillStyle = 'rgba(255,205,140,0.06)';
    g.fillRect(u.px(b.x), u.pz(b.z), 2, u.s(b.d));
  }
  // fringe lots pads
  for (i = 0; i < plan.fringeLots.length; i++) {
    b = plan.fringeLots[i];
    g.fillStyle = _rgba(_districtFill(b.district), 1, (rand() - 0.5) * 12);
    g.fillRect(u.px(b.x), u.pz(b.z), u.s(b.w), u.s(b.d));
  }
}

function _paintParks(g, plan, u, rand) {
  var i, j, b;
  for (i = 0; i < plan.blocks.length; i++) {
    b = plan.blocks[i];
    if (b.kind !== 'park') continue;
    var X = u.px(b.x), Z = u.pz(b.z), W = u.s(b.w), D = u.s(b.d);
    g.fillStyle = _rgba('#3d5230', 1, (rand() - 0.5) * 14);
    g.fillRect(X, Z, W, D);
    // meadow patches
    for (j = 0; j < 3; j++) {
      g.fillStyle = 'rgba(120,140,70,' + (0.05 + rand() * 0.06) + ')';
      var mw = W * (0.3 + rand() * 0.4), md = D * (0.3 + rand() * 0.4);
      g.fillRect(X + rand() * (W - mw), Z + rand() * (D - md), mw, md);
    }
    // tree canopy blobs — soft dark green stamps
    var n = Math.max(3, Math.round((W * D) / 2400));
    for (j = 0; j < n; j++) {
      var tx = X + 4 + rand() * (W - 8);
      var tz = Z + 4 + rand() * (D - 8);
      var tr = 3 + rand() * 7;
      var rg = g.createRadialGradient(tx - tr * 0.3, tz - tr * 0.3, 0, tx, tz, tr);
      rg.addColorStop(0, 'rgba(86,107,51,0.9)');
      rg.addColorStop(0.7, 'rgba(47,69,38,0.85)');
      rg.addColorStop(1, 'rgba(30,46,28,0)');
      g.fillStyle = rg;
      g.beginPath();
      g.arc(tx, tz, tr, 0, Math.PI * 2);
      g.fill();
    }
    // central park gets a pale path loop
    if (b.central && W > 30 && D > 30) {
      g.strokeStyle = 'rgba(180,162,128,0.35)';
      g.lineWidth = 2;
      g.strokeRect(X + W * 0.18, Z + D * 0.18, W * 0.64, D * 0.64);
    }
  }
}

function _paintPlaza(g, plan, u, rand) {
  var p = plan.plaza;
  if (!p) return;
  var X = u.px(p.x), Z = u.pz(p.z), W = u.s(p.w), D = u.s(p.d);
  var FP = __CITY_FUTURE;   // FUTURE: dark graphite paving, a faint cyan grid, a glowing ring
  g.fillStyle = FP ? '#1c2230' : '#8a7a62';
  g.fillRect(X, Z, W, D);
  // paving grid
  g.strokeStyle = FP ? 'rgba(120,200,255,0.16)' : 'rgba(90,78,60,0.55)';
  g.lineWidth = 1;
  var step = u.s(7);
  var x, z;
  g.beginPath();
  for (x = X + step; x < X + W; x += step) { g.moveTo(x, Z); g.lineTo(x, Z + D); }
  for (z = Z + step; z < Z + D; z += step) { g.moveTo(X, z); g.lineTo(X + W, z); }
  g.stroke();
  // central circular motif
  var cx = X + W / 2, cz = Z + D / 2, cr = Math.min(W, D) * 0.22;
  g.strokeStyle = FP ? 'rgba(110,225,255,0.75)' : 'rgba(120,102,76,0.8)';
  g.lineWidth = 2.5;
  g.beginPath(); g.arc(cx, cz, cr, 0, Math.PI * 2); g.stroke();
  g.fillStyle = FP ? 'rgba(90,160,220,0.22)' : 'rgba(160,140,104,0.5)';
  g.beginPath(); g.arc(cx, cz, cr * 0.55, 0, Math.PI * 2); g.fill();
}

function _paintRoads(g, plan, u) {
  var ge = plan.gridExtent;
  var i, ln;
  var top = u.pz(-ge), bot = u.pz(ge), lef = u.px(-ge), rig = u.px(ge);

  // Streets first (thin), then avenues on top (slightly lighter)
  for (var pass = 0; pass < 2; pass++) {
    for (i = 0; i < plan.roads.ns.length; i++) {
      ln = plan.roads.ns[i];
      if ((pass === 0) === ln.avenue) continue;
      g.fillStyle = ln.avenue ? '#2b2930' : '#26242a';
      g.fillRect(u.px(ln.pos - ln.width / 2), top, u.s(ln.width), bot - top);
    }
    for (i = 0; i < plan.roads.ew.length; i++) {
      ln = plan.roads.ew[i];
      if ((pass === 0) === ln.avenue) continue;
      g.fillStyle = ln.avenue ? '#2b2930' : '#26242a';
      g.fillRect(lef, u.pz(ln.pos - ln.width / 2), rig - lef, u.s(ln.width));
    }
  }

  // Spokes: avenues continuing out to the highway ring
  g.fillStyle = '#2b2930';
  var hw = plan.highway;
  var aw = u.s(plan.roads.avenueWidth);
  for (i = 0; i < plan.spokes.length; i++) {
    var s = plan.spokes[i];
    if (s.axis === 'ns') {
      g.fillRect(u.px(s.pos) - aw / 2, u.pz(-hw.halfZ), aw, u.pz(-ge) - u.pz(-hw.halfZ));
      g.fillRect(u.px(s.pos) - aw / 2, u.pz(ge), aw, u.pz(hw.halfZ) - u.pz(ge));
    } else {
      g.fillRect(u.px(-hw.halfX), u.pz(s.pos) - aw / 2, u.px(-ge) - u.px(-hw.halfX), aw);
      g.fillRect(u.px(ge), u.pz(s.pos) - aw / 2, u.px(hw.halfX) - u.px(ge), aw);
    }
  }

  // Avenue centre dashes (warm yellow) + faint white lane dashes
  g.lineWidth = 1.6;
  g.strokeStyle = 'rgba(214,168,84,0.5)';
  g.setLineDash([14, 18]);
  g.beginPath();
  for (i = 0; i < plan.roads.ns.length; i++) {
    ln = plan.roads.ns[i];
    if (!ln.avenue) continue;
    g.moveTo(u.px(ln.pos), u.pz(-hw.halfZ * 0.999));
    g.lineTo(u.px(ln.pos), u.pz(hw.halfZ * 0.999));
  }
  for (i = 0; i < plan.roads.ew.length; i++) {
    ln = plan.roads.ew[i];
    if (!ln.avenue) continue;
    g.moveTo(u.px(-hw.halfX * 0.999), u.pz(ln.pos));
    g.lineTo(u.px(hw.halfX * 0.999), u.pz(ln.pos));
  }
  g.stroke();

  g.lineWidth = 1;
  g.strokeStyle = 'rgba(230,220,200,0.14)';
  g.setLineDash([8, 14]);
  g.beginPath();
  var off = u.s(plan.roads.avenueWidth * 0.26);
  for (i = 0; i < plan.roads.ns.length; i++) {
    ln = plan.roads.ns[i];
    if (!ln.avenue) continue;
    g.moveTo(u.px(ln.pos) - off, top); g.lineTo(u.px(ln.pos) - off, bot);
    g.moveTo(u.px(ln.pos) + off, top); g.lineTo(u.px(ln.pos) + off, bot);
  }
  for (i = 0; i < plan.roads.ew.length; i++) {
    ln = plan.roads.ew[i];
    if (!ln.avenue) continue;
    g.moveTo(lef, u.pz(ln.pos) - off); g.lineTo(rig, u.pz(ln.pos) - off);
    g.moveTo(lef, u.pz(ln.pos) + off); g.lineTo(rig, u.pz(ln.pos) + off);
  }
  g.stroke();
  g.setLineDash([]);

  // Crosswalks at avenue-avenue intersections
  g.fillStyle = 'rgba(225,215,195,0.22)';
  var j, k;
  var stripe = u.s(1.4), gapS = u.s(1.6);
  for (i = 0; i < plan.roads.ns.length; i++) {
    if (!plan.roads.ns[i].avenue) continue;
    for (j = 0; j < plan.roads.ew.length; j++) {
      if (!plan.roads.ew[j].avenue) continue;
      var ax = u.px(plan.roads.ns[i].pos);
      var az = u.pz(plan.roads.ew[j].pos);
      var haw = u.s(plan.roads.avenueWidth) / 2;
      // two zebra bands per axis, just outside the intersection box
      for (k = -3; k <= 3; k++) {
        var sOff = k * (stripe + gapS);
        g.fillRect(ax + sOff - stripe / 2, az - haw - u.s(4.4), stripe, u.s(3));
        g.fillRect(ax + sOff - stripe / 2, az + haw + u.s(1.4), stripe, u.s(3));
        g.fillRect(ax - haw - u.s(4.4), az + sOff - stripe / 2, u.s(3), stripe);
        g.fillRect(ax + haw + u.s(1.4), az + sOff - stripe / 2, u.s(3), stripe);
      }
    }
  }
}

function _roundRectPath(g, x, y, w, h, r) {
  g.beginPath();
  g.moveTo(x + r, y);
  g.lineTo(x + w - r, y);
  g.arcTo(x + w, y, x + w, y + r, r);
  g.lineTo(x + w, y + h - r);
  g.arcTo(x + w, y + h, x + w - r, y + h, r);
  g.lineTo(x + r, y + h);
  g.arcTo(x, y + h, x, y + h - r, r);
  g.lineTo(x, y + r);
  g.arcTo(x, y, x + r, y, r);
  g.closePath();
}

function _paintHighway(g, plan, u) {
  // The freeways are ELEVATED, winding decks (3D geometry). On the ground we
  // paint only their soft shadows, following each route and fading out where the
  // deck climbs high (a tall viaduct casts little sharp shadow) — no phantom road
  // at grade. Iterates every route in plan.highways.
  var routes = (plan.highways && plan.highways.length) ? plan.highways
               : (plan.highway ? [plan.highway] : []);
  for (var ri = 0; ri < routes.length; ri++) {
    var hw = routes[ri], pts = hw && hw.points;
    if (!pts || pts.length < 2) continue;
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i], y = p[1] || 26;
      var op = 0.24 - y * 0.0026;                 // higher deck -> fainter shadow
      if (op <= 0.01) continue;
      var px = u.px(p[0]), pz = u.pz(p[2]), rad = u.s((hw.width || 34) * 0.75 + 7);
      var grd = g.createRadialGradient(px, pz, 0, px, pz, rad);
      grd.addColorStop(0, 'rgba(0,0,0,' + op.toFixed(3) + ')');
      grd.addColorStop(1, 'rgba(0,0,0,0)');
      g.fillStyle = grd;
      g.beginPath(); g.arc(px, pz, rad, 0, Math.PI * 2); g.fill();
    }
  }
}

function _paintBeach(g, plan, u) {
  // A sandy beach between the city and the sea, painted OVER the road ends so the
  // streets meet sand instead of running into the water. A band following the
  // wavy shoreline: dry sand inland, damp sand at the waterline.
  if (!plan.ocean) return;
  var half = plan.half, x, x0 = -half, x1 = half, step = (x1 - x0) / 96;
  // dry-sand fill: from the beach's north edge down to the waterline
  g.beginPath();
  var first = true;
  for (x = x0; x <= x1; x += step) { var pz1 = u.pz(_beachTopZ(plan, x)); if (first) { g.moveTo(u.px(x), pz1); first = false; } else g.lineTo(u.px(x), pz1); }
  for (x = x1; x >= x0; x -= step) g.lineTo(u.px(x), u.pz(_oceanShoreZ(plan, x)));
  g.closePath();
  g.fillStyle = '#b49a72';                 // warm dry sand
  g.fill();
  // damp sand near the water: a darker band hugging the waterline
  g.beginPath();
  first = true;
  for (x = x0; x <= x1; x += step) { var pz2 = u.pz(_oceanShoreZ(plan, x) + 34); if (first) { g.moveTo(u.px(x), pz2); first = false; } else g.lineTo(u.px(x), pz2); }
  for (x = x1; x >= x0; x -= step) g.lineTo(u.px(x), u.pz(_oceanShoreZ(plan, x)));
  g.closePath();
  g.fillStyle = 'rgba(120,98,70,0.55)';    // damp sand
  g.fill();
}

function _riverPath(g, plan, u) {
  var s = plan.river.samples;
  g.beginPath();
  g.moveTo(u.px(s[0].x), u.pz(s[0].z));
  for (var i = 1; i < s.length; i++) g.lineTo(u.px(s[i].x), u.pz(s[i].z));
}

function _paintRiver(g, plan, u) {
  var i;
  var meanW = plan.river.meanWidth;

  // Muddy banks first (wider, warm dark)
  _riverPath(g, plan, u);
  g.strokeStyle = '#2e2a22';
  g.lineWidth = u.s(meanW + 26);
  g.lineJoin = 'round';
  g.lineCap = 'round';
  g.stroke();

  // Water body — cool deep gradient top to bottom
  var wg = g.createLinearGradient(0, 0, 0, u.size);
  wg.addColorStop(0, '#1d2c38');
  wg.addColorStop(0.5, '#22394b');
  wg.addColorStop(1, '#1b2a36');
  _riverPath(g, plan, u);
  g.strokeStyle = wg;
  g.lineWidth = u.s(meanW);
  g.stroke();

  // Subtle darker channel core
  _riverPath(g, plan, u);
  g.strokeStyle = 'rgba(10,20,28,0.35)';
  g.lineWidth = u.s(meanW * 0.45);
  g.stroke();

  // --- Reflected golden-hour glow smear -----------------------------------
  // Built from (a) narrowing warm re-strokes offset toward the sun and
  // (b) elongated elliptical glow stamps along the course, both additive.
  g.save();
  g.globalCompositeOperation = 'lighter';

  var sun = plan.sun;
  var rot = Math.atan2(sun.dir.z, sun.dir.x); // elongate along sun azimuth
  var offX = sun.dir.x * u.s(6), offZ = sun.dir.z * u.s(6);

  var passes = [
    { w: meanW * 0.55, a: 0.05, col: '255,150,70' },
    { w: meanW * 0.34, a: 0.07, col: '255,176,94' },
    { w: meanW * 0.17, a: 0.10, col: '255,205,140' },
    { w: meanW * 0.07, a: 0.16, col: '255,226,180' }
  ];
  for (i = 0; i < passes.length; i++) {
    g.save();
    g.translate(offX * (i / passes.length), offZ * (i / passes.length));
    _riverPath(g, plan, u);
    g.strokeStyle = 'rgba(' + passes[i].col + ',' + passes[i].a + ')';
    g.lineWidth = u.s(passes[i].w);
    g.stroke();
    g.restore();
  }

  // Elliptical stamps — strongest mid-river where the water bends broadside
  var s = plan.river.samples;
  for (i = 4; i < s.length - 4; i += 6) {
    var px = u.px(s[i].x), pz = u.pz(s[i].z);
    var strength = 0.10 + 0.08 * Math.abs(Math.sin(s[i].z * 0.004 + 0.9));
    g.save();
    g.translate(px + offX, pz + offZ);
    g.rotate(rot);
    g.scale(2.6, 0.55); // long axis toward the sun
    var rg = g.createRadialGradient(0, 0, 0, 0, 0, u.s(s[i].w * 0.5));
    rg.addColorStop(0, 'rgba(255,205,140,' + strength + ')');
    rg.addColorStop(0.55, 'rgba(255,160,80,' + (strength * 0.45) + ')');
    rg.addColorStop(1, 'rgba(255,140,60,0)');
    g.fillStyle = rg;
    g.beginPath();
    g.arc(0, 0, u.s(s[i].w * 0.5), 0, Math.PI * 2);
    g.fill();
    g.restore();
  }
  g.restore();
}

function _paintBridges(g, plan, u) {
  var i, b;
  var sun = plan.sun;
  for (i = 0; i < plan.bridges.length; i++) {
    b = plan.bridges[i];
    var X = u.px(b.xCenter - b.span / 2);
    var Z = u.pz(b.z - b.width / 2);
    var W = u.s(b.span), D = u.s(b.width);

    // Baked bridge shadow on the water (offset by shadow dir)
    g.fillStyle = 'rgba(8,12,18,0.35)';
    g.fillRect(X + sun.shadowDir.x * u.s(10), Z + sun.shadowDir.z * u.s(10) + D * 0.4, W, D * 0.9);

    // Deck
    g.fillStyle = '#34323a';
    g.fillRect(X, Z, W, D);
    // kerbs
    g.fillStyle = 'rgba(200,190,170,0.28)';
    g.fillRect(X, Z, W, 1.5);
    g.fillRect(X, Z + D - 1.5, W, 1.5);
    // centre dash
    g.strokeStyle = 'rgba(214,168,84,0.5)';
    g.lineWidth = 1.4;
    g.setLineDash([12, 14]);
    g.beginPath();
    g.moveTo(X, Z + D / 2);
    g.lineTo(X + W, Z + D / 2);
    g.stroke();
    g.setLineDash([]);
  }
}

function _paintShadowStreaks(g, plan, u) {
  // Baked long golden-hour shadows: each lot smears a translucent dark
  // streak along plan.sun.shadowDir, length proportional to its height hint.
  var sun = plan.sun;
  var all = plan.lots.concat(plan.fringeLots);
  var steps = 5;
  g.save();
  g.globalCompositeOperation = 'multiply';
  for (var i = 0; i < all.length; i++) {
    var L = all[i];
    if (L.height < 22) continue;
    var lenW = _clamp(L.height * 1.7, 30, 330); // world units
    var dx = sun.shadowDir.x * u.s(lenW) / steps;
    var dz = sun.shadowDir.z * u.s(lenW) / steps;
    var X = u.px(L.x), Z = u.pz(L.z), W = u.s(L.w), D = u.s(L.d);
    for (var k = 1; k <= steps; k++) {
      var a = 0.075 * (1 - (k - 1) / steps);
      g.fillStyle = 'rgba(24,18,14,' + a.toFixed(3) + ')';
      g.fillRect(X + dx * k, Z + dz * k, W, D);
    }
  }
  g.restore();
}

function _paintAtmosphere(g, plan, u) {
  var size = u.size;
  // Golden wash from the sun side (soft-light keeps values believable)
  g.save();
  g.globalCompositeOperation = 'soft-light';
  var sun = plan.sun;
  var gx0 = size / 2 + sun.dir.x * size * 0.6;
  var gz0 = size / 2 + sun.dir.z * size * 0.6;
  var gx1 = size / 2 - sun.dir.x * size * 0.6;
  var gz1 = size / 2 - sun.dir.z * size * 0.6;
  var lg = g.createLinearGradient(gx0, gz0, gx1, gz1);
  lg.addColorStop(0, 'rgba(255,170,90,0.5)');
  lg.addColorStop(0.5, 'rgba(200,150,110,0.12)');
  lg.addColorStop(1, 'rgba(70,80,120,0.35)');
  g.fillStyle = lg;
  g.fillRect(0, 0, size, size);
  g.restore();

  // Vignette
  g.save();
  g.globalCompositeOperation = 'multiply';
  var rg = g.createRadialGradient(size / 2, size / 2, size * 0.32, size / 2, size / 2, size * 0.72);
  rg.addColorStop(0, 'rgba(255,255,255,1)');
  rg.addColorStop(1, 'rgba(196,188,196,1)');
  g.fillStyle = rg;
  g.fillRect(0, 0, size, size);
  g.restore();
}

function _paintGrain(g, plan, u, rand, makeCanvas) {
  var n = 256;
  var noise = makeCanvas(n, n);
  var ng = noise.getContext('2d');
  var img = ng.createImageData(n, n);
  var d = img.data;
  for (var i = 0; i < n * n; i++) {
    var v = 110 + (rand() * 70) | 0;
    d[i * 4] = v; d[i * 4 + 1] = v; d[i * 4 + 2] = v;
    d[i * 4 + 3] = (rand() * 34) | 0;
  }
  ng.putImageData(img, 0, 0);
  g.save();
  g.globalCompositeOperation = 'overlay';
  g.globalAlpha = 0.55;
  var pat = g.createPattern(noise, 'repeat');
  g.fillStyle = pat;
  g.fillRect(0, 0, u.size, u.size);
  g.restore();
}

// ---------------------------------------------------------------------------
// buildGround(ctx) — ONE plane, ONE draw call. Its 2048 canvas texture is
// painted entirely from the plan (reuses ctx.world.plan if present, else
// builds it). Returns the mesh; stores { mesh, texture } on ctx.world.ground.
// ---------------------------------------------------------------------------
function buildGround(ctx) {
  var THREE_ = (ctx && ctx.THREE) || (typeof THREE !== 'undefined' ? THREE : null);
  if (!THREE_) throw new Error('buildGround: THREE (r159) not found on ctx.THREE or globals');

  var plan = (ctx && ctx.world && ctx.world.plan) || buildCityPlan(ctx);
  var rand = _cityRng(ctx, 0x67d);
  var size = 3072;                    // keep ~1px/world-unit over the larger world

  var makeCanvas;
  if (ctx && typeof ctx.createCanvas === 'function') {
    makeCanvas = ctx.createCanvas;
  } else if (typeof document !== 'undefined') {
    makeCanvas = function (w, h) {
      var c = document.createElement('canvas');
      c.width = w; c.height = h;
      return c;
    };
  } else {
    throw new Error('buildGround: no document and no ctx.createCanvas');
  }

  var canvas = makeCanvas(size, size);
  var g = canvas.getContext('2d');

  // world -> pixel transform (u = x, v = z)
  var S = size / plan.worldSize;
  var half = plan.half;
  var u = {
    size: size,
    px: function (x) { return (x + half) * S; },
    pz: function (z) { return (z + half) * S; },
    s: function (len) { return len * S; }
  };

  // ---- Paint (order matters) ------------------------------------------------
  _paintBase(g, plan, u, rand);
  _paintBlocks(g, plan, u, rand);
  _paintParks(g, plan, u, rand);
  _paintPlaza(g, plan, u, rand);
  _paintRoads(g, plan, u);
  _paintHighway(g, plan, u);
  _paintBeach(g, plan, u);        // sand over the road ends at the coast
  _paintRiver(g, plan, u);
  _paintBridges(g, plan, u);
  _paintShadowStreaks(g, plan, u);
  _paintAtmosphere(g, plan, u);
  _paintGrain(g, plan, u, rand, makeCanvas);

  // ---- Texture + mesh ---------------------------------------------------------
  var tex = new THREE_.CanvasTexture(canvas);
  tex.colorSpace = THREE_.SRGBColorSpace; // r159: sRGBEncoding is gone
  tex.wrapS = THREE_.ClampToEdgeWrapping;
  tex.wrapT = THREE_.ClampToEdgeWrapping;
  // Brief pins anisotropy at 4 — enough to keep the road dashes crisp at the
  // grazing angles the orbit produces, cheap enough for the perf budget.
  tex.anisotropy = 4;
  tex.needsUpdate = true;

  // The plane extends well past the built city (which spills out to ~0.66*worldSize)
  // and toward the dome horizon, so its edge is never in view — you see city
  // fading into outskirts and haze, not a cut-off. The painted texture stays over
  // the central worldSize; its (base-ground) border is clamped outward across the
  // rest, so the extension reads as empty ground, not a stretched road grid.
  // The LAND plate ends at the shoreline: build the ground as a grid whose SOUTH
  // edge follows the coast (z = shoreline(x)) rather than a full square. South of
  // that is ocean only — so the ground never sits under the sea and can't show
  // through wave troughs ("waves inland"). North/far edges reach toward the dome;
  // UVs map world (x,z) onto the central worldSize texture (base-ground clamps
  // beyond it), matching the old plane so the city still lines up.
  var GROUND = plan.worldSize * 1.9, GH = GROUND / 2, WS = plan.worldSize;
  var GCOLS = 64, GROWS = 28, gpos = [], guvA = [], gidx = [];
  for (var gc = 0; gc <= GCOLS; gc++) {
    var gx = -GH + GROUND * gc / GCOLS, gzS = _oceanShoreZ(plan, gx);   // coast = south boundary
    for (var gr = 0; gr <= GROWS; gr++) {
      var gz = gzS + (GH - gzS) * gr / GROWS;
      gpos.push(gx, 0, gz);
      guvA.push(0.5 + gx / WS, 0.5 - gz / WS);
    }
  }
  var gstride = GROWS + 1;
  for (var gc2 = 0; gc2 < GCOLS; gc2++) for (var gr2 = 0; gr2 < GROWS; gr2++) {
    var ga = gc2 * gstride + gr2, gb = ga + 1, gd = (gc2 + 1) * gstride + gr2, ge = gd + 1;
    gidx.push(ga, gb, gd, gb, ge, gd);   // wound so the front face points UP (+y)
  }
  var gnorm = new Float32Array(gpos.length);
  for (var gn = 1; gn < gnorm.length; gn += 3) gnorm[gn] = 1;   // flat ground → all normals up
  var geo = new THREE_.BufferGeometry();
  geo.setAttribute('position', new THREE_.Float32BufferAttribute(gpos, 3));
  geo.setAttribute('normal', new THREE_.Float32BufferAttribute(gnorm, 3));
  geo.setAttribute('uv', new THREE_.Float32BufferAttribute(guvA, 2));
  geo.setIndex(gidx);
  tex.wrapS = tex.wrapT = THREE_.ClampToEdgeWrapping;

  var mat = new THREE_.MeshStandardMaterial({
    map: tex,
    roughness: 0.96,
    metalness: 0.0,
    side: THREE_.DoubleSide   // insurance: ground stays visible regardless of winding
  });

  var mesh = new THREE_.Mesh(geo, mat);
  mesh.name = 'cityGround';
  mesh.position.y = 0;
  mesh.receiveShadow = true;
  mesh.userData.plan = plan;

  if (ctx) {
    ctx.world = ctx.world || {};
    ctx.world.ground = { mesh: mesh, texture: tex };
    if (ctx.scene && typeof ctx.scene.add === 'function') ctx.scene.add(mesh);
  }
  return mesh;
}

// ============================================================================
// Subsystem [2] — buildBuildings(ctx)
// ----------------------------------------------------------------------------
// The architecture: district-typed instanced filler towers with floor-scale
// window textures, per-instance dark facade tints, compound massing, instanced
// rooftop clutter, restrained neon signage, the 12 preserved landmark
// skyscrapers on the plan's landmark spots, and ctx.beaconSpots for the
// street-life subsystem to blink.
//
// CONSUMES THE ACTUAL plan_ground.js SCHEMA (not the brief approximation):
//   plan.lots / plan.fringeLots : [{x, z, w, d, district, height, landmark}]
//       x,z = MIN CORNER (w along x, d along z); districts are
//       downtown | commercial | midtown | industrial | residential.
//   plan.landmarkSpots : [{name, x, z, w, d, height}] — five spots named
//       spire | glassSlab | domeHall | clockTower | antennaTower (min corner).
//   The plan lives at ctx.plan or ctx.world.plan (plan_ground stores the
//   latter); we accept either and rebuild via buildCityPlan as a last resort.
//
// TWO DELIBERATE DEVIATIONS FROM THE RAW PLAN DATA (both forced by the brief,
// which is the binding contract on the world):
//   1. Plaza exclusion. The brief demands no buildings within r<300 of the
//      origin (the camera orbits the clocktower at r about 240, so anything
//      closer would sweep through the lens). plan_ground classifies its
//      downtown at r<235, INSIDE that circle — so lots whose footprint
//      reaches inside r 310 are skipped, and landmark spots that fall in the
//      plaza are pushed radially out to r 350+ on their original azimuth.
//   2. Tower-ring promotion. With the plan's downtown swallowed by the plaza
//      the skyline would top out at ~120; the brief wants a 140-340 supertall
//      cluster near the tower. Commercial/midtown lots in the ring
//      r 320..560 are therefore promoted (h*2.1+30, capped 340, falling off
//      with radius) so a proper downtown wall rises just outside the plaza.
//      The baked ground-shadow streaks under-read for promoted lots, but at
//      0.075 alpha per streak step the mismatch is invisible.
//
// WINDOW RULE (the past TV-static bug) — numbers verified here:
//   Filler textures are a 96x128 canvas holding C=6 window columns x R=8
//   floor rows. One texture tile therefore spans R*F = 8*15 = 120 world units
//   vertically and 6 columns horizontally. So:
//       repeat.y = height/(F*R) = height/120   -> one floor per 15 units.
//         e.g. a 190-tall tower: 190/120 = 1.58 tiles = 12.7 floor rows. OK.
//         The buggy form (height/F = 12.7 TILES = 101 rows) is 8x too dense.
//       repeat.x = width/(12*C) = width/72     -> one column per ~12 units.
//         e.g. a 45-wide face: 45/72 = 0.63 tiles = 3.8 columns. OK.
//   InstancedMesh shares one repeat per material, so fillers are bucketed
//   into NARROW HEIGHT BANDS and each bucket's repeat is set from its median
//   height/width — worst-case deviation inside a band is ~+-35% of window
//   size, nowhere near the 8x error that aliased into static.
//   Landmarks keep the original per-mesh rule: an 8x8-window 64px texture
//   with repeat = size/(F*8) (e.g. Burj base 86 wide: 86/120 = 0.72 tiles =
//   5.7 columns = one per 15 units).
//
// Budget: 10 filler InstancedMeshes + 3 clutter + 1 neon + 12 landmark groups
// (58 plain meshes) = ~72 draw calls worst case, under the 80 allowed.
// Function definitions ONLY — zero top-level execution. All helpers are
// _bb-prefixed so nothing collides with plan_ground's _city* helpers when the
// files are concatenated into the page script.
// ============================================================================

// RNG/clamp are shared with the planner (_cityMulberry32 / _clamp) — one
// implementation, salted differently per subsystem.
function _bbRng(ctx, salt) {
  if (ctx && typeof ctx.rng === 'function') return ctx.rng;
  var seed = (ctx && ctx.seed) ? ctx.seed : 20260720;
  return _cityMulberry32((seed ^ (salt || 0)) >>> 0);
}

function _bbMakeCanvas(ctx) {
  if (ctx && typeof ctx.createCanvas === 'function') return ctx.createCanvas;
  if (typeof document !== 'undefined') {
    return function (w, h) {
      var c = document.createElement('canvas');
      c.width = w; c.height = h;
      return c;
    };
  }
  return null;
}

// ---------------------------------------------------------------------------
// FACADES — one pane layout shared by every map, and windows sized from the world.
//
// A facade is a sheet of C=6 bays x R=8 floors. Every map of a building — the window LIGHTS
// (emissive), the pane relief (normal), the glass/frame gloss (roughness) and the daytime glass
// (albedo) — is drawn from the same pane rectangles (_facadePane), so a lit window is exactly a
// window: no light spills across a mullion, and no pane sits dark beside a glow that misses it.
// (The lights used to be randomly sized blobs with baked halos; the landmarks used an 8-bay light
// sheet over a 6-bay relief sheet, so their lights ran across the mullions.)
//
// How many bays and floors a face gets is worked out in the vertex shader (_bbFacadeUV) from the
// mesh's FINAL world transform: a whole number of bays ~BAY units wide across each face (each side
// of a prism), and whole floors F units tall up it. So window proportions stay sane on any
// building, at any size, scale, rotation or taper. (Before, repeats were whole 6- or 8-bay sheets
// fixed per material from a bucket median, so a narrow face squeezed six bays into ten units —
// tall slivers — and landmarks, rescaled to fit their lots after their repeats were set, stretched
// further.) Roofs and caps get no window lights at all.
// ---------------------------------------------------------------------------
var __CITY_FUTURE = false;   // set by initCity3D before anything is built
var _FACADE_BAY = 12;        // target bay width, world units
var _FACADE_FLOOR = 15;      // floor height, world units (= F)
// The pane layout per theme: the classic city has punched windows in a stone/spandrel wall; the
// future city a curtain wall — wide panes, slim mullions, a slab band at each floor.
function _facadeSpec() {
  return __CITY_FUTURE
    ? { C: 6, R: 8, cell: 48, pw: 0.86, ph: 0.70, future: true }
    : { C: 6, R: 8, cell: 32, pw: 0.62, ph: 0.66, future: false };
}
function _facadePane(spec, x, y) {
  var w = spec.cell * spec.pw, h = spec.cell * spec.ph;
  return { x: x * spec.cell + (spec.cell - w) / 2, y: y * spec.cell + (spec.cell - h) / 2, w: w, h: h };
}

// Thin light lines — the building edges and rings, needles, aviation lights, sky traffic — are often
// narrower than a pixel at distance. As the camera orbits they drop in and out of the raster, and
// the bloom turned that into strobing. Each is widened in the vertex shader to at least ~1.6 px on
// screen along its thin axes, and dimmed by the same factor, so it covers whole pixels steadily
// while giving off the same light. One updater keeps the pixel size in step with the camera.
function _lineAA(mat, ctx) {
  var uPix = { value: 0.0015 };
  mat.onBeforeCompile = function (sh) {
    sh.uniforms.uLinePix = uPix;
    sh.vertexShader = sh.vertexShader
      .replace('#include <common>', '#include <common>\nuniform float uLinePix;\nvarying float vLineFade;')
      .replace('#include <begin_vertex>', '#include <begin_vertex>\n{\n  float lineFade = 1.0;\n'
        + '#ifdef USE_INSTANCING\n'
        + '  vec3 sc = vec3(length(instanceMatrix[0].xyz), length(instanceMatrix[1].xyz), length(instanceMatrix[2].xyz));\n'
        + '  vec3 cw = (modelMatrix * instanceMatrix * vec4(0.0, 0.0, 0.0, 1.0)).xyz;\n'
        + '  float minW = distance(cameraPosition, cw) * uLinePix * 1.6;\n'
        + '  vec3 kx = vec3(1.0);\n'
        + '  if (sc.x < 3.0) kx.x = max(1.0, minW / sc.x);\n'
        + '  if (sc.y < 3.0) kx.y = max(1.0, minW / sc.y);\n'
        + '  if (sc.z < 3.0) kx.z = max(1.0, minW / sc.z);\n'
        + '  transformed *= kx;\n'
        + '  lineFade = 1.0 / max(max(kx.x, kx.y), kx.z);\n'
        + '#endif\n'
        + '  vLineFade = lineFade;\n}');
    sh.fragmentShader = sh.fragmentShader
      .replace('#include <common>', '#include <common>\nvarying float vLineFade;')
      .replace('#include <color_fragment>', '#include <color_fragment>\ndiffuseColor.rgb *= vLineFade;');
  };
  mat.customProgramCacheKey = function () { return 'lineaa'; };
  if (ctx) {
    if (!ctx._lineAAU) {
      ctx._lineAAU = [];
      if (ctx.updates) ctx.updates.push(function () {
        var cam = ctx.camera, r = ctx.renderer; if (!cam || !r) return;
        var h = (r.domElement && r.domElement.height) || 1;
        var v = 2 * Math.tan(cam.fov * Math.PI / 360) / h;          // world size of one pixel at distance 1
        for (var q = 0; q < ctx._lineAAU.length; q++) ctx._lineAAU[q].value = v;
      });
    }
    ctx._lineAAU.push(uPix);
  }
  return mat;
}

// Light lines drawn as ANTI-ALIASED GLOW instead of solid boxes. A solid bar's edge is a hard step,
// and a bar a pixel or two wide flips whole pixels on and off as the camera orbits — which the
// bloom's threshold then turns into strobing (measured with the 'flickerprobe' message: the lines
// more than doubled the frame's flicker). Here each bar is widened in the vertex shader to a band
// several pixels across (and at least 2.5x its own width up close), and the fragment shader paints
// a smooth profile across it: a core with a soft edge whose width never drops below ~1 px, plus a
// faint halo, with the core's height scaled so a far, sub-pixel line gives off the light its real
// width would. A smooth profile has no edge to alias, so neither the line nor its bloom can pop.
// Drawn additively, depth-tested but not depth-writing, so buildings still hide them.
function _glowLine(mat, ctx) {
  mat.transparent = true; mat.depthWrite = false; mat.blending = THREE.AdditiveBlending;
  var uPix = { value: 0.0015 };
  mat.onBeforeCompile = function (sh) {
    sh.uniforms.uLinePix = uPix;
    sh.vertexShader = sh.vertexShader
      .replace('#include <common>', '#include <common>\nuniform float uLinePix;\nvarying vec3 vLLocal;\nvarying vec3 vLNorm;\nvarying vec3 vLThin;\nvarying float vLHalfPx;\nvarying float vLPhysHalfPx;')
      .replace('#include <begin_vertex>', '#include <begin_vertex>\n{\n'
        + '  vec3 sc = vec3(length(instanceMatrix[0].xyz), length(instanceMatrix[1].xyz), length(instanceMatrix[2].xyz));\n'
        + '  vec3 thin = vec3(step(sc.x, 3.0), step(sc.y, 3.0), step(sc.z, 3.0));\n'
        + '  float physW = min(min(mix(1e4, sc.x, thin.x), mix(1e4, sc.y, thin.y)), mix(1e4, sc.z, thin.z));\n'
        + '  vec3 cw = (modelMatrix * instanceMatrix * vec4(0.0, 0.0, 0.0, 1.0)).xyz;\n'
        + '  float pix = max(1e-5, distance(cameraPosition, cw) * uLinePix);\n'
        + '  float wideW = max(physW * 2.5, pix * 7.0);\n'
        + '  transformed *= mix(vec3(1.0), vec3(wideW) / sc, thin);\n'
        + '  vLLocal = position; vLNorm = normal; vLThin = thin;\n'
        + '  vLHalfPx = 0.5 * wideW / pix; vLPhysHalfPx = 0.5 * physW / pix;\n}');
    sh.fragmentShader = sh.fragmentShader
      .replace('#include <common>', '#include <common>\nvarying vec3 vLLocal;\nvarying vec3 vLNorm;\nvarying vec3 vLThin;\nvarying float vLHalfPx;\nvarying float vLPhysHalfPx;')
      .replace('#include <color_fragment>', '#include <color_fragment>\n{\n'
        + '  vec3 aL = abs(vLLocal) * 2.0 * vLThin;\n'
        + '  aL *= vec3(1.0) - step(vec3(0.5), abs(vLNorm));\n'          // drop the axis this face is perpendicular to
        + '  float dpx = max(max(aL.x, aL.y), aL.z) * vLHalfPx;\n'       // pixels from the line's axis
        + '  float sig = max(vLPhysHalfPx, 0.9);\n'
        + '  float amp = min(1.0, vLPhysHalfPx / sig + 0.12);\n'          // a far, thin line is dimmer, not thinner
        + '  float core = exp(-(dpx * dpx) / (sig * sig)) * amp;\n'
        + '  float halo = 0.42 * amp * exp(-(dpx * dpx) / (5.0 * sig * sig + 5.0));\n'   // the line's own glow
        + '  diffuseColor.rgb *= core + halo;\n}');
  };
  mat.customProgramCacheKey = function () { return 'glowline'; };
  if (ctx) {
    if (!ctx._lineAAU) {
      ctx._lineAAU = [];
      if (ctx.updates) ctx.updates.push(function () {
        var cam = ctx.camera, r = ctx.renderer; if (!cam || !r) return;
        var h = (r.domElement && r.domElement.height) || 1;
        var v = 2 * Math.tan(cam.fov * Math.PI / 360) / h;
        for (var q = 0; q < ctx._lineAAU.length; q++) ctx._lineAAU[q].value = v;
      });
    }
    ctx._lineAAU.push(uPix);
  }
  return mat;
}

// Window tiling from the world transform (see above). mode 'box': a unit box (fillers, landmark
// boxes) — each face's width is the length of the local axis it spans, after scaling. mode 'poly':
// a CylinderGeometry/LatheGeometry of `seg` sides and local max radius rLocal — bays come in whole
// multiples per side, so every corner lands on a mullion. hLocal: the geometry's own height (1 for
// the unit shapes, the profile height for a lathe).
function _bbFacadeUV(mat, o) {
  o = o || {};
  var mode = o.mode === 'poly' ? 'poly' : 'box';
  var uni = { uRLocal: { value: o.rLocal || 0.5 }, uSeg: { value: o.seg || 12 }, uHLocal: { value: o.hLocal || 1 } };
  var body = '{\n'
    + '  mat3 FM = mat3(modelMatrix);\n'
    + '#ifdef USE_INSTANCING\n  FM = FM * mat3(instanceMatrix);\n#endif\n'
    + '  float wallH = length(FM * vec3(0.0, 1.0, 0.0)) * uHLocal;\n'
    + '  float floors = max(1.0, floor(wallH / ' + _FACADE_FLOOR.toFixed(1) + ' + 0.5));\n'
    + (mode === 'box'
      ? '  vec3 tl = abs(normal.x) > 0.5 ? vec3(0.0, 0.0, 1.0) : vec3(1.0, 0.0, 0.0);\n'
        + '  float bays = max(1.0, floor(length(FM * tl) / ' + _FACADE_BAY.toFixed(1) + ' + 0.5));\n'
      : '  float side = 2.0 * uRLocal * sin(3.14159265 / uSeg) * length(FM * vec3(1.0, 0.0, 0.0));\n'
        + '  float bays = uSeg * max(1.0, floor(side / ' + _FACADE_BAY.toFixed(1) + ' + 0.5));\n')
    + '  vec2 fuv = vec2(uv.x * bays / 6.0, uv.y * floors / 8.0);\n'
    + '#ifdef USE_MAP\n  vMapUv = fuv;\n#endif\n'
    + '#ifdef USE_EMISSIVEMAP\n  vEmissiveMapUv = fuv;\n#endif\n'
    + '#ifdef USE_NORMALMAP\n  vNormalMapUv = fuv;\n#endif\n'
    + '#ifdef USE_ROUGHNESSMAP\n  vRoughnessMapUv = fuv;\n#endif\n'
    + '  vFacadeWall = abs(normal.y) < 0.7 ? 1.0 : 0.0;\n'   // roofs and caps: no window lights
    + '}';
  mat.onBeforeCompile = function (sh) {
    sh.uniforms.uRLocal = uni.uRLocal; sh.uniforms.uSeg = uni.uSeg; sh.uniforms.uHLocal = uni.uHLocal;
    sh.vertexShader = sh.vertexShader
      .replace('#include <common>', '#include <common>\nuniform float uRLocal;\nuniform float uSeg;\nuniform float uHLocal;\nvarying float vFacadeWall;')
      .replace('#include <uv_vertex>', '#include <uv_vertex>\n' + body);
    sh.fragmentShader = sh.fragmentShader
      .replace('#include <common>', '#include <common>\nvarying float vFacadeWall;')
      .replace('#include <emissivemap_fragment>', '#include <emissivemap_fragment>\ntotalEmissiveRadiance *= vFacadeWall;');
  };
  mat.customProgramCacheKey = function () { return 'facade|' + mode; };
  mat.userData.facadeUV = uni;
}

// Window LIGHTS: each pane either dark or lit, and a lit pane fills exactly its rectangle. Inside
// it: a ceiling-to-floor falloff, some blinds half drawn, and a dim glow in a few unlit rooms, so
// the lit windows read as rooms rather than flat stickers. The classic city mixes warm lamplight
// with cool offices; the future city is cool white / ice blue / violet, lit in runs along each
// floor (open-plan offices), which gives it its ribbons without breaking the panes. Bloom supplies
// the glow at night, so nothing is painted outside a pane.
function _bbWinTexture(THREE_, makeCanvas, rand, pal, density) {
  var sp = _facadeSpec(), C = sp.C, R = sp.R, cell = sp.cell, W = C * cell, H = R * cell;
  var c = makeCanvas(W, H), g = c.getContext('2d');
  g.fillStyle = '#04050a'; g.fillRect(0, 0, W, H);
  var WARM = ['#ffd9a0', '#ffcf8a', '#ffe6c0', '#ffbe78', '#fff2d6', '#ffc980'];
  var COOL = ['#cfe0ff', '#bcd4ff', '#dfeaff'];
  var FUTC = ['#e2f6ff', '#c8ecff', '#b0e0ff', '#e8ecff', '#d6ccff', '#bff4ff'];
  var coolBias = Math.max(0.12, Math.min(0.45, density * 0.7));
  function paneColour() {
    if (sp.future) return FUTC[(rand() * FUTC.length) | 0];
    var set = rand() > coolBias ? WARM : COOL;
    return set[(rand() * set.length) | 0];
  }
  for (var y = 0; y < R; y++) {
    var darkFloor = rand() < 0.12;
    var run = rand() < density, runCol = paneColour();           // future: runs of lit bays
    for (var x = 0; x < C; x++) {
      var p = _facadePane(sp, x, y);
      var lit;
      if (sp.future) { if (rand() < 0.3) { run = rand() < density + 0.1; runCol = paneColour(); } lit = run && !darkFloor; }
      else lit = !darkFloor && rand() < density;
      if (!lit) {
        if (rand() < 0.10) { g.globalAlpha = 0.10; g.fillStyle = '#8aa0c0'; g.fillRect(p.x + 1, p.y + 1, p.w - 2, p.h - 2); g.globalAlpha = 1; }
        continue;
      }
      var col = sp.future ? runCol : paneColour();
      var b = 0.55 + rand() * 0.45;
      var gr = g.createLinearGradient(0, p.y, 0, p.y + p.h);     // ceiling light falls off toward the floor
      gr.addColorStop(0, col); gr.addColorStop(1, col);
      g.globalAlpha = b; g.fillStyle = gr; g.fillRect(p.x + 1, p.y + 1, p.w - 2, p.h - 2);
      g.globalAlpha = 0.22; g.fillStyle = '#000';
      g.fillRect(p.x + 1, p.y + p.h * 0.62, p.w - 2, p.h * 0.38 - 1);   // lower part of the room is dimmer
      if (rand() < 0.22) {                                        // blinds part drawn
        var bh = (0.25 + rand() * 0.4) * (p.h - 2);
        g.globalAlpha = 0.6; g.fillStyle = sp.future ? '#0a1220' : '#1a1208';
        g.fillRect(p.x + 1, p.y + 1, p.w - 2, bh);
      }
      g.globalAlpha = 1;
    }
  }
  var t = new THREE_.CanvasTexture(c);
  t.colorSpace = THREE_.SRGBColorSpace;
  t.magFilter = THREE_.LinearFilter; t.minFilter = THREE_.LinearMipmapLinearFilter; t.generateMipmaps = true;
  t.wrapS = t.wrapT = THREE_.RepeatWrapping; t.anisotropy = 8; t.needsUpdate = true;
  return t;
}

// ---------------------------------------------------------------------------
// Facade PBR maps — albedo / normal / roughness, drawn from the same pane rectangles as the window
// lights above, so by day the glass, frames and relief sit exactly where the lights are at night.
// Classic: stone/spandrel wall, raised pilasters, recessed punched panes with a frame ridge.
// Future: curtain wall — slim mullions, a slab band at each floor, wide panes; dark metal spandrel.
// Generated once; materials clone them (the shader sets the tiling, see _bbFacadeUV).
// ---------------------------------------------------------------------------
function _bbFacadeMaps(THREE_, makeCanvas, rand) {
  var sp = _facadeSpec(), C = sp.C, R = sp.R, cell = sp.cell, W = C * cell, H = R * cell;
  var x, y, gi, p;

  function tex(cv, srgb) {
    var t = new THREE_.CanvasTexture(cv);
    if (srgb) t.colorSpace = THREE_.SRGBColorSpace;
    t.wrapS = t.wrapT = THREE_.RepeatWrapping;
    t.magFilter = THREE_.LinearFilter;
    t.minFilter = THREE_.LinearMipmapLinearFilter;
    t.generateMipmaps = true;
    t.anisotropy = 8;
    t.needsUpdate = true;
    return t;
  }

  // ---- height field (source for the normal map) ----------------------------
  var hc = makeCanvas(W, H), hg = hc.getContext('2d');
  hg.fillStyle = '#808080'; hg.fillRect(0, 0, W, H);   // wall sits at mid height
  for (gi = 0; gi < W * H * (sp.future ? 0.01 : 0.05); gi++) {   // concrete grain (metal: barely any)
    var gv = 128 + (((rand() - 0.5) * 26) | 0);
    hg.fillStyle = 'rgb(' + gv + ',' + gv + ',' + gv + ')';
    hg.fillRect((rand() * W) | 0, (rand() * H) | 0, 1, 1);
  }
  if (sp.future) {
    hg.fillStyle = 'rgba(190,190,190,0.6)';              // slab band at each floor
    for (y = 0; y < R; y++) hg.fillRect(0, y * cell + cell - Math.max(2, cell * 0.08), W, Math.max(2, cell * 0.08));
  } else {
    hg.fillStyle = 'rgba(198,198,198,0.5)';              // raised pilasters between bays
    for (x = 0; x <= C; x++) hg.fillRect(x * cell - 1, 0, 2, H);
  }
  for (y = 0; y < R; y++) for (x = 0; x < C; x++) {
    p = _facadePane(sp, x, y);
    hg.fillStyle = '#3c3c3c'; hg.fillRect(p.x, p.y, p.w, p.h);           // recessed glass
    hg.strokeStyle = '#dcdcdc'; hg.lineWidth = sp.future ? 1.5 : 2;
    hg.strokeRect(p.x - 1, p.y - 1, p.w + 2, p.h + 2);                   // frame / mullion ridge
  }

  // ---- albedo --------------------------------------------------------------
  var ac = makeCanvas(W, H), ag = ac.getContext('2d');
  ag.fillStyle = sp.future ? '#3a4352' : '#d8d4cc'; ag.fillRect(0, 0, W, H);   // spandrel: dark metal / light stone
  for (gi = 0; gi < W * H * (sp.future ? 0.02 : 0.06); gi++) {
    var av = (sp.future ? 70 : 200) + (((rand() - 0.5) * (sp.future ? 20 : 60)) | 0);
    ag.fillStyle = 'rgba(' + av + ',' + (av - 4) + ',' + (av - (sp.future ? 0 : 14)) + ',0.5)';
    ag.fillRect((rand() * W) | 0, (rand() * H) | 0, 1, 1);
  }
  for (y = 0; y < R; y++) for (x = 0; x < C; x++) {
    p = _facadePane(sp, x, y);
    ag.fillStyle = sp.future ? '#3b536f' : '#49525f'; ag.fillRect(p.x, p.y, p.w, p.h);   // daytime glass
    ag.strokeStyle = sp.future ? '#8e9bb0' : '#b9b4a8'; ag.lineWidth = sp.future ? 1.5 : 2;
    ag.strokeRect(p.x - 1, p.y - 1, p.w + 2, p.h + 2);                   // frame
  }

  // ---- roughness (smooth panes, matte frames) -------------------------------
  var rc = makeCanvas(W, H), rg = rc.getContext('2d');
  rg.fillStyle = sp.future ? '#8a8a8a' : '#c8c8c8'; rg.fillRect(0, 0, W, H);
  for (y = 0; y < R; y++) for (x = 0; x < C; x++) {
    p = _facadePane(sp, x, y);
    var rv = (sp.future ? 18 : 26) + ((rand() * (sp.future ? 22 : 40)) | 0);   // glass = smooth, per-pane jitter
    rg.fillStyle = 'rgb(' + rv + ',' + rv + ',' + rv + ')';
    rg.fillRect(p.x, p.y, p.w, p.h);
  }

  // ---- normal map from the height field (Sobel) ----------------------------
  var src = hg.getImageData(0, 0, W, H).data;
  var nc = makeCanvas(W, H), ng = nc.getContext('2d');
  var nimg = ng.createImageData(W, H), nd = nimg.data;
  function hAt(px, py) { px = (px + W) % W; py = (py + H) % H; return src[(py * W + px) * 4]; }
  var strength = 2.2;
  for (y = 0; y < H; y++) for (x = 0; x < W; x++) {
    var dx = (hAt(x - 1, y) - hAt(x + 1, y)) / 255 * strength;
    var dy = (hAt(x, y - 1) - hAt(x, y + 1)) / 255 * strength;
    var len = Math.sqrt(dx * dx + dy * dy + 1);
    var idx = (y * W + x) * 4;
    nd[idx]     = ((dx / len) * 0.5 + 0.5) * 255;
    nd[idx + 1] = ((dy / len) * 0.5 + 0.5) * 255;
    nd[idx + 2] = (1 / len) * 255;
    nd[idx + 3] = 255;
  }
  ng.putImageData(nimg, 0, 0);

  return { albedo: tex(ac, true), rough: tex(rc, false), normal: tex(nc, false) };
}

// ---------------------------------------------------------------------------
// Rooftop texture — flat gravel/tar roofs with a parapet edge, a couple of
// HVAC units (soft baked shadow for depth), vents and a hatch. Fills the box
// TOP face so roofs stop reading as more window wall. One per material for
// per-building variety; repeat stays 1 (ClampToEdge) so the parapet frames the
// roof edge exactly once instead of tiling into the interior.
// ---------------------------------------------------------------------------
function _bbRoofTexture(THREE_, makeCanvas, rand) {
  var S = 256, c = makeCanvas(S, S), g = c.getContext('2d');
  // gravel/tar base + grain
  var base = 42 + ((rand() * 12) | 0);
  g.fillStyle = 'rgb(' + base + ',' + (base - 3) + ',' + (base - 7) + ')';
  g.fillRect(0, 0, S, S);
  var i;
  for (i = 0; i < S * S * 0.10; i++) {
    var gv = base + (((rand() - 0.5) * 34) | 0);
    g.fillStyle = 'rgba(' + gv + ',' + gv + ',' + (gv - 4) + ',0.5)';
    g.fillRect((rand() * S) | 0, (rand() * S) | 0, 1, 1);
  }
  // parapet: darker inset field with a lighter raised rim
  g.strokeStyle = 'rgba(20,19,17,0.9)'; g.lineWidth = 10;
  g.strokeRect(8, 8, S - 16, S - 16);
  g.strokeStyle = 'rgba(120,116,106,0.55)'; g.lineWidth = 3;
  g.strokeRect(6, 6, S - 12, S - 12);

  function shadowBox(x, y, w, h, col, top) {
    g.save();
    g.shadowColor = 'rgba(0,0,0,0.55)'; g.shadowBlur = 10;
    g.shadowOffsetX = 5; g.shadowOffsetY = 6;
    g.fillStyle = col; g.fillRect(x, y, w, h);
    g.restore();
    if (top) {                               // grille lines on the unit top
      g.strokeStyle = 'rgba(0,0,0,0.35)'; g.lineWidth = 1;
      for (var k = y + 4; k < y + h - 2; k += 4) { g.beginPath(); g.moveTo(x + 3, k); g.lineTo(x + w - 3, k); g.stroke(); }
    }
  }
  // 1–3 HVAC units
  var units = 1 + ((rand() * 3) | 0);
  for (i = 0; i < units; i++) {
    var uw = 26 + (rand() * 40) | 0, uh = 22 + (rand() * 34) | 0;
    var ux = 34 + rand() * (S - 68 - uw), uy = 34 + rand() * (S - 68 - uh);
    shadowBox(ux, uy, uw, uh, 'rgb(' + (96 + (rand() * 24 | 0)) + ',' + (98) + ',' + (104) + ')', true);
  }
  // roof-access hatch
  if (rand() < 0.7) { var hs = 18 + (rand() * 10 | 0); shadowBox(30 + rand() * 60, 30 + rand() * 60, hs, hs, '#5a4a3a', false); }
  // vents / pipes
  var vents = 2 + ((rand() * 4) | 0);
  for (i = 0; i < vents; i++) {
    g.save(); g.shadowColor = 'rgba(0,0,0,0.5)'; g.shadowBlur = 6; g.shadowOffsetY = 3;
    g.fillStyle = '#1d1c1a'; g.beginPath();
    g.arc(40 + rand() * (S - 80), 40 + rand() * (S - 80), 3 + rand() * 4, 0, 6.2832); g.fill();
    g.restore();
  }
  var t = new THREE_.CanvasTexture(c);
  t.colorSpace = THREE_.SRGBColorSpace;
  t.wrapS = t.wrapT = THREE_.ClampToEdgeWrapping;
  t.magFilter = THREE_.LinearFilter;
  t.minFilter = THREE_.LinearMipmapLinearFilter;
  t.generateMipmaps = true; t.anisotropy = 4; t.needsUpdate = true;
  return t;
}

// ---------------------------------------------------------------------------
// The 12 landmark builders, PRESERVED from app/botc_server.py lines 2128-2141
// (silhouettes intact, lightly re-commented). Returned as a named map plus a
// footprint/height table used to fit each one onto its lot. All geometry is
// built at the original scale; placement scales the whole group.
// ---------------------------------------------------------------------------
function _bbLandmarkKit(THREE_, F, winTex, glassMats, envMap, facade) {
  var boxGeo = new THREE_.BoxGeometry(1, 1, 1);
  var V2 = THREE_.Vector2;
  // Window tiling: every glass surface gets _bbFacadeUV (boxP / cylP / the gherkin's lathe), which
  // sizes bays and floors from the mesh's FINAL world transform — after the fitter below rescales
  // the landmark onto its lot — and shares one pane layout across lights, relief and gloss.

  function glass(tint) {
    var t = winTex;   // shared: the shader tiles it per face (_bbFacadeUV), so no per-mesh clone or repeat
    // Cool glass tint. The OLD code lifted this toward near-white (l>=0.5),
    // which — on a smooth mirror surface reflecting the PMREM-blurred sky —
    // produced a milky plastic column. Keep it a darker steel-blue so the
    // reflection reads as tinted glass, not polished chrome.
    var c = new THREE_.Color(tint || 0x0c0e16), hsl = {};
    c.getHSL(hsl);
    c.setHSL(hsl.h, Math.min(Math.max(hsl.s, 0.10), 0.28), 0.34 + hsl.l * 0.12);
    // Reflective glass when a sky envMap is available — these are the biggest,
    // most visible towers, so mirrored sky sells them as skyscrapers. The pane
    // normal + roughness maps break the reflection into a real curtain-wall
    // grid instead of one smooth smear.
    var m;
    if (envMap) {
      var nMap = facade.normal, rMap = facade.rough;   // shared, as above
      m = new THREE_.MeshStandardMaterial({
        color: c, emissive: 0xffffff, emissiveMap: t, emissiveIntensity: 1,
        metalness: 0.72, roughness: 1.0, roughnessMap: rMap,   // panes smooth, frames matte
        normalMap: nMap, normalScale: new V2(0.55, 0.55),
        envMap: envMap, envMapIntensity: 1.25
      });
      m.userData.glass = true;
    } else {
      m = new THREE_.MeshLambertMaterial({
        color: c, emissive: 0xffffff, emissiveMap: t, emissiveIntensity: 1
      });
    }
    m.userData.dayColor = c.clone();            // base albedo; bbStep scales this per frame
    glassMats.push(m);
    return m;
  }
  function metal(c) { return new THREE_.MeshLambertMaterial({ color: (c || 0x5f4636) }); }
  // Real metal, not gold paint. metal() above is a MeshLambertMaterial: no metalness,
  // no roughness, no reflection -- so crowns, masts and finials rendered as flat tan
  // shapes that read as yellow plastic against the sky. A standard material at
  // metalness 1 with the sky envMap mirrors its surroundings the way stainless steel
  // does: it picks up the maroon sky and the low sun instead of sitting there as a
  // block of colour, and it stops looking like a different material to the city.
  function shinyMetal(c) {
    if (!envMap) return new THREE_.MeshLambertMaterial({ color: (c || 0xaab2bb) });
    var m = new THREE_.MeshStandardMaterial({
      color: (c || 0xaab2bb), metalness: 1.0, roughness: 0.24,
      envMap: envMap, envMapIntensity: 1.5
    });
    m.userData.dayColor = m.color.clone();
    // Same reflection curve as the glass: a bright day-sky mirror at night is wrong.
    m.userData.glass = true;
    glassMats.push(m);
    return m;
  }
  function boxP(w, h, dp, y0, tint, solid) {
    var mat = solid ? metal(tint) : glass(tint);
    var m = new THREE_.Mesh(boxGeo, mat);
    m.scale.set(w, h, dp);
    m.position.y = y0 + h / 2;
    if (!solid) _bbFacadeUV(mat, { mode: 'box' });   // windows from the final (fitted) size, per face
    return m;
  }
  function cylP(topR, botR, h, seg, y0, tint, solid, shiny) {
    var mat = shiny ? shinyMetal(tint) : (solid ? metal(tint) : glass(tint));
    var m = new THREE_.Mesh(new THREE_.CylinderGeometry(topR, botR, 1, seg), mat);
    m.scale.set(1, h, 1);
    m.position.y = y0 + h / 2;
    if (!solid && !shiny) _bbFacadeUV(mat, { mode: 'poly', rLocal: Math.max(topR, botR), seg: seg });
    return m;
  }
  var V = THREE_.Vector2;

  // Crown lighting as an emissive MAP, not a flat emissive colour. A landmark crown isn't a
  // slab of glowing metal after dark — it's picked out by rows of bulbs strung along its
  // setbacks, with the metal between them staying dark. Black base = unlit; only the bulbs
  // carry light, so the tiers keep their shape at night instead of turning into one blob.
  var _crownTex = null;
  function crownLightMap() {
    if (_crownTex) return _crownTex;
    var S = 256, c = document.createElement('canvas'); c.width = c.height = S;
    var g = c.getContext('2d');
    g.fillStyle = '#000'; g.fillRect(0, 0, S, S);
    function bulbs(y, n, r, a) {
      for (var i = 0; i < n; i++) {
        var x = (i + 0.5) * S / n;
        var rg = g.createRadialGradient(x, y, 0, x, y, r);
        rg.addColorStop(0.0, 'rgba(255,232,186,' + a + ')');
        rg.addColorStop(0.40, 'rgba(255,196,116,' + (a * 0.55) + ')');
        rg.addColorStop(1.0, 'rgba(255,176,86,0)');
        g.fillStyle = rg; g.beginPath(); g.arc(x, y, r, 0, Math.PI * 2); g.fill();
      }
    }
    bulbs(S * 0.20, 26, S * 0.034, 1.00);   // bright row along the tier's upper rim
    bulbs(S * 0.62, 20, S * 0.028, 0.80);   // sparser row below it
    var t = new THREE_.CanvasTexture(c);
    t.wrapS = t.wrapT = THREE_.RepeatWrapping;
    t.repeat.set(3, 1);                      // wrap the bulb run around the four faces
    _crownTex = t;
    return t;
  }

  var builders = {
    // Burj Khalifa: telescoping square tiers to a needle.
    burj: function () {
      var g = new THREE_.Group(), y = 0, w = 86, i;
      for (i = 0; i < 9; i++) { g.add(boxP(w, 38, w, y, 0x0e1018)); y += 38; w *= 0.86; }
      g.add(cylP(0.4, 3, 120, 8, y, 0x9aa3ad, true, true));
      return g;
    },
    // The Shard: a glass body that tapers only mildly (so the window grid
    // doesn't compress to slivers), capped by a SOLID metal spire for the tip.
    // The old version ran one cone all the way to a 1.2 point — the windows got
    // squeezed into warped wedges near the top ("concerning"). Splitting it lets
    // the panes read cleanly on the body and the pointed tip be a clean spire.
    shard: function () {
      var g = new THREE_.Group();
      var body = cylP(16, 44, 232, 4, 0, 0x0a1016);          // glass body: 44 -> 16, mild taper
      body.rotation.y = Math.PI / 4;
      g.add(body);
      // Spire tip: SMOOTH reflective glass (same glass family as the body) — no
      // window/relief maps, so the panes don't warp as the cone narrows to a point.
      var spire = cylP(0.6, 16, 128, 4, 232, 0x0a1016);      // glass (not solid)
      spire.rotation.y = Math.PI / 4;
      spire.material.emissiveMap = null; spire.material.normalMap = null;
      spire.material.roughnessMap = null; spire.material.roughness = 0.12;
      spire.material.needsUpdate = true;
      g.add(spire);
      return g;
    },
    // Empire State: classic setbacks + mast.
    empire: function () {
      var g = new THREE_.Group(), y = 0;
      g.add(boxP(140, 120, 110, y, 0x141016)); y += 120;
      g.add(boxP(88, 140, 78, y, 0x141016)); y += 140;
      g.add(boxP(52, 86, 48, y, 0x141016)); y += 86;
      g.add(boxP(28, 36, 26, y, 0x141016)); y += 36;
      g.add(cylP(1, 3, 90, 10, y, 0x9aa3ad, true, true));
      return g;
    },
    // Chrysler: shaft + shrinking crown tiers + needle.
    // The crown is FOUR-sided and rotated to line its faces up with the shaft below. It used
    // to be 12-gon cones, which read as a round hat awkwardly balanced on a square tower —
    // the silhouette never resolved into one building. Square tiers make it read as setbacks.
    chrysler: function () {
      var g = new THREE_.Group(), y = 0;
      g.add(boxP(78, 220, 78, y, 0x161018)); y += 220;
      var r = 52, i;   // circumradius: face-to-face is r*sqrt(2), just inside the 78 shaft
      for (i = 0; i < 5; i++) {
        var tier = cylP(r * 0.6, r, 18, 4, y, 0xaab2bb, true, true);
        tier.rotation.y = Math.PI / 4;                 // flats parallel to the shaft's faces
        // Floodlit after dark. Unlit, the crown simply vanished into the night sky and the
        // tower lost the thing that identifies it. Registering the material with the window
        // set puts it on the same day/night curve as every other light in the city.
        tier.material.emissive = new THREE_.Color(0xffffff);   // white: the MAP carries the colour
        tier.material.emissiveMap = crownLightMap();
        tier.material.emissiveIntensity = 0;
        tier.material.needsUpdate = true;
        tier.material.userData.dayColor = tier.material.color.clone();
        glassMats.push(tier.material);
        g.add(tier);
        y += 18; r *= 0.72;
      }
      g.add(cylP(0.3, 2, 66, 8, y, 0xc2c9d1, true, true));
      return g;
    },
    // Gherkin: lathe of a sine-bulged profile.
    gherkin: function () {
      // 30 St Mary Axe: a BULLET — solid base flat on the ground, widest ~35%
      // up, tapering to a blunt rounded tip. The old profile tapered to a point
      // at BOTH ends, producing a spindle/almond rather than a building.
      var H = 300, R = 56, N = 22, pts = [], i;
      for (i = 0; i <= N; i++) {
        var t = i / N, yy = t * H;
        var bulge = Math.sqrt(Math.max(0, 1 - Math.pow((t - 0.35) / 0.75, 2)));   // wide body, centred low
        var topTaper = t < 0.7 ? 1 : (1 - (t - 0.7) / 0.3 * 0.82);                // draw the top third to a blunt cap
        var rr = Math.max(4, R * bulge * topTaper);
        pts.push(new V(rr, yy));
      }
      var mat = glass(0x0c1414);
      var m = new THREE_.Mesh(new THREE_.LatheGeometry(pts, 28), mat);
      _bbFacadeUV(mat, { mode: 'poly', rLocal: R, seg: 28, hLocal: H });
      var g = new THREE_.Group();
      g.add(m);
      return g;
    },
    // Taipei 101: base + 8 flaring pagoda segments + spire.
    taipei: function () {
      var g = new THREE_.Group(), y = 0, i;
      g.add(boxP(118, 86, 118, y, 0x101418)); y += 86;
      for (i = 0; i < 8; i++) {
        var m = cylP(44, 34, 34, 4, y, 0x0e141a);
        m.rotation.y = Math.PI / 4;
        g.add(m); y += 34;
      }
      g.add(cylP(0.3, 4, 78, 8, y, 0x9aa3ad, true, true));
      return g;
    },
    // One WTC: tapered octagonal prism + antenna.
    onewtc: function () {
      var g = new THREE_.Group();
      var m = cylP(30, 46, 340, 8, 0, 0x0a1016);
      m.rotation.y = Math.PI / 8;
      g.add(m);
      g.add(cylP(0.4, 1.5, 90, 8, 340, 0xc2c9d1, true, true));
      return g;
    },
    // Bank of China: three interlocking triangular prisms of rising height.
    boc: function () {
      var g = new THREE_.Group();
      var tri = function (h, x, z) {
        var m = cylP(38, 38, h, 3, 0, 0x0e1220);
        m.position.x = x; m.position.z = z;
        m.rotation.y = Math.PI / 6;
        return m;
      };
      g.add(tri(150, 0, 0));
      g.add(tri(240, 12, -8));
      g.add(tri(330, -6, 10));
      g.add(cylP(0.3, 1, 58, 6, 330, 0x9aa3ad, true, true));
      return g;
    },
    // Transamerica: a single slender 4-sided pyramid.
    transam: function () {
      var g = new THREE_.Group();
      var m = cylP(0.5, 40, 300, 4, 0, 0x121016);
      m.rotation.y = Math.PI / 4;
      g.add(m);
      return g;
    },
    // Petronas (one tower of the pair): stacked shrinking drums + pinnacle.
    petronas: function () {
      var g = new THREE_.Group(), y = 0, r = 46, i;
      for (i = 0; i < 6; i++) { g.add(cylP(r, r, 46, 16, y, 0x0c1018)); y += 46; r *= 0.9; }
      g.add(cylP(0.3, 3, 80, 10, y, 0xc2c9d1, true, true));
      return g;
    },
    // Turning Torso: 9 slab segments, each twisted a little further.
    torso: function () {
      var g = new THREE_.Group(), y = 0, i;
      for (i = 0; i < 9; i++) {
        var m = boxP(44, 34, 28, y, 0x101822);
        m.rotation.y = i * 0.14;
        g.add(m); y += 34;
      }
      return g;
    },
    // Flatiron: a low triangular prism, stretched on one axis.
    flatiron: function () {
      var g = new THREE_.Group();
      var m = cylP(40, 40, 120, 3, 0, 0x161018);
      m.scale.z = 1.7;
      g.add(m);
      return g;
    },

    // ---- Additional silhouettes, to fill the emptier lots ------------------
    // Each is built from the same boxP/cylP primitives, and each is chosen to read
    // DIFFERENTLY at skyline distance — a hole, a lean, a needle, a bulb, a cross, a
    // stack — since at this range only the outline survives.

    // Grande Arche / CCTV: two legs carrying a span, leaving a hole in the skyline.
    // The negative space is the whole point — nothing else on the roster has it.
    arch: function () {
      var g = new THREE_.Group(), H = 250, LEG = 40, SPAN = 150;
      var l = boxP(LEG, H, 52, 0, 0x121820); l.position.x = -(SPAN - LEG) / 2; g.add(l);
      var r = boxP(LEG, H, 52, 0, 0x121820); r.position.x = (SPAN - LEG) / 2; g.add(r);
      var top = boxP(SPAN, 44, 52, H, 0x121820); g.add(top);           // the lintel closes the arch
      var base = boxP(SPAN + 26, 16, 68, -16, 0x0f141a, true); g.add(base);
      return g;
    },

    // Stepped ziggurat: broad plinth climbing in setbacks to a small crown. Reads as
    // MASS rather than height — a useful counterweight among all the needles.
    ziggurat: function () {
      var g = new THREE_.Group(), y = 0, w = 150, i;
      for (i = 0; i < 7; i++) {
        g.add(boxP(w, 32, w, y, 0x141019));
        y += 32; w *= 0.82;
      }
      g.add(cylP(2, 5, 40, 6, y, 0xaab2bb, true, true));                     // small finial
      return g;
    },

    // Sail: a slab that leans as it rises, each floor plate offset and narrowed.
    // The lean is what identifies it — everything else on the skyline is plumb.
    sail: function () {
      var g = new THREE_.Group(), y = 0, w = 96, dp = 30, i;
      for (i = 0; i < 12; i++) {
        var m = boxP(w, 26, dp, y, 0x0d1620);
        // Was i * 3.4 -- 37 units of sideways drift over 312 of height. Because each
        // floor plate is a full box rather than a sheared one, that did not read as a
        // designed lean; it read as a stack of slabs sliding apart. A tenth of it gives
        // the silhouette a slight sail-like rake while staying plumb.
        m.position.x = i * 0.35;
        g.add(m);
        y += 26; w *= 0.94;
      }
      return g;
    },

    // Obelisk: a wide podium under a tall tapered needle — the tallest thing around,
    // and almost pure vertical line.
    obelisk: function () {
      var g = new THREE_.Group();
      g.add(boxP(96, 44, 96, 0, 0x11151c, true));
      var sh = cylP(9, 34, 330, 4, 44, 0x141a22);
      sh.rotation.y = Math.PI / 4;                                     // flats face the streets
      g.add(sh);
      g.add(cylP(0.5, 9, 46, 4, 374, 0xc2c9d1, true, true));
      return g;
    },

    // Observation tower: slim concrete shaft, a flared pod two-thirds up, then a mast.
    // The bulb high on a thin stem is unmistakable in outline.
    obsTower: function () {
      var g = new THREE_.Group();
      g.add(cylP(13, 21, 250, 14, 0, 0x6a6259, true));                 // shaft
      g.add(cylP(40, 26, 22, 18, 214, 0x0e1620));                      // pod underside flare
      g.add(cylP(34, 40, 16, 18, 236, 0x0e1620));                      // pod glass ring
      g.add(cylP(9, 13, 26, 12, 252, 0x6a6259, true));                 // above-pod shaft
      g.add(cylP(0.6, 4, 96, 8, 278, 0xaab2bb, true, true));                 // mast
      return g;
    },

    // Cruciform tower: two slabs crossed on plan, so it keeps a strong profile from
    // every camera angle instead of turning edge-on and vanishing like a flat slab.
    crossTower: function () {
      var g = new THREE_.Group(), H = 300;
      g.add(boxP(120, H, 34, 0, 0x101820));
      g.add(boxP(34, H, 120, 0, 0x101820));
      g.add(boxP(140, 18, 140, -18, 0x0f141a, true));                  // podium
      g.add(boxP(46, 26, 46, H, 0x1a222c, true));                      // plant room cap
      return g;
    }
  };

  // Nominal footprint (widest horizontal extent) and total height of each
  // builder at scale 1 — used to fit a landmark onto its lot.
  var dims = {
    burj: { f: 86, h: 462 }, shard: { f: 62, h: 360 }, empire: { f: 140, h: 472 },
    chrysler: { f: 78, h: 376 }, gherkin: { f: 112, h: 300 }, taipei: { f: 118, h: 436 },
    onewtc: { f: 88, h: 430 }, boc: { f: 92, h: 388 }, transam: { f: 57, h: 300 },
    petronas: { f: 92, h: 356 }, torso: { f: 52, h: 306 }, flatiron: { f: 76, h: 120 },
    // New silhouettes. f = widest horizontal extent, h = total height at scale 1 — the
    // fitter uses these to size each one onto its lot, so they must match the geometry above.
    arch: { f: 176, h: 294 }, ziggurat: { f: 150, h: 264 }, sail: { f: 134, h: 312 },
    obelisk: { f: 96, h: 420 }, obsTower: { f: 80, h: 374 }, crossTower: { f: 140, h: 326 }
  };
  return { builders: builders, dims: dims };
}

// ---------------------------------------------------------------------------
// buildBuildings(ctx) — the whole subsystem. Adds a single root group to the
// scene, sets ctx.beaconSpots, registers one update fn for day/night/dread
// window behaviour, and returns { group, beaconSpots, drawCalls }.
// ---------------------------------------------------------------------------
function buildBuildings(ctx) {
  var THREE_ = (ctx && ctx.THREE) || (typeof THREE !== 'undefined' ? THREE : null);
  if (!THREE_) return null;                          // never break the page

  var plan = (ctx && ctx.plan) || (ctx && ctx.world && ctx.world.plan) || null;
  if (!plan && typeof buildCityPlan === 'function') plan = buildCityPlan(ctx);
  if (!plan || !plan.lots || !plan.lots.length) return null;

  var makeCanvas = _bbMakeCanvas(ctx);
  if (!makeCanvas) return null;

  var rand = _bbRng(ctx, 0xb17d);
  var F = (ctx && ctx.F) || 15;
  // Clear apron around the clocktower plaza. Was 310 — a huge bare disc that
  // left ~15 lot-blocks near the board empty. The tower's own plaza furniture
  // only reaches r~46, so 130 keeps a clean square around the tower while
  // letting the downtown core build right up to it (fills the empty ring).
  var PLAZA_R = 130;
  var root = new THREE_.Group();
  root.name = 'cityBuildings';

  // --- Sky-reflection environment for glass towers --------------------------
  // A maroon-sky gradient, PMREM-filtered, applied as an envMap ON THE TOWER
  // MATERIALS ONLY (not scene.environment) so it gives glass towers their
  // reflection WITHOUT dumping maroon image-based light onto the ground and
  // every other building — that global IBL was washing the whole scene out
  // (the "funky lighting"). Matte houses/shops stay Lambert and ignore it.
  // Best-effort: if renderer or PMREM is missing, towers build non-reflective.
  var envMap = null;
  try {
    if (ctx.renderer && THREE_.PMREMGenerator) {
      // Structured equirectangular sky so the glass has something real to mirror:
      // a maroon vertical gradient PLUS a bright sun disc + halo at the sun's
      // azimuth and a warm horizon band. A flat gradient (the old 16px strip)
      // reflects as featureless shading — this reads as an actual reflected sky.
      var EW = 512, EH = 256;
      var ec = makeCanvas(EW, EH), eg = ec.getContext('2d');
      var egr = eg.createLinearGradient(0, 0, 0, EH);
      var ESTOPS = (ctx && ctx.future)
        ? [[0.00, '#0b1734'], [0.46, '#1f4a86'], [0.56, '#4f8fc8'], [0.62, '#a6e2ff'], [0.70, '#1d2c48'], [1.00, '#080b14']]   // FUTURE: cobalt sky, ice-blue horizon
        : [[0.00, '#340c10'], [0.46, '#6f2724'], [0.56, '#a84a38'], [0.62, '#c9704a'], [0.70, '#5a2e2c'], [1.00, '#140c0e']];  // maroon sky, warm horizon band
      for (var esi = 0; esi < ESTOPS.length; esi++) egr.addColorStop(ESTOPS[esi][0], ESTOPS[esi][1]);
      eg.fillStyle = egr; eg.fillRect(0, 0, EW, EH);
      // horizon glow streak
      var hg = eg.createLinearGradient(0, EH * 0.5, 0, EH * 0.68);
      hg.addColorStop(0, 'rgba(210,120,80,0)'); hg.addColorStop(0.5, 'rgba(220,130,85,0.35)'); hg.addColorStop(1, 'rgba(210,120,80,0)');
      eg.fillStyle = hg; eg.fillRect(0, EH * 0.5, EW, EH * 0.18);
      // sun disc + halo at the plan's sun azimuth/elevation
      var sunAz = (ctx.plan && ctx.plan.sun && ctx.plan.sun.azimuthRad) || 2.75;
      var su = (((sunAz / (2 * Math.PI)) % 1 + 1) % 1) * EW;
      var sv = EH * 0.5 - (26 / 90) * (EH * 0.5);       // ~26deg elevation above the horizon
      for (var sc2 = -1; sc2 <= 1; sc2++) {             // draw wrapped copies so the seam is clean
        var cx2 = su + sc2 * EW;
        var sg = eg.createRadialGradient(cx2, sv, 0, cx2, sv, EH * 0.42);
        sg.addColorStop(0.00, 'rgba(255,248,232,0.95)');
        sg.addColorStop(0.08, 'rgba(255,226,180,0.85)');
        sg.addColorStop(0.30, 'rgba(240,150,95,0.30)');
        sg.addColorStop(1.00, 'rgba(220,120,80,0)');
        eg.fillStyle = sg; eg.fillRect(0, 0, EW, EH);
      }
      var eqTex = new THREE_.CanvasTexture(ec);
      eqTex.mapping = THREE_.EquirectangularReflectionMapping;
      eqTex.colorSpace = THREE_.SRGBColorSpace;
      var pmrem = new THREE_.PMREMGenerator(ctx.renderer);
      envMap = pmrem.fromEquirectangular(eqTex).texture;
      eqTex.dispose(); pmrem.dispose();
    }
  } catch (e) { envMap = null; }

  var o = new THREE_.Object3D();                      // matrix scratch
  var col = new THREE_.Color();                       // tint scratch
  var fillerMats = [];                                // emissive mats to drive day/night
  var lmGlassMats = [];

  // --- Palettes / facade tints (brief: very dark desaturated blues/purples/browns)
  var PAL_COOL = ['#cfe6ff', '#bfe0ff', '#e8f2ff', '#a9d4ff'];
  var PAL_WARM = ['#ffd7a0', '#ffc078', '#ffe6c0', '#ff9e6a'];
  var PAL_MIX = ['#cfe6ff', '#ffd7a0', '#bfe0ff', '#ffc078', '#e8f2ff'];
  var PAL_NEONISH = ['#cfe6ff', '#9ef0ff', '#ff9edd', '#bfe0ff', '#d9b3ff', '#ffd27a'];
  var PAL_DIM = ['#ffd7a0', '#caa87e', '#ffc078'];
  var NEON = [0x9ef0ff, 0xff9edd, 0xb9ff9e, 0xd9b3ff, 0xffd27a];
  // Realistic DAYTIME facade albedos (stone / concrete / tinted glass). By day
  // these read as sunlit buildings; bbStep multiplies them down at night via the
  // material colour so the old mood (near-black towers under glowing windows)
  // is preserved. Dark night tints alone made the day city a black silhouette.
  var TINTS = [0x9a908a, 0x8b929c, 0xa39a8e, 0x848c94, 0x9c8f88, 0x8e94a2, 0xa8a09a, 0x8a9098];
  // FUTURE (Glass theme): a cool glass-and-light skyline instead of the maroon-dusk stone city —
  // cool-white and violet interiors (no warm lamplight), blue-grey glass facades, more of them
  // reflective, taller and rounder towers downtown, every edge traced in light (section 3c),
  // needles on the supertalls, sleek landmarks only, and flying traffic (buildSkyTraffic).
  var FUT = !!(ctx && ctx.future);
  if (FUT) {
    PAL_COOL = ['#cff6ff', '#a6ecff', '#e9f6ff', '#b8dcff'];
    PAL_WARM = ['#d9ccff', '#b9f0ff', '#e6f2ff', '#c4b8ff'];
    PAL_MIX = ['#cff6ff', '#d9ccff', '#a6ecff', '#ffffff', '#b8dcff'];
    PAL_NEONISH = ['#7ff3ff', '#c39bff', '#ff8be0', '#cff6ff', '#9ad8ff'];
    PAL_DIM = ['#9fb8d8', '#b9c8e8', '#8fa6c8'];
    TINTS = [0x7d8ba0, 0x6f7f98, 0x8996ab, 0x66748c, 0x93a0b4, 0x5e6c84, 0x8592a8, 0x74829a];
  }

  // ==========================================================================
  // 1. Gather + filter lots (actual schema: min-corner x/z, w/d, height).
  // ==========================================================================
  var rawLots = plan.lots.concat(plan.fringeLots || []);
  var lots = [];
  var i, L, cx, cz, r, halfDiag;

  // Freeway corridor test — nearest horizontal distance from (x,z) to ANY highway
  // deck polyline, plus that deck's height there. Buildings under the elevated
  // network duck under (clamp) or clear, and landmarks are kept clear, so no
  // roadway ever slices a building. Considers every route in plan.highways.
  var fwRoutes = ((plan.highways && plan.highways.length) ? plan.highways
                 : (plan.highway ? [plan.highway] : []))
                 .concat(plan.ramps || []);   // ramps count too, so nothing pokes through a ramp
  var fwHalf = ((plan.highway && plan.highway.width) || 34) / 2 + 3;
  var fwTH = 3.2;                                       // deck thickness (matches the deck builder)
  function freewayAt(x, z) {
    var best = null, ri;
    for (ri = 0; ri < fwRoutes.length; ri++) {
      var pts = fwRoutes[ri].points; if (!pts) continue;
      var bestD2 = Infinity, bestY = 26, a, n = pts.length;
      for (a = 0; a < n; a++) {
        var p0 = pts[a], p1 = pts[(a + 1) % n];
        var vx = p1[0] - p0[0], vz = p1[2] - p0[2];
        var L2 = vx * vx + vz * vz || 1;
        var tt = ((x - p0[0]) * vx + (z - p0[2]) * vz) / L2;
        if (tt < 0) tt = 0; else if (tt > 1) tt = 1;
        var px = p0[0] + vx * tt, pz = p0[2] + vz * tt;
        var dx = x - px, dz = z - pz, d2 = dx * dx + dz * dz;
        if (d2 < bestD2) { bestD2 = d2; bestY = p0[1] + (p1[1] - p0[1]) * tt; }
      }
      var d = Math.sqrt(bestD2);
      if (!best || d < best.d) best = { d: d, y: bestY };
    }
    return best;
  }
  // Landmark footprints must sit fully beside the corridor (deck threads between
  // towers, never through one).
  function lmClearOfFreeway(mx, mz, mw, md) {
    var fw = freewayAt(mx, mz);
    if (!fw) return true;
    return (fw.d - 0.5 * Math.sqrt(mw * mw + md * md)) > (fwHalf + 55);
  }
  // The LOWEST deck (route or ramp) whose corridor a footprint reaches into, or
  // null. Used to clamp a building UNDER whatever passes over it — clamping to the
  // nearest deck alone let towers poke through a lower ramp/crossing nearby.
  function lowestDeckOver(cx, cz, hd) {
    // Scan EVERY deck vertex within reach of the footprint and take the LOWEST y.
    // (A descending ramp drops across the building's width, so the nearest point
    // alone isn't the lowest thing above it — the far, lower end can still clip.)
    var minY = Infinity, ri, ok = false, reach = fwHalf + 6 + hd, r2 = reach * reach;
    for (ri = 0; ri < fwRoutes.length; ri++) {
      var pts = fwRoutes[ri].points; if (!pts) continue;
      for (var a = 0; a < pts.length; a++) {
        var p0 = pts[a], dx = cx - p0[0], dz = cz - p0[2];
        if (dx * dx + dz * dz < r2 && p0[1] < minY) { minY = p0[1]; ok = true; }
      }
    }
    return ok ? minY : null;
  }
  // Clamp/drop a lot so it always ducks under the lowest deck above it. Returns
  // false if the lot should be dropped (deck too low to fit anything).
  function duckUnderDecks(q) {
    var hd = 0.5 * Math.sqrt(q.w * q.w + q.d * q.d);
    var dy = lowestDeckOver(q.cx, q.cz, hd);
    if (dy == null) return true;
    var maxH = dy - fwTH - 6;
    if (maxH < 16) return false;
    if (q.h > maxH) q.h = maxH;
    return true;
  }

  // ---- Occupancy grid — the single authority that guarantees no two buildings
  // overlap. Space is diced into CELL-sized squares; a building claims every cell
  // whose centre falls inside its footprint (shrunk a touch so normal street gaps
  // between neighbours never read as a collision). Landmarks claim first, then
  // fillers: any placement whose cells are already taken is skipped. This is what
  // makes "a building is inside another building" structurally impossible.
  var CELL = 8, occ = Object.create(null);
  function bldgCells(cx, cz, w, d, shrink) {
    var hw = w * 0.5 * shrink, hd = d * 0.5 * shrink, out = [];
    var gx0 = Math.floor((cx - hw) / CELL), gx1 = Math.floor((cx + hw) / CELL);
    var gz0 = Math.floor((cz - hd) / CELL), gz1 = Math.floor((cz + hd) / CELL);
    for (var gx = gx0; gx <= gx1; gx++) for (var gz = gz0; gz <= gz1; gz++) out.push(gx + ',' + gz);
    return out;
  }
  function cellsFree(cells) { for (var ci = 0; ci < cells.length; ci++) if (occ[cells[ci]]) return false; return true; }
  function claimCells(cells) { for (var ci = 0; ci < cells.length; ci++) occ[cells[ci]] = 1; }

  for (i = 0; i < rawLots.length; i++) {
    L = rawLots[i];
    if (!L || !(L.w > 4) || !(L.d > 4)) continue;
    if (L.landmark) continue;                         // plan landmark spots: built below
    cx = L.x + L.w / 2; cz = L.z + L.d / 2;
    r = Math.sqrt(cx * cx + cz * cz);
    halfDiag = 0.5 * Math.sqrt(L.w * L.w + L.d * L.d);
    if (r - halfDiag < PLAZA_R) continue;             // plaza exclusion (see header)
    if (L.z < _beachTopZ(plan, cx)) continue;         // lot reaches into the beach/sea → drop it (clean beachfront)
    if (rand() < 0.02) continue;                      // ~2% empty pads (a metropolis is packed)
    var h = L.height || 12;
    // Tower-ring promotion (see header deviation 2). Tuned so the ring just
    // outside the plaza actually crosses the 130 tower threshold: base
    // midtown lots run ~35-76, so h*2.6+40 lands the promoted wall at
    // ~130-240 near r 320, decaying to ~110 by r 600.
    if ((L.district === 'commercial' || L.district === 'midtown') &&
        h >= 30 && r > 315 && r < 600 && rand() < 0.7) {
      var falloff = 1 - (r - 315) / 285;
      h = Math.min(340, Math.round((h * 2.6 + 40) * (0.6 + 0.4 * falloff)));
    }
    if (FUT && L.district !== 'industrial') {
      // FUTURE: a skyscraper city. The core goes 1.45-1.9x taller, mid-rise blocks become towers,
      // and nearly half the low streets go up too; past r=900 the skyline eases down so it still
      // has a peak. (Runs before the freeway clamp below, so nothing pokes through a deck.)
      if (L.district === 'commercial' || L.district === 'midtown' || L.district === 'downtown') {
        h = h >= 40 ? Math.round(h * (1.45 + rand() * 0.45)) : Math.round(60 + rand() * 90);
      } else if (h >= 24) {
        h = Math.round(h * (1.8 + rand() * 0.9));
      } else if (rand() < 0.45) {
        h = Math.round(45 + rand() * 85);
      }
      h = Math.min(480, Math.round(h * (r > 900 ? 0.7 : 1)));
    }
    // Duck under (or clear out for) the elevated freeway so the deck never
    // pierces a building. Lots whose footprint reaches into the deck corridor
    // are clamped below the local deck underside; where the deck runs too low to
    // fit anything worthwhile beneath, the lot is dropped (a cleared corridor).
    var fw = freewayAt(cx, cz);
    if (fw && (fw.d - halfDiag) < (fwHalf + 6)) {
      var maxH = fw.y - fwTH - 6;
      if (maxH < 16) continue;
      if (h > maxH) h = maxH;
    }
    lots.push({ cx: cx, cz: cz, w: L.w, d: L.d, h: h, r: r, district: L.district || 'residential' });
  }

  // A distant DOWNTOWN CLUSTER out past the main sprawl — a big, dense SECOND
  // downtown on the horizon, not a handful of skinny towers. A grid of candidate
  // lots across a wide blob: chunky supertalls in the core tapering to mid-rise
  // at the edges. Pushed as ordinary lots so the OCCUPANCY GRID packs them tight
  // (no self-overlap) and they get the full glass/window treatment.
  (function farCluster() {
    var ws = plan.worldSize || 2800;
    var cR = ws * 0.60, az = 2.15;                    // fixed direction (NW, on land), deterministic
    var ccx = Math.cos(az) * cR, ccz = Math.sin(az) * cR;
    var R = 600, step = 42;                           // cluster radius + candidate spacing
    for (var gx = -R; gx <= R; gx += step) for (var gz = -R; gz <= R; gz += step) {
      var lx = gx + (rand() - 0.5) * step * 0.7, lz = gz + (rand() - 0.5) * step * 0.7;
      var dd = Math.hypot(lx, lz);
      if (dd > R || rand() < 0.10) continue;          // circular blob, a few gaps
      var f = 1 - dd / R;                             // 1 at the core → 0 at the rim
      var x = ccx + lx, z = ccz + lz;
      var bw = 24 + rand() * 40 + f * 46;             // chunky near the core, not all skinny
      var bd = 24 + rand() * 40 + f * 46;
      var bh = Math.min(430, 80 + rand() * 100 + f * (150 + rand() * 170));  // supertall core, mid-rise apron
      lots.push({
        cx: x, cz: z, w: bw, d: bd, h: bh,
        r: Math.hypot(x, z), district: (rand() < 0.65 ? 'commercial' : 'downtown')
      });
    }
  })();

  // Final duck-under pass over EVERY lot (incl. the far cluster, which skipped the
  // per-lot carve above): clamp each below the lowest deck/ramp it sits under, or
  // drop it — so nothing pokes through any elevated roadway.
  lots = lots.filter(duckUnderDecks);

  // Shared facade PBR maps (albedo/normal/roughness), generated once and cloned
  // per material. Built here so BOTH the landmark towers and the filler skyline
  // can carry the same window-pane relief + roughness.
  var facade = _bbFacadeMaps(THREE_, makeCanvas, rand);

  // ==========================================================================
  // 2. Landmarks — 5 plan spots by name + 7 auto-picked lots for the rest.
  // ==========================================================================
  var lmTex = _bbWinTexture(THREE_, makeCanvas, _bbRng(ctx, 0x77a1), null, 0.5);   // same pane layout as the fillers
  var kit = _bbLandmarkKit(THREE_, F, lmTex, lmGlassMats, envMap, facade);
  var beaconSpots = [];
  var lmMeshCount = 0;

  // Which silhouette suits which named plan spot.
  var SPOT_PREF = { spire: 'burj', glassSlab: 'shard', domeHall: 'gherkin', clockTower: 'empire', antennaTower: 'onewtc' };
  // Interleaved so the new silhouettes aren't all placed last (and therefore all on the
  // worst leftover lots) — the distinctive ones get a fair shot at a good site.
  // Priority order. Extras are seated in this order and anything that can't find a lot big
  // enough for it is simply left out, so the list doubles as "who gets dropped first": the
  // distinctive new silhouettes are seated first, the older generic towers give way.
  // 'flatiron' was dropped: a low triangular prism whose rotated, stretched footprint kept
  // landing across a kerb, and it was the least distinctive silhouette on the roster — the
  // space is better spent on the shapes that actually read at this distance.
  var EXTRA_ORDER = ['arch', 'obsTower', 'ziggurat', 'obelisk', 'crossTower', 'sail',
                     'chrysler', 'taipei', 'petronas', 'boc', 'transam', 'torso'];
  if (FUT) {   // FUTURE: no Art Deco or masonry monuments — the Empire State / Chrysler / ziggurat / obelisk give way
    SPOT_PREF.clockTower = 'torso';
    EXTRA_ORDER = ['sail', 'crossTower', 'obsTower', 'arch', 'taipei', 'petronas', 'boc', 'transam'];
  }

  var spots = [];                                     // normalized {name, cx, cz, w, d, height}
  var planSpots = plan.landmarkSpots || [];
  for (i = 0; i < planSpots.length; i++) {
    var s = planSpots[i];
    var name = SPOT_PREF[s.name] || EXTRA_ORDER[0];
    spots.push({
      builder: name,
      cx: s.x + s.w / 2, cz: s.z + s.d / 2,
      w: s.w || 46, d: s.d || 46, height: s.height || 230
    });
  }
  // Auto-pick big ring lots for the remaining seven; consume them from fillers.
  var extras = EXTRA_ORDER.slice();
  var used = {};                                      // avoid duplicate builders on plan spots
  for (i = 0; i < spots.length; i++) used[spots[i].builder] = true;
  extras = extras.filter(function (n) { return !used[n]; });

  // Reach further out and accept slightly smaller lots: with 13 extras to seat, the old
  // 330..680 band simply ran out of qualifying sites and the tail of the list never placed.
  // Does a footprint of half-width `half` centred at (cx,cz) stay out of every street?
  // Landmarks were previously only tested against the freeway — the surface grid was never
  // checked, which is exactly how they ended up parked in the middle of roads.
  function lmClearOfRoads(cx, cz, half) {
    var R = (plan && plan.roads) || {}, q2, ln2;
    var ns = R.ns || [], ew = R.ew || [];
    for (q2 = 0; q2 < ns.length; q2++) {
      ln2 = ns[q2];
      if (Math.abs(cx - ln2.pos) < (ln2.width / 2 + half)) return false;   // N-S road bands sit at x = pos
    }
    for (q2 = 0; q2 < ew.length; q2++) {
      ln2 = ew[q2];
      if (Math.abs(cz - ln2.pos) < (ln2.width / 2 + half)) return false;   // E-W road bands sit at z = pos
    }
    return true;
  }

  var candidates = lots.filter(function (q) {
    return q.w * q.d >= 1500 && q.r > 300 && q.r < 780 &&
      lmClearOfFreeway(q.cx, q.cz, q.w, q.d) &&
      (q.district === 'commercial' || q.district === 'midtown' || q.district === 'downtown');
  }).sort(function (a, b) { return (b.w * b.d) - (a.w * a.d); });

  var consumed = [];
  var j, k;
  var LM_MIN_SCALE = 0.34;                      // matches the fitter's floor, with a little margin
  for (i = 0; i < extras.length; i++) {
    var pick = null;
    var needF = (kit.dims[extras[i]] || { f: 90 }).f;   // this silhouette's own footprint
    for (j = 0; j < candidates.length; j++) {
      var cand = candidates[j];
      if (consumed.indexOf(cand) >= 0) continue;
      // The lot must actually hold this building at its smallest allowed scale, or the
      // overhang lands on the street. A wide arch needs a wide lot; a slim tower doesn't.
      if ((Math.min(cand.w, cand.d) - 4) < needF * LM_MIN_SCALE) continue;
      var halfF = needF * LM_MIN_SCALE * 0.5;
      if (!lmClearOfRoads(cand.cx, cand.cz, halfF)) continue;
      var ok = true;
      for (k = 0; k < spots.length; k++) {
        var dx = cand.cx - spots[k].cx, dz = cand.cz - spots[k].cz;
        if (dx * dx + dz * dz < 150 * 150) { ok = false; break; }
      }
      if (ok) { pick = cand; break; }
    }
    if (pick) {
      consumed.push(pick);
      spots.push({ builder: extras[i], cx: pick.cx, cz: pick.cz, w: pick.w, d: pick.d, height: Math.max(pick.h, 190 + rand() * 110) });
    } else {
      // Fallback ring spot — keeps all 12 silhouettes present in any world.
      var az = 0.9 + i * 2.4;
      var rr = 410 + (i % 3) * 75;
      spots.push({ builder: extras[i], cx: Math.cos(az) * rr, cz: Math.sin(az) * rr, w: 48, d: 48, height: 200 + rand() * 90 });
    }
  }
  // Drop consumed lots from the filler pool.
  if (consumed.length) lots = lots.filter(function (q) { return consumed.indexOf(q) < 0; });

  // Place: push out of the plaza, keep mutual spacing, fit scale, add beacons.
  var placedCenters = [];
  for (i = 0; i < spots.length; i++) {
    var sp = spots[i];
    var dims = kit.dims[sp.builder];
    var g0 = kit.builders[sp.builder]();
    g0.userData.landmark = sp.builder;                // so tooling can see which silhouettes placed
    lmMeshCount += g0.children.length;

    var scx = sp.cx, scz = sp.cz;
    var sr = Math.sqrt(scx * scx + scz * scz);
    if (sr < 350) {                                   // plan spot inside the plaza: slide outward
      var azm = sr > 1 ? Math.atan2(scz, scx) : rand() * Math.PI * 2;
      sr = 355 + rand() * 110;
      scx = Math.cos(azm) * sr; scz = Math.sin(azm) * sr;
    }
    for (j = 0; j < 24; j++) {                        // spacing pass: nudge azimuth until clear
      var tooClose = false;
      for (k = 0; k < placedCenters.length; k++) {
        var ddx = scx - placedCenters[k][0], ddz = scz - placedCenters[k][1];
        if (ddx * ddx + ddz * ddz < 155 * 155) { tooClose = true; break; }
      }
      if (!tooClose && !lmClearOfFreeway(scx, scz, sp.w, sp.d)) tooClose = true;  // freeway is an obstacle too
      // ...and so is the street grid: nudging by azimuth used to walk a tower straight into
      // an avenue, since only the freeway was ever consulted here.
      if (!tooClose && !lmClearOfRoads(scx, scz, (dims.f * 0.5 * 0.6))) tooClose = true;
      if (!tooClose) break;
      var az2 = Math.atan2(scz, scx) + 0.22;
      scx = Math.cos(az2) * sr; scz = Math.sin(az2) * sr;
    }
    placedCenters.push([scx, scz]);

    // Fit: XZ to the lot, Y toward landmark-grade height. Mild anisotropy is
    // allowed (the original placement did the same) but capped so silhouettes
    // never turn into needles or pancakes.
    var sXZ = _clamp((Math.min(sp.w, sp.d) - 4) / dims.f, 0.30, 1.15);
    var targetH = (sp.builder === 'flatiron')
      ? _clamp((sp.height || 200) * 0.55, 66, 130)
      : (sp.height || 230) * (1.35 + rand() * 0.35);
    // Rounded/bulk silhouettes (gherkin, torso, petronas) keep near their
    // designed proportions — a 2.2x vertical stretch turns the gherkin into a
    // spindle. Slabs and spires may still stretch tall.
    var round = (sp.builder === 'gherkin' || sp.builder === 'torso' || sp.builder === 'petronas');
    var sY = _clamp(targetH / dims.h, sXZ * 0.7, sXZ * (round ? 1.2 : 2.2));

    g0.scale.set(sXZ, sY, sXZ);
    g0.rotation.y = rand() < 0.5 ? 0 : Math.PI / 2;   // grid city: axis-aligned
    // A landmark can't duck under a deck (fixed silhouette), so if this tower
    // would poke through any highway/ramp above it, push it radially outward in
    // steps until it clears. Uses the ACTUAL scaled bounding box (masts/spires
    // included) so tall tips don't slip through the estimate.
    g0.updateMatrixWorld(true);
    var lbb = new THREE_.Box3().setFromObject(g0);
    var lmTopY = isFinite(lbb.max.y) ? lbb.max.y : dims.h * sY;
    var lmHd = isFinite(lbb.max.x) ? 0.5 * Math.hypot(lbb.max.x - lbb.min.x, lbb.max.z - lbb.min.z) : dims.f * sXZ * 0.71;
    for (var pg = 0; pg < 40; pg++) {
      var dOver = lowestDeckOver(scx, scz, lmHd);
      if (dOver == null || lmTopY < dOver - 9) break;   // clear of everything above
      var pr2 = Math.hypot(scx, scz) + 55, pa2 = Math.atan2(scz, scx);
      scx = Math.cos(pa2) * pr2; scz = Math.sin(pa2) * pr2;
    }
    // GET OFF THE ROAD. Everything above only ever estimated the footprint, and the five
    // named plan spots skip the candidate filter entirely — so this is the one check that
    // actually decides it, using the REAL scaled bounding box after all fitting is done.
    // Each pass finds the worst offending street and slides the tower perpendicular to it,
    // which is the shortest way out of a road band (radial nudging can travel along one).
    var lmHx = isFinite(lbb.max.x) ? (lbb.max.x - lbb.min.x) / 2 : dims.f * sXZ / 2;
    var lmHz = isFinite(lbb.max.z) ? (lbb.max.z - lbb.min.z) / 2 : dims.f * sXZ / 2;
    var RD = (plan && plan.roads) || {}, MARGIN = 5;
    for (var rp = 0; rp < 24; rp++) {
      var worst = null, worstOver = 0, q3, ln3, over;
      for (q3 = 0; q3 < (RD.ns || []).length; q3++) {          // N-S bands: constrain X
        ln3 = RD.ns[q3];
        over = (ln3.width / 2 + lmHx + MARGIN) - Math.abs(scx - ln3.pos);
        if (over > worstOver) { worstOver = over; worst = { axis: 'x', pos: ln3.pos }; }
      }
      for (q3 = 0; q3 < (RD.ew || []).length; q3++) {          // E-W bands: constrain Z
        ln3 = RD.ew[q3];
        over = (ln3.width / 2 + lmHz + MARGIN) - Math.abs(scz - ln3.pos);
        if (over > worstOver) { worstOver = over; worst = { axis: 'z', pos: ln3.pos }; }
      }
      if (!worst) break;                                        // clear of every street
      if (worst.axis === 'x') scx += (scx >= worst.pos ? worstOver : -worstOver);
      else scz += (scz >= worst.pos ? worstOver : -worstOver);
    }
    // Some silhouettes are simply WIDER THAN THE BLOCK (the shard spans 143 units; the grid
    // can be ~112 between kerbs), so no amount of sliding clears both neighbouring streets —
    // the loop above just oscillates. Measure the block this tower actually stands in and
    // shrink it to fit, centred between the kerbs.
    function _gap(bands, at, half) {
      var lo = -1e9, hi = 1e9, q4, ln4;
      for (q4 = 0; q4 < (bands || []).length; q4++) {
        ln4 = bands[q4];
        var edgeLo = ln4.pos + ln4.width / 2, edgeHi = ln4.pos - ln4.width / 2;
        if (edgeLo <= at && edgeLo > lo) lo = edgeLo;
        if (edgeHi >= at && edgeHi < hi) hi = edgeHi;
      }
      return (lo > -1e8 && hi < 1e8) ? { lo: lo, hi: hi, mid: (lo + hi) / 2, half: (hi - lo) / 2 } : null;
    }
    var gx = _gap(RD.ns, scx, lmHx), gz = _gap(RD.ew, scz, lmHz);
    var fitS = 1;
    if (gx && lmHx > gx.half - MARGIN) fitS = Math.min(fitS, Math.max(0.25, (gx.half - MARGIN) / lmHx));
    if (gz && lmHz > gz.half - MARGIN) fitS = Math.min(fitS, Math.max(0.25, (gz.half - MARGIN) / lmHz));
    if (fitS < 0.999) {
      g0.scale.set(sXZ * fitS, sY, sXZ * fitS);   // height untouched — keep the silhouette tall
      lmHx *= fitS; lmHz *= fitS;
      if (gx) scx = _clamp(scx, gx.lo + lmHx + MARGIN, gx.hi - lmHx - MARGIN);
      if (gz) scz = _clamp(scz, gz.lo + lmHz + MARGIN, gz.hi - lmHz - MARGIN);
    }
    placedCenters[placedCenters.length - 1] = [scx, scz];

    g0.position.set(scx, 0, scz);
    root.add(g0);
    // Claim the landmark's footprint so no filler can be placed inside it.
    claimCells(bldgCells(scx, scz, dims.f * sXZ, dims.f * sXZ, 0.92));

    var topY = dims.h * sY;
    if (topY > 210) beaconSpots.push([scx, topY + 4, scz]);
  }

  // ==========================================================================
  // 3. Filler buckets — routed by height band (narrow bands keep the shared
  //    texture repeat honest, see window rule above), palette by district.
  // ==========================================================================
  function routeKey(q) {
    if (q.district === 'industrial') return 'ind';
    if (q.h >= 130) return rand() < 0.62 ? 'twrA' : 'twrB';
    if (q.h >= 60) return (q.district === 'commercial') ? 'hiCool' : (rand() < 0.5 ? 'hiCool' : 'hiWarm');
    if (q.h >= 24) return rand() < 0.5 ? 'loWarm' : 'loCool';
    return rand() < 0.5 ? 'resA' : 'resB';
  }
  var bucketDefs = {
    twrA: { pal: PAL_COOL, density: 0.50 },   // downtown glass wall
    twrB: { pal: PAL_NEONISH, density: 0.46 },// glass with neon accents
    hiCool: { pal: PAL_MIX, density: 0.44 },
    hiWarm: { pal: PAL_WARM, density: 0.42 },
    loWarm: { pal: PAL_WARM, density: 0.38 },
    loCool: { pal: PAL_MIX, density: 0.36 },
    resA: { pal: PAL_WARM, density: 0.34 },
    resB: { pal: PAL_DIM, density: 0.26 },   // sleepier streets
    ind: { pal: PAL_DIM, density: 0.16 },    // near-dark sheds
    round: { pal: PAL_COOL, density: 0.48 }  // cylinder towers (variety)
  };
  var buckets = {};
  var names = Object.keys(bucketDefs);
  for (i = 0; i < names.length; i++) buckets[names[i]] = [];

  var mains = [];                                     // main boxes (for clutter/beacons)
  var extraTiers = [];                                // FUTURE: the lower tiers of stepped towers
  for (i = 0; i < lots.length; i++) {
    var q = lots[i];
    var entry = {
      x: q.cx, z: q.cz, w: Math.max(6, q.w - 3), d: Math.max(6, q.d - 3),
      h: q.h, tint: TINTS[(rand() * TINTS.length) | 0], round: false
    };
    // Occupancy gate: skip any lot whose footprint cells are already claimed (by
    // a landmark or an earlier building) — this is what makes overlaps impossible.
    var eCells = bldgCells(entry.x, entry.z, entry.w, entry.d, 0.85);
    if (!cellsFree(eCells)) continue;
    claimCells(eCells);
    // A few taller commercial/midtown towers go cylindrical for skyline variety.
    if (q.h >= 60 && q.district !== 'industrial' && q.district !== 'residential' && rand() < (FUT ? 0.26 : 0.10)) {
      entry.round = true;
      entry.w = entry.d = Math.min(entry.w, entry.d);
      buckets.round.push(entry);
    } else {
      var bkey = routeKey(q);
      // FUTURE: setbacks. A tall tower steps in as it rises — a podium, then one or two narrower
      // tiers — each tier an instance in the same bucket (windows stay floor-true, see
      // _bbFacadeUV). The main entry becomes the top tier, so roof clutter and needles sit on
      // the real roof; the lower tiers go to extraTiers for the light lines.
      if (FUT && q.h >= 110 && q.district !== 'industrial' && rand() < 0.75) {
        var nT = q.h >= 220 ? 3 : 2, H0 = entry.h, fx = entry.w, fz = entry.d, ty0 = 0;
        var cuts = nT === 3 ? [0.38, 0.72] : [0.5], shr = nT === 3 ? [1.0, 0.8, 0.6] : [1.0, 0.72];
        for (var ti = 0; ti < nT - 1; ti++) {
          var yTop = Math.round(H0 * (cuts[ti] + (rand() - 0.5) * 0.06));
          var tier = { x: entry.x, z: entry.z, w: fx * shr[ti], d: fz * shr[ti], h: yTop, y0: ty0, tint: entry.tint, round: false };
          buckets[bkey].push(tier); extraTiers.push(tier);
          ty0 = yTop;
        }
        entry.w = fx * shr[nT - 1]; entry.d = fz * shr[nT - 1]; entry.y0 = ty0;
      }
      buckets[bkey].push(entry);
    }
    mains.push(entry);
  }

  // --- Build one InstancedMesh per non-empty bucket -------------------------
  var boxGeo = new THREE_.BoxGeometry(1, 1, 1);
  var cylGeo = new THREE_.CylinderGeometry(0.5, 0.5, 1, 12);
  var fillerDraws = 0;

  // Glass-tower buckets read as reflective skyscrapers (MeshStandard, metalness,
  // sky envMap); everyone else is matte stone/brick (MeshLambert) — that's the
  // house/shop vs skyscraper distinction. GLASSY set is tall, glassy districts.
  var GLASSY = FUT ? { twrA: 1, twrB: 1, hiCool: 1, hiWarm: 1, loCool: 1, loWarm: 1, round: 1 }
                   : { twrA: 1, twrB: 1, hiCool: 1, round: 1 };
  var VARIANTS = 3;                                     // window-pattern variants per bucket
  // (facade PBR maps were generated earlier, before the landmark kit)

  for (i = 0; i < names.length; i++) {
    var key = names[i];
    var list = buckets[key];
    if (!list.length) continue;                        // e.g. no downtown survives the plaza
    var def = bucketDefs[key];
    var glassy = !!GLASSY[key] && envMap;
    // No texture repeats here: the shader (_bbFacadeUV) tiles whole bays and floors per face from
    // each instance's own size, so every building gets sane windows, not a bucket median's.

    // Split the bucket across N pattern variants so buildings of the same type
    // don't all share one identical lit-window sheet (the "same light patterns"
    // complaint). Each variant gets a freshly-seeded texture + jittered density.
    var parts = [];
    for (var vp = 0; vp < VARIANTS; vp++) parts.push([]);
    for (j = 0; j < list.length; j++) parts[(rand() * VARIANTS) | 0].push(list[j]);

    for (var vi = 0; vi < VARIANTS; vi++) {
      var sub = parts[vi];
      if (!sub.length) continue;
      var tex = _bbWinTexture(THREE_, makeCanvas, rand, def.pal, def.density * (0.82 + rand() * 0.36));

      // The facade maps are shared, not cloned per material: the shader tiles them (_bbFacadeUV).
      var nMap = facade.normal;

      var mat;
      if (glassy) {
        var rMap = facade.rough;
        mat = new THREE_.MeshStandardMaterial({
          color: 0xffffff, emissive: 0xffffff, emissiveMap: tex, emissiveIntensity: 1,
          metalness: 0.78, roughness: 1.0, roughnessMap: rMap,       // panes smooth, frames matte
          normalMap: nMap, normalScale: new THREE_.Vector2(0.5, 0.5),
          envMap: envMap, envMapIntensity: 1.5
        });
        mat.userData.glass = true;   // so bloom/day-night can dim the reflection at night
        if (FUT) {   // FUTURE: smooth mirror curtain wall by day — barely any mullion relief, sleeker glass
          mat.normalScale.set(0.35, 0.35); mat.metalness = 0.85;   // curtain-wall relief from the shared pane maps
        }
      } else {
        var aMap = facade.albedo;
        mat = new THREE_.MeshLambertMaterial({
          color: 0xffffff,                             // instanceColor multiplies this
          map: aMap,                                   // textured stone/spandrel + daytime glass
          normalMap: nMap, normalScale: new THREE_.Vector2(0.8, 0.8),
          emissive: 0xffffff, emissiveMap: tex, emissiveIntensity: 1
        });
      }
      _bbFacadeUV(mat, key === 'round' ? { mode: 'poly', rLocal: 0.5, seg: 12 } : { mode: 'box' });
      fillerMats.push(mat);

      // Distinct rooftop for the top face — gravel/parapet/HVAC instead of more
      // window wall. Per-face material array: box top is materialIndex 2,
      // cylinder top cap is index 1; every other face reuses the wall material.
      var roofMat = new THREE_.MeshLambertMaterial({
        color: 0xffffff, map: _bbRoofTexture(THREE_, makeCanvas, rand)
      });
      var matArr = (key === 'round')
        ? [mat, roofMat, mat]                       // side, top cap, bottom cap
        : [mat, mat, roofMat, mat, mat, mat];       // +x,-x,TOP,-y,+z,-z
      var mesh = new THREE_.InstancedMesh(key === 'round' ? cylGeo : boxGeo, matArr, sub.length);
      for (j = 0; j < sub.length; j++) {
        var e = sub[j], ey0 = e.y0 || 0;               // y0: a setback tier's base (0 for whole buildings)
        o.position.set(e.x, (ey0 + e.h) / 2, e.z);
        o.rotation.set(0, 0, 0);
        o.scale.set(e.w, e.h - ey0, e.d);
        o.updateMatrix();
        mesh.setMatrixAt(j, o.matrix);
        // Per-instance facade tint, with a whisper of value jitter.
        col.setHex(e.tint);
        col.offsetHSL(0, 0, (rand() - 0.5) * 0.02);
        mesh.setColorAt(j, col);
      }
      mesh.instanceMatrix.needsUpdate = true;
      if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
      mesh.name = 'filler_' + key + '_' + vi;
      root.add(mesh);
      fillerDraws += 1;
    }
  }

  // ==========================================================================
  // 3c. FUTURE light lines — every building over a few storeys has its vertical edges and roof
  //     line traced in light (drums get rings), and the supertalls get lit needles. One instanced
  //     draw for the bars, one for the rings; colour per building; dim by day, glowing at night
  //     (bbStep drives edgeMat, and the bloom pass does the glow).
  // ==========================================================================
  var edgeMat = null, beaconMat = null, padMat = null;
  if (FUT && mains.length) {
    var EDGE_COLS = [0x6ff0ff, 0x6ff0ff, 0xbfe9ff, 0x9a8bff, 0x6ff0ff, 0xff6fd8, 0xbfe9ff, 0x6ff0ff];
    var bars = [], rings = [], pads = [], tips = [];
    var edgeList = mains.concat(extraTiers), tierCol = {};
    for (j = 0; j < edgeList.length; j++) {
      var mb = edgeList[j]; if (mb.h < 26) continue;
      var tkey = mb.x.toFixed(1) + ',' + mb.z.toFixed(1);   // one colour per building, across its tiers
      var ecol = tierCol[tkey] || (tierCol[tkey] = EDGE_COLS[(rand() * EDGE_COLS.length) | 0]);
      var th = 0.5 + Math.min(0.9, mb.h / 300), by0 = mb.y0 || 0, bh = mb.h - by0, bmid = (by0 + mb.h) / 2;
      if (mb.round) {
        rings.push({ x: mb.x, z: mb.z, r: mb.w * 0.5 + 0.3, y: mb.h - 0.7, c: ecol });
        if (mb.h > 90) rings.push({ x: mb.x, z: mb.z, r: mb.w * 0.5 + 0.3, y: mb.h * 0.55, c: ecol });
        if (mb.h > 180) rings.push({ x: mb.x, z: mb.z, r: mb.w * 0.5 + 0.3, y: mb.h * 0.28, c: ecol });
      } else {
        var hw = mb.w / 2, hd = mb.d / 2;
        bars.push({ x: mb.x - hw, y: bmid, z: mb.z - hd, sx: th, sy: bh, sz: th, c: ecol });
        bars.push({ x: mb.x + hw, y: bmid, z: mb.z - hd, sx: th, sy: bh, sz: th, c: ecol });
        bars.push({ x: mb.x - hw, y: bmid, z: mb.z + hd, sx: th, sy: bh, sz: th, c: ecol });
        bars.push({ x: mb.x + hw, y: bmid, z: mb.z + hd, sx: th, sy: bh, sz: th, c: ecol });
        bars.push({ x: mb.x, y: mb.h, z: mb.z - hd, sx: mb.w + th, sy: th, sz: th, c: ecol });
        bars.push({ x: mb.x, y: mb.h, z: mb.z + hd, sx: mb.w + th, sy: th, sz: th, c: ecol });
        bars.push({ x: mb.x - hw, y: mb.h, z: mb.z, sx: th, sy: th, sz: mb.d + th, c: ecol });
        bars.push({ x: mb.x + hw, y: mb.h, z: mb.z, sx: th, sy: th, sz: mb.d + th, c: ecol });
      }
      if (j >= mains.length) continue;                 // needles and pads only on the real roofs
      if (mb.h >= 120 && rand() < 0.45) {
        var sh = 16 + mb.h * 0.2;
        bars.push({ x: mb.x, y: mb.h + sh / 2, z: mb.z, sx: 1.1, sy: sh, sz: 1.1, c: 0xffffff });
        tips.push({ x: mb.x, y: mb.h + sh + 0.8, z: mb.z });
      } else if (!mb.round && mb.h >= 90 && Math.min(mb.w, mb.d) >= 18 && rand() < 0.3) {
        pads.push({ x: mb.x, y: mb.h + 0.35, z: mb.z, r: Math.min(mb.w, mb.d) * 0.34 });   // a helipad ring
        tips.push({ x: mb.x + mb.w * 0.42, y: mb.h + 1.2, z: mb.z + mb.d * 0.42 });
      } else if (mb.h >= 150) {
        tips.push({ x: mb.x, y: mb.h + 1.2, z: mb.z });   // an aviation light on the roof
      }
    }
    edgeMat = new THREE_.MeshBasicMaterial({ color: 0xffffff });
    edgeMat.toneMapped = false;                         // HDR values feed the bloom at night
    _glowLine(edgeMat, ctx);                            // anti-aliased glow: no shimmer, no strobing bloom
    padMat = new THREE_.MeshBasicMaterial({ color: 0xffffff }); padMat.toneMapped = false;   // flat rings: no widening
    if (bars.length) {
      var eBars = new THREE_.InstancedMesh(boxGeo, edgeMat, bars.length);
      for (j = 0; j < bars.length; j++) {
        var bb = bars[j];
        o.position.set(bb.x, bb.y, bb.z); o.rotation.set(0, 0, 0); o.scale.set(bb.sx, bb.sy, bb.sz); o.updateMatrix();
        eBars.setMatrixAt(j, o.matrix); eBars.setColorAt(j, col.setHex(bb.c));
      }
      eBars.instanceMatrix.needsUpdate = true; if (eBars.instanceColor) eBars.instanceColor.needsUpdate = true;
      eBars.name = 'futureEdges'; root.add(eBars); fillerDraws += 1;
    }
    if (rings.length) {
      var ringGeo = new THREE_.CylinderGeometry(1, 1, 1, 24, 1, true);
      var eRings = new THREE_.InstancedMesh(ringGeo, edgeMat, rings.length);
      for (j = 0; j < rings.length; j++) {
        var rg = rings[j];
        o.position.set(rg.x, rg.y, rg.z); o.rotation.set(0, 0, 0); o.scale.set(rg.r, 1.2, rg.r); o.updateMatrix();
        eRings.setMatrixAt(j, o.matrix); eRings.setColorAt(j, col.setHex(rg.c));
      }
      eRings.instanceMatrix.needsUpdate = true; if (eRings.instanceColor) eRings.instanceColor.needsUpdate = true;
      eRings.name = 'futureRings'; root.add(eRings); fillerDraws += 1;
    }
    if (pads.length) {
      var padGeo = new THREE_.RingGeometry(0.8, 1.0, 40); padGeo.rotateX(-Math.PI / 2);
      var ePads = new THREE_.InstancedMesh(padGeo, padMat, pads.length);
      for (j = 0; j < pads.length; j++) {
        var pd = pads[j];
        o.position.set(pd.x, pd.y, pd.z); o.rotation.set(0, 0, 0); o.scale.set(pd.r, 1, pd.r); o.updateMatrix();
        ePads.setMatrixAt(j, o.matrix); ePads.setColorAt(j, col.setHex(0xbfefff));
      }
      ePads.instanceMatrix.needsUpdate = true; if (ePads.instanceColor) ePads.instanceColor.needsUpdate = true;
      ePads.name = 'futurePads'; root.add(ePads); fillerDraws += 1;
    }
    if (tips.length) {   // aviation lights: red, blinking in sync (bbStep), brighter at night
      beaconMat = new THREE_.MeshBasicMaterial({ color: 0xff2a2a }); beaconMat.toneMapped = false;
      _lineAA(beaconMat, ctx);
      var eTips = new THREE_.InstancedMesh(new THREE_.SphereGeometry(1, 10, 8), beaconMat, tips.length);
      for (j = 0; j < tips.length; j++) {
        o.position.set(tips[j].x, tips[j].y, tips[j].z); o.rotation.set(0, 0, 0); o.scale.setScalar(1.1); o.updateMatrix();
        eTips.setMatrixAt(j, o.matrix);
      }
      eTips.instanceMatrix.needsUpdate = true;
      eTips.name = 'futureBeacons'; root.add(eTips); fillerDraws += 1;
    }
  }

  // ==========================================================================
  // 3b. Park trees — the plan's park blocks (central park, riverside greenway,
  //     pocket parks) were painted green on the ground but had NO 3D content,
  //     so they read as empty vacant squares. Scatter instanced trees across
  //     each so they read as parks. Two instanced meshes (trunks + foliage),
  //     foliage tinted per-instance for a natural mixed-green canopy.
  // ==========================================================================
  var parkBlocks = (plan.blocks || []).filter(function (b) { return b.kind === 'park'; });
  var treeSpots = [];
  for (i = 0; i < parkBlocks.length; i++) {
    var pb = parkBlocks[i], pin = 9;
    var pax = pb.x + pin, paz = pb.z + pin, paw = pb.w - 2 * pin, pad = pb.d - 2 * pin;
    if (paw < 12 || pad < 12) continue;
    var nTrees = Math.min(44, Math.max(4, Math.round(paw * pad / 430)));
    for (var tk = 0; tk < nTrees; tk++) {
      treeSpots.push([pax + rand() * paw, paz + rand() * pad, 0.75 + rand() * 1.0]);
    }
  }
  if (treeSpots.length) {
    var trunkGeo = new THREE_.CylinderGeometry(0.6, 0.95, 1, 6);
    var trunkMesh = new THREE_.InstancedMesh(trunkGeo, new THREE_.MeshLambertMaterial({ color: 0x4a3524 }), treeSpots.length);
    var folGeo = new THREE_.IcosahedronGeometry(1, 0);   // low-poly canopy blob
    var folMesh = new THREE_.InstancedMesh(folGeo, new THREE_.MeshLambertMaterial({ color: 0xffffff }), treeSpots.length);
    for (var ts = 0; ts < treeSpots.length; ts++) {
      var tp = treeSpots[ts], tsc = tp[2];
      var trunkH = 7 * tsc, crownR = 5.5 * tsc, crownY = trunkH + crownR * 0.55;
      o.position.set(tp[0], trunkH / 2, tp[1]); o.rotation.set(0, 0, 0); o.scale.set(1.5 * tsc, trunkH, 1.5 * tsc);
      o.updateMatrix(); trunkMesh.setMatrixAt(ts, o.matrix);
      o.position.set(tp[0], crownY, tp[1]); o.rotation.set(0, rand() * 3.1, rand() * 0.4); o.scale.set(crownR, crownR * 1.15, crownR);
      o.updateMatrix(); folMesh.setMatrixAt(ts, o.matrix);
      col.setHSL(0.27 + rand() * 0.07, 0.32 + rand() * 0.22, 0.20 + rand() * 0.12);
      folMesh.setColorAt(ts, col);
    }
    trunkMesh.instanceMatrix.needsUpdate = true;
    folMesh.instanceMatrix.needsUpdate = true;
    if (folMesh.instanceColor) folMesh.instanceColor.needsUpdate = true;
    trunkMesh.name = 'parkTrunks'; folMesh.name = 'parkFoliage';
    root.add(trunkMesh); root.add(folMesh);
  }

  // Filler beacons: any promoted tower that clears 210 (cap it — street-life
  // wants a scatter of red dots, not a rash).
  var fillerBeacons = 0;
  for (i = 0; i < mains.length && fillerBeacons < 10; i++) {
    if (mains[i].h > 210 && rand() < 0.6) {
      beaconSpots.push([mains[i].x, mains[i].h + 3, mains[i].z]);
      fillerBeacons += 1;
    }
  }

  // ==========================================================================
  // 4. Rooftop clutter — tanks / AC boxes / antennas on ~25% of roofs < 160.
  //    Three InstancedMeshes, one shared dark material family.
  // ==========================================================================
  var tanks = [], acs = [], ants = [];
  for (i = 0; i < mains.length; i++) {
    var m2 = mains[i];
    if (m2.round || m2.h >= 160 || m2.h < 12 || rand() >= 0.25) continue;
    var inw = m2.w * 0.5, ind = m2.d * 0.5;            // keep clutter off the parapet
    if (rand() < 0.55) {
      tanks.push({
        x: m2.x + (rand() - 0.5) * inw, z: m2.z + (rand() - 0.5) * ind,
        y: m2.h, r: 2.0 + rand() * 1.4, h: 3.5 + rand() * 3
      });
    }
    var nAC = 1 + ((rand() * 2) | 0);
    for (j = 0; j < nAC; j++) {
      acs.push({
        x: m2.x + (rand() - 0.5) * inw, z: m2.z + (rand() - 0.5) * ind,
        y: m2.h, w: 2.5 + rand() * 3, hh: 1.4 + rand() * 1.2, dd: 2.5 + rand() * 3
      });
    }
    if (rand() < 0.45) {
      ants.push({
        x: m2.x + (rand() - 0.5) * inw, z: m2.z + (rand() - 0.5) * ind,
        y: m2.h, h: 7 + rand() * 14
      });
    }
  }
  var clutterDraws = 0;
  if (tanks.length) {
    var tankMesh = new THREE_.InstancedMesh(cylGeo, new THREE_.MeshLambertMaterial({ color: 0x1a1518 }), tanks.length);
    for (j = 0; j < tanks.length; j++) {
      var tk = tanks[j];
      o.position.set(tk.x, tk.y + tk.h / 2, tk.z);
      o.rotation.set(0, 0, 0);
      o.scale.set(tk.r * 2, tk.h, tk.r * 2);
      o.updateMatrix();
      tankMesh.setMatrixAt(j, o.matrix);
    }
    tankMesh.instanceMatrix.needsUpdate = true;
    tankMesh.name = 'roofTanks';
    if (FUT) tankMesh.visible = false;   // FUTURE: no wooden water tanks on glass towers
    root.add(tankMesh);
    clutterDraws += 1;
  }
  if (acs.length) {
    var acMesh = new THREE_.InstancedMesh(boxGeo, new THREE_.MeshLambertMaterial({ color: 0x171a20 }), acs.length);
    for (j = 0; j < acs.length; j++) {
      var ac = acs[j];
      o.position.set(ac.x, ac.y + ac.hh / 2, ac.z);
      o.rotation.set(0, 0, 0);
      o.scale.set(ac.w, ac.hh, ac.dd);
      o.updateMatrix();
      acMesh.setMatrixAt(j, o.matrix);
    }
    acMesh.instanceMatrix.needsUpdate = true;
    acMesh.name = 'roofAC';
    root.add(acMesh);
    clutterDraws += 1;
  }
  if (ants.length) {
    var antMesh = new THREE_.InstancedMesh(boxGeo, new THREE_.MeshLambertMaterial({ color: 0x0e1014 }), ants.length);
    for (j = 0; j < ants.length; j++) {
      var an = ants[j];
      o.position.set(an.x, an.y + an.h / 2, an.z);
      o.rotation.set(0, 0, 0);
      o.scale.set(0.5, an.h, 0.5);
      o.updateMatrix();
      antMesh.setMatrixAt(j, o.matrix);
    }
    antMesh.instanceMatrix.needsUpdate = true;
    antMesh.name = 'roofAntennas';
    root.add(antMesh);
    clutterDraws += 1;
  }

  // ==========================================================================
  // 5. Neon signage — up to 40 thin emissive strips/panels on the taller
  //    urban roofs. One InstancedMesh, per-instance neon colour. Restrained:
  //    a crown line here, a sign panel there — not Vegas.
  // ==========================================================================
  // Neon signage removed — the thin emissive crown strips floated above the
  // roof edges and read as random coloured lines rather than signage.
  var neonInst = [];
  var neonMat = null, neonDraws = 0;
  if (neonInst.length) {
    neonMat = new THREE_.MeshBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0.9 });
    neonMat.toneMapped = false;                        // let the colours sing
    var neonMesh = new THREE_.InstancedMesh(boxGeo, neonMat, neonInst.length);
    for (j = 0; j < neonInst.length; j++) {
      var ne = neonInst[j];
      o.position.set(ne.x, ne.y, ne.z);
      o.rotation.set(0, 0, 0);
      o.scale.set(ne.w, ne.hh, ne.dd);
      o.updateMatrix();
      neonMesh.setMatrixAt(j, o.matrix);
      neonMesh.setColorAt(j, col.setHex(ne.c));
    }
    neonMesh.instanceMatrix.needsUpdate = true;
    if (neonMesh.instanceColor) neonMesh.instanceColor.needsUpdate = true;
    neonMesh.name = 'neonSignage';
    root.add(neonMesh);
    neonDraws = 1;
  }

  // ==========================================================================
  // 6. Day/night/dread response — one update fn, zero per-frame allocations.
  //    Windows: dim by day, bright at night; dread quietly turns lights out.
  //    Neon: faint by day, full at night.
  // ==========================================================================
  var cur = { win: 1.0, neon: 0.6, facade: 1.0, refl: 1.5, edge: 1.0 };
  function bbStep(t, dt) {
    var night = false, dread = 0;
    if (ctx) {
      if (typeof ctx.night === 'function') night = !!ctx.night();
      if (typeof ctx.dread === 'function') dread = ctx.dread() || 0;
    }
    // Day windows drop to near-off: under real daylight a lit window is
    // invisible, and the old 0.5 made every facade sparkle at noon.
    var twin = (night ? 1.6 : (FUT ? 0.22 : 0.05)) * (1 - dread * 0.22);   // day windows barely lit (daylight drowns them); the future city's ribbons still read faintly
    var tneon = (night ? 1.0 : 0.06) * (1 - dread * 0.3);
    // Facade albedo multiplier: FULL by day (buildings are brightly sunlit),
    // pulled down at night so the towers recede into silhouette behind their
    // glowing windows + the moonlight — the mood the night look depends on.
    var tfac = night ? 0.30 : 1.0;
    // Glass reflection strength: strong by day (mirrors the sunlit sky env),
    // low at night (the env is a day sky — a bright sun reflection at night is wrong).
    var trefl = night ? 0.30 : 1.5;
    var kk = Math.min(1, (dt || 0.016) * 3);           // frame-rate independent lerp
    cur.win += (twin - cur.win) * kk;
    cur.neon += (tneon - cur.neon) * kk;
    cur.facade += (tfac - cur.facade) * kk;
    cur.refl += (trefl - cur.refl) * kk;
    // FUTURE light lines: crisp by day, glowing by night. Kept just UNDER the bloom threshold (0.9):
    // the lines draw their own smooth halo (_glowLine), and a thin line fed into the bloom's
    // quarter-size bright pass straddled its blocks differently every frame and strobed (measured:
    // the bloom on the lines was most of the city's flicker).
    cur.edge += ((night ? 0.86 : 0.7) * (1 - dread * 0.3) - cur.edge) * kk;
    if (edgeMat) edgeMat.color.setScalar(cur.edge);
    if (padMat) padMat.color.setScalar(cur.edge * 0.8);
    if (beaconMat) {   // a slow aviation blink: on for ~0.35 s every 1.6 s
      var on = ((t || 0) % 1.6) < 0.35;
      beaconMat.color.setRGB(1, 0.16, 0.16).multiplyScalar(on ? (night ? 4.0 : 2.0) : (night ? 0.5 : 0.25));
    }
    var n;
    for (n = 0; n < fillerMats.length; n++) {
      fillerMats[n].emissiveIntensity = cur.win;
      fillerMats[n].color.setScalar(cur.facade);       // white base * instanceColor tint * this
      if (fillerMats[n].userData.glass) fillerMats[n].envMapIntensity = cur.refl;
    }
    for (n = 0; n < lmGlassMats.length; n++) {
      var m = lmGlassMats[n];
      m.emissiveIntensity = cur.win;
      if (m.userData.dayColor) m.color.copy(m.userData.dayColor).multiplyScalar(cur.facade);
      if (m.userData.glass) m.envMapIntensity = cur.refl;   // dim reflection at night
    }
    if (neonMat) neonMat.opacity = cur.neon;
  }
  if (ctx && ctx.updates && typeof ctx.updates.push === 'function') ctx.updates.push(bbStep);

  // ==========================================================================
  // 7. Wire up + bookkeeping.
  // ==========================================================================
  if (ctx) {
    ctx.beaconSpots = beaconSpots;
    ctx.world = ctx.world || {};
    ctx.world.buildings = {
      group: root,
      winMats: fillerMats.concat(lmGlassMats),
      beaconSpots: beaconSpots
    };
    if (ctx.scene && typeof ctx.scene.add === 'function') ctx.scene.add(root);
  }

  var drawCalls = fillerDraws + clutterDraws + neonDraws + lmMeshCount;
  return { group: root, beaconSpots: beaconSpots, drawCalls: drawCalls };
}

// ============================================================================
// sky.js — Subsystem [3] buildSky(ctx)
//
// Realistic Three.js city-backdrop sky:
//   - Skydome with shader-based day/night gradient crossfade + sun halo term
//   - World-fixed golden-hour sun sprite + matching DirectionalLight
//   - REAL-PHASE moon sprite (phase computed from the actual current date via
//     Jean Meeus, Astronomical Algorithms ch. 48 low-precision series; the
//     terminator is drawn geometrically on a canvas texture)
//   - Slowly rotating star field (THREE.Points on a tilted celestial axis)
//   - Drifting, wrapping cloud sprites with day/night/dread tinting
//   - HemisphereLight ambient
//   - OWNS scene.fog: lerps between day / night / dread fog targets
//
// Contract:
//   buildSky(ctx) -> { group, update(dt, state), setNight(t), setDread(t),
//                      lights, drawCalls, dispose() }
//
//   ctx is expected to provide (all defensively defaulted):
//     ctx.THREE        — the three.js module (falls back to global THREE)
//     ctx.scene        — THREE.Scene to attach to and own fog on
//     ctx.rng          — deterministic 0..1 random fn (falls back Math.random)
//     ctx.worldRadius  — approximate city extent radius (default 1200)
//     ctx.state        — optional live state object read each frame:
//                          state.night  0 = full day .. 1 = full night
//                          state.dread  0 = normal   .. 1 = full dread
//
//   update(dt, state) lerps EVERY visual toward its target — nothing snaps.
//   External code may either mutate ctx.state / pass state into update, or
//   call setNight / setDread to drive targets directly.
//
// r159 notes honored:
//   - Canvas color textures get texture.colorSpace = THREE.SRGBColorSpace
//     (r152+ color management; .encoding is gone).
//   - Light intensities chosen for useLegacyLights = false (r155+ default).
//   - Celestial materials set fog:false so the sky is never fogged by the
//     very fog it owns.
//   - No geometry.applyMatrix (removed); transforms via object properties.
//
// Function definitions ONLY — nothing executes at module top level.
// ============================================================================

function buildSky(ctx) {
  const THREE = (ctx && ctx.THREE) ||
    (typeof window !== 'undefined' ? window.THREE : undefined) ||
    (typeof globalThis !== 'undefined' ? globalThis.THREE : undefined);
  if (!THREE) { throw new Error('buildSky: THREE not available on ctx or global scope'); }

  const scene = ctx.scene;
  const rng = (typeof ctx.rng === 'function') ? ctx.rng : Math.random;
  const R = ctx.worldRadius || 1200;          // city extent → sky scaled from it
  const DOME_R = R * 2.4;                     // skydome radius
  const CLOUD_COUNT = 14;                     // scattered & thin on clear early days, closing to overcast as dread rises

  // --------------------------------------------------------------------------
  // Palette — day is REAL late-afternoon daylight (blue zenith, warm amber
  // horizon, a sun disc that clears the skyline and genuinely lights the
  // city); night is deep indigo; dread is a desaturated bruised murk that
  // eats the horizon. The old build locked "day" to a near-black ember dusk,
  // which read as permanent night — deliberately abandoned.
  // --------------------------------------------------------------------------
  const PAL = {
    // Day sky is MAROON (per request) but the daylight is full midday, not
    // dusk — the maroon lives only in the sky/fog colours; the sun + hemisphere
    // light stay bright and near-neutral so building faces read as sunlit.
    dayZenith:     new THREE.Color(0x6a1a22),   // deep maroon overhead
    dayHorizon:    new THREE.Color(0xa8443c),   // lighter maroon toward the horizon
    nightZenith:   new THREE.Color(0x070a14),
    nightHorizon:  new THREE.Color(0x231a20),
    dreadZenith:   new THREE.Color(0x191420),
    dreadHorizon:  new THREE.Color(0x3a2626),
    sunCore:       new THREE.Color(0xfff2d0),
    sunLight:      new THREE.Color(0xfff2e2),   // bright, near-white midday sun
    moonLight:     new THREE.Color(0xaebbd6),
    fogDay:        new THREE.Color(0xbe6355),   // matched to the sky's horizon band (dayHorizon + halo) so the far ground melts into the sky — no visible horizon line
    fogNight:      new THREE.Color(0x0a0d17),
    fogDread:      new THREE.Color(0x431009),
    hemiSkyDay:    new THREE.Color(0xe4b7ad),   // bright warm fill (keeps the city luminous)
    hemiGndDay:    new THREE.Color(0x6b5a49),
    hemiSkyNight:  new THREE.Color(0x2b3350),
    hemiGndNight:  new THREE.Color(0x0d0d12),
    hemiSkyDread:  new THREE.Color(0x2c2430),
    hemiGndDread:  new THREE.Color(0x120e0c),
    cloudDay:      new THREE.Color(0xfff0dd),
    cloudNight:    new THREE.Color(0x2a3348),
    cloudDread:    new THREE.Color(0x3a2f33)
  };
  if (ctx && ctx.future) {
    // FUTURE (Glass theme): a clean cobalt day fading to ice blue at the horizon, and an indigo
    // night with a violet glow low in the sky; neutral-cool light instead of the maroon dusk.
    PAL.dayZenith.setHex(0x1d4a8c);   PAL.dayHorizon.setHex(0x8cc4ea);
    PAL.nightZenith.setHex(0x04050d); PAL.nightHorizon.setHex(0x1c1640);
    PAL.dreadZenith.setHex(0x0e0a1c); PAL.dreadHorizon.setHex(0x351a44);
    PAL.sunLight.setHex(0xf3f7ff);    PAL.moonLight.setHex(0xb6c8ee);
    PAL.fogDay.setHex(0x86b6dc);      PAL.fogNight.setHex(0x090a1a);   PAL.fogDread.setHex(0x22102e);
    PAL.hemiSkyDay.setHex(0xc3d9f2);  PAL.hemiGndDay.setHex(0x4a5566);
    PAL.hemiSkyNight.setHex(0x2c3c6c); PAL.hemiGndNight.setHex(0x0a0b14);
    PAL.hemiSkyDread.setHex(0x2a2440); PAL.hemiGndDread.setHex(0x0e0c14);
    PAL.cloudDay.setHex(0xeef5ff);    PAL.cloudNight.setHex(0x262f4c); PAL.cloudDread.setHex(0x2e2640);
  }

  // FogExp2 density targets: day is a light warm haze (the city must read
  // sunlit, not smothered), night 0.00040; dread adds up to +0.0007 while
  // the colour bleeds toward the #431009 bruise.
  const FOG_D = { day: 0.00048, night: 0.00052, dreadAdd: 0.0007 };

  // --------------------------------------------------------------------------
  // Small math helpers
  // --------------------------------------------------------------------------
  function clamp01(v) { return v < 0 ? 0 : (v > 1 ? 1 : v); }
  function lerp(a, b, t) { return a + (b - a) * t; }
  // Frame-rate independent exponential approach (Freya Holmer style damp).
  function damp(cur, target, rate, dt) {
    return lerp(cur, target, 1 - Math.exp(-rate * dt));
  }

  // --------------------------------------------------------------------------
  // Meeus moon phase — Astronomical Algorithms, ch. 48 (low-precision terms).
  // Returns { fraction 0..1 illuminated, waxing bool }.
  // --------------------------------------------------------------------------
  function moonPhaseMeeus(date) {
    const RAD = Math.PI / 180;
    const jd = date.getTime() / 86400000 + 2440587.5;       // Unix ms → Julian Day
    const T = (jd - 2451545.0) / 36525;                      // Julian centuries J2000
    const T2 = T * T, T3 = T2 * T, T4 = T3 * T;
    // Mean elongation of the Moon (deg)
    const D = 297.8501921 + 445267.1114034 * T - 0.0018819 * T2 + T3 / 545868 - T4 / 113065000;
    // Sun mean anomaly (deg)
    const M = 357.5291092 + 35999.0502909 * T - 0.0001536 * T2 + T3 / 24490000;
    // Moon mean anomaly (deg)
    const Mp = 134.9633964 + 477198.8675055 * T + 0.0087414 * T2 + T3 / 69699 - T4 / 14712000;
    // Phase angle i (deg) — Meeus 48.4
    const i = 180 - D
      - 6.289 * Math.sin(Mp * RAD)
      + 2.100 * Math.sin(M * RAD)
      - 1.274 * Math.sin((2 * D - Mp) * RAD)
      - 0.658 * Math.sin(2 * D * RAD)
      - 0.214 * Math.sin(2 * Mp * RAD)
      - 0.110 * Math.sin(D * RAD);
    const fraction = (1 + Math.cos(i * RAD)) / 2;            // Meeus 48.1
    // Elongation D (mod 360) below 180 → Moon east of Sun → waxing.
    const dNorm = ((D % 360) + 360) % 360;
    return { fraction: clamp01(fraction), waxing: dNorm < 180 };
  }

  // --------------------------------------------------------------------------
  // Canvas texture helpers
  // --------------------------------------------------------------------------
  function makeCanvas(size) {
    const c = document.createElement('canvas');
    c.width = size; c.height = size;
    return c;
  }
  function canvasTexture(canvas) {
    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;                   // r152+ color mgmt
    tex.anisotropy = 2;
    return tex;
  }

  // Golden sun disc + layered glow
  function makeSunTexture() {
    const S = 256, c = makeCanvas(S), g = c.getContext('2d');
    const cx = S / 2;
    const grd = g.createRadialGradient(cx, cx, 0, cx, cx, cx);
    grd.addColorStop(0.00, 'rgba(255, 250, 235, 1.0)');
    grd.addColorStop(0.10, 'rgba(255, 238, 200, 1.0)');
    grd.addColorStop(0.22, 'rgba(255, 202, 120, 0.85)');
    grd.addColorStop(0.45, 'rgba(255, 160, 70, 0.30)');
    grd.addColorStop(0.75, 'rgba(255, 130, 50, 0.08)');
    grd.addColorStop(1.00, 'rgba(255, 120, 40, 0.0)');
    g.fillStyle = grd;
    g.fillRect(0, 0, S, S);
    return canvasTexture(c);
  }

  // Real-phase moon, kept SIMPLE: a clean lit crescent/disc (no maria detail).
  // The unlit part is ERASED rather than darkened, so the dark half blends into
  // the night sky. No halo — just the lit disc.
  function makeMoonTexture(fraction, waxing) {
    const S = 256, c = makeCanvas(S), g = c.getContext('2d');
    const cx = S / 2, r = S * 0.34;

    // Bright disc (no surface detail).
    const disc = g.createRadialGradient(cx - r * 0.25, cx - r * 0.3, r * 0.1, cx, cx, r);
    disc.addColorStop(0, '#f6efdf');
    disc.addColorStop(0.85, '#e2dccc');
    disc.addColorStop(1, '#c7c2b6');
    g.fillStyle = disc;
    g.beginPath();
    g.arc(cx, cx, r, 0, Math.PI * 2);
    g.fill();

    // Shadow = complement of the lit region, ERASED (destination-out) so the
    // unlit half becomes transparent and blends into the night sky — leaving
    // only the lit crescent. Terminator ellipse signs by t = 2f-1.
    const t = 2 * fraction - 1;
    const a = Math.abs(t) * r;
    const shadowOnRight = !waxing;
    g.globalCompositeOperation = 'destination-out';
    g.fillStyle = 'rgba(0,0,0,0.98)';          // erase the unlit half almost entirely so it blends into night
    g.beginPath();
    if (shadowOnRight) {
      g.arc(cx, cx, r, -Math.PI / 2, Math.PI / 2, false);
      if (t > 0) { g.ellipse(cx, cx, a, r, 0, Math.PI / 2, -Math.PI / 2, true); }
      else       { g.ellipse(cx, cx, a, r, 0, Math.PI / 2, Math.PI * 1.5, false); }
    } else {
      g.arc(cx, cx, r, -Math.PI / 2, Math.PI / 2, true);
      if (t > 0) { g.ellipse(cx, cx, a, r, 0, Math.PI / 2, Math.PI * 1.5, false); }
      else       { g.ellipse(cx, cx, a, r, 0, Math.PI / 2, -Math.PI / 2, true); }
    }
    g.closePath();
    g.fill();

    // NO halo. There used to be a soft rim glow painted behind the disc here, which read
    // as a big bloom ring around the moon — the moon is meant to sit flat against the night
    // like the real thing, not glow. (The post-process bloom never touched it: the sprite is
    // deliberately held under the bright-pass threshold, see moonMat below.)

    return canvasTexture(c);
  }

  // Puffy cloud: several overlapping soft radial blobs, kept away from the
  // canvas edge and then multiplied by an elliptical falloff mask so the sprite
  // ALWAYS fades to fully transparent at its rectangular boundary — otherwise a
  // blob that reaches the edge shows a hard cut-off line (the "clouds cut off
  // abruptly" bug).
  function makeCloudTexture() {
    const W = 256, H = 128, c = makeCanvas(W); c.height = H;
    const g = c.getContext('2d');
    const blobs = 7;
    for (let k = 0; k < blobs; k++) {
      // Blobs live in the central 24%..76% band so the mask has room to fade.
      const bx = W * (0.26 + 0.48 * (k / (blobs - 1))) + (rng() - 0.5) * W * 0.06;
      const by = H * (0.50 + (rng() - 0.5) * 0.16);
      const br = H * (0.24 + rng() * 0.16);
      const grd = g.createRadialGradient(bx, by, 0, bx, by, br);
      grd.addColorStop(0.0, 'rgba(255,255,255,0.55)');
      grd.addColorStop(0.6, 'rgba(255,255,255,0.22)');
      grd.addColorStop(1.0, 'rgba(255,255,255,0.0)');
      g.fillStyle = grd;
      g.fillRect(0, 0, W, H);
    }
    // Elliptical edge fade: squash the coordinate space so one radial gradient
    // becomes an ellipse fitting the W x H canvas, opaque in the middle and 0 at
    // the rim. destination-in keeps only what the mask covers.
    g.globalCompositeOperation = 'destination-in';
    g.save();
    g.translate(W / 2, H / 2);
    g.scale(1, H / W);
    const mask = g.createRadialGradient(0, 0, 0, 0, 0, W / 2);
    mask.addColorStop(0.0, 'rgba(255,255,255,1)');
    mask.addColorStop(0.58, 'rgba(255,255,255,1)');
    mask.addColorStop(1.0, 'rgba(255,255,255,0)');
    g.fillStyle = mask;
    g.fillRect(-W, -W, 2 * W, 2 * W);
    g.restore();
    g.globalCompositeOperation = 'source-over';
    return canvasTexture(c);
  }

  // --------------------------------------------------------------------------
  // Root group
  // --------------------------------------------------------------------------
  const group = new THREE.Group();
  group.name = 'sky';
  const disposables = [];                       // geometries / materials / textures

  // --------------------------------------------------------------------------
  // [1 draw call] Skydome — inward-facing sphere, shader gradient with
  // day/night crossfade, dread tint, and a forward-scatter sun halo.
  // --------------------------------------------------------------------------
  // Sun direction comes from the CITY PLAN when available, so the sky's sun, the
  // baked ground-shadow streaks, and the river's reflected glare all agree on
  // where the light lives. Falls back to the original hardcoded golden-hour WSW.
  const _ps = (ctx.plan && ctx.plan.sun) || (ctx.world && ctx.world.plan && ctx.world.plan.sun) || null;
  const sunDir = _ps
    ? new THREE.Vector3(
        _ps.dir.x * Math.cos(_ps.elevationDeg * Math.PI / 180),
        Math.sin(_ps.elevationDeg * Math.PI / 180),
        _ps.dir.z * Math.cos(_ps.elevationDeg * Math.PI / 180)).normalize()
    : new THREE.Vector3(-0.62, 0.155, -0.77).normalize();
  // Moon: ~26 deg elevation (y=sin26=0.438), azimuth ~46 deg — roughly opposite
  // the sun so the two are never in frame together. Same reasoning as the sun:
  // 26 deg rides above the board dial into the corner sky instead of hiding
  // behind it. The old (0.55,0.60,0.58) sat at ~37 deg, off the top of frame.
  const moonDir = new THREE.Vector3(0.624, 0.438, 0.647).normalize();

  const domeGeo = new THREE.SphereGeometry(DOME_R, 32, 20);
  const domeMat = new THREE.ShaderMaterial({
    side: THREE.BackSide,
    depthWrite: false,
    fog: false,
    toneMapped: false,                 // keep the authored maroon gradient (see ACES note in the shell)
    uniforms: {
      uDayZenith:    { value: PAL.dayZenith },
      uDayHorizon:   { value: PAL.dayHorizon },
      uNightZenith:  { value: PAL.nightZenith },
      uNightHorizon: { value: PAL.nightHorizon },
      uDreadZenith:  { value: PAL.dreadZenith },
      uDreadHorizon: { value: PAL.dreadHorizon },
      uNight:        { value: 0 },
      uDread:        { value: 0 },
      uSunDir:       { value: sunDir.clone() }
    },
    vertexShader: [
      'varying vec3 vDir;',
      'void main() {',
      '  vDir = normalize(position);',
      '  vec4 mv = modelViewMatrix * vec4(position, 1.0);',
      '  gl_Position = projectionMatrix * mv;',
      '}'
    ].join('\n'),
    fragmentShader: [
      'varying vec3 vDir;',
      'uniform vec3 uDayZenith, uDayHorizon, uNightZenith, uNightHorizon;',
      'uniform vec3 uDreadZenith, uDreadHorizon;',
      'uniform float uNight, uDread;',
      'uniform vec3 uSunDir;',
      'void main() {',
      '  float h = clamp(vDir.y, 0.0, 1.0);',
      '  float grad = pow(1.0 - h, 2.2);',            // horizon-weighted falloff
      '  vec3 day   = mix(uDayZenith,   uDayHorizon,   grad);',
      '  vec3 night = mix(uNightZenith, uNightHorizon, grad);',
      '  vec3 col = mix(day, night, uNight);',
      '  // bright midday forward scatter around the sun (near-white, not the old',
      '  // sunset orange), fading with night',
      '  float cosA = clamp(dot(vDir, uSunDir), 0.0, 1.0);',
      '  float halo = pow(cosA, 20.0) * 0.75 + pow(cosA, 4.0) * 0.22;',
      '  col += vec3(1.0, 0.86, 0.72) * halo * (1.0 - uNight) * (1.0 - uDread * 0.8);',
      '  // dread swallows everything toward the bruise palette',
      '  vec3 dread = mix(uDreadZenith, uDreadHorizon, grad);',
      '  col = mix(col, dread, uDread);',
      '  gl_FragColor = vec4(col, 1.0);',
      '}'
    ].join('\n')
  });
  const dome = new THREE.Mesh(domeGeo, domeMat);
  dome.frustumCulled = false;
  dome.renderOrder = -100;                      // paint first, behind everything
  group.add(dome);
  disposables.push(domeGeo, domeMat);

  // --------------------------------------------------------------------------
  // [1 draw call] Sun sprite — world-fixed at golden-hour elevation
  // --------------------------------------------------------------------------
  const sunTex = makeSunTexture();
  const sunMat = new THREE.SpriteMaterial({
    map: sunTex, fog: false, depthWrite: false,
    transparent: true, blending: THREE.AdditiveBlending, toneMapped: false
  });
  const sunSprite = new THREE.Sprite(sunMat);
  sunSprite.position.copy(sunDir).multiplyScalar(DOME_R * 0.93);
  sunSprite.scale.setScalar(DOME_R * 0.34);
  sunSprite.renderOrder = -90;
  group.add(sunSprite);
  disposables.push(sunTex, sunMat);

  // Directional sun light — the thing that actually LIGHTS the city by day:
  // every Lambert/Standard face turned sunward brightens, the rest fall to
  // the hemisphere fill, which is what gives buildings readable form.
  const sunLight = new THREE.DirectionalLight(PAL.sunLight.getHex(), 7.0);
  sunLight.position.copy(sunDir).multiplyScalar(R * 1.5);
  sunLight.target.position.set(0, 0, 0);
  // Shadow caster. The orbit only ever frames the area near the tower, so the
  // ortho frustum focuses on ±430 around the origin for crisp shadows where
  // they're seen; distant buildings fall outside it (harmless — they're tiny).
  sunLight.castShadow = true;
  // 1024 + plain PCF instead of 2048 + PCFSoft: a quarter of the shadow-map texels and a much
  // cheaper filter tap. On a distant, slowly-orbiting skyline the softness was never legible.
  // 2048 (was 1024): the map is rendered ONCE and frozen (baked shadows), so the extra resolution
  // costs memory, not frame time — and it sharpens every shadow on the facades and streets. The
  // filter stays plain PCF, which is the part that is paid per pixel per frame.
  sunLight.shadow.mapSize.set(2048, 2048);
  const sc = sunLight.shadow.camera;
  sc.left = -430; sc.right = 430; sc.top = 430; sc.bottom = -430;
  sc.near = 100; sc.far = 3200;
  sunLight.shadow.bias = -0.0004;
  sunLight.shadow.normalBias = 1.2;   // pushes sample point along the normal — kills acne on the big flat facades
  group.add(sunLight);
  group.add(sunLight.target);

  // --------------------------------------------------------------------------
  // [1 draw call] Moon sprite — REAL phase for today, computed via Meeus
  // --------------------------------------------------------------------------
  const phase = moonPhaseMeeus(new Date());
  const moonTex = makeMoonTexture(phase.fraction, phase.waxing);
  const moonMat = new THREE.SpriteMaterial({
    map: moonTex, fog: false, depthWrite: false,
    // Held just under the bloom bright-pass threshold (0.9 luma) so the moon
    // reads bright but doesn't bloom (the sun still does).
    color: new THREE.Color(0.82, 0.82, 0.86),
    transparent: true, opacity: 0, toneMapped: false
  });
  const moonSprite = new THREE.Sprite(moonMat);
  moonSprite.position.copy(moonDir).multiplyScalar(DOME_R * 0.90);
  // Narrowing the lens from 72 to 55 magnifies everything by tan(36)/tan(27.5) = 1.40,
  // so the moon has to come down by about the same factor or it balloons.
  moonSprite.scale.setScalar(DOME_R * 0.10);
  moonSprite.renderOrder = -90;
  group.add(moonSprite);
  disposables.push(moonTex, moonMat);

  // Cool fill light from the moon, scaled by phase fraction so a crescent
  // genuinely gives less light than a full moon.
  const moonLight = new THREE.DirectionalLight(PAL.moonLight.getHex(), 0);
  moonLight.position.copy(moonDir).multiplyScalar(R * 1.5);
  moonLight.target.position.set(0, 0, 0);
  group.add(moonLight);
  group.add(moonLight.target);
  // Cool moonlight strong enough to actually model the city at night (the old
  // 0.35 max barely registered against the emissive windows). Still phase-
  // scaled, so a crescent gives less than a full moon.
  const MOON_LIGHT_MAX = 1.3 * (0.3 + 0.7 * phase.fraction);

  // --------------------------------------------------------------------------
  // [1 draw call] Stars — Points on the upper hemisphere, tilted spin axis
  // --------------------------------------------------------------------------
  const STAR_COUNT = 1400;
  const starPos = new Float32Array(STAR_COUNT * 3);
  const starCol = new Float32Array(STAR_COUNT * 3);
  const starTint = [
    [1.00, 1.00, 1.00], [0.80, 0.87, 1.00], [1.00, 0.92, 0.78], [0.95, 0.98, 1.00]
  ];
  for (let k = 0; k < STAR_COUNT; k++) {
    // Uniform on sphere, rejecting below-horizon so no stars under the city
    let x, y, z;
    do {
      const u = rng() * 2 - 1;
      const th = rng() * Math.PI * 2;
      const s = Math.sqrt(1 - u * u);
      x = s * Math.cos(th); y = u; z = s * Math.sin(th);
    } while (y < 0.03);
    const rr = DOME_R * 0.97;
    starPos[k * 3] = x * rr; starPos[k * 3 + 1] = y * rr; starPos[k * 3 + 2] = z * rr;
    const tint = starTint[Math.floor(rng() * starTint.length)];
    const lum = 0.35 + rng() * 0.65;
    starCol[k * 3] = tint[0] * lum; starCol[k * 3 + 1] = tint[1] * lum; starCol[k * 3 + 2] = tint[2] * lum;
  }
  const starGeo = new THREE.BufferGeometry();
  starGeo.setAttribute('position', new THREE.BufferAttribute(starPos, 3));
  starGeo.setAttribute('color', new THREE.BufferAttribute(starCol, 3));
  const starMat = new THREE.PointsMaterial({
    size: 2.2, sizeAttenuation: false, vertexColors: true,
    transparent: true, opacity: 0, depthWrite: false,
    blending: THREE.AdditiveBlending, fog: false, toneMapped: false
  });
  const stars = new THREE.Points(starGeo, starMat);
  stars.frustumCulled = false;
  stars.renderOrder = -95;
  // Tilted celestial axis: outer group carries the tilt, inner spins in Y
  const starAxis = new THREE.Group();
  starAxis.rotation.z = THREE.MathUtils.degToRad(28);
  starAxis.add(stars);
  group.add(starAxis);
  disposables.push(starGeo, starMat);

  // --------------------------------------------------------------------------
  // [CLOUD_COUNT draw calls] Clouds — drifting, wrapping sprites
  // --------------------------------------------------------------------------
  const cloudTex = makeCloudTexture();
  disposables.push(cloudTex);
  const windAngle = rng() * Math.PI * 2;
  const wind = new THREE.Vector3(Math.cos(windAngle), 0, Math.sin(windAngle));
  const WRAP_R = R * 1.7;
  const clouds = [];
  for (let k = 0; k < CLOUD_COUNT; k++) {
    // Each cloud has a light CLEAR-day opacity and a heavy OVERCAST opacity; the
    // update lerps between them by dread, so a peaceful day one is near-clear and
    // a bloodbath late game closes to overcast.
    const baseOp = 0.10 + rng() * 0.20;        // scattered & thin when dread=0
    const fullOp = 0.62 + rng() * 0.33;        // near-solid cover when dread=1
    const mat = new THREE.SpriteMaterial({
      map: cloudTex, fog: false, depthWrite: false,
      transparent: true, opacity: baseOp,
      color: PAL.cloudDay.clone(), toneMapped: false
    });
    const spr = new THREE.Sprite(mat);
    const ang = rng() * Math.PI * 2;
    const rad = WRAP_R * Math.sqrt(rng());
    spr.position.set(Math.cos(ang) * rad, R * (0.42 + rng() * 0.38), Math.sin(ang) * rad);
    const w = R * (0.34 + rng() * 0.50);
    spr.scale.set(w, w * 0.42, 1);
    spr.renderOrder = -80;
    group.add(spr);
    clouds.push({
      sprite: spr, mat: mat,
      speed: R * (0.004 + rng() * 0.006),       // world units / sec
      bobPhase: rng() * Math.PI * 2,
      bobAmp: R * 0.004,
      baseOpacity: baseOp, fullOpacity: fullOp
    });
    disposables.push(mat);
  }

  // --------------------------------------------------------------------------
  // Hemisphere ambient
  // --------------------------------------------------------------------------
  const hemi = new THREE.HemisphereLight(
    PAL.hemiSkyDay.getHex(), PAL.hemiGndDay.getHex(), 3.4);
  group.add(hemi);

  // --------------------------------------------------------------------------
  // Fog ownership — this subsystem creates and drives scene.fog
  // --------------------------------------------------------------------------
  if (scene) {
    scene.fog = new THREE.FogExp2(PAL.fogDay.getHex(), FOG_D.day);
  }
  if (scene) { scene.add(group); }

  // --------------------------------------------------------------------------
  // State + update — every visible quantity is exponentially damped toward
  // its target so day/night/dread changes glide instead of popping.
  // --------------------------------------------------------------------------
  let nightTarget = 0, dreadTarget = 0;
  let night = 0, dread = 0;
  let elapsed = 0;

  // Scratch colors reused every frame (no per-frame allocation)
  const cA = new THREE.Color(), cB = new THREE.Color(), cC = new THREE.Color();

  function setNight(t) { nightTarget = clamp01(t); }
  function setDread(t) { dreadTarget = clamp01(t); }

  function update(dt, state) {
    if (!(dt > 0)) { dt = 0.016; }
    if (dt > 0.25) { dt = 0.25; }               // clamp tab-switch spikes
    elapsed += dt;

    // Pull live targets from the passed state or ctx.state if present
    const s = state || ctx.state;
    if (s) {
      if (typeof s.night === 'number') { nightTarget = clamp01(s.night); }
      else if (typeof s.dayNight === 'number') { nightTarget = clamp01(s.dayNight); }
      if (typeof s.dread === 'number') { dreadTarget = clamp01(s.dread); }
    }

    // Smoothed master factors — dread reacts a touch faster than dusk falls
    night = damp(night, nightTarget, 1.4, dt);
    dread = damp(dread, dreadTarget, 2.0, dt);
    const day = 1 - night;

    // ---- Skydome. Dread (deaths) NO LONGER darkens the sky — that "sky darkens
    // when players die" tint made the day look funky. Deadlier days just cloud
    // over (below) and turn stormy at night (rain), the sky colour itself stays.
    domeMat.uniforms.uNight.value = night;
    domeMat.uniforms.uDread.value = 0;

    // ---- Sun: FULL daylight strength, always (deadlier days cloud OVER, the
    // sun does not dim).
    sunLight.intensity = 7.0 * day;
    sunLight.color.copy(PAL.sunLight);
    // Skip the entire shadow pass once the sun stops contributing. Re-rendering a shadow map
    // every frame for a light at zero intensity is pure waste, and most of a game is at night.
    var wantShadow = day > 0.02;
    /* A light at zero intensity still costs. three.js builds every material's shader around
       the lights in the render list, so an unlit sun keeps a directional-light term in the
       fragment shader of every building, every road and the tower itself, evaluated per
       pixel to add nothing. Dropping it from the list at night removes that term. Toggled
       here, at the day/night boundary, rather than per frame - flipping `visible` forces a
       material recompile, so it must happen where it already happens for castShadow.
       Honest caveat: this is a principled saving, not a measured one - it sits under the
       run-to-run noise on this GPU. */
    sunLight.visible = day > 0.001;
    if (sunLight.castShadow !== wantShadow) {
      sunLight.castShadow = wantShadow;
      // One re-bake at dawn: with autoUpdate=false, a page opened at night has never rendered
      // the map at all — arm a single shadow pass now that there is a sun to cast it.
      if (wantShadow && ctx && ctx.renderer && ctx.renderer.shadowMap) ctx.renderer.shadowMap.needsUpdate = true;
    }
    sunMat.opacity = day;

    // ---- Moon: fades in at night, phase-scaled light (no dread dimming)
    moonMat.opacity = night;
    moonLight.intensity = MOON_LIGHT_MAX * night;

    // ---- Stars: night-only, slow celestial rotation, gentle global twinkle.
    // Reduced motion freezes the rotation and the twinkle but keeps the
    // day/night opacity lerp honest.
    const RM = !!(ctx && ctx.RM);
    if (!RM) { stars.rotation.y = elapsed * 0.0015; }   // brief: ~0.0015 rad/s
    const twinkle = RM ? 1
      : 0.92 + 0.08 * Math.sin(elapsed * 1.7) * Math.sin(elapsed * 0.63 + 1.3);
    starMat.opacity = night * twinkle;

    // ---- Clouds: drift with wind, wrap at the rim, bob. Natural day/night tint
    // (no dread bruise); they only THICKEN with dread, below.
    cA.copy(PAL.cloudDay).lerp(PAL.cloudNight, night);
    for (let k = 0; k < clouds.length; k++) {
      const cl = clouds[k];
      if (!RM) {
        const p = cl.sprite.position;
        p.x += wind.x * cl.speed * dt;                  // speed is world units / sec
        p.z += wind.z * cl.speed * dt;
        if (p.x * p.x + p.z * p.z > WRAP_R * WRAP_R) {
          p.x = -p.x * 0.98; p.z = -p.z * 0.98;         // wrap to the far rim
        }
        p.y += Math.sin(elapsed * 0.25 + cl.bobPhase) * cl.bobAmp * dt;
      }
      cl.mat.color.copy(cA);
      // Thicken with dread: clear-day base -> overcast full. This is what makes
      // later, deadlier days cloud over (the sun stays bright behind it).
      cl.mat.opacity = cl.baseOpacity + (cl.fullOpacity - cl.baseOpacity) * dread;
    }

    // ---- Hemisphere ambient: day → night only (dread no longer darkens it)
    cA.copy(PAL.hemiSkyDay).lerp(PAL.hemiSkyNight, night);
    cB.copy(PAL.hemiGndDay).lerp(PAL.hemiGndNight, night);
    hemi.color.copy(cA);
    hemi.groundColor.copy(cB);
    hemi.intensity = lerp(3.4, 0.22, night);

    // ---- Fog (owned here): FogExp2 colour + density lerp day→night (no dread)
    if (scene && scene.fog) {
      cA.copy(PAL.fogDay).lerp(PAL.fogNight, night);
      scene.fog.color.copy(cA);
      const dTgt = lerp(FOG_D.day, FOG_D.night, night);
      scene.fog.density = damp(scene.fog.density, dTgt, 2.5, dt);
    }
  }

  function dispose() {
    for (let k = 0; k < disposables.length; k++) {
      if (disposables[k] && typeof disposables[k].dispose === 'function') {
        disposables[k].dispose();
      }
    }
    if (scene) { scene.remove(group); }
  }

  return {
    group: group,
    update: update,
    setNight: setNight,
    setDread: setDread,
    lights: { sun: sunLight, moon: moonLight, hemi: hemi },
    moonPhase: phase,                            // exposed for HUD / debug
    drawCalls: 4 + CLOUD_COUNT,                  // dome + sun + moon + stars + clouds
    dispose: dispose
  };
}

// ---- [4] STREET LIFE — sodium streetlights, head/tail-light traffic, aircraft crossers, tower beacons.
// Everything repeated lives in five THREE.Points systems total (lamps, headlights, taillights,
// aircraft, beacons) = 5 draw calls, all soft additive glow discs from one shared canvas texture.
// Per-slot fading (parked cars, asynchronous blinks) rides on vertex colors under AdditiveBlending:
// a black vertex is a fully invisible point, so one material serves hundreds of independent dimmers
// without per-point opacity or extra draw calls. All per-frame work writes into Float32Arrays that
// are allocated once here — the update fn never allocates.
//
// ctx.plan is another agent's output, so every read is liberal: polylines may be arrays of
// {x,z} / {x,y,z} / [x,z] / [x,y,z] / Vector3s, or even a flat [x0,z0,x1,z1,...] number list, and
// highway/bridge entries may wrap their points in .points/.poly/.pts. Anything unreadable is
// skipped, and if no roads survive at all we synthesise a minimal grid + ring so the backdrop
// still breathes instead of throwing.
function buildStreetLife(ctx){
  if(!ctx || !ctx.scene || typeof THREE==='undefined') return;
  const scene=ctx.scene, plan=ctx.plan||{}, RM=!!ctx.RM;
  const night=(typeof ctx.night==='function')?ctx.night:function(){ return true; };
  const dread=(typeof ctx.dread==='function')?ctx.dread:function(){ return 0; };

  // Deterministic PRNG — rebuilds place the same lamps/cars, which keeps visual diffs sane and
  // avoids any dependence on how many times Math.random was pulled by earlier subsystems.
  let seed=0x5eed1; function rnd(){ seed=(seed*1664525+1013904223)>>>0; return seed/4294967296; }

  // One 64px radial glow shared by every system: hot core, long soft falloff. Small texture,
  // NearestFilter is wrong here — default linear keeps the disc smooth at any point size.
  function glowTex(){
    const c=document.createElement('canvas'); c.width=64; c.height=64;
    const g=c.getContext('2d'), gr=g.createRadialGradient(32,32,0,32,32,32);
    gr.addColorStop(0,'rgba(255,255,255,1)'); gr.addColorStop(0.22,'rgba(255,255,255,0.85)');
    gr.addColorStop(0.5,'rgba(255,255,255,0.28)'); gr.addColorStop(1,'rgba(255,255,255,0)');
    g.fillStyle=gr; g.fillRect(0,0,64,64);
    const t=new THREE.CanvasTexture(c); t.colorSpace=THREE.SRGBColorSpace; return t;
  }
  const GLOW=glowTex();

  // ---- liberal point coercion. defY fills in height when the plan speaks 2D.
  function toPt(p, defY){
    if(!p) return null;
    if(Array.isArray(p)){
      if(p.length>=3 && typeof p[0]==='number') return [p[0],p[1],p[2]];
      if(p.length===2 && typeof p[0]==='number') return [p[0],defY,p[1]];
      return null;
    }
    if(typeof p.x==='number'){
      if(typeof p.z==='number') return [p.x, (typeof p.y==='number'?p.y:defY), p.z];
      if(typeof p.y==='number') return [p.x, defY, p.y];   // 2D convention: y means z
    }
    return null;
  }
  // A path = arc-length table over a polyline: cum[i] = distance to vertex i, dirs[i] = unit
  // direction of segment i. sampleAt binary-searches cum, so agents can live anywhere on the
  // network with one O(log n) lookup per frame — no per-agent segment bookkeeping to corrupt.
  function makePath(rawIn, defY, closed, kind){
    let raw=rawIn; if(!raw) return null;
    if(raw.points||raw.poly||raw.pts) raw=raw.points||raw.poly||raw.pts;
    if(!Array.isArray(raw) || raw.length<2) return null;
    let pts=[];
    if(typeof raw[0]==='number'){                       // flat [x0,z0,x1,z1,...]
      for(let i=0;i+1<raw.length;i+=2) pts.push([raw[i],defY,raw[i+1]]);
    }else{
      for(let i=0;i<raw.length;i++){ const q=toPt(raw[i],defY); if(q) pts.push(q); }
    }
    if(pts.length<2) return null;
    if(closed){ const a=pts[0], b=pts[pts.length-1];
      if(Math.hypot(a[0]-b[0],a[2]-b[2])>1) pts.push([a[0],a[1],a[2]]); }
    const cum=[0], dirs=[];
    for(let i=1;i<pts.length;i++){
      const dx=pts[i][0]-pts[i-1][0], dy=pts[i][1]-pts[i-1][1], dz=pts[i][2]-pts[i-1][2];
      const L=Math.max(1e-6, Math.sqrt(dx*dx+dy*dy+dz*dz));
      cum.push(cum[cum.length-1]+L); dirs.push([dx/L,dy/L,dz/L]);
    }
    const len=cum[cum.length-1];
    if(len<40) return null;                             // degenerate stubs earn no cars or lamps
    return {pts:pts, cum:cum, dirs:dirs, len:len, closed:!!closed, kind:kind};
  }
  const SP=[0,0,0], SD=[0,0,0];                         // shared scratch — never realloc in-frame
  function sampleAt(P, s, pos, dir){
    const cum=P.cum; let lo=0, hi=cum.length-1;
    while(hi-lo>1){ const mid=(lo+hi)>>1; if(cum[mid]<=s) lo=mid; else hi=mid; }
    const sg=P.dirs[lo], p0=P.pts[lo], d=s-cum[lo];
    pos[0]=p0[0]+sg[0]*d; pos[1]=p0[1]+sg[1]*d; pos[2]=p0[2]+sg[2]*d;
    if(dir){ dir[0]=sg[0]; dir[1]=sg[1]; dir[2]=sg[2]; }
  }

  // ---- road network from the plan (avenues at grade, highway on its deck y).
  const paths=[];
  const rawAves=Array.isArray(plan.avenues)?plan.avenues:[];
  for(let i=0;i<rawAves.length;i++){ const P=makePath(rawAves[i],0,false,'ave'); if(P) paths.push(P); }
  const hwys=(plan.highways&&plan.highways.length)?plan.highways:(plan.highway?[plan.highway]:[]);
  for(let hi=0;hi<hwys.length;hi++){ const H=makePath(hwys[hi],26,true,'hwy'); if(H) paths.push(H); }
  if(!paths.length){
    // Fallback grid: two avenue pairs skirting the plaza plus a highway ring, so a broken or
    // missing plan still yields believable street life rather than a dead black city.
    const E=2400, ring=[];
    [[-320,0],[320,0]].forEach(function(o){
      paths.push(makePath([[o[0],-E],[o[0],E]],0,false,'ave'));
      paths.push(makePath([[-E,o[0]],[E,o[0]]],0,false,'ave'));
    });
    for(let i=0;i<=40;i++){ const a=i/40*Math.PI*2; ring.push([Math.cos(a)*1800,26,Math.sin(a)*1800]); }
    const R=makePath(ring,26,true,'hwy'); if(R) paths.push(R);
    for(let i=paths.length-1;i>=0;i--) if(!paths[i]) paths.splice(i,1);
  }

  // ================= ELEVATED FREEWAY NETWORK — decks, piers, on/off ramps ========
  // Every highway route (beltway + crossing loops) and every ramp is built as a
  // roadway ribbon (fascia edges give it thickness) following its polyline, with
  // concrete piers dropped from the LOCAL deck height to grade. Routes at
  // different heights overpass each other → interchanges. One shared group.
  (function buildFreeways(){
    const routes = (plan && plan.highways) || (plan && plan.highway ? [plan.highway] : []);
    if(!routes.length) return;
    const grp = new THREE.Group(); grp.name='freeway';
    const TH = 3.2;
    const deckMat = new THREE.MeshStandardMaterial({ color:0x2c2a31, roughness:0.92, metalness:0.05, side:THREE.DoubleSide });
    const pierMat = new THREE.MeshStandardMaterial({ color:0x615c56, roughness:0.95, metalness:0.02 });
    function buildDeck(poly, halfW, closed){
      let pts = poly.map(function(p){ return Array.isArray(p) ? [p[0],(p[1]||26),p[2]] : [p.x,(p.y||26),p.z]; });
      let N = pts.length;
      if(closed && N>1){ const a0=pts[0], b0=pts[N-1]; if(Math.hypot(a0[0]-b0[0],a0[2]-b0[2])<1){ pts.pop(); N--; } }
      if(N < 2) return;
      function nrm(i){ const i0=closed?(i-1+N)%N:Math.max(0,i-1), i1=closed?(i+1)%N:Math.min(N-1,i+1);
        const p0=pts[i0], p1=pts[i1], dx=p1[0]-p0[0], dz=p1[2]-p0[2], L=Math.hypot(dx,dz)||1; return [dz/L, -dx/L]; }
      const rings=[];
      for(let i=0;i<N;i++){ const n=nrm(i), p=pts[i], dy=p[1];
        rings.push({ lt:[p[0]+n[0]*halfW, dy, p[2]+n[1]*halfW], rt:[p[0]-n[0]*halfW, dy, p[2]-n[1]*halfW],
                     lb:[p[0]+n[0]*halfW, dy-TH, p[2]+n[1]*halfW], rb:[p[0]-n[0]*halfW, dy-TH, p[2]-n[1]*halfW] }); }
      const pos=[], idx=[]; function pv(v){ pos.push(v[0],v[1],v[2]); return pos.length/3-1; }
      const segs = closed ? N : N-1;
      for(let i=0;i<segs;i++){ const j=(i+1)%N, A=rings[i], B=rings[j];
        const aLt=pv(A.lt),aRt=pv(A.rt),aLb=pv(A.lb),aRb=pv(A.rb);
        const bLt=pv(B.lt),bRt=pv(B.rt),bLb=pv(B.lb),bRb=pv(B.rb);
        idx.push(aLt,aRt,bLt, bLt,aRt,bRt);   // roadway top
        idx.push(aLb,bLb,aRb, aRb,bLb,bRb);   // underside
        idx.push(aLt,bLt,aLb, aLb,bLt,bLb);   // left fascia
        idx.push(aRt,aRb,bRt, bRt,aRb,bRb);   // right fascia
      }
      const geo=new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.Float32BufferAttribute(pos,3));
      geo.setIndex(idx); geo.computeVertexNormals();
      const deck=new THREE.Mesh(geo, deckMat); deck.receiveShadow=true; grp.add(deck);
      // piers along the length; skip where the deck is basically at grade (ramp ends)
      const pn = closed ? N : N-1, cum=[0];
      for(let i=1;i<=pn;i++){ const p0=pts[i-1], p1=pts[i%N]; cum.push(cum[i-1]+Math.hypot(p1[0]-p0[0],p1[2]-p0[2])); }
      const total=cum[pn], count=Math.max(closed?6:2, Math.round(total/120));
      const piers=new THREE.InstancedMesh(new THREE.CylinderGeometry(3.2,4.4,1,10), pierMat, count);
      piers.castShadow=true; const pd=new THREE.Object3D(); let placed=0;
      for(let c=0;c<count;c++){ const s=(c/count)*total; let lo=0; while(lo<pn && cum[lo+1]<s) lo++;
        const segL=(cum[lo+1]-cum[lo])||1, f=(s-cum[lo])/segL, p0=pts[lo], p1=pts[(lo+1)%N];
        const ly=p0[1]+(p1[1]-p0[1])*f, h=ly-TH; if(h<3) continue; const rw=1+h/300;
        pd.position.set(p0[0]+(p1[0]-p0[0])*f, h/2, p0[2]+(p1[2]-p0[2])*f);
        pd.scale.set(rw, h, rw); pd.updateMatrix(); piers.setMatrixAt(placed++, pd.matrix); }
      piers.count=placed; if(placed){ piers.instanceMatrix.needsUpdate=true; grp.add(piers); }
    }
    for(let r=0;r<routes.length;r++){ const rt=routes[r]; buildDeck(rt.points||rt, (rt.width||34)/2 + 3, true); }
    const ramps=(plan && plan.ramps) || [];
    for(let r=0;r<ramps.length;r++){ buildDeck(ramps[r].points, (ramps[r].width||14)/2 + 2, false); }
    grp.children.length && scene.add(grp);
  })();

  // ================= STREETLIGHTS — one Points system, ~900 sodium points =================
  // Fill order is fixed-count first (plaza ring, park lamps, highway masts), then avenues get an
  // ADAPTIVE spacing (>=55u) sized to land the total near TARGET — so a plan with 6 avenues and a
  // plan with 30 both come out around 900 points instead of overflowing or looking sparse.
  const TARGET=900, LMAX=1100, lampPos=[], lampCol=[], lampBase=[];
  const sodium=new THREE.Color(0xffb46a), lc=new THREE.Color();
  function pushLamp(x,y,z,jitter,poleH){
    if(lampPos.length>=LMAX*3) return;
    if(y < 20 && z < _beachTopZ(plan, x)) return;   // no at-grade lamps on the beach or sea
    lampPos.push(x,y,z);
    lampBase.push(x, y-(poleH||14), z);   // foot of the pole (below grade is fine — it's hidden)
    // per-lamp warmth variance: real sodium heads never match; +-8% keeps rows from banding.
    const v=0.86+rnd()*0.24;
    lc.copy(sodium).multiplyScalar(v*(jitter||1));
    lampCol.push(lc.r,lc.g,lc.b);
  }
  // plaza ring: a formal circle of lamps just inside the paved plaza edge (r 300 per the brief).
  for(let i=0;i<26;i++){ const a=i/26*Math.PI*2; pushLamp(Math.cos(a)*282,14,Math.sin(a)*282); }
  // park path lamps: dimmer greenery lighting — a small loose ring per park cell.
  const parks=Array.isArray(plan.parks)?plan.parks:[];
  for(let i=0;i<parks.length && i<20;i++){
    const pk=parks[i], c=toPt(pk,0); if(!c) continue;
    const size=(typeof pk.w==='number'?pk.w:(typeof pk.size==='number'?pk.size:(typeof pk.r==='number'?pk.r*2:120)));
    const r=Math.min(55, Math.max(18, size*0.3)), n=5, a0=rnd()*Math.PI*2;
    for(let j=0;j<n;j++){ const a=a0+j/n*Math.PI*2;
      pushLamp(c[0]+Math.cos(a)*r, 10, c[2]+Math.sin(a)*r, 0.6); }
  }
  // bridge lamps: one at each end and midspan, riding whatever height the bridge polyline carries.
  const bridges=Array.isArray(plan.bridges)?plan.bridges:[];
  for(let i=0;i<bridges.length && i<24;i++){
    const b=bridges[i];
    const B=makePath((b&&b.a&&b.b)?[b.a,b.b]:b, 0, false, 'br'); if(!B) continue;
    [0.06,0.5,0.94].forEach(function(f){ sampleAt(B, B.len*f, SP); pushLamp(SP[0], SP[1]+14, SP[2]); });
  }
  // highway masts every ~70u at grade +6 (median masts, hence no side offset). Scanning by
  // kind — rather than the hwy variable — also lights the fallback ring when the plan was empty.
  for(let i=0;i<paths.length;i++){ const P=paths[i]; if(P.kind!=='hwy') continue;
    for(let s=35; s<P.len; s+=70){ sampleAt(P,s,SP); pushLamp(SP[0],SP[1]+6,SP[2],1,6); } }
  // avenues: adaptive spacing, lamps alternate road sides (+-12 of a 26-wide avenue), pole-top y 14.
  let aveLen=0; for(let i=0;i<paths.length;i++) if(paths[i].kind==='ave') aveLen+=paths[i].len;
  const remain=Math.max(60, TARGET-lampPos.length/3);
  const spacing=Math.max(55, aveLen/remain);
  let flip=1;
  for(let i=0;i<paths.length;i++){
    const P=paths[i]; if(P.kind!=='ave') continue;
    for(let s=spacing*0.5; s<P.len; s+=spacing){
      sampleAt(P,s,SP,SD); flip=-flip;
      pushLamp(SP[0]+SD[2]*12*flip, SP[1]+14, SP[2]-SD[0]*12*flip);
    }
  }
  const lampGeo=new THREE.BufferGeometry();
  lampGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(lampPos),3));
  lampGeo.setAttribute('color',    new THREE.BufferAttribute(new Float32Array(lampCol),3));
  const lampMat=new THREE.PointsMaterial({size:8, map:GLOW, vertexColors:true, transparent:true,
    opacity:0.05, blending:THREE.AdditiveBlending, depthWrite:false, sizeAttenuation:true, toneMapped:false});
  const lamps=new THREE.Points(lampGeo, lampMat); scene.add(lamps);

  // ---- ACTUAL streetlight geometry: a dark pole + an emissive lamp head under
  // each glow point, so the lights are real objects (they cast shadows and give
  // the wet streets something to reflect) rather than floating dots.
  const NLAMP=lampPos.length/3;
  const poleMesh=new THREE.InstancedMesh(new THREE.CylinderGeometry(0.5,0.7,1,5),
    new THREE.MeshLambertMaterial({color:0x24262c}), NLAMP);
  const headMatL=new THREE.MeshStandardMaterial({color:0x201409, emissive:0xffb46a, emissiveIntensity:0.05, roughness:0.5});
  const headMesh=new THREE.InstancedMesh(new THREE.BoxGeometry(2.4,1.1,3.2), headMatL, NLAMP);
  const _lo=new THREE.Object3D();
  for(let i=0;i<NLAMP;i++){
    const tx=lampPos[i*3], ty=lampPos[i*3+1], tz=lampPos[i*3+2], by=lampBase[i*3+1];
    const h=Math.max(6, ty-by);
    _lo.position.set(tx, by+h/2, tz); _lo.rotation.set(0,0,0); _lo.scale.set(1,h,1); _lo.updateMatrix();
    poleMesh.setMatrixAt(i,_lo.matrix);
    _lo.position.set(tx, ty-0.4, tz); _lo.scale.set(1,1,1); _lo.updateMatrix();   // head just under the glow
    headMesh.setMatrixAt(i,_lo.matrix);
  }
  poleMesh.instanceMatrix.needsUpdate=true; headMesh.instanceMatrix.needsUpdate=true;
  poleMesh.castShadow=true; headMesh.castShadow=true;
  poleMesh.name='lampPoles'; headMesh.name='lampHeads';
  scene.add(poleMesh); scene.add(headMesh);

  // ---- WET-STREET reflection pools: a flat additive glow on the road under
  // each lamp, faded in only on rainy nights (see the update). This is what
  // sells wet asphalt — the streetlights smearing down onto the road.
  const reflGeo=new THREE.PlaneGeometry(1,1); reflGeo.rotateX(-Math.PI/2);
  const reflMat=new THREE.MeshBasicMaterial({map:GLOW, color:0xffb46a, transparent:true, opacity:0,
    blending:THREE.AdditiveBlending, depthWrite:false, toneMapped:false});
  const reflMesh=new THREE.InstancedMesh(reflGeo, reflMat, NLAMP);
  reflMesh.frustumCulled=false; reflMesh.name='wetReflections';
  const _ro=new THREE.Object3D();
  for(let i=0;i<NLAMP;i++){
    const tx=lampPos[i*3], tz=lampPos[i*3+2], by=lampBase[i*3+1];
    const pool=34+rnd()*16;
    _ro.position.set(tx, Math.max(0.4, by)+0.4, tz);   // on the road at the pole foot
    _ro.scale.set(pool, 1, pool*1.6);                  // stretched along z a touch, like a reflection
    _ro.updateMatrix(); reflMesh.setMatrixAt(i,_ro.matrix);
  }
  reflMesh.instanceMatrix.needsUpdate=true;
  scene.add(reflMesh);

  // ================= TRAFFIC — 240 agents, two Points sharing slot indices =================
  // 300, down from 900. Instancing means this was never about draw calls -- it is one
  // either way -- but every car is a simulated agent whose matrix is rewritten and
  // re-uploaded each update, and 900 sets of body + headlight geometry is a lot of vertex
  // work for traffic seen from a rooftop's distance. At a third the count the streets still
  // read as moving; the GPU saving is under this machine's measurement noise, the CPU one is not.
  const NCAR=300, agents=[];   // instanced (1 draw call each), position update throttled
  const headArr=new Float32Array(NCAR*3), tailArr=new Float32Array(NCAR*3);
  const headCol=new Float32Array(NCAR*3), tailCol=new Float32Array(NCAR*3);

  // ---- Headlight BEAMS: a forward-widening pool of light thrown on the road
  // ahead of each car. One InstancedMesh (1 draw call for all 240): a flat
  // wedge quad lying on the pavement, apex at the car, oriented to its heading.
  // The cone shape + falloff is baked into an additive texture so the geometry
  // is a single quad. Per-car brightness rides on instanceColor (a black
  // instance = invisible), which folds the day/night dim and the parked-car
  // fade into one cheap update — no extra draw calls, no per-car lights.
  function beamTex(){
    const W=128,H=64,c=document.createElement('canvas'); c.width=W; c.height=H;
    const g=c.getContext('2d'), img=g.createImageData(W,H), d=img.data;
    for(let x=0;x<W;x++){
      const u=x/(W-1);                                   // 0 = apex (at car), 1 = far end
      const halfW=0.10+0.42*u;                           // cone widens forward
      const bright=Math.pow(1-u,1.25);                   // and fades with distance
      for(let y=0;y<H;y++){
        const v=(y-(H-1)/2)/((H-1)/2);                   // -1..1 across the beam
        const edge=Math.exp(-(v*v)/(halfW*halfW)*2.0);   // gaussian falloff to the sides
        const a=Math.max(0,Math.min(1,bright*edge));
        const o=(y*W+x)*4;
        d[o]=255; d[o+1]=246; d[o+2]=214; d[o+3]=Math.round(a*255);   // warm headlight white
      }
    }
    g.putImageData(img,0,0);
    const t=new THREE.CanvasTexture(c); t.colorSpace=THREE.SRGBColorSpace; return t;
  }
  const BEAMTEX=beamTex();
  // Unit quad, apex at local origin, extending along +X, lying flat in XZ.
  const beamGeo=new THREE.PlaneGeometry(1,1);
  beamGeo.translate(0.5,0,0);                            // x in [0,1]: 0 = apex
  beamGeo.rotateX(-Math.PI/2);                           // lay it on the ground (spans x,z)
  const beamMat=new THREE.MeshBasicMaterial({map:BEAMTEX, transparent:true, depthWrite:false,
    blending:THREE.AdditiveBlending, side:THREE.DoubleSide, fog:true, toneMapped:false});
  const beams=new THREE.InstancedMesh(beamGeo, beamMat, NCAR);
  beams.name='carBeams';
  beams.frustumCulled=false; beams.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
  const beamDummy=new THREE.Object3D(), beamTmp=new THREE.Color();
  const BEAM_LEN=26, BEAM_W=11;                          // road-pool dimensions (world units)
  for(let i=0;i<NCAR;i++){ beamTmp.setScalar(0); beams.setColorAt(i, beamTmp); }

  // ---- ACTUAL car bodies: one merged geometry per agent (a lower body box + a
  // shorter, set-back cabin), oriented to its heading — so traffic reads as real
  // vehicles with a silhouette, not cubes. Local +X = length (heading), y=0 =
  // ground contact. Merged into ONE non-indexed geometry so all cars stay a
  // single instanced draw call. Per-car paint via instanceColor.
  const CAR_COLORS=[0x2b2f36,0xd8dde3,0x141518,0x8a1f1f,0x1f3a6e,0x9aa0a8,0x3a2a1a,0xc9c9cf];
  const carGeo=(function(){
    function part(w,h,d,x,y,z){ const b=new THREE.BoxGeometry(w,h,d); b.translate(x,y,z); return b.toNonIndexed(); }
    const parts=[ part(9,1.6,4.2, 0,0.8,0),          // lower body: y 0..1.6
                  part(5.2,1.4,3.7, -0.5,2.0,0) ];   // cabin: shorter, set back, y 1.3..2.7
    const pos=[], nor=[], uv=[];
    for(let i=0;i<parts.length;i++){ const g=parts[i];
      const p=g.attributes.position.array, n=g.attributes.normal.array, uu=g.attributes.uv.array;
      for(let k=0;k<p.length;k++){ pos.push(p[k]); nor.push(n[k]); }
      for(let k=0;k<uu.length;k++){ uv.push(uu[k]); }
      g.dispose();
    }
    const geo=new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.Float32BufferAttribute(pos,3));
    geo.setAttribute('normal',   new THREE.Float32BufferAttribute(nor,3));
    geo.setAttribute('uv',       new THREE.Float32BufferAttribute(uv,2));
    geo.computeBoundingSphere();
    return geo;
  })();
  const carMesh=new THREE.InstancedMesh(carGeo,
    new THREE.MeshStandardMaterial({roughness:0.42, metalness:0.35}), NCAR);
  carMesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
  carMesh.frustumCulled=false; carMesh.castShadow=true; carMesh.name='cars';
  const carDummy=new THREE.Object3D(), carCol=new THREE.Color();
  for(let i=0;i<NCAR;i++){ carCol.setHex(CAR_COLORS[(rnd()*CAR_COLORS.length)|0]); carMesh.setColorAt(i,carCol); }

  let havePaths=paths.length>0, totalLen=0;
  for(let i=0;i<paths.length;i++) totalLen+=paths[i].len;
  if(havePaths){
    for(let i=0;i<NCAR;i++){
      // length-weighted path pick: long avenues and the highway carry proportionally more cars.
      let pick=rnd()*totalLen, P=paths[0];
      for(let j=0;j<paths.length;j++){ if(pick<paths[j].len){ P=paths[j]; break; } pick-=paths[j].len; }
      agents.push({
        P:P, s:rnd()*P.len, dir:(rnd()<0.5?-1:1),
        v:(P.kind==='hwy'?65+rnd()*25:40+rnd()*25),      // highway 65-90, avenues 40-65
        lane:2.5+rnd()*1.5,                              // right-of-heading offset, so directions split sides
        b:0.7+rnd()*0.3                                  // per-car brightness variance
      });
    }
  }
  function placeAgents(){                                // shared by init, RM freeze, and the tick
    for(let i=0;i<agents.length;i++){
      const a=agents[i], P=a.P;
      const sp=(a.dir>0)?a.s:(P.len-a.s);                // reverse cars walk the table backwards
      sampleAt(P, sp, SP, SD);
      const hx=SD[0]*a.dir, hz=SD[2]*a.dir;              // heading in travel direction
      const ox=hz*a.lane, oz=-hx*a.lane;                 // constant right-side lane offset
      const j=i*3, y=SP[1]+2;
      // AT-GRADE cars over the sea are hidden (the avenue grid runs into the bay);
      // elevated freeway traffic stays — that deck is a bridge over the water.
      const drown = (SP[1] < 5) && (SP[2] < _beachTopZ(plan, SP[0]));   // hide at-grade cars over the beach + sea
      const fx=SP[0]+hx*3.2+ox, fz=SP[2]+hz*3.2+oz;     // front of the car (headlight origin)
      headArr[j]=fx; headArr[j+1]=drown?-9999:y; headArr[j+2]=fz;
      tailArr[j]=SP[0]-hx*3.2+ox; tailArr[j+1]=drown?-9999:y; tailArr[j+2]=SP[2]-hz*3.2+oz;
      // Beam: apex at the car front, local +X aligned to the heading, laid flat.
      // Rotating +X by rotation.y=theta gives (cos, 0, -sin), so theta=atan2(-hz,hx).
      const yaw=Math.atan2(-hz, hx);
      beamDummy.position.set(fx, SP[1]+0.6, fz);
      beamDummy.rotation.set(0, yaw, 0);
      beamDummy.scale.set(drown?0:BEAM_LEN, drown?0:1, drown?0:BEAM_W);
      beamDummy.updateMatrix();
      beams.setMatrixAt(i, beamDummy.matrix);
      // Car body: centred on the lane, sitting on the road, aligned to heading.
      // Geometry origin is at ground contact (y=0), so place it right at SP[1].
      carDummy.position.set(SP[0]+ox, SP[1], SP[2]+oz);
      carDummy.rotation.set(0, yaw, 0);
      carDummy.scale.set(drown?0:1, drown?0:1, drown?0:1);
      carDummy.updateMatrix();
      carMesh.setMatrixAt(i, carDummy.matrix);
    }
  }
  if(havePaths){ placeAgents(); beams.instanceMatrix.needsUpdate=true; carMesh.instanceMatrix.needsUpdate=true; scene.add(beams); scene.add(carMesh); }
  const headGeo=new THREE.BufferGeometry(), tailGeo=new THREE.BufferGeometry();
  headGeo.setAttribute('position', new THREE.BufferAttribute(headArr,3).setUsage(THREE.DynamicDrawUsage));
  headGeo.setAttribute('color',    new THREE.BufferAttribute(headCol,3).setUsage(THREE.DynamicDrawUsage));
  tailGeo.setAttribute('position', new THREE.BufferAttribute(tailArr,3).setUsage(THREE.DynamicDrawUsage));
  tailGeo.setAttribute('color',    new THREE.BufferAttribute(tailCol,3).setUsage(THREE.DynamicDrawUsage));
  const headMat=new THREE.PointsMaterial({size:6, map:GLOW, color:0xcfe0ff, vertexColors:true,
    transparent:true, opacity:0.85, blending:THREE.AdditiveBlending, depthWrite:false, sizeAttenuation:true, toneMapped:false});
  const tailMat=new THREE.PointsMaterial({size:5, map:GLOW, color:0xff3b30, vertexColors:true,
    transparent:true, opacity:0.85, blending:THREE.AdditiveBlending, depthWrite:false, sizeAttenuation:true, toneMapped:false});
  const heads=new THREE.Points(headGeo, headMat), tails=new THREE.Points(tailGeo, tailMat);
  heads.frustumCulled=false; tails.frustumCulled=false;  // positions churn; a stale sphere would cull them
  if(havePaths){ scene.add(heads); scene.add(tails); }

  // ================= AIRCRAFT — 2 crossers, one Points system (bodies + strobes) =================
  // Two long straight chords high above the skyline, different headings and periods so they never
  // sync. Slots 0-1 are dim steady bodies, 2-3 are hard white strobes (double-flash, aviation style).
  // fog:false — at cruising distance FogExp2 would smother the strobe punch, and sky objects own
  // that exemption per the brief.
  const AC=[
    {x:-3700,y:760,z:-1500, dx:0.94,dz:0.34, L:7600, v:52, off:rnd()*7000, ph:rnd()},
    {x: 2600,y:880,z:-3300, dx:-0.44,dz:0.90, L:7400, v:44, off:rnd()*7000, ph:rnd()}
  ];
  const airArr=new Float32Array(4*3), airCol=new Float32Array(4*3);
  const airGeo=new THREE.BufferGeometry();
  airGeo.setAttribute('position', new THREE.BufferAttribute(airArr,3).setUsage(THREE.DynamicDrawUsage));
  airGeo.setAttribute('color',    new THREE.BufferAttribute(airCol,3).setUsage(THREE.DynamicDrawUsage));
  const airMat=new THREE.PointsMaterial({size:3, map:GLOW, vertexColors:true, transparent:true,
    opacity:1, blending:THREE.AdditiveBlending, depthWrite:false, sizeAttenuation:false, fog:false, toneMapped:false});
  const aircraft=new THREE.Points(airGeo, airMat); aircraft.frustumCulled=false; scene.add(aircraft);
  function placeAircraft(t){
    for(let k=0;k<2;k++){
      const A=AC[k], d=((t*A.v+A.off)%A.L+A.L)%A.L, j=k*3;
      const x=A.x+A.dx*d, z=A.z+A.dz*d;
      airArr[j]=x; airArr[j+1]=A.y; airArr[j+2]=z;              // body
      airArr[j+6]=x; airArr[j+7]=A.y+4; airArr[j+8]=z;          // strobe rides just above
    }
  }
  placeAircraft(0);
  airCol[0]=airCol[3]=0.30; airCol[1]=airCol[4]=0.26; airCol[2]=airCol[5]=0.22;   // warm dim bodies

  // ================= TOWER BEACONS — red FAA blinkers on the supertall crowns =================
  const spots=Array.isArray(ctx.beaconSpots)?ctx.beaconSpots:[];
  const bParams=[], bPos=[];
  for(let i=0;i<spots.length;i++){
    const q=toPt(spots[i],220); if(!q) continue;
    bPos.push(q[0],q[1],q[2]);
    bParams.push(0.9+rnd()*0.5, rnd()*Math.PI*2);        // per-beacon blink rate + phase — async by design
  }
  const NB=bPos.length/3;
  let beacons=null, beaconCol=null, beaconMat=null;
  if(NB>0){
    beaconCol=new Float32Array(NB*3);
    const bGeo=new THREE.BufferGeometry();
    bGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array(bPos),3));
    bGeo.setAttribute('color',    new THREE.BufferAttribute(beaconCol,3).setUsage(THREE.DynamicDrawUsage));
    beaconMat=new THREE.PointsMaterial({size:8, map:GLOW, color:0xff3b30, vertexColors:true,
      transparent:true, opacity:0.55, blending:THREE.AdditiveBlending, depthWrite:false, sizeAttenuation:true, toneMapped:false});
    beacons=new THREE.Points(bGeo, beaconMat); scene.add(beacons);
    for(let i=0;i<NB;i++){ const j=i*3; beaconCol[j]=beaconCol[j+1]=beaconCol[j+2]=0.5; }
  }

  // (Birds removed — the PointsMaterial specks rendered as flat squares/"cubes".)

  // ================= BOATS — a few craft drifting the river =================
  const riverX=(plan.riverXW && typeof plan.riverXW==='function') ? plan.riverXW : null;
  const NBOAT=5, boatState=[];
  const boatMesh=new THREE.InstancedMesh(new THREE.BoxGeometry(6.5,2.4,17),
    new THREE.MeshStandardMaterial({color:0x373c44, roughness:0.6, metalness:0.1}), NBOAT);
  boatMesh.frustumCulled=false; boatMesh.castShadow=true; boatMesh.name='boats';
  const boatDummy=new THREE.Object3D();
  const half=(plan.half||1000);
  for(let i=0;i<NBOAT;i++) boatState.push({ z:(rnd()*2-1)*half*0.9, dir:(rnd()<0.5?1:-1), sp:26+rnd()*22 });
  function placeBoats(){
    for(let i=0;i<NBOAT;i++){ const b=boatState[i];
      const rv=riverX?riverX(b.z):{x:0};
      boatDummy.position.set(rv.x, 0.4, b.z);
      boatDummy.rotation.set(0, b.dir>0?0:Math.PI, 0);
      boatDummy.updateMatrix(); boatMesh.setMatrixAt(i, boatDummy.matrix);
    }
    boatMesh.instanceMatrix.needsUpdate=true;
  }
  if(riverX){ placeBoats(); scene.add(boatMesh);
    ctx.updates.push(function(t, dt){ if(!(dt>0)||dt>0.5) dt=0.016; if(RM) return;
      for(let i=0;i<NBOAT;i++){ const b=boatState[i]; b.z+=b.dir*b.sp*dt;
        if(b.z>half){ b.z=half; b.dir=-1; } else if(b.z<-half){ b.z=-half; b.dir=1; } }
      placeBoats();
    });
  }

  // ================= per-frame update =================
  // cur/tgt lerps keep day-night-dread transitions frame-rate independent (the brief's
  // cur += (tgt-cur)*min(1, dt*k) idiom). Motion and blinking freeze under reduced-motion, but the
  // state lerps still run so a live day/night toggle is respected even in RM mode.
  let lampCur=0.05, activeCur=0.4, beaconCur=0.55, wetCur=0, carAccum=0;
  const groundMat=(ctx.world&&ctx.world.ground&&ctx.world.ground.mesh)?ctx.world.ground.mesh.material:null;
  const groundRough0=groundMat?groundMat.roughness:0.96;
  ctx.updates.push(function(t, dt){
    if(!(dt>0) || dt>0.5) dt=0.016;                      // tab-switch spikes must not slam the lerps
    const N=night(), D=dread();
    // -- wet streets: night + rising dread = rain (matches updateWeather). The
    // road darkens and glosses, and the reflection pools under the lamps glow.
    const wetTgt = N ? Math.max(0, Math.min(1, (D-0.30)/0.55)) : 0;
    wetCur += (wetTgt-wetCur)*Math.min(1,dt*0.8);
    // -- streetlights: 0.05 by day, full sodium by night; dread adds an uneasy mains-flicker.
    let lampTgt=N?1:0.05;
    lampCur+=(lampTgt-lampCur)*Math.min(1,dt*2.2);
    let flick=1;
    if(D>0.02 && !RM) flick=1-D*0.14*(0.5+0.5*Math.sin(t*11.3)*Math.sin(t*4.7+1.7));
    lampMat.opacity=lampCur*flick;
    reflMat.opacity=wetCur*lampCur*flick*0.6;            // reflected lamplight on wet road
    if(groundMat){ groundMat.color.setScalar(1-wetCur*0.45); groundMat.roughness=groundRough0-wetCur*0.5; }
    headMatL.emissiveIntensity=Math.max(0.04, lampCur*flick*2.2);   // the real lamp heads glow with the same beat
    // -- traffic: 40% of slots by day, 100% at night, thinning as dread empties the streets.
    const activeTgt=(N?1:0.4)*(1-0.25*D);
    activeCur+=(activeTgt-activeCur)*Math.min(1,dt*1.5);
    if(havePaths){
      // Heavy per-car work (advance, rebuild matrices, per-slot fade) is throttled
      // to ~20Hz — with dense traffic (NCAR large) doing it every frame is a
      // bottleneck, and this main thread is shared with the 2D board, so the less
      // often the 900-car solve runs the smoother the foreground. Rendering still
      // runs at full rate; cars just re-solve a hair less often (imperceptible for
      // background traffic). RM freezes it entirely.
      carAccum += dt;
      if(!RM && carAccum >= 0.050){
        const cdt = carAccum; carAccum = 0;
        for(let i=0;i<agents.length;i++){ const a=agents[i]; a.s=(a.s+a.v*cdt)%a.P.len; }
        placeAgents();
        headGeo.attributes.position.needsUpdate=true;
        tailGeo.attributes.position.needsUpdate=true;
        beams.instanceMatrix.needsUpdate=true;           // cars moved → beams + bodies follow
        carMesh.instanceMatrix.needsUpdate=true;
        // per-slot fade: slots below the active waterline glow, the slot AT the line
        // fades in/out, so density changes read as cars parking up, not popping.
        // Beams are a NIGHT thing — full at night, a faint wash by day.
        const line=activeCur*NCAR, beamK=N?1:0.18;
        for(let i=0;i<NCAR;i++){
          const a=Math.max(0, Math.min(1, line-i))*agents[i].b, j=i*3;
          headCol[j]=headCol[j+1]=headCol[j+2]=a;
          tailCol[j]=tailCol[j+1]=tailCol[j+2]=a;
          beamTmp.setScalar(a*beamK); beams.setColorAt(i, beamTmp);
        }
        headGeo.attributes.color.needsUpdate=true;
        tailGeo.attributes.color.needsUpdate=true;
        if(beams.instanceColor) beams.instanceColor.needsUpdate=true;
      }
      const trafOp=N?0.95:0.7;
      headMat.opacity+=(trafOp-headMat.opacity)*Math.min(1,dt*2);
      tailMat.opacity=headMat.opacity;
    }
    // -- aircraft: drift + double-flash strobes. RM keeps them parked with a steady faint strobe.
    if(!RM){
      placeAircraft(t);
      airGeo.attributes.position.needsUpdate=true;
      for(let k=0;k<2;k++){
        const f=((t*0.85+AC[k].ph)%1+1)%1;
        const s=(f<0.05||(f>0.11&&f<0.155))?1:0.02;      // flash-flash-pause, like the real thing
        const j=6+k*3; airCol[j]=s; airCol[j+1]=s; airCol[j+2]=s;
      }
      airGeo.attributes.color.needsUpdate=true;
    }else{ airCol[6]=airCol[7]=airCol[8]=airCol[9]=airCol[10]=airCol[11]=0.4; airGeo.attributes.color.needsUpdate=true; }
    // -- beacons: slow asynchronous red pulses; slightly bolder at night, never fully dark by day
    // (real obstruction lights run around the clock).
    if(beacons){
      const bTgt=N?1:0.55;
      beaconCur+=(bTgt-beaconCur)*Math.min(1,dt*2);
      beaconMat.opacity=beaconCur;
      if(!RM){
        for(let i=0;i<NB;i++){
          const b=Math.pow(Math.max(0, Math.sin(t*bParams[i*2]+bParams[i*2+1])), 8)*0.96+0.04;
          const j=i*3; beaconCol[j]=b; beaconCol[j+1]=b*0.55; beaconCol[j+2]=b*0.5;   // hot-core red
        }
        beacons.geometry.attributes.color.needsUpdate=true;
      }
    }
  });
}

/* ============================================================================
 * Subsystem [5] — Gothic Clocktower + Camera Rig
 * ----------------------------------------------------------------------------
 * Exports (function declarations only, no top-level execution):
 *
 *   buildClocktower(ctx) -> THREE.Group
 *     Builds the slim, always-lit gothic clocktower at the world origin,
 *     four glowing clock faces centred at y = 150, an octagonal belfry
 *     (across-flats 20.33 world units — sized together with the camera so
 *     the belfry's on-screen width stays inside 0.40..0.48 of viewport
 *     height for the whole orbit), plus plaza furniture (bollards, lamps,
 *     benches, planters) and three local accent lights. Adds everything to
 *     ctx.scene under a group named 'clocktower', publishes tower metrics
 *     on ctx.tower, and installs ctx.updateClockHands().
 *
 *   setupCamera(ctx) -> THREE.PerspectiveCamera
 *     Creates the hero camera and the 160-seconds-per-revolution orbit rig
 *     (with prefers-reduced-motion static fallback), installs
 *     ctx.updateCamera(t) and the framing-verification helper
 *     ctx.projectTower(), assigns ctx.camera, and primes the first pose.
 *
 * ctx contract assumed (all reads are defensive):
 *   ctx.THREE                  three.js namespace (falls back to window.THREE)
 *   ctx.scene                  THREE.Scene to add the tower group to
 *   ctx.renderer               used only to read the viewport size
 *   ctx.width / ctx.height     viewport fallback if no renderer
 *   ctx.prefersReducedMotion   optional boolean override; otherwise the
 *                              '(prefers-reduced-motion: reduce)' media query
 *                              is consulted (guarded for headless runs)
 *
 * ctx.updateCamera(t): t is elapsed SECONDS. If t is missing/non-finite the
 * rig self-clocks from performance.now() so a bare updateCamera() still works.
 *
 * Framing math:
 *   The rig is slaved to the 2D board circle (window.__boardGeo, published by
 *   layoutCircle in viewport px). Every frame: the camera flies level with the
 *   dial centre (y = belfry.centerY — zero vertical tilt so the dial projects
 *   as a true circle), the distance is solved so camera.alignWorldR world
 *   units on the dial face project to the token-centre ring, setViewOffset
 *   pins the dial centre to the board centre, and the tower's Y rotation is
 *   set to the orbit angle so its handless front face never leaves the lens.
 *   ctx.projectTower() verifies centre error <= 2 px, ring error <= 3%.
 *
 * r159 notes honoured here:
 *   - Physically-correct lights are the default (useLegacyLights=false), so
 *     Point/Spot intensities are in candela-ish magnitudes with decay < 2.
 *     The 'always-lit' guarantee comes from emissive materials, not lights.
 *   - Cylinder/Cone thetaStart offsets (PI/8 for 8-gons, PI/4 for 4-gons)
 *     rotate the primitives so FLATS face the cardinal axes.
 *   - InstancedMesh: frustumCulled=false (geometry-only bounding volumes
 *     would pop instances), DynamicDrawUsage only on the live clock hands.
 *   - No renderer/global state is touched; color space is the host's call.
 *
 * Draw-call budget: 19 meshes (no shadow-casting lights => 19 draw calls).
 * ============================================================================ */

/* --------------------------------------------------------------------------
 * Immutable spec shared by both entry points. Pure data, no side effects.
 * ------------------------------------------------------------------------ */
function towerSpec() {
  var R = 11.0; // belfry octagon circumradius
  return {
    belfry: {
      circumradius: R,
      acrossFlats: 2 * R * Math.cos(Math.PI / 8), // 20.3253
      minY: 138,
      maxY: 162,
      centerY: 150,
      faceOffsets: {
        surround: 10.22, dial: 10.31, marker: 10.40, hand: 10.46, hub: 10.52
      },
      // Dial sized to nearly fill the belfry face (like Big Ben's, but pushed
      // further: the game's 2D gear UI overlays this face, so the glowing dial
      // ring should read as the same object at the same scale).
      dialRadius: 8.6,
      surroundRadius: 9.35
    },
    shaft: {
      baseHalfWidth: 6.5, topHalfWidth: 5.25, baseY: 6, topY: 138
    },
    topY: 176.0, // finial beacon (spire trimmed so the whole crown fits the frame)
    camera: {
      // The rig re-solves the whole pose from the 2D board circle every frame
      // (see setupCamera): the camera flies LEVEL with the dial centre (zero
      // vertical tilt — the dial projects as a true circle), the orbit distance
      // is solved so alignWorldR world units on the dial face project to the
      // token-centre ring (board R - TOK px), and a view offset pins the dial
      // centre onto the board centre. No fixed height/fraction constants left.
      fovDeg: 55,                // an ordinary lens. 72 put things at the frame edge,
                                // which is exactly where a wide lens stretches worst.
      near: 1,
      far: 4200,
      periodSec: 160,          // one full orbit — the tower turns in lock-step
      // World radius on the dial that the token-centre ring maps onto. 7.4 is
      // the middle of the hour-marker band (markers span 6.0..7.9), so the
      // player tokens land on the markers like numerals on a real dial.
      alignWorldR: 7.4,
      basePhase: -0.35,
      staticAngle: 0.62        // reduced-motion pose: fixed angle, still aligned
    },
    palette: {
      stoneDark: 0x262a34, stoneMid: 0x343947, stoneTrim: 0x4a5063,
      roof: 0x1f262f, surround: 0x14161d,
      dialBase: 0x0d0a05, dialGlow: 0xffd9a2,
      hand: 0x0b0c10,
      windowBase: 0x0f0b07, windowGlow: 0xff9d4d,
      metal: 0x1b1e26, lampBase: 0x201409, lampGlow: 0xffd7a0,
      plaza: 0x20232c, inlay: 0x8f7c52, wood: 0x50392a, foliage: 0x1d2b1f,
      warmLight: 0xffd2a0
    }
  };
}

/* --------------------------------------------------------------------------
 * Small shared utilities.
 * ------------------------------------------------------------------------ */
function _tcGetThree(ctx) {
  var t = (ctx && ctx.THREE) ||
          (typeof window !== 'undefined' ? window.THREE : null) ||
          (typeof THREE !== 'undefined' ? THREE : null);
  if (!t) {
    throw new Error('tower_camera: THREE namespace not found (ctx.THREE / window.THREE)');
  }
  return t;
}

function _tcViewport(ctx, out) {
  if (ctx && ctx.renderer && ctx.renderer.domElement) {
    var el = ctx.renderer.domElement;
    /* CSS pixels ONLY. el.width/height are the DRAWING BUFFER - CSS pixels times the
       pixel ratio - and an OffscreenCanvas has no clientWidth to prefer, so inside the
       worker this quietly fell through to device pixels. While the ratio was pinned at
       1.0 the two were identical and nothing showed. The moment it became 1.25 the camera
       rig started solving in device pixels against a board anchor still measured in CSS
       ones, and setViewOffset sheared the dial left by exactly (bufferWidth/2 - boardX).
       projectTower could not catch it either: it reads the same viewport, so it was
       self-consistently wrong and still reported ok. Falling through to ctx.width/height
       below - which the page sets from its own innerWidth - keeps one unit throughout. */
    var w = el.clientWidth;
    var h = el.clientHeight;
    if (w > 0 && h > 0) { out.w = w; out.h = h; return out; }
  }
  if (ctx && ctx.width > 0 && ctx.height > 0) {
    out.w = ctx.width; out.h = ctx.height; return out;
  }
  if (typeof window !== 'undefined' && window.innerWidth > 0) {
    out.w = window.innerWidth; out.h = window.innerHeight; return out;
  }
  out.w = 1920; out.h = 1080;
  return out;
}

function _tcReducedMotion(ctx) {
  if (ctx && typeof ctx.prefersReducedMotion === 'boolean') {
    return ctx.prefersReducedMotion;
  }
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    try {
      return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    } catch (e) { /* headless / stub environments */ }
  }
  return false;
}

/* Shaft half-width at height y (linear taper, matches shaft geometry). */
function _tcShaftHalfWidth(spec, y) {
  var s = spec.shaft;
  var f = (y - s.baseY) / (s.topY - s.baseY);
  return s.baseHalfWidth + (s.topHalfWidth - s.baseHalfWidth) * Math.max(0, Math.min(1, f));
}

/* ==========================================================================
 * buildClocktower(ctx)
 * ======================================================================== */
function buildClocktower(ctx) {
  var THREE = _tcGetThree(ctx);
  var spec = towerSpec();
  var P = spec.palette;
  if (ctx && ctx.future) {
    // FUTURE: the tower in dark blue-black glass and polished metal, lit cool white and cyan.
    P = Object.assign({}, P, {
      stoneDark: 0x161b26, stoneMid: 0x1f2634, stoneTrim: 0x2c3546, roof: 0x121722, surround: 0x0c0f16,
      dialBase: 0x05070c, dialGlow: 0x1a4a66, hand: 0xe8f4ff, windowBase: 0x05080d, windowGlow: 0x5fe6ff,
      metal: 0x2a3344, lampBase: 0x0a1018, lampGlow: 0x9ee8ff, plaza: 0x141922, inlay: 0x5fe6ff,
      wood: 0x1c2230, foliage: 0x16241f, warmLight: 0xbfe6ff
    });
  }
  var TWO_PI = Math.PI * 2;

  var group = new THREE.Group();
  group.name = 'clocktower';

  /* ---- shared materials (14, all MeshStandardMaterial) ------------------ */
  var mat = {
    stoneDark: new THREE.MeshStandardMaterial({ color: P.stoneDark, roughness: 0.93, metalness: 0.02 }),
    stoneMid:  new THREE.MeshStandardMaterial({ color: P.stoneMid,  roughness: 0.90, metalness: 0.03 }),
    stoneTrim: new THREE.MeshStandardMaterial({ color: P.stoneTrim, roughness: 0.85, metalness: 0.05 }),
    roof:      new THREE.MeshStandardMaterial({ color: P.roof,      roughness: 0.60, metalness: 0.35 }),
    surround:  new THREE.MeshStandardMaterial({ color: P.surround,  roughness: 0.70, metalness: 0.20 }),
    dial:      new THREE.MeshStandardMaterial({ color: P.dialBase,  roughness: 0.50, emissive: P.dialGlow, emissiveIntensity: 2.3 }),
    hand:      new THREE.MeshStandardMaterial({ color: P.hand,      roughness: 0.55, metalness: 0.45 }),
    window:    new THREE.MeshStandardMaterial({ color: P.windowBase, roughness: 0.8, emissive: P.windowGlow, emissiveIntensity: 1.15 }),
    metal:     new THREE.MeshStandardMaterial({ color: P.metal,     roughness: 0.50, metalness: 0.70 }),
    lamp:      new THREE.MeshStandardMaterial({ color: P.lampBase,  roughness: 0.4, emissive: P.lampGlow, emissiveIntensity: 2.6 }),
    plaza:     new THREE.MeshStandardMaterial({ color: P.plaza,     roughness: 0.95, polygonOffset: true, polygonOffsetFactor: -1, polygonOffsetUnits: -1 }),
    inlay:     new THREE.MeshStandardMaterial({ color: P.inlay,     roughness: 0.45, metalness: 0.50 }),
    wood:      new THREE.MeshStandardMaterial({ color: P.wood,      roughness: 0.85, metalness: 0.0 }),
    foliage:   new THREE.MeshStandardMaterial({ color: P.foliage,   roughness: 0.95, metalness: 0.0 })
  };
  if (ctx && ctx.future) {   // FUTURE: glossy dark glass and polished metal, not matte stone
    mat.stoneDark.roughness = 0.28; mat.stoneDark.metalness = 0.65;
    mat.stoneMid.roughness = 0.24;  mat.stoneMid.metalness = 0.7;
    mat.stoneTrim.roughness = 0.2;  mat.stoneTrim.metalness = 0.85;
    mat.roof.roughness = 0.22;      mat.roof.metalness = 0.8;
    mat.surround.roughness = 0.3;   mat.surround.metalness = 0.7;
    mat.inlay.emissive = new THREE.Color(P.inlay); mat.inlay.emissiveIntensity = 1.4;   // cyan trim lines glow
    mat.dial.emissiveIntensity = 0.9;   // a dark glass face with a soft cool glow, not a white lamp
  }

  /* ---- shared unit geometries (scaled per instance) ---------------------- */
  var unitBox   = new THREE.BoxGeometry(1, 1, 1);
  var pivotBox  = new THREE.BoxGeometry(1, 1, 1); pivotBox.translate(0, 0.5, 0);   // pivot at base, extends +Y
  var unitCone4 = new THREE.ConeGeometry(0.5, 1, 4); unitCone4.translate(0, 0.5, 0); // pivot at base
  var unitCyl   = new THREE.CylinderGeometry(0.5, 0.5, 1, 10);
  var unitSphere = new THREE.SphereGeometry(0.5, 14, 10);
  var unitCircle = new THREE.CircleGeometry(1, 48);

  var dummy = new THREE.Object3D();
  function setInst(im, i, fn) {
    dummy.position.set(0, 0, 0);
    dummy.rotation.set(0, 0, 0);
    dummy.scale.set(1, 1, 1);
    fn(dummy);
    dummy.updateMatrix();
    im.setMatrixAt(i, dummy.matrix);
  }
  function finishInst(im, dynamic) {
    if (dynamic) im.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
    im.instanceMatrix.needsUpdate = true;
    im.frustumCulled = false; // instance-safe; the tower is on screen anyway
    group.add(im);
    return im;
  }

  /* =======================================================================
   * TOWER — slim tapered square shaft, octagonal belfry, needle spire
   * ===================================================================== */

  // [dc 1] shaft: tapered square prism (4-seg cylinder, flats facing cardinals)
  var SQ = Math.SQRT1_2; // square across-flats w  =>  circumradius w * SQRT1_2 * ... (w/sqrt2)
  var shaft = new THREE.Mesh(
    new THREE.CylinderGeometry(spec.shaft.topHalfWidth * 2 * SQ, spec.shaft.baseHalfWidth * 2 * SQ, 132, 4, 1, false, Math.PI / 4),
    mat.stoneMid
  );
  shaft.position.y = 72; // spans y 6..138
  group.add(shaft);

  // [dc 2] dark stonework boxes: plinth + 4 corner buttresses + 4 plaza planters
  var stoneBoxes = new THREE.InstancedMesh(unitBox, mat.stoneDark, 9);
  setInst(stoneBoxes, 0, function (d) { d.position.set(0, 3, 0); d.scale.set(19, 6, 19); }); // plinth y 0..6
  var bi = 1, sx, sz;
  for (sx = -1; sx <= 1; sx += 2) {
    for (sz = -1; sz <= 1; sz += 2) {
      (function (px, pz, i) {
        setInst(stoneBoxes, i, function (d) {
          d.position.set(px * 6.5, 46, pz * 6.5);
          d.scale.set(2.6, 80, 2.6); // buttresses y 6..86
        });
      })(sx, sz, bi++);
    }
  }
  var pk;
  for (pk = 0; pk < 4; pk++) {
    (function (a, i) {
      setInst(stoneBoxes, i, function (d) {
        d.position.set(Math.sin(a) * 46, 0.65, Math.cos(a) * 46);
        d.rotation.y = a;
        d.scale.set(3.4, 1.3, 3.4); // plaza planter boxes
      });
    })(Math.PI / 4 + pk * Math.PI / 2, bi++);
  }
  finishInst(stoneBoxes, false);

  // [dc 3] trim bands: plinth cap, mid string course, upper collar
  var bands = new THREE.InstancedMesh(unitBox, mat.stoneTrim, 3);
  setInst(bands, 0, function (d) { d.position.y = 6.6;  d.scale.set(20.6, 1.4, 20.6); });
  setInst(bands, 1, function (d) { d.position.y = 82;   d.scale.set(12.6, 1.2, 12.6); });
  setInst(bands, 2, function (d) { d.position.y = 130;  d.scale.set(11.4, 1.4, 11.4); });
  finishInst(bands, false);

  // [dc 4] corbelled flare: square shaft -> octagonal belfry
  var corbel = new THREE.Mesh(
    new THREE.CylinderGeometry(spec.belfry.circumradius + 0.05, 7.5, 7, 8, 1, false, Math.PI / 8),
    mat.stoneMid
  );
  corbel.position.y = 134.5; // spans 131..138, top mates with belfry base
  group.add(corbel);

  // [dc 5] belfry: regular octagon prism, flats facing the cardinals,
  // spans y 138..162 so the clock faces sit centred at y = 150.
  var belfry = new THREE.Mesh(
    new THREE.CylinderGeometry(spec.belfry.circumradius, spec.belfry.circumradius, 24, 8, 1, false, Math.PI / 8),
    mat.stoneMid
  );
  belfry.position.y = spec.belfry.centerY;
  group.add(belfry);

  // [dc 6] belfry cap cornice ring
  var capRing = new THREE.Mesh(
    new THREE.CylinderGeometry(11.9, 11.9, 1.8, 8, 1, false, Math.PI / 8),
    mat.stoneTrim
  );
  capRing.position.y = 163.0; // 162.1..163.9
  group.add(capRing);

  // [dc 7] needle spire (octagonal), base y 163.9, tip y 174.9 — kept short so
  // the crown stays inside the top of the frame at the close-orbit distance.
  var spire = new THREE.Mesh(
    new THREE.ConeGeometry(11.5, 11, 8, 1, false, Math.PI / 8),
    mat.roof
  );
  spire.position.y = 169.4;
  group.add(spire);

  // [dc 8] pinnacles: 8 on belfry cornice corners + 4 buttress caps
  var pinnacles = new THREE.InstancedMesh(unitCone4, mat.roof, 12);
  var pv;
  for (pv = 0; pv < 8; pv++) {
    (function (a, i) {
      setInst(pinnacles, i, function (d) {
        d.position.set(Math.sin(a) * 11.2, 163.6, Math.cos(a) * 11.2);
        d.rotation.y = a;
        d.scale.set(1.7, 5.5, 1.7);
      });
    })(Math.PI / 8 + pv * Math.PI / 4, pv);
  }
  bi = 8;
  for (sx = -1; sx <= 1; sx += 2) {
    for (sz = -1; sz <= 1; sz += 2) {
      (function (px, pz, i) {
        setInst(pinnacles, i, function (d) {
          d.position.set(px * 6.5, 86, pz * 6.5);
          d.scale.set(3.0, 4.5, 3.0);
        });
      })(sx, sz, bi++);
    }
  }
  finishInst(pinnacles, false);

  /* ---- the four clocks (cardinal facets, centres at y = 150) ------------ */
  var faceYaws = [0, Math.PI / 2, Math.PI, -Math.PI / 2]; // normals +z, +x, -z, -x
  var off = spec.belfry.faceOffsets;
  var fy = spec.belfry.centerY;

  // [dc 9] dark surround plates
  var surrounds = new THREE.InstancedMesh(unitCircle, mat.surround, 4);
  // [dc 10] glowing dials (the always-lit guarantee: emissive, light-independent)
  var dials = new THREE.InstancedMesh(unitCircle, mat.dial, 4);
  var fi;
  for (fi = 0; fi < 4; fi++) {
    (function (yaw, i) {
      var nx = Math.sin(yaw), nz = Math.cos(yaw);
      setInst(surrounds, i, function (d) {
        d.position.set(nx * off.surround, fy, nz * off.surround);
        d.rotation.y = yaw;
        d.scale.set(spec.belfry.surroundRadius, spec.belfry.surroundRadius, 1);
      });
      setInst(dials, i, function (d) {
        d.position.set(nx * off.dial, fy, nz * off.dial);
        d.rotation.y = yaw;
        d.scale.set(spec.belfry.dialRadius, spec.belfry.dialRadius, 1);
      });
    })(faceYaws[fi], fi);
  }
  finishInst(surrounds, false);
  finishInst(dials, false);

  // [dc 11] markers + hands + hubs, one instanced mesh, per-instance scale.
  //   indices 0..47 markers, 48..55 hands (hour, minute per face), 56..59 hubs
  var handsIM = new THREE.InstancedMesh(pivotBox, mat.hand, 60);
  var mi = 0, mk;
  for (fi = 0; fi < 4; fi++) {
    for (mk = 0; mk < 12; mk++) {
      (function (yaw, a, major, i) {
        var nx = Math.sin(yaw), nz = Math.cos(yaw);
        var len = major ? 1.9 : 1.1;           // scaled with the enlarged dial
        setInst(handsIM, i, function (d) {
          d.position.set(nx * off.marker, fy, nz * off.marker);
          d.rotation.set(0, yaw, -a, 'YXZ');   // clockwise as seen from the front
          d.translateY(7.9 - len);             // marker spans (7.9-len)..7.9
          d.scale.set(major ? 0.62 : 0.38, len, 0.1);
        });
      })(faceYaws[fi], mk * Math.PI / 6, mk % 3 === 0, mi++);
    }
  }
  for (fi = 0; fi < 4; fi++) {
    (function (yaw, i) {
      var nx = Math.sin(yaw), nz = Math.cos(yaw);
      setInst(handsIM, i, function (d) {
        d.position.set(nx * off.hub, fy, nz * off.hub);
        d.rotation.y = yaw;
        d.translateY(-0.5);
        d.scale.set(1.1, 1.0, 0.16);
      });
    })(faceYaws[fi], 56 + fi);
  }
  /* The tower's dial carries NO markers, hands, or hub of its own — the 2D UI
   * owns the whole clock face (gears in #mandala, hour ticks in #ticks, hands
   * in #hands), drawn on top of the 3D dial's parchment glow. So all 60 marker/
   * hand/hub instances are collapsed to zero scale: this removes the near-black
   * hour ticks AND the near-black centre hub (the "black square") that used to
   * show through, and lets the 2D ticks sit IN FRONT of the gears. */
  for (mk = 0; mk < 60; mk++) {
    setInst(handsIM, mk, function (d) { d.scale.set(0, 0, 0); });
  }
  finishInst(handsIM, false);
  var towerState = { handsStampMs: Infinity };   // nothing to refresh
  ctx.updateClockHands = null;

  // [dc 12] gothic lancet windows: 12 on the shaft (3 tiers x 4 sides, warm
  // interior glow) + 4 large louvre lancets on the belfry's diagonal facets.
  var lancetShape = new THREE.Shape();
  lancetShape.moveTo(-0.75, 0);
  lancetShape.lineTo(-0.75, 4.6);
  lancetShape.quadraticCurveTo(-0.75, 5.6, 0, 6.2);
  lancetShape.quadraticCurveTo(0.75, 5.6, 0.75, 4.6);
  lancetShape.lineTo(0.75, 0);
  lancetShape.closePath();
  var lancetGeo = new THREE.ShapeGeometry(lancetShape, 6);
  var lancets = new THREE.InstancedMesh(lancetGeo, mat.window, 16);
  var tierBaseY = [34, 64, 94];
  mi = 0;
  var ti;
  for (ti = 0; ti < 3; ti++) {
    for (fi = 0; fi < 4; fi++) {
      (function (yaw, baseY, i) {
        var offOut = _tcShaftHalfWidth(spec, baseY + 3.1) + 0.12;
        var nx = Math.sin(yaw), nz = Math.cos(yaw);
        setInst(lancets, i, function (d) {
          d.position.set(nx * offOut, baseY, nz * offOut);
          d.rotation.y = yaw;
        });
      })(faceYaws[fi], tierBaseY[ti], mi++);
    }
  }
  var apothem = spec.belfry.circumradius * Math.cos(Math.PI / 8);
  for (fi = 0; fi < 4; fi++) {
    (function (yaw, i) {
      var nx = Math.sin(yaw), nz = Math.cos(yaw);
      setInst(lancets, i, function (d) {
        d.position.set(nx * (apothem + 0.06), 143.5, nz * (apothem + 0.06));
        d.rotation.y = yaw;
        d.scale.set(1.9, 1.6, 1); // belfry louvres on the diagonals
      });
    })(Math.PI / 4 + fi * Math.PI / 2, mi++);
  }
  finishInst(lancets, false);

  /* =======================================================================
   * PLAZA — cobble disc, brass inlay ring, bollards, lamps, benches, shrubs
   * ===================================================================== */

  // [dc 13] plaza disc (sits just above the city ground plane, offset+bias)
  var plazaGeo = new THREE.CircleGeometry(80, 72);
  plazaGeo.rotateX(-Math.PI / 2);
  var plaza = new THREE.Mesh(plazaGeo, mat.plaza);
  plaza.position.y = 0.03;
  group.add(plaza);

  // [dc 14] brass compass inlay ring around the tower base
  var inlayGeo = new THREE.RingGeometry(18, 19.4, 72);
  inlayGeo.rotateX(-Math.PI / 2);
  var inlay = new THREE.Mesh(inlayGeo, mat.inlay);
  inlay.position.y = 0.07;
  group.add(inlay);

  // [dc 15] dark metal cylinders: 16 bollards (r=22) + 8 lamp posts (r=36)
  var metalCyls = new THREE.InstancedMesh(unitCyl, mat.metal, 24);
  var k;
  for (k = 0; k < 16; k++) {
    (function (a, i) {
      setInst(metalCyls, i, function (d) {
        d.position.set(Math.sin(a) * 22, 0.55, Math.cos(a) * 22);
        d.scale.set(0.56, 1.1, 0.56);
      });
    })(k * Math.PI / 8, k);
  }
  for (k = 0; k < 8; k++) {
    (function (a, i) {
      setInst(metalCyls, i, function (d) {
        d.position.set(Math.sin(a) * 36, 3.5, Math.cos(a) * 36);
        d.scale.set(0.22, 7, 0.22);
      });
    })(Math.PI / 8 + k * Math.PI / 4, 16 + k);
  }
  finishInst(metalCyls, false);

  // [dc 16] glow spheres: 8 lamp heads + the spire finial beacon
  var glowSpheres = new THREE.InstancedMesh(unitSphere, mat.lamp, 9);
  for (k = 0; k < 8; k++) {
    (function (a, i) {
      setInst(glowSpheres, i, function (d) {
        d.position.set(Math.sin(a) * 36, 7.15, Math.cos(a) * 36);
        d.scale.set(1.15, 1.15, 1.15);
      });
    })(Math.PI / 8 + k * Math.PI / 4, k);
  }
  setInst(glowSpheres, 8, function (d) {
    d.position.set(0, spec.topY, 0);
    d.scale.set(1.7, 1.7, 1.7);
  });
  finishInst(glowSpheres, false);

  // [dc 17] bench woodwork: 8 seats + 8 tilted backrests (r=28, facing tower)
  var benchWood = new THREE.InstancedMesh(unitBox, mat.wood, 16);
  // [dc 18] bench legs: 16 metal slabs
  var benchLegs = new THREE.InstancedMesh(unitBox, mat.metal, 16);
  for (k = 0; k < 8; k++) {
    (function (a, i) {
      var cx = Math.sin(a) * 28, cz = Math.cos(a) * 28;
      setInst(benchWood, i * 2, function (d) {
        d.position.set(cx, 0.95, cz);
        d.rotation.y = a;
        d.scale.set(4.2, 0.3, 1.3);
      });
      setInst(benchWood, i * 2 + 1, function (d) {
        d.position.set(cx, 1.45, cz);
        d.rotation.set(0.18, a, 0, 'YXZ'); // backrest leans outward
        d.translateZ(0.55);
        d.scale.set(4.2, 1.0, 0.14);
      });
      setInst(benchLegs, i * 2, function (d) {
        d.position.set(cx, 0.4, cz);
        d.rotation.y = a;
        d.translateX(1.7);
        d.scale.set(0.25, 0.8, 1.15);
      });
      setInst(benchLegs, i * 2 + 1, function (d) {
        d.position.set(cx, 0.4, cz);
        d.rotation.y = a;
        d.translateX(-1.7);
        d.scale.set(0.25, 0.8, 1.15);
      });
    })(k * Math.PI / 4, k);
  }
  finishInst(benchWood, false);
  finishInst(benchLegs, false);

  // [dc 19] shrubs in the planters
  var shrubs = new THREE.InstancedMesh(unitSphere, mat.foliage, 4);
  for (k = 0; k < 4; k++) {
    (function (a, i) {
      setInst(shrubs, i, function (d) {
        d.position.set(Math.sin(a) * 46, 1.9, Math.cos(a) * 46);
        d.scale.set(3.0, 2.0, 3.0);
      });
    })(Math.PI / 4 + k * Math.PI / 2, k);
  }
  finishInst(shrubs, false);

  /* ---- local accent lights (no shadows; the clock glow is emissive) ------
   * Physical-light units (r155+ default). Modest, tower-local, and marked
   * by name so the global lighting subsystem can find/rebalance them. */
  var uplight = new THREE.SpotLight(P.warmLight, 1800, 320, 0.42, 0.55, 1.4);
  uplight.name = 'clocktowerUplight';
  uplight.position.set(30, 4, 24);
  uplight.castShadow = false;
  uplight.target.position.set(0, 150, 0);
  group.add(uplight);
  group.add(uplight.target);

  var belfryGlow = new THREE.PointLight(P.warmLight, 950, 120, 1.8);
  belfryGlow.name = 'clocktowerBelfryGlow';
  belfryGlow.position.set(0, 151, 0);
  belfryGlow.castShadow = false;
  group.add(belfryGlow);

  var plazaGlow = new THREE.PointLight((ctx && ctx.future) ? 0x9ee8ff : 0xffc890, 350, 80, 1.9);
  plazaGlow.name = 'clocktowerPlazaGlow';
  plazaGlow.position.set(0, 9, 0);
  plazaGlow.castShadow = false;
  group.add(plazaGlow);

  /* ---- publish + attach -------------------------------------------------- */
  ctx.tower = {
    group: group,
    spec: spec,
    belfry: spec.belfry,
    topY: spec.topY,
    state: towerState
  };
  if (ctx.scene) ctx.scene.add(group);
  return group;
}

/* ==========================================================================
 * setupCamera(ctx)
 * ======================================================================== */
function setupCamera(ctx) {
  var THREE = _tcGetThree(ctx);
  var spec = (ctx.tower && ctx.tower.spec) || towerSpec();
  var C = spec.camera;
  var B = spec.belfry;
  var TWO_PI = Math.PI * 2;

  var vp = { w: 0, h: 0 };
  _tcViewport(ctx, vp);

  var camera = new THREE.PerspectiveCamera(C.fovDeg, vp.w / vp.h, C.near, C.far);
  camera.name = 'heroOrbitCamera';

  var tanHalf = Math.tan(C.fovDeg * 0.5 * Math.PI / 180);
  var FACE_Y = B.centerY;              // dial centre height — the camera flies LEVEL with it
  var FACE_OFF = B.faceOffsets.dial;   // dial plane's outward offset from the tower axis

  var rig = {
    orbitRadius: 0,                       // re-solved every frame from the 2D board
    angularSpeed: TWO_PI / C.periodSec,   // 160 s per revolution
    basePhase: C.basePhase,
    reduced: _tcReducedMotion(ctx),
    staticAngle: C.staticAngle,
    startMs: (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now()
  };

  var target = new THREE.Vector3();
  var projV = new THREE.Vector3();

  function selfClockSeconds() {
    var nowMs = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
    return (nowMs - rig.startMs) * 0.001;
  }

  /* Live 2D anchor: the board circle in viewport px, published by layoutCircle
   * as window.__boardGeo. rpx is the TOKEN-CENTRE ring (avatars at r, tokens
   * TOK inward). Pre-deal / degenerate layouts fall back to a centred frame. */
  function boardAnchor() {
    var g = (typeof window !== 'undefined') ? window.__boardGeo : null;
    if (g && g.r > 0) return { x: g.x, y: g.y, rpx: Math.max(40, g.r - g.tok) };
    return { x: vp.w * 0.5, y: vp.h * 0.5, rpx: Math.min(vp.w, vp.h) * 0.30 };
  }

  /* ctx.updateCamera(t) — t in elapsed SECONDS (self-clocks if omitted).
   * The whole pose is re-solved every frame from the live 2D board circle:
   *   - the camera flies LEVEL with the dial centre (zero vertical tilt, so
   *     the dial projects as a true circle, never an ellipse),
   *   - the orbit distance is solved so alignWorldR world units on the dial
   *     face project to exactly rpx pixels — the token ring lands on the
   *     hour-marker band,
   *   - setViewOffset shears the frustum so the dial centre sits on the board
   *     circle's centre, wherever the page layout put it,
   *   - the tower turns WITH the camera (face 0, normal +z, rotated by the
   *     orbit angle always points at the lens), so the handless dial never
   *     leaves the frame: the 2D UI is this clock's face and hands, and the
   *     city drifting past behind it is what sells the rotation. */
  ctx.updateCamera = function (t) {
    _tcViewport(ctx, vp);
    camera.aspect = vp.w / vp.h;
    var a = boardAnchor();
    var pxPerWorld = a.rpx / C.alignWorldR;
    var dist = (vp.h * 0.5) / (pxPerWorld * tanHalf);   // camera -> dial PLANE
    rig.orbitRadius = dist + FACE_OFF;                  // the plane sits FACE_OFF out from the axis
    var s = (typeof t === 'number' && isFinite(t)) ? t : selfClockSeconds();
    var angle = rig.reduced ? rig.staticAngle : rig.basePhase + s * rig.angularSpeed;
    camera.position.set(Math.sin(angle) * rig.orbitRadius, FACE_Y, Math.cos(angle) * rig.orbitRadius);
    target.set(0, FACE_Y, 0);
    camera.lookAt(target);
    // setViewOffset calls updateProjectionMatrix itself, folding in the aspect set above.
    camera.setViewOffset(vp.w, vp.h, vp.w * 0.5 - a.x, vp.h * 0.5 - a.y, vp.w, vp.h);
    if (ctx.tower && ctx.tower.group) ctx.tower.group.rotation.y = angle;
  };

  /* ctx.projectTower() — alignment verification. Projects the dial centre and
   * a dial-edge point with the CURRENT pose and reports where they landed
   * against the 2D board circle. ok === true iff the centre is within 2 px
   * and the projected ring radius within 3% of the token ring. */
  ctx.projectTower = function () {
    _tcViewport(ctx, vp);
    camera.updateMatrixWorld();
    var a = boardAnchor();
    var ang = (ctx.tower && ctx.tower.group) ? ctx.tower.group.rotation.y : 0;
    var fx = Math.sin(ang) * FACE_OFF, fz = Math.cos(ang) * FACE_OFF;
    projV.set(fx, FACE_Y, fz).project(camera);
    var cxPx = (projV.x * 0.5 + 0.5) * vp.w;
    var cyPx = (-projV.y * 0.5 + 0.5) * vp.h;
    projV.set(fx, FACE_Y + C.alignWorldR, fz).project(camera);
    var rPx = Math.abs((-projV.y * 0.5 + 0.5) * vp.h - cyPx);
    var dc = Math.hypot(cxPx - a.x, cyPx - a.y);
    var rErr = a.rpx > 0 ? Math.abs(rPx - a.rpx) / a.rpx : 1;
    return {
      dialCenterPx: [Math.round(cxPx * 10) / 10, Math.round(cyPx * 10) / 10],
      boardCenterPx: [Math.round(a.x * 10) / 10, Math.round(a.y * 10) / 10],
      centerErrPx: Math.round(dc * 100) / 100,
      dialRingPx: Math.round(rPx * 10) / 10,
      targetRingPx: Math.round(a.rpx * 10) / 10,
      radiusErr: Math.round(rErr * 10000) / 10000,
      viewportWidth: vp.w,
      viewportHeight: vp.h,
      orbitRadius: Math.round(rig.orbitRadius * 100) / 100,
      reducedMotion: rig.reduced,
      ok: dc <= 2 && rErr <= 0.03
    };
  };

  ctx.camera = camera;
  ctx.cameraRig = rig;
  ctx.updateCamera(0); // prime the first pose so a render before the first tick is framed
  return camera;
}

// ============================================================================
// INTEGRATION SHELL — wires the five city subsystems into one fail-safe boot.
//
// The subsystem files above (plan/ground, buildings, sky, street life,
// tower/camera) were designed in parallel; this shell is the one place that
// reconciles their interfaces:
//   - ctx is built here, exposing BOTH ctx.plan and ctx.world.plan (different
//     files call it different things), plus the night()/dread() cached polls.
//   - _adaptPlanForStreetLife converts the planner's line-record roads,
//     rounded-rect highway descriptor and span-style bridges into the point
//     polylines the street-life system samples. It runs AFTER buildGround
//     (the painter consumed the original shapes) and before buildStreetLife.
//   - The whole init is wrapped so a backdrop failure can only cost the
//     backdrop — the board must never die because of scenery (the historical
//     "only the gears render" bug). The per-frame step likewise disables
//     itself after 5 consecutive failures instead of spamming errors forever.
//   - window.__city.step(dt) runs one frame synchronously IGNORING
//     document.hidden — the hidden-tab verification harness depends on it.
// ============================================================================
// Highway route — a WINDING elevated freeway, not a rectangular ring. A closed
// loop (continuous traffic) whose radius waves so the edges never run straight,
// with one deep inward lobe that sweeps the route THROUGH downtown, and a height
// profile that climbs into a tall viaduct — highest exactly where it crosses the
// core so it clears the towers. Expanded EARLY (right after buildCityPlan) so
// the ground shadow paint and the building corridor-carve can both see it.
// _bbFreeway builds the deck + piers per-point, cars sample the polyline. Fully
// deterministic (fixed phases) so rebuilds trace the same road. Idempotent.
function _expandHighwayRoute(plan) {
  var hw = plan && plan.highway;
  if (!hw || plan.highways) return;
  var X = hw.halfX, Z = hw.halfZ, W = hw.width, C = hw.corner, RMIN = 300;
  function lobe(t, a, w) { return Math.pow(Math.max(0, 0.5 + 0.5 * Math.cos(t - a)), w); }

  // Primary WINDING BELTWAY: wavy radius, one deep downtown dive + a tall viaduct.
  function belt() {
    var pts = [], M = 132, baseY = 22, DIVE_A = Math.PI * 0.82, HIGH_A = Math.PI * 1.72;
    for (var i = 0; i < M; i++) {
      var t = i / M * Math.PI * 2;
      var wav = 0.90 + 0.16 * Math.sin(3 * t + 0.7) + 0.09 * Math.sin(5 * t + 2.1);
      var dive = lobe(t, DIVE_A, 3), rad = wav * (1 - 0.66 * dive);
      var x = Math.cos(t) * X * rad, z = Math.sin(t) * Z * rad, d = Math.hypot(x, z);
      if (d < RMIN) { var k = RMIN / d; x *= k; z *= k; }
      var y = baseY + 8 * Math.sin(2 * t + 0.5) + 66 * dive + 30 * lobe(t, HIGH_A, 8);
      if (y < 15) y = 15;
      pts.push([x, y, z]);
    }
    return { points: pts, halfX: X, halfZ: Z, corner: C, width: W };
  }
  // A CROSSING LOOP (elliptical) at its own base height — different rx/rz/phase/y
  // so it overpasses the belt and the other loop (crossings read as interchanges).
  function loop(rx, rz, y0, yAmp, ph) {
    var pts = [], M = 120;
    for (var i = 0; i < M; i++) {
      var t = i / M * Math.PI * 2;
      var wr = 1 + 0.13 * Math.sin(3 * t + ph) + 0.07 * Math.sin(5 * t + ph * 1.7);
      var x = Math.cos(t) * rx * wr, z = Math.sin(t) * rz * wr, d = Math.hypot(x, z);
      if (d < RMIN) { var k = RMIN / d; x *= k; z *= k; }
      var y = y0 + yAmp * Math.sin(2 * t + ph); if (y < 14) y = 14;
      pts.push([x, y, z]);
    }
    return { points: pts, halfX: rx, halfZ: rz, corner: C, width: W };
  }
  var r0 = belt();
  var r1 = loop(X * 0.66, Z * 1.02, 40, 18, 1.1);   // N-S elongated, mid height
  var r2 = loop(X * 1.02, Z * 0.62, 56, 14, 2.5);   // E-W elongated, higher — overpasses the others
  plan.highways = [r0, r1, r2];
  plan.highway = r0;                                 // primary (kept for anything referencing it)

  // ON/OFF RAMPS: from a few points on each route, spur a deck curving out toward
  // the city and easing down to grade — the "advanced" bit tying the network to
  // the streets. Open polylines (the deck builder handles non-closed).
  var ramps = [];
  function addRamps(route) {
    var p = route.points, n = p.length;
    for (var k = 0; k < 3; k++) {
      var idx = Math.floor((k + 0.5) / 3 * n) % n;
      var a = p[idx], nx = p[(idx + 2) % n], pvp = p[(idx - 2 + n) % n];
      var tx = nx[0] - pvp[0], tz = nx[2] - pvp[2], tl = Math.hypot(tx, tz) || 1; tx /= tl; tz /= tl;
      var perpx = -tz, perpz = tx;
      if (a[0] * perpx + a[2] * perpz > 0) { perpx = -perpx; perpz = -perpz; }   // aim toward the core
      var Py = a[1], L = Math.max(120, Py * 4.5), rp = [], seg = 6;
      for (var s = 0; s <= seg; s++) {
        var f = s / seg;
        rp.push([a[0] + tx * L * 0.45 * f + perpx * L * 0.9 * f,
                 Py * (1 - f) * (1 - f) + 0.3,
                 a[2] + tz * L * 0.45 * f + perpz * L * 0.9 * f]);
      }
      // Land the ramp ON A ROAD. Left alone, the spur just stopped at whatever point the
      // curve happened to reach — often open ground, so it read as a road amputated in a
      // field. Snap the foot to the nearest avenue (whichever axis is the shorter move) and
      // spread that correction back over the last few points, so it curves onto the street
      // instead of kinking at the end.
      var end = rp[seg], best = null;
      function consider(axis, pos) {
        var d = pos - end[axis];
        if (!best || Math.abs(d) < Math.abs(best.d)) best = { axis: axis, d: d };
      }
      var lanes = (plan.roads && plan.roads.ns) || [], lanesE = (plan.roads && plan.roads.ew) || [], q;
      for (q = 0; q < lanes.length; q++) if (lanes[q].avenue) consider(0, lanes[q].pos);
      for (q = 0; q < lanesE.length; q++) if (lanesE[q].avenue) consider(2, lanesE[q].pos);
      if (best && Math.abs(best.d) < 90) {
        for (var b = 1; b <= 3 && seg - b >= 0; b++) {
          var wgt = (4 - b) / 4;                       // 0.75 / 0.5 / 0.25 back down the ramp
          rp[seg - b + 1][best.axis] += best.d * ((b === 1) ? 1 : wgt);
        }
        end[best.axis] += 0;                            // already moved by the b===1 pass
      }
      ramps.push({ points: rp, width: 14 });
    }
  }
  addRamps(r0); addRamps(r1); addRamps(r2);
  plan.ramps = ramps;
}

function _adaptPlanForStreetLife(ctx) {
  var plan = ctx.plan;
  if (!plan || !plan.roads) return;
  var ge = plan.gridExtent, hw = plan.highway;
  var aves = [], i, ln, reach;
  // Avenue centrelines as [x,z] point pairs. Spoke avenues (the ones the
  // planner extends beyond the grid) run all the way to the highway ring.
  for (i = 0; i < plan.roads.ns.length; i++) {
    ln = plan.roads.ns[i];
    if (!ln.avenue) continue;
    reach = Math.abs(ln.pos) < 420 ? hw.halfZ : ge;
    aves.push([[ln.pos, -reach], [ln.pos, reach]]);
  }
  for (i = 0; i < plan.roads.ew.length; i++) {
    ln = plan.roads.ew[i];
    if (!ln.avenue) continue;
    reach = Math.abs(ln.pos) < 420 ? hw.halfX : ge;
    aves.push([[-reach, ln.pos], [reach, ln.pos]]);
  }
  plan.avenues = aves;
  // Highway route (winding elevated freeway) is expanded EARLIER, right after
  // the plan is built, so the ground paint + building corridor-carve can see it.
  _expandHighwayRoute(plan);
  // Bridges: {z, xCenter, span} -> {a, b} endpoint pairs at grade.
  var brs = [];
  for (i = 0; i < (plan.bridges || []).length; i++) {
    var b = plan.bridges[i];
    brs.push({ a: [b.xCenter - b.span / 2, 0, b.z], b: [b.xCenter + b.span / 2, 0, b.z] });
  }
  plan.bridges = brs;
  // Parks: park-kind blocks -> centre points with a size hint for lamp rings.
  var parks = [];
  for (i = 0; i < (plan.blocks || []).length; i++) {
    var blk = plan.blocks[i];
    if (blk.kind !== 'park') continue;
    parks.push({ x: blk.x + blk.w / 2, z: blk.z + blk.d / 2, w: Math.min(blk.w, blk.d) });
  }
  plan.parks = parks;
}

// ===========================================================================
// buildEnvirons(ctx) — everything past the built city: a reflective OCEAN to the
// south, a prominent RIVER of the same water flowing down into it, and the land
// outskirts filled with low sprawl, forest, and distant hills so the horizon has
// depth instead of a bare edge. All read from plan; deterministic.
// ===========================================================================
// ============================================================================
// buildAirport(ctx) -- a lit field out past the sprawl, with one departure every
// ~12s climbing over the skyline. Ported verbatim from the sushi-buffet draft;
// it depends only on ctx.THREE / ctx.scene / ctx.updates.
// ============================================================================
function buildAirport(ctx) {
  var THREE = ctx.THREE, group = new THREE.Group();
  group.name = 'airport';
  ctx.scene.add(group);

  /* Where the field sits decides everything about how a departure reads, because the
     plane always flies AT the city - so the airport's bearing from downtown is also the
     direction the aircraft crosses the frame.

     Two things fix it. The street grid reaches +-860 and the highway ring sits at 880, so
     the tarmac has to be past 900 or it lands in the middle of a block. And the choice
     camera stands out past downtown looking back in, which means the airport wants to be
     roughly opposite it - far side of the city, so the climb-out comes over the skyline
     and toward the lens rather than away into the dark.

     The bearing keeps the field on the choice camera's LEFT, which is what makes a
     departure cross the frame left to right - measured with the airprobe below rather
     than reasoned about, because the first attempt at reasoning it out put the airport on
     the wrong side and reversed the flight.

     R comes in from 1644 to 1300. Out at 1644 the aircraft was a speck against the
     horizon haze and the field's lights never cleared the buildings from the tower's own
     camera; 1300 is the closest it can sit on this bearing and still clear both the
     street grid (+-860) and the ring road (880) - the runway is 520 long, so its near
     threshold has to stay off the blocks - while leaving about fifty units of beach
     between that threshold and the water. The climb-out crosses over downtown at a few
     hundred feet, which is what puts it in shot from the dial when the orbit brings that
     quarter round. */
  var R = 1300, BEARING = -0.717;             // radians, measured from +x toward +z
  var AX = Math.cos(BEARING) * R, AZ = Math.sin(BEARING) * R;
  // Runway heading: straight at the city centre, so departures cross the skyline.
  var hx = -AX, hz = -AZ;
  var hl = Math.hypot(hx, hz) || 1;
  hx /= hl; hz /= hl;
  var heading = Math.atan2(hx, hz);

  var RW_LEN = 520, RW_W = 34;

  // ---- tarmac -------------------------------------------------------------
  var strip = new THREE.Mesh(
    new THREE.BoxGeometry(RW_W, 1.2, RW_LEN),
    new THREE.MeshLambertMaterial({ color: 0x14161a }));
  strip.position.set(AX, 0.6, AZ);
  strip.rotation.y = heading;
  strip.name = 'airportStrip';
  group.add(strip);

  // ---- every light on the field, in one instanced mesh ---------------------
  var pts = [], cols = [];
  var C_EDGE = new THREE.Color(0xffd9a0), C_THRESH = new THREE.Color(0x66ff88),
      C_END = new THREE.Color(0xff5b4a), C_TERM = new THREE.Color(0xfff0cf);
  var cosH = Math.cos(heading), sinH = Math.sin(heading);
  function place(fwd, side, y, col) {
    // runway-local (along, across) -> world
    pts.push([AX + sinH * fwd + cosH * side, y, AZ + cosH * fwd - sinH * side]);
    cols.push(col);
  }
  for (var d = -RW_LEN / 2; d <= RW_LEN / 2; d += 26) {
    place(d, RW_W / 2 + 3, 2.2, C_EDGE);
    place(d, -(RW_W / 2 + 3), 2.2, C_EDGE);
  }
  for (var t2 = -RW_W / 2; t2 <= RW_W / 2; t2 += 9) {
    place(-RW_LEN / 2 - 6, t2, 2.2, C_THRESH);   // threshold, where a roll begins
    place(RW_LEN / 2 + 6, t2, 2.2, C_END);       // far end
  }
  // a terminal apron off to the side
  for (var q = 0; q < 26; q++) {
    place(-RW_LEN / 2 + 40 + (q % 13) * 22, (q < 13 ? 1 : 1.35) * (RW_W / 2 + 60), 6 + (q % 3) * 4, C_TERM);
  }

  var lightGeo = new THREE.BoxGeometry(3.2, 3.2, 3.2);
  var lights = new THREE.InstancedMesh(lightGeo,
    new THREE.MeshBasicMaterial({ toneMapped: false }), pts.length);
  var o = new THREE.Object3D();
  for (var i = 0; i < pts.length; i++) {
    o.position.set(pts[i][0], pts[i][1], pts[i][2]);
    o.rotation.set(0, 0, 0); o.scale.set(1, 1, 1); o.updateMatrix();
    lights.setMatrixAt(i, o.matrix);
    lights.setColorAt(i, cols[i]);
  }
  lights.instanceMatrix.needsUpdate = true;
  if (lights.instanceColor) lights.instanceColor.needsUpdate = true;
  lights.name = 'airportLights';
  group.add(lights);

  // terminal block, so the lights have something to belong to
  var term = new THREE.Mesh(new THREE.BoxGeometry(150, 26, 46),
    new THREE.MeshLambertMaterial({ color: 0x1b1e24 }));
  term.position.set(AX + cosH * (RW_W / 2 + 62), 13, AZ - sinH * (RW_W / 2 + 62));
  term.rotation.y = heading;
  group.add(term);

  // ---- the aircraft: one object, reused for every departure -----------------
  var plane = new THREE.Group();
  plane.name = 'airportPlane';
  var body = new THREE.Mesh(new THREE.BoxGeometry(4.4, 4.4, 20),
    new THREE.MeshLambertMaterial({ color: 0x23262c }));
  plane.add(body);
  var wing = new THREE.Mesh(new THREE.BoxGeometry(30, 1.4, 5.4),
    new THREE.MeshLambertMaterial({ color: 0x23262c }));
  wing.position.z = 1; plane.add(wing);
  var tail = new THREE.Mesh(new THREE.BoxGeometry(1.4, 8, 5),
    new THREE.MeshLambertMaterial({ color: 0x23262c }));
  tail.position.set(0, 5, 8.5); plane.add(tail);

  function navLight(x, colour) {
    var m = new THREE.Mesh(new THREE.BoxGeometry(2.2, 2.2, 2.2),
      new THREE.MeshBasicMaterial({ color: colour, toneMapped: false }));
    m.position.set(x, 0, 1);
    plane.add(m);
    return m;
  }
  navLight(-15.6, 0xff3322);            // port
  navLight(15.6, 0x33ff55);             // starboard
  var strobe = navLight(0, 0xffffff);   // the one that blinks
  strobe.position.set(0, 3, -9);

  plane.visible = false;
  group.add(plane);
  // Published for the airprobe below: which way a departure actually crosses the frame is
  // a question about this object's world position over time, and guessing at it from the
  // camera solve on paper got the answer backwards once already.
  ctx.airportPlane = plane;
  ctx.airportAt = { x: AX, z: AZ, heading: heading };

  /* Departures. The aircraft rolls, rotates, climbs and is put away again; `phase` is
     seconds since this departure began, and everything is a function of it. Headings vary
     so the same flight is not flown over and over - a straight-out climb and two banked
     turns, picked per departure. */
  var GAP = 12, ROLL = 6.2, CLIMB = 26;
  var wait = 3.5, phase = -1, bank = 0;

  ctx.updates.push(function (t, dt) {
    var d = (dt > 0 && dt < 0.5) ? dt : 0.016;

    if (phase < 0) {
      wait -= d;
      if (wait > 0) return;
      phase = 0;
      bank = [-0.42, 0, 0.42][(Math.random() * 3) | 0];
      plane.visible = true;
    }

    phase += d;

    // Along-runway distance: accelerating roll, then a constant climb-out speed.
    var along, up, pitch;
    if (phase < ROLL) {
      var u = phase / ROLL;
      along = -RW_LEN / 2 + u * u * RW_LEN;      // quadratic: slow start, fast rotate
      up = 3;
      pitch = 0;
    } else {
      var c = phase - ROLL;
      along = RW_LEN / 2 + c * 150;
      up = 3 + c * c * 7 + c * 26;               // rotate then settle into a climb
      pitch = Math.min(0.30, c * 0.35);
    }

    // Banked departures curve away from the runway centreline as they climb.
    var side = (phase < ROLL) ? 0 : bank * Math.pow(phase - ROLL, 1.7) * 12;

    plane.position.set(AX + sinH * along + cosH * side, up, AZ + cosH * along - sinH * side);
    plane.rotation.set(-pitch, heading + bank * Math.min(1, (phase - ROLL) / 6), bank * 0.5);

    // Strobe: a double flash about once a second, the way real anti-collision lights go.
    var f = (phase % 1.1) / 1.1;
    strobe.visible = (f < 0.045) || (f > 0.10 && f < 0.145);

    if (phase > ROLL + CLIMB) {
      plane.visible = false;
      phase = -1;
      wait = GAP * (0.75 + Math.random() * 0.5);   // a dozen seconds, give or take
    }
  });

  return group;
}


function buildEnvirons(ctx) {
  var THREE = ctx.THREE || (typeof window !== 'undefined' && window.THREE);
  if (!THREE) return;
  var scene = ctx.scene, plan = ctx.plan;
  if (!scene || !plan) return;
  var rand = _cityRng(ctx, 0x0cea);
  var makeCanvas = _bbMakeCanvas(ctx);
  var group = new THREE.Group(); group.name = 'environs';
  var FAR = 3200;                                        // ocean reaches PAST the ground into the fog, so no land shows beyond the sea
  var shore = function (x) { return _oceanShoreZ(plan, x); };
  var onLand = function (x, z, m) { return z > shore(x) + (m || 30); };

  // ---- sky env for water reflections (PMREM: maroon sky + a sun disc) ----
  var waterEnv = null;
  try {
    if (ctx.renderer && THREE.PMREMGenerator && makeCanvas) {
      var EW = 256, EH = 128, ec = makeCanvas(EW, EH), eg = ec.getContext('2d');
      var grd = eg.createLinearGradient(0, 0, 0, EH);
      grd.addColorStop(0.0, '#2a1414'); grd.addColorStop(0.55, '#7a4038');
      grd.addColorStop(0.72, '#c8746a'); grd.addColorStop(1.0, '#5a2f2c');
      eg.fillStyle = grd; eg.fillRect(0, 0, EW, EH);
      var az = (plan.sun && plan.sun.azimuthRad) || 2.2;
      var su = (((az / (Math.PI * 2)) % 1) + 1) % 1;
      for (var sc = -1; sc <= 1; sc++) {
        var sx = (su + sc) * EW, sy = EH * 0.66;
        var sg = eg.createRadialGradient(sx, sy, 0, sx, sy, 46);
        sg.addColorStop(0, 'rgba(255,240,220,1)'); sg.addColorStop(0.3, 'rgba(255,200,150,0.9)');
        sg.addColorStop(1, 'rgba(255,150,110,0)');
        eg.fillStyle = sg; eg.beginPath(); eg.arc(sx, sy, 46, 0, 6.2832); eg.fill();
      }
      var eqTex = new THREE.CanvasTexture(ec);
      eqTex.colorSpace = THREE.SRGBColorSpace; eqTex.mapping = THREE.EquirectangularReflectionMapping;
      var pmrem = new THREE.PMREMGenerator(ctx.renderer);
      waterEnv = pmrem.fromEquirectangular(eqTex).texture;
      eqTex.dispose(); pmrem.dispose();
    }
  } catch (e) { waterEnv = null; }

  // ---- animated ripple normal map ----
  var rippleTex = null;
  if (makeCanvas) {
    var RS = 128, rc = makeCanvas(RS, RS), rg = rc.getContext('2d');
    var rim = rg.createImageData(RS, RS), rd = rim.data;
    function hAt(x, y) { return 0.5 + 0.25 * Math.sin(x * 0.20) + 0.15 * Math.sin(y * 0.17 + 1.3) + 0.10 * Math.sin((x + y) * 0.11 + 2.1); }
    for (var yy = 0; yy < RS; yy++) for (var xx = 0; xx < RS; xx++) {
      var dx = (hAt(xx - 1, yy) - hAt(xx + 1, yy)) * 2.2, dy = (hAt(xx, yy - 1) - hAt(xx, yy + 1)) * 2.2;
      var len = Math.sqrt(dx * dx + dy * dy + 1), i = (yy * RS + xx) * 4;
      rd[i] = ((dx / len) * 0.5 + 0.5) * 255; rd[i + 1] = ((dy / len) * 0.5 + 0.5) * 255; rd[i + 2] = (1 / len) * 255; rd[i + 3] = 255;
    }
    rg.putImageData(rim, 0, 0);
    rippleTex = new THREE.CanvasTexture(rc);
    rippleTex.wrapS = rippleTex.wrapT = THREE.RepeatWrapping; rippleTex.repeat.set(150, 150);
  }

  // Water that READS as water: a clear blue-teal diffuse (contrasts the maroon
  // surroundings) with LOW roughness so the sun throws a sharp, rippling glitter
  // streak across it — the single strongest "this is the sea" cue. Low metalness
  // keeps the blue visible; the sky envMap is only a subtle sheen.
  var WATER_COL = 0x123a52;
  var waterMat = new THREE.MeshStandardMaterial({
    color: WATER_COL, roughness: 0.09, metalness: 0.15, side: THREE.DoubleSide,
    envMap: waterEnv, envMapIntensity: waterEnv ? 0.45 : 0,
    normalMap: rippleTex, normalScale: new THREE.Vector2(0.6, 0.6)
  });
  // The RIVER is calm inland water — its own material: smoother/flatter with a
  // much gentler ripple, so it reads as a quiet river, not choppy sea "waves on
  // the land". (Only the ocean gets the big rolling swells.)
  var riverMat = new THREE.MeshStandardMaterial({
    color: 0x14324a, roughness: 0.62, metalness: 0.06, side: THREE.DoubleSide,
    envMap: waterEnv, envMapIntensity: waterEnv ? 0.18 : 0,
    normalMap: rippleTex, normalScale: new THREE.Vector2(0.04, 0.04)
  });

  // ---- ocean: a subdivided grid (wavy coast north → far south) whose vertices
  // are animated into rolling swells each frame (see the update below), so it
  // reads as a real moving sea, not a flat sheet.
  var oceanGeo = null;
  (function ocean() {
    var COLS = 80, ROWS = 36, pos = [], idx = [];
    for (var ci = 0; ci <= COLS; ci++) {
      var x = -FAR + (2 * FAR) * ci / COLS, sZ = shore(x);
      for (var ri = 0; ri <= ROWS; ri++) {
        var z = sZ + (-FAR - sZ) * ri / ROWS;
        pos.push(x, 0.1, z);
      }
    }
    var stride = ROWS + 1;
    for (var c2 = 0; c2 < COLS; c2++) for (var r2 = 0; r2 < ROWS; r2++) {
      var a = c2 * stride + r2, b = a + 1, cc = (c2 + 1) * stride + r2, d = cc + 1;
      idx.push(a, cc, b, b, cc, d);
    }
    var g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3).setUsage(THREE.DynamicDrawUsage));
    g.setAttribute('normal', new THREE.Float32BufferAttribute(new Float32Array(pos.length), 3).setUsage(THREE.DynamicDrawUsage));
    g.setIndex(idx); g.computeVertexNormals();
    oceanGeo = g;
    var m = new THREE.Mesh(g, waterMat); m.name = 'ocean'; m.renderOrder = -1; m.frustumCulled = false; group.add(m);
  })();

  // ---- river: 3D water ribbon following the course down into the ocean ----
  (function river() {
    var s = plan.river && plan.river.samples;
    if (!s || s.length < 2) return;
    var pts = s.slice().sort(function (p, q) { return p.z - q.z; });
    var rows = [];
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i];
      if (p.z < shore(p.x) - 60) continue;              // below the coast → ocean takes over
      rows.push([p.x, p.z, p.w * 0.6 + 7]);             // half-width, a touch wider = prominent
    }
    if (rows.length < 2) return;
    var pos = [], idx = [];
    for (var r2 = 0; r2 < rows.length; r2++) { var rr = rows[r2]; pos.push(rr[0] - rr[2], 0.18, rr[1]); pos.push(rr[0] + rr[2], 0.18, rr[1]); }
    for (var r3 = 0; r3 < rows.length - 1; r3++) { var a = r3 * 2, b = a + 1, cc = a + 2, d = a + 3; idx.push(a, cc, b, b, cc, d); }
    var g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.Float32BufferAttribute(pos, 3));
    g.setIndex(idx); g.computeVertexNormals();
    var m = new THREE.Mesh(g, riverMat); m.name = 'river'; group.add(m);
  })();

  // ---- outskirts sprawl: a DENSE low-rise belt ringing the city (land only) ----
  // Grid-based (not sparse random) so the transition from city to countryside
  // reads as continuous built-up sprawl, not scattered dots.
  (function sprawl() {
    var spots = [], SPAL = [0x6b5f57, 0x7a6b60, 0x585049, 0x6f6157, 0x4f4842, 0x746a5e, 0x5c534b];
    var step = 46, lim = FAR - 60, rIn = 2060, rOut = lim;   // just past the (radial) far ring
    for (var gx = -lim; gx <= lim; gx += step) for (var gz = -lim; gz <= lim; gz += step) {
      var x = gx + (rand() - 0.5) * step * 0.7, z = gz + (rand() - 0.5) * step * 0.7, rr = Math.hypot(x, z);
      if (rr < rIn || rr > rOut) continue;
      if (!onLand(x, z, 40)) continue;
      if (rand() < 0.14) continue;                    // a few street gaps
      spots.push([x, z]);
    }
    if (!spots.length) return;
    var mesh = new THREE.InstancedMesh(new THREE.BoxGeometry(1, 1, 1), new THREE.MeshLambertMaterial({ color: 0xffffff }), spots.length);
    var o = new THREE.Object3D(), col = new THREE.Color();
    for (var i = 0; i < spots.length; i++) {
      var far = Math.min(1, (Math.hypot(spots[i][0], spots[i][1]) - rIn) / (rOut - rIn));
      var w = 14 + rand() * 24, d = 14 + rand() * 24;
      var h = (rand() < 0.14 ? 34 + rand() * 46 : 9 + rand() * 24) * (1 - far * 0.35);  // taller near the city, low at the rim
      o.position.set(spots[i][0], h / 2, spots[i][1]); o.rotation.set(0, 0, 0); o.scale.set(w, h, d); o.updateMatrix();
      mesh.setMatrixAt(i, o.matrix); col.setHex(SPAL[(rand() * SPAL.length) | 0]); mesh.setColorAt(i, col);
    }
    mesh.instanceMatrix.needsUpdate = true; if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
    mesh.name = 'outskirtsSprawl'; group.add(mesh);

    /* Lit windows among them, thinning out towards the rim.

       Without these the lit city stopped at a hard line: downtown glowed, the belt
       around it was pitch dark, and the join read as the edge of the model rather than
       the edge of a city. (Ported from the sushi-buffet draft.)

       DENSITY carries the fade, not brightness. A light that dims with distance still
       marks a boundary when the dimming stops; fewer and fewer lights simply run out.
       Quadratic in the normalised distance, so it falls away quickly just outside the
       city and leaves a long sparse tail at the rim. Brightness follows a little way
       behind, enough that the far ones sit back without going grey.

       Positions are jittered off the building centres rather than placed on them: one
       light per box on a 46-unit grid reads as a grid, which is the single thing the
       sprawl is built to avoid. */
    (function sprawlLights() {
      var pts = [], WPAL = [0xffd9a0, 0xffc98a, 0xfff0cf, 0xd6dcff];
      for (var s2 = 0; s2 < spots.length; s2++) {
        var sx = spots[s2][0], sz = spots[s2][1];
        var tt = Math.min(1, Math.max(0, (Math.hypot(sx, sz) - rIn) / (rOut - rIn)));
        var near = 1 - tt;
        if (rand() > 0.55 * near * near) continue;
        var many = 1 + ((rand() < 0.34) ? 1 : 0);
        for (var k2 = 0; k2 < many; k2++) {
          pts.push([sx + (rand() - 0.5) * 30, 5 + rand() * 17, sz + (rand() - 0.5) * 30, near]);
        }
      }
      if (!pts.length) return;
      var lm = new THREE.InstancedMesh(new THREE.BoxGeometry(3.4, 3.4, 3.4),
        new THREE.MeshBasicMaterial({ toneMapped: false, transparent: true, opacity: 0 }),
        pts.length);
      var o2 = new THREE.Object3D(), c2 = new THREE.Color();
      for (var i2 = 0; i2 < pts.length; i2++) {
        o2.position.set(pts[i2][0], pts[i2][1], pts[i2][2]);
        o2.rotation.set(0, 0, 0); o2.scale.set(1, 1, 1); o2.updateMatrix();
        lm.setMatrixAt(i2, o2.matrix);
        c2.setHex(WPAL[(rand() * WPAL.length) | 0]).multiplyScalar(0.42 + 0.58 * pts[i2][3]);
        lm.setColorAt(i2, c2);
      }
      lm.instanceMatrix.needsUpdate = true;
      if (lm.instanceColor) lm.instanceColor.needsUpdate = true;
      lm.name = 'sprawlLights';
      group.add(lm);
      /* Off in daylight, and skipped entirely rather than drawn at zero -- a transparent
         instanced mesh at opacity 0 still costs a draw call and a blend pass.

         The draft read ctx.state.night directly; this build exposes night as ctx.night(),
         a boolean, so the crossfade is done here with the same frame-rate independent
         lerp bbStep uses rather than snapping the whole belt on at dusk. */
      var lit = 0;
      if (ctx && ctx.updates && ctx.updates.push) ctx.updates.push(function (t2, dt) {
        var want = (typeof ctx.night === 'function' && ctx.night()) ? 1 : 0;
        lit += (want - lit) * Math.min(1, (dt || 0.016) * 3);
        lm.material.opacity = lit;
        lm.visible = lit > 0.02;
      });
    })();
  })();

  // ---- forest: DENSE instanced trees in the outer land ring + among the sprawl ----
  (function forest() {
    var spots = [], GREENS = [0x2f4a2a, 0x374f2c, 0x28401f, 0x3d5630, 0x334a26];
    var step = 40, lim = FAR + 90, rIn = 2000, rOut = lim;
    for (var gx = -lim; gx <= lim; gx += step) for (var gz = -lim; gz <= lim; gz += step) {
      var x = gx + (rand() - 0.5) * step * 0.8, z = gz + (rand() - 0.5) * step * 0.8, rr = Math.hypot(x, z);
      if (rr < rIn || rr > rOut) continue;
      if (!onLand(x, z, 55)) continue;
      if (rand() < 0.77) continue;                    // clumps, not a solid wall (~2000 trees, trimmed from ~5000 for perf)
      spots.push([x, z, 6 + rand() * 8]);
    }
    if (!spots.length) return;
    // Trees are just low-poly spheres now — no trunk mesh. That's ONE InstancedMesh
    // instead of two: half the forest's draw calls and ~half its vertices. At this
    // distance (fog-shrouded horizon filler) the missing trunks read fine as rounded
    // treetops/brush. Icosahedron(1,0) is a 20-face sphere — a real SphereGeometry
    // would be ~1000 tris each, so this stays the cheapest possible round shape.
    var folMesh = new THREE.InstancedMesh(new THREE.IcosahedronGeometry(1, 0), new THREE.MeshLambertMaterial({ color: 0xffffff }), spots.length);
    var o = new THREE.Object3D(), col = new THREE.Color();
    for (var i = 0; i < spots.length; i++) {
      var sc = spots[i][2];
      o.position.set(spots[i][0], sc * 1.35, spots[i][1]); o.rotation.set(0, 0, 0); o.scale.set(sc * 1.4, sc * 1.7, sc * 1.4); o.updateMatrix(); folMesh.setMatrixAt(i, o.matrix);
      col.setHex(GREENS[(rand() * GREENS.length) | 0]); folMesh.setColorAt(i, col);
    }
    folMesh.instanceMatrix.needsUpdate = true;
    if (folMesh.instanceColor) folMesh.instanceColor.needsUpdate = true;
    folMesh.name = 'forestFoliage'; group.add(folMesh);
  })();

  // ---- distant hills on the far land rim ----
  // (Distant hills removed — the lit domes read as artificial. The far horizon is
  // carried by fog instead: the sprawl + forest simply dissolve into the haze.)

  // ---- animate: rolling swells, drifting ripples, dim water at night ----
  // The ~3000-vertex swell recompute is the heaviest per-frame CPU cost in the whole
  // backdrop (thousands of trig calls). Since the 2D game board shares this main thread,
  // running it every frame is what makes the board hitch — so it's throttled to ~12Hz.
  // On a slow-orbiting distant sea that's imperceptible; the board keeps the freed time.
  var wNight = 0, oceanAcc = 0, OCEAN_DT = 1 / 12;
  ctx.updates.push(function (t, dt) {
    if (!(dt > 0) || dt > 0.5) dt = 0.016;
    if (rippleTex) { rippleTex.offset.x += dt * 0.015; rippleTex.offset.y += dt * 0.011; }
    // Ocean swells: displace each grid vertex by summed travelling sines and set
    // the analytic normal, so the surface visibly rolls and catches the light.
    oceanAcc += dt;
    if (oceanGeo && oceanAcc >= OCEAN_DT) {
      oceanAcc = 0;
      var pa = oceanGeo.attributes.position, na = oceanGeo.attributes.normal, ar = pa.array, nr = na.array;
      for (var vi = 0; vi < ar.length; vi += 3) {
        var x = ar[vi], z = ar[vi + 2];
        // Calm at the coast, building up offshore — so waves never lap right at
        // the city edge (which read as "waves on the land").
        var tap = Math.min(1, Math.max(0, (shore(x) - z) / 750));   // calm well out from shore; swells only far offshore
        var p1 = 0.020 * z + 0.9 * t;
        var p2 = 0.028 * x + 0.033 * z + 1.3 * t + 1.0;
        var p3 = 0.045 * (x * 0.7 - z) + 1.7 * t;
        ar[vi + 1] = 0.1 + tap * (4.5 * Math.sin(p1) + 2.6 * Math.sin(p2) + 1.6 * Math.sin(p3));
        var c1 = Math.cos(p1), c2 = Math.cos(p2), c3 = Math.cos(p3);
        var dhx = tap * (2.6 * 0.028 * c2 + 1.6 * 0.045 * 0.7 * c3);
        var dhz = tap * (4.5 * 0.020 * c1 + 2.6 * 0.033 * c2 - 1.6 * 0.045 * c3);
        var il = 1 / Math.sqrt(dhx * dhx + dhz * dhz + 1);
        nr[vi] = -dhx * il; nr[vi + 1] = il; nr[vi + 2] = -dhz * il;
      }
      pa.needsUpdate = true; na.needsUpdate = true;
    }
    wNight += (((ctx.state ? ctx.state.night : 0)) - wNight) * Math.min(1, dt * 2);
    waterMat.envMapIntensity = (waterEnv ? 0.45 : 0) * (1 - wNight * 0.7);
    waterMat.color.setHex(WATER_COL).multiplyScalar(1 - wNight * 0.5);
    riverMat.envMapIntensity = (waterEnv ? 0.18 : 0) * (1 - wNight * 0.7);
    riverMat.color.setHex(0x14324a).multiplyScalar(1 - wNight * 0.5);
  });

  scene.add(group);
  ctx.world = ctx.world || {}; ctx.world.environs = group;
}

// ============================================================================
// FUTURE (Glass theme): flying traffic. Vehicles stream round the city on elliptical sky lanes
// above most of the skyline, each an elongated light that blooms into a streak at night. One
// instanced draw; positions are a closed-form function of time, so there is nothing to integrate
// and no allocation per frame. Reduced motion freezes them in place.
// ============================================================================
function buildSkyTraffic(ctx) {
  var THREE_ = ctx && ctx.THREE, scene = ctx && ctx.scene;
  if (!THREE_ || !scene) return;
  var rand = _cityRng(ctx, 0x5ca7);
  var N = 150, lanes = [], i;
  var COLS = [0xcff6ff, 0xcff6ff, 0x7ff3ff, 0xffffff, 0xff6fd8, 0x9a8bff];
  for (i = 0; i < N; i++) {
    var r = 300 + rand() * 800, dir = rand() < 0.5 ? 1 : -1;
    lanes.push({
      r: r, ex: 0.72 + rand() * 0.5, y: 200 + rand() * 130,
      a0: rand() * Math.PI * 2, w: dir * (16 + rand() * 20) / r,   // ~16-36 world units / s
      bob: rand() * 6.283, c: COLS[(rand() * COLS.length) | 0]
    });
  }
  var mat = new THREE_.MeshBasicMaterial({ color: 0xffffff });
  mat.toneMapped = false;
  _glowLine(mat, ctx);
  var mesh = new THREE_.InstancedMesh(new THREE_.BoxGeometry(1, 1, 1), mat, N);
  mesh.name = 'skyTraffic'; mesh.frustumCulled = false;
  var o = new THREE_.Object3D(), col = new THREE_.Color();
  for (i = 0; i < N; i++) mesh.setColorAt(i, col.setHex(lanes[i].c));
  if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
  scene.add(mesh);
  var tt = 0, glow = 1.2;
  function step(t, dt) {
    if (!ctx.RM) tt += (dt || 0.016);
    var night = (typeof ctx.night === 'function') && ctx.night();
    glow += ((night ? 2.8 : 1.15) - glow) * Math.min(1, (dt || 0.016) * 3);
    mat.color.setScalar(glow);
    for (var k = 0; k < N; k++) {
      var L = lanes[k], a = L.a0 + L.w * tt, ca = Math.cos(a), sa = Math.sin(a);
      var dx = -sa * L.r * L.ex * L.w, dz = ca * L.r * L.w;     // heading along the lane
      o.position.set(ca * L.r * L.ex, L.y + Math.sin(tt * 0.6 + L.bob) * 2.5, sa * L.r);
      o.rotation.set(0, Math.atan2(dx, dz), 0);
      o.scale.set(1.5, 0.9, 7.5);
      o.updateMatrix();
      mesh.setMatrixAt(k, o.matrix);
    }
    mesh.instanceMatrix.needsUpdate = true;
  }
  step(0, 0);
  if (ctx.updates) ctx.updates.push(step);
}

function initCity3D() {
  var canvas = document.getElementById('city');
  var __present = null, __renderCanvas = null;   // see BUFFERED BACKDROP below
  if (!canvas || typeof THREE === 'undefined') return;
  var renderer = null;
  try {
    // With bloom on, the only draw that reaches the default framebuffer is the composite
    // quad - nothing to antialias, so this buffer would be allocated and resolved every
    // frame for no reason. The plain-render fallback does need it.
    // BUFFERED BACKDROP. Nothing interacts with the city — the camera path, traffic and sky are all
    // functions of time — so frames can be rendered AHEAD and shown on schedule. The renderer draws
    // into a private OffscreenCanvas; each finished frame becomes an ImageBitmap in a short queue,
    // and the visible canvas (a 'bitmaprenderer') is handed the frame that is due. A slow frame in
    // here (a shader compile, a GC pause, the dawn shadow re-bake) is then absorbed by the queue
    // instead of showing as a stutter. Falls back to drawing straight to the visible canvas.
    try {
      if (typeof OffscreenCanvas !== 'undefined' && canvas && canvas.getContext) {
        var rc = new OffscreenCanvas(Math.max(1, innerWidth | 0), Math.max(1, innerHeight | 0));
        rc.style = {};                                   // three writes canvas.style on resize
        var bctx = canvas.getContext('bitmaprenderer');
        if (bctx) { __present = bctx; __renderCanvas = rc; }
      }
    } catch (eB) { __present = null; __renderCanvas = null; }
    renderer = new THREE.WebGLRenderer({ canvas: __renderCanvas || canvas, alpha: true, antialias: !__env.bloom });
  } catch (e) {
    console.error('city: WebGL unavailable — backdrop disabled, board unaffected', e);
    return;
  }
  try {
    renderer.setClearColor(0x000000, 0);
    renderer.outputColorSpace = THREE.SRGBColorSpace;
    // Filmic tone mapping: the whole reason the day read flat/washed was
    // NoToneMapping — sunlit faces clipped to pure white and midtones sat dead.
    // ACES grades the lit geometry (buildings, ground, tower) with a proper
    // highlight roll-off and richer midtones. The sky dome / sun / moon / stars
    // opt OUT (material.toneMapped=false in buildSky) so their authored maroon
    // and additive glows are preserved.
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure = 1.15;
    // Sun shadows — the biggest realism cue: buildings, the tower, streetlights
    // and traffic cast real shadows on the ground and each other by day (at
    // night the sun intensity is 0, so shadows vanish for free). Soft PCF.
    renderer.shadowMap.enabled = true;
    renderer.shadowMap.type = THREE.PCFShadowMap;
    // Render at native (DPR capped at 1.0). A sub-native RENDER_SCALE was tried here and
    // reverted — it is left at 1.0 rather than deleted so the knob is obvious if wanted again.
    var RENDER_SCALE = 1.0;
    // Native density, capped at 2. Rendering at 1.0 on a scaled display (this one runs
    // at 125%, dpr 1.25) means drawing 64% of the pixels and letting the browser stretch
    // the result - which is exactly what "blurry" looks like.
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2) * RENDER_SCALE);
    renderer.setSize(innerWidth || 1, innerHeight || 1);

    var scene = new THREE.Scene();
    var RM = matchMedia('(prefers-reduced-motion:reduce)').matches;
    var ctx = {
      THREE: THREE, scene: scene, renderer: renderer, camera: null,
      F: 15, seed: 20260720,
      future: !!__env.future,
      worldSize: 2800, worldRadius: 1400,   // larger sprawl; plane + sky scale from these
      width: innerWidth, height: innerHeight,
      world: {}, plan: null, updates: [],
      RM: RM, prefersReducedMotion: RM,
      state: { night: 0, dread: 0 },
      night: function () { return ctx.state.night >= 0.5; },
      dread: function () { return ctx.state.dread; }
    };

    __CITY_FUTURE = !!ctx.future;   // the facade/ground makers read this (curtain wall, cool palette)
    // Build order matters: plan -> ground (paints from the original shapes) ->
    // buildings (sets beaconSpots) -> adapter -> street life (consumes both) ->
    // sky (reads plan.sun for its light direction) -> tower -> camera rig.
    ctx.plan = buildCityPlan(ctx);
    _expandHighwayRoute(ctx.plan);            // route ready before ground paint + building carve
    buildGround(ctx);
    buildBuildings(ctx);
    _adaptPlanForStreetLife(ctx);
    buildStreetLife(ctx);
    if (ctx.future) buildSkyTraffic(ctx);   // flying traffic lanes above the skyline
    buildEnvirons(ctx);              // ocean + river + forest/hills/sprawl horizon
    buildAirport(ctx);               // lit field past the sprawl, one departure every ~12s
    var sky = buildSky(ctx);
    buildClocktower(ctx);
    setupCamera(ctx);

    // Enable shadow casting/receiving on the solid geometry once everything is
    // built. Sprites/points (sky, glows) and the additive car beams are skipped;
    // the ground receives only (it's flat, nothing to cast).
    scene.traverse(function (o) {
      if (!(o.isMesh || o.isInstancedMesh)) return;
      var n = o.name || '';
      if (n === 'cityGround') { o.receiveShadow = true; o.castShadow = false; return; }
      if (n === 'carBeams') { o.castShadow = false; o.receiveShadow = false; return; }
      // Movers must not cast into a BAKED map (below) — a frozen car shadow reads as a
      // stain on the road. Their shadows were sub-pixel at this distance anyway.
      if (n === 'cars' || n === 'boats' || n === 'ocean' || n === 'river') {
        o.castShadow = false; o.receiveShadow = (n === 'ocean' || n === 'river'); return;
      }
      o.castShadow = true; o.receiveShadow = true;
    });

    // BAKED SHADOWS. The sun direction is fixed and every caster left above is static, so the
    // shadow map is rendered ONCE and frozen — identical picture, and the per-frame cost of
    // re-drawing all geometry into the shadow map disappears. needsUpdate arms the single bake
    // on the next render; the dawn toggle in the sky re-arms it when shadows come back on.
    renderer.shadowMap.autoUpdate = false;
    renderer.shadowMap.needsUpdate = true;

    // ---- BLOOM post-process (hand-rolled — no addons, works with the vendored
    // UMD build). The scene renders LINEAR/HDR to a float target; bright areas
    // (lights, emissive windows, the sun) are extracted above a threshold,
    // blurred separably, and added back in a final composite that also does the
    // ACES tonemap + sRGB. Bloom strength is low by day (a touch of haze on the
    // brightest highlights) and high at night (the city lights actually glow).
    // Fully guarded: any failure sets bloom.ok=false and step() falls back to a
    // plain tonemapped direct render.
    var bloom = (function () {
      try {
        var HF = THREE.HalfFloatType;
        var qScene = new THREE.Scene();
        var qCam = new THREE.OrthographicCamera(-1, 1, 1, -1, 0, 1);
        var quad = new THREE.Mesh(new THREE.PlaneGeometry(2, 2), null);
        quad.frustumCulled = false; qScene.add(quad);
        var VERT = 'varying vec2 vUv;void main(){vUv=uv;gl_Position=vec4(position.xy,0.0,1.0);}';
        var rtScene, rtA, rtB, FW, FH, HW, HH;
        // MSAA for the offscreen scene pass. The scene renders into rtScene (for
        // bloom), so the renderer's own canvas antialias never touches building
        // edges — a multisampled render target is what actually AAs the geometry.
        // WebGL2 only; resolves automatically when rtScene.texture is sampled.
        // Below ~0.8 render scale the upscale filter softens edges more than MSAA ever would, so
        // multisampling is pure bandwidth for no visible gain — drop it entirely.
        var BLUR_DOWN = 4;
        // Multisampling an RGBA16F target is bandwidth, and bandwidth is what integrated
        // graphics runs out of first. Past this many device pixels it costs more than a
        // vsync is worth; under it, it is affordable and stays on. Recomputed inside
        // alloc(), so a resized window re-decides on its own.
        var PIXEL_BUDGET = 2100000;
        function msaaFor(w, h) {
          if (RENDER_SCALE < 0.8) return 0;
          if (!(renderer.capabilities && renderer.capabilities.isWebGL2)) return 0;
          return (w * h > PIXEL_BUDGET) ? 0 : 2;
        }
        var MSAA = 2;
        function alloc(w, h) {
          if (rtScene) { rtScene.dispose(); rtA.dispose(); rtB.dispose(); }
          FW = w; FH = h;
          MSAA = msaaFor(w, h);
          rtScene = new THREE.WebGLRenderTarget(w, h, {
            type: HF, magFilter: THREE.LinearFilter, minFilter: THREE.LinearFilter, samples: MSAA
          });
          HW = Math.max(1, (w / BLUR_DOWN) | 0); HH = Math.max(1, (h / BLUR_DOWN) | 0);
          if (brightMat) brightMat.uniforms.uTexel.value.set(1 / w, 1 / h);
          if (compMat) compMat.uniforms.uRes.value.set(1 / w, 1 / h);
          var o = { type: HF, depthBuffer: false, magFilter: THREE.LinearFilter, minFilter: THREE.LinearFilter };
          rtA = new THREE.WebGLRenderTarget(HW, HH, o);
          rtB = new THREE.WebGLRenderTarget(HW, HH, o);
          // (Two full-screen ambient-occlusion buffers used to be allocated here. Nothing ever
          // rendered into them or sampled them — no AO pass was ever wired up — so they were
          // pure VRAM cost, reallocated on every resize. Removed.)
        }
        var brightMat = new THREE.ShaderMaterial({
          toneMapped: false, depthTest: false, depthWrite: false,
          uniforms: { tDiffuse: { value: null }, uThreshold: { value: 0.9 }, uTexel: { value: new THREE.Vector2(1 / 1024, 1 / 1024) } },
          vertexShader: VERT,
          // The bright pass writes a quarter-size target, so each output texel stands for a 4x4 block
          // of the scene. One bilinear tap only saw the middle 2x2 of it: a thin bright line fell
          // between taps one frame and on one the next, and the bloom strobed (see the tent below).
          fragmentShader: 'uniform sampler2D tDiffuse;uniform float uThreshold;uniform vec2 uTexel;varying vec2 vUv;'
            // A 9-tap tent (1-2-1 x 1-2-1, taps two texels apart, each a bilinear 2x2) over ~6x6 texels:
            // a box filter of the 4x4 block still let a thin bright feature alias as it slid across
            // block boundaries; the tent band-limits it, so the bloom input moves smoothly.
            + 'vec3 tp(vec2 o){return texture2D(tDiffuse,vUv+uTexel*o).rgb;}'
            + 'void main(){vec3 c=(tp(vec2(-2.0,-2.0))+tp(vec2(2.0,-2.0))+tp(vec2(-2.0,2.0))+tp(vec2(2.0,2.0))'
            + '+2.0*(tp(vec2(0.0,-2.0))+tp(vec2(0.0,2.0))+tp(vec2(-2.0,0.0))+tp(vec2(2.0,0.0)))+4.0*tp(vec2(0.0)))/16.0;'
            + 'float l=dot(c,vec3(0.2126,0.7152,0.0722));'
            + 'float k=smoothstep(uThreshold,uThreshold+0.8,l);gl_FragColor=vec4(c*k,1.0);}'
        });
        var blurMat = new THREE.ShaderMaterial({
          toneMapped: false, depthTest: false, depthWrite: false,
          uniforms: { tDiffuse: { value: null }, uDir: { value: new THREE.Vector2() } },
          vertexShader: VERT,
          fragmentShader: 'uniform sampler2D tDiffuse;uniform vec2 uDir;varying vec2 vUv;void main(){vec3 s=vec3(0.0);'
            + 's+=texture2D(tDiffuse,vUv+uDir*-4.0).rgb*0.051;s+=texture2D(tDiffuse,vUv+uDir*-3.0).rgb*0.090;'
            + 's+=texture2D(tDiffuse,vUv+uDir*-2.0).rgb*0.120;s+=texture2D(tDiffuse,vUv+uDir*-1.0).rgb*0.147;'
            + 's+=texture2D(tDiffuse,vUv).rgb*0.163;s+=texture2D(tDiffuse,vUv+uDir*1.0).rgb*0.147;'
            + 's+=texture2D(tDiffuse,vUv+uDir*2.0).rgb*0.120;s+=texture2D(tDiffuse,vUv+uDir*3.0).rgb*0.090;'
            + 's+=texture2D(tDiffuse,vUv+uDir*4.0).rgb*0.051;gl_FragColor=vec4(s,1.0);}'
        });
        var compMat = new THREE.ShaderMaterial({
          toneMapped: false, depthTest: false, depthWrite: false,
          uniforms: { tScene: { value: null }, tBloom: { value: null }, uStrength: { value: 0.6 }, uExposure: { value: 1.15 },
                      uRes: { value: new THREE.Vector2(1 / 1024, 1 / 1024) } },
          vertexShader: VERT,
          fragmentShader: 'uniform sampler2D tScene;uniform sampler2D tBloom;uniform float uStrength;uniform float uExposure;uniform vec2 uRes;varying vec2 vUv;'
            // Three.js ACESFilmicToneMapping, replicated exactly (incl. the /0.6
            // exposure scale) so the graded look matches the direct-render path.
            + 'vec3 rrt(vec3 v){vec3 a=v*(v+0.0245786)-0.000090537;vec3 b=v*(0.983729*v+0.4329510)+0.238081;return a/b;}'
            + 'vec3 aces(vec3 color){color*=uExposure/0.6;'
            + 'mat3 mi=mat3(0.59719,0.07600,0.02840,0.35458,0.90834,0.13383,0.04823,0.01566,0.83777);'
            + 'mat3 mo=mat3(1.60475,-0.10208,-0.00327,-0.53108,1.10813,-0.07276,-0.07367,-0.00605,1.07602);'
            + 'color=mi*color;color=rrt(color);color=mo*color;return clamp(color,0.0,1.0);}'
            + 'vec3 l2s(vec3 c){return mix(1.055*pow(max(c,0.0),vec3(0.41666))-0.055,c*12.92,step(c,vec3(0.0031308)));}'
            // FXAA (Lottes' classic, as in the three.js examples) on the tonemapped image: where the
            // four diagonal neighbours show a high-contrast edge, blend two-to-four samples ALONG it.
            // It softens the hard stair-steps on building edges, window frames and the glow lines
            // that 2x MSAA leaves, for a handful of texture reads per pixel, inside the pass that
            // already runs (no extra target).
            + 'vec3 tm(vec2 uv){return aces(texture2D(tScene,uv).rgb+texture2D(tBloom,uv).rgb*uStrength);}'
            + 'float lu(vec3 c){return dot(c,vec3(0.299,0.587,0.114));}'
            + 'void main(){vec2 px=uRes;vec3 cM=tm(vUv);'
            + 'vec3 cNW=tm(vUv+vec2(-1.0,-1.0)*px),cNE=tm(vUv+vec2(1.0,-1.0)*px),cSW=tm(vUv+vec2(-1.0,1.0)*px),cSE=tm(vUv+vec2(1.0,1.0)*px);'
            + 'float lM=lu(cM),lNW=lu(cNW),lNE=lu(cNE),lSW=lu(cSW),lSE=lu(cSE);'
            + 'float lMin=min(lM,min(min(lNW,lNE),min(lSW,lSE))),lMax=max(lM,max(max(lNW,lNE),max(lSW,lSE)));'
            + 'vec3 c=cM;'
            + 'if(lMax-lMin>max(0.0312,lMax*0.125)){'
            + 'vec2 dir=vec2(-((lNW+lNE)-(lSW+lSE)),((lNW+lSW)-(lNE+lSE)));'
            + 'float red=max((lNW+lNE+lSW+lSE)*0.03125,1.0/128.0);'
            + 'dir=clamp(dir*(1.0/(min(abs(dir.x),abs(dir.y))+red)),-8.0,8.0)*px;'
            + 'vec3 rA=0.5*(tm(vUv+dir*(1.0/3.0-0.5))+tm(vUv+dir*(2.0/3.0-0.5)));'
            + 'vec3 rB=rA*0.5+0.25*(tm(vUv-dir*0.5)+tm(vUv+dir*0.5));'
            + 'float lB=lu(rB);c=(lB<lMin||lB>lMax)?rA:rB;}'
            // A soft vignette (after the tonemap): the eye settles on the centre, where the board is.
            + 'float vg=smoothstep(0.95,0.25,length((vUv-0.5)*vec2(1.15,1.0)));'
            + 'c*=mix(0.80,1.0,vg);gl_FragColor=vec4(l2s(c),1.0);}'
        });
        /* Device pixels, not CSS pixels. The scene renders into rtScene and is only
           then composited to the canvas, so this target - not setPixelRatio - is what
           actually decides how much detail survives whenever bloom is on. */
        function bufSize() {
          var v = new THREE.Vector2();
          renderer.getDrawingBufferSize(v);
          return [Math.max(1, v.x | 0), Math.max(1, v.y | 0)];
        }
        var _b0 = bufSize();
        alloc(_b0[0], _b0[1]);
        function pass(mat, target) { quad.material = mat; renderer.setRenderTarget(target); renderer.render(qScene, qCam); }
        var bNight = 0;
        return {
          ok: true,
          // Reads the buffer itself rather than trusting the caller's CSS-pixel size,
          // and skips the realloc when nothing actually changed.
          resize: function () {
            var b = bufSize();
            if (b[0] !== FW || b[1] !== FH) alloc(b[0], b[1]);
          },
          render: function () {
            // day/night eased locally so bloom strength doesn't jump on the flip
            bNight += ((ctx.state.night ? 1 : 0) - bNight) * 0.06;
            /* Night strength: 1.85 -> 0.72 -> 0.32. At the original value every lit window
               downtown wore a halo and the bright ones fused into blobs; the city read as
               soft focus rather than as lights. What is left now is a hint of glow on the
               genuinely bright things - it is doing the job bloom is actually for, which
               is suggesting that a light is brighter than the screen can show, rather than
               smearing everything that happens to be lit. The day figure is untouched. */
            compMat.uniforms.uStrength.value = 0.1 + 0.32 * bNight;
            var pT = renderer.toneMapping; renderer.toneMapping = THREE.NoToneMapping;
            renderer.setRenderTarget(rtScene); renderer.render(scene, ctx.camera);   // linear HDR (autoclears)
            renderer.toneMapping = pT;
            brightMat.uniforms.tDiffuse.value = rtScene.texture; pass(brightMat, rtA);
            for (var k = 0; k < 4; k++) {                             // more, wider blur = a soft real glow
              // The step is in blur-target pixels and the target is BLUR_DOWN-th size, so
              // scaling by it holds the glow at one width whatever resolution it runs at.
              var sp = (1.6 + k * 0.9) * (2 / BLUR_DOWN);
              blurMat.uniforms.tDiffuse.value = rtA.texture; blurMat.uniforms.uDir.value.set(sp / HW, 0); pass(blurMat, rtB);
              blurMat.uniforms.tDiffuse.value = rtB.texture; blurMat.uniforms.uDir.value.set(0, sp / HH); pass(blurMat, rtA);
            }
            compMat.uniforms.tScene.value = rtScene.texture; compMat.uniforms.tBloom.value = rtA.texture;
            pass(compMat, null);
          }
        };
      } catch (e) { console.error('bloom setup failed — plain render', e); return { ok: false }; }
    })();
    // Bloom is OFF by default: this headless pane can't verify a post-process
    // Bloom is always on (the toggle was removed).
    var bloomOn = true;

    // Cached poll of the page's day/night phase and the --dread CSS variable.
    // The sky (and every subsystem) lerps toward these, so a 12-frame cadence
    // is invisible while saving the getComputedStyle cost per frame.
    var frame = 0;
    function poll() {
      ctx.state.night = document.body.classList.contains('night') ? 1 : 0;
      var d = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--dread'));
      ctx.state.dread = isNaN(d) ? 0 : Math.max(0, Math.min(1, d));
    }
    poll();

    var t = 0, shown = false, lastW = -1, lastH = -1, errs = 0, dead = false;
    var dtAvg = 0;   // low-pass of the frame delta; see step()
    var __frames = 0;
    self.__frameCount = function () { return __frames; };
    function step(dt) {
      __frames++;
      if (!(dt > 0) || dt > 0.25) dt = 0.016;
      /* The animation clock advances on a SMOOTHED delta, not the raw one.

         Producing a frame on time and having it shown on time are different things. The
         worker's own loop is steady - measured p50 5.6ms of work against a 16.67ms budget,
         one frame over budget in six hundred - but the compositor does not always present
         on every vsync, so the deltas arriving here alternate 16.7 / 33.3 / 16.7. Feeding
         those straight into the orbit is CORRECT in real time and still looks bad: the
         camera lurches by double the angle on the long frames. Uneven positions, evenly
         shown, are judder just the same.

         A one-pole filter fixes the appearance without lying about the clock. Its output
         converges on the true mean delta, so the rotation keeps real time over any window
         longer than a few frames and never drifts - it just refuses to hand the camera a
         step twice the size of the last one. The coefficient is deliberately loose enough
         to follow a genuine rate change (a drop to a settled 30fps is tracked within a few
         frames) and tight enough to absorb single-frame jitter, which is all this is.

         Everything downstream shares it - orbit, traffic, clouds, sky - because a mixed
         clock would just move the stutter from one to another. */
      if (!(dtAvg > 0)) dtAvg = dt;
      dtAvg += (dt - dtAvg) * 0.12;
      dt = dtAvg;
      t += dt;
      if ((frame++ % 12) === 0) poll();
      if (lastW !== innerWidth || lastH !== innerHeight) {
        lastW = innerWidth; lastH = innerHeight;
        ctx.width = lastW; ctx.height = lastH;
        renderer.setSize(lastW || 1, lastH || 1);
        if (bloom && bloom.ok) bloom.resize();   // after setSize, so the buffer is current
      }
      ctx.updateCamera(t);
      for (var i = 0; i < ctx.updates.length; i++) ctx.updates[i](t, dt);
      sky.update(dt, ctx.state);
      if (bloom && bloom.ok && bloomOn) { bloom.render(); }
      else { renderer.setRenderTarget(null); renderer.render(scene, ctx.camera); }
      if (!shown && !__present) { shown = true; canvas.classList.add('on'); }
    }

    // Cap the backdrop at ~15fps. The 2D game board (tokens, bubbles, streaming
    // text) shares this main thread, and every backdrop frame blocks it briefly —
    // so the fewer backdrop frames per second, the more the board stays smooth.
    // It's a slow-orbiting background (a full turn takes ~160s), so 15fps reads
    // fine; the priority is a buttery-smooth foreground. (Rendering already pauses
    // entirely when the tab is hidden.)
    // BACKDROP_FPS is the one safe GPU lever left: cost scales linearly with it, and unlike
    // render scale it cannot affect framing, centering or sharpness. The orbit takes ~160s per
    // revolution, so even single-digit rates read as smooth motion. Measured: the cap holds
    // (15 -> 15.1fps actual), so this number is real, not aspirational.
    // Measured at 1920x1080: ~14.7 ms of GPU per frame, so 60fps kept the GPU ~88% busy and the
    // board lagged. The rate is the Storyteller's choice (settings panel; 0 = paused on the last
    // frame), default 30: the orbit is slow enough that it looks the same at half the cost.
    var BACKDROP_FPS = __env.fps;
    var last = 0, lastFrame = 0, FRAME_MS = 1000 / Math.max(1, BACKDROP_FPS);
    self.__setBackdropFps = function (n) {
      BACKDROP_FPS = Math.max(0, +n || 0); FRAME_MS = 1000 / Math.max(1, BACKDROP_FPS); last = 0;
    };
    // The buffered loop (see BUFFERED BACKDROP): keep AHEAD frames rendered, stamped with their
    // simulation time; every tick, show the newest one that is due on the real clock. Production
    // runs at fixed steps of 1/fps, up to two frames a tick while the queue refills. If it ever
    // falls behind the display clock it jumps ahead in one step rather than drifting later.
    var AHEAD = 3, queue = [], prodClock = 0, dispClock = 0, presented = 0, lastErr = null;
    self.__bufState = function () {
      return { buffered: !!__present, queue: queue.length, prodClock: +prodClock.toFixed(3), dispClock: +dispClock.toFixed(3),
               presented: presented, shown: shown, dead: dead, errs: errs, lastErr: lastErr, fps: BACKDROP_FPS };
    };
    function bufferedTick(ts) {
      var dtReal = last ? Math.min(0.25, (ts - last) / 1000) : 0;
      last = ts;
      dispClock += dtReal;
      var due = null;
      while (queue.length && queue[0].t <= dispClock + 1e-4) { if (due) due.bmp.close(); due = queue.shift(); }
      if (due) {
        __present.transferFromImageBitmap(due.bmp); presented++;
        if (!shown) { shown = true; canvas.classList.add('on'); }
      }
      var fdt = 1 / Math.max(1, BACKDROP_FPS);
      for (var k = 0; k < 2 && queue.length < AHEAD; k++) {
        var stepDt = fdt;
        if (prodClock + fdt < dispClock) stepDt = dispClock - prodClock + fdt;   // fell behind: catch up
        prodClock += stepDt;
        step(stepDt);
        queue.push({ t: prodClock, bmp: __renderCanvas.transferToImageBitmap() });
        if (BACKDROP_FPS <= 0) break;                    // paused: one frame is all it needs
      }
    }
    (function tick(ts) {
      requestAnimationFrame(tick);
      // Paused still draws the first frame, so the city is there, just still.
      if (dead || document.hidden || (BACKDROP_FPS <= 0 && shown)) { last = 0; return; }
      if (__present) {
        try { bufferedTick(ts); errs = 0; }
        catch (e) {
          errs += 1; lastErr = String((e && e.stack) || e).slice(0, 400);
          if (errs >= 5) { dead = true; console.error('city: 5 consecutive frame failures — backdrop stopped, board unaffected', e); }
        }
        return;
      }
      if (ts - lastFrame < FRAME_MS - 4) return;         // frame-rate cap
      lastFrame = ts;
      var dt = last ? (ts - last) / 1000 : 0.016;
      last = ts;
      try {
        step(dt);
        errs = 0;
      } catch (e) {
        errs += 1;
        if (errs >= 5) {
          dead = true;
          console.error('city: 5 consecutive frame failures — backdrop stopped, board unaffected', e);
        }
      }
    })(0);

    try {
      window.__city = {
        renderer: renderer, scene: scene, ctx: ctx, bloom: bloom,
        get camera() { return ctx.camera; },
        get bloomOn() { return bloomOn; },
        setBloom: function (v) { bloomOn = !!v && bloom && bloom.ok; try { localStorage.setItem('botc.bloom', bloomOn ? '1' : '0'); } catch (e) {} return bloomOn; },
        step: function (dt) { step(dt || 0.016); }   // harness: render even while hidden
      };
    } catch (e) { /* debug handle is best-effort */ }
  } catch (e) {
    console.error('city init failed — backdrop disabled, board unaffected', e);
  }
}

// ---- message bridge to the main thread ------------------------------------
// ==========================================================================
// VICTORY FIREWORKS — real bursts over the city, not a 2D overlay.
//
// One additive THREE.Points cloud (a single draw call) simulated in world space above
// downtown, so the shells sit BEHIND the skyline, get occluded by towers as the camera
// orbits, and are picked up by the bloom pass — which is what sells them as light rather
// than sprites. Built lazily on the first trigger: a game that never ends pays nothing.
// Dead particles are simply drawn black; under additive blending black is invisible, so
// there is no per-frame compaction of the buffer.
// ==========================================================================
var FW = null;
// Saturated, SINGLE-dominant-channel colours. The old palettes carried near-white entries
// ([0.86,0.93,1.0]) and, because the points blend ADDITIVELY, overlapping sparks summed toward
// white before the bloom pass blew them out completely — the bursts read as fireworks-coloured
// snow. Keeping the off-channels near zero means even a pile-up of ten sparks stays blue/red:
// 10 x [0.1,0.35,1.0] clips to blue, not white. Peak values sit under 1.0 for the same reason.
var FW_PALETTES = {
  good: [[0.06, 0.34, 0.98], [0.02, 0.20, 0.92], [0.16, 0.48, 1.0], [0.00, 0.28, 0.80]],
  evil: [[0.98, 0.10, 0.04], [0.92, 0.04, 0.02], [1.00, 0.22, 0.06], [0.80, 0.02, 0.08]]
};
function fireworksInit() {
  if (FW || !self.__city) return FW;
  var THREE = self.THREE, ctx = self.__city.ctx, MAX = 9000;    // headroom for ~5k live sparks
  var geo = new THREE.BufferGeometry();
  var pos = new Float32Array(MAX * 3), col = new Float32Array(MAX * 3);
  geo.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  geo.setAttribute('color', new THREE.BufferAttribute(col, 3));
  geo.setDrawRange(0, MAX);
  var mat = new THREE.PointsMaterial({
    size: 8, vertexColors: true, transparent: true, opacity: 0.9,
    blending: THREE.AdditiveBlending, depthWrite: false, sizeAttenuation: true, fog: false
  });
  var pts = new THREE.Points(geo, mat);
  pts.frustumCulled = false; pts.renderOrder = 5; pts.name = 'fireworks'; pts.visible = false;
  ctx.scene.add(pts);

  FW = { pts: pts, pos: pos, col: col, MAX: MAX, n: 0, on: false, pal: FW_PALETTES.good,
         parts: [], rockets: [], acc: 0 };

  ctx.updates.push(function (t, dt) {
    if (!FW.on && !FW.parts.length && !FW.rockets.length) { if (pts.visible) pts.visible = false; return; }
    if (!(dt > 0) || dt > 0.25) dt = 0.033;
    pts.visible = true;
    var i, p, k;
    // launch: a shell every ~0.55s while active
    FW.acc += dt;
    if (FW.on && FW.acc > 0.044) {         // 2.5x the one-shell-per-0.11s rate — busy, not a wall
      FW.acc = 0;
      var ang = Math.random() * Math.PI * 2, rad = 160 + Math.random() * 840;
      FW.rockets.push({
        x: Math.cos(ang) * rad, y: 30, z: Math.sin(ang) * rad,
        vy: 290 + Math.random() * 180, fuse: 0.95 + Math.random() * 0.6,
        c: FW.pal[(Math.random() * FW.pal.length) | 0]
      });
    }
    for (i = FW.rockets.length - 1; i >= 0; i--) {
      var r = FW.rockets[i];
      r.y += r.vy * dt; r.vy -= 120 * dt; r.fuse -= dt;
      if (r.fuse <= 0 || r.vy <= 20) {
        var n = 90 + ((Math.random() * 70) | 0), spd = 90 + Math.random() * 70;   // original burst size; the RATE carries the 2.5x
        for (k = 0; k < n; k++) {                       // spherical burst
          var u = Math.random() * 2 - 1, th = Math.random() * Math.PI * 2, sq = Math.sqrt(1 - u * u), s = spd * (0.55 + 0.45 * Math.random());
          FW.parts.push({ x: r.x, y: r.y, z: r.z, vx: sq * Math.cos(th) * s, vy: u * s, vz: sq * Math.sin(th) * s,
                          age: 0, life: 1.5 + Math.random() * 1.4, c: r.c });
        }
        FW.rockets.splice(i, 1);
      }
    }
    for (i = FW.parts.length - 1; i >= 0; i--) {
      p = FW.parts[i]; p.age += dt;
      if (p.age >= p.life) { FW.parts.splice(i, 1); continue; }
      var drag = 1 - 0.55 * dt;
      p.vx *= drag; p.vz *= drag; p.vy = p.vy * drag - 55 * dt;   // gravity-bent trails
      p.x += p.vx * dt; p.y += p.vy * dt; p.z += p.vz * dt;
    }
    // write the buffer: rockets first (bright heads), then sparks faded by age
    var w = 0;
    for (i = 0; i < FW.rockets.length && w < FW.MAX; i++, w++) {
      var rr = FW.rockets[i], o = w * 3;
      FW.pos[o] = rr.x; FW.pos[o + 1] = rr.y; FW.pos[o + 2] = rr.z;
      FW.col[o] = rr.c[0]; FW.col[o + 1] = rr.c[1]; FW.col[o + 2] = rr.c[2];
    }
    for (i = 0; i < FW.parts.length && w < FW.MAX; i++, w++) {
      p = FW.parts[i]; var o2 = w * 3, f = 1 - p.age / p.life; f = f * f * 0.85;
      FW.pos[o2] = p.x; FW.pos[o2 + 1] = p.y; FW.pos[o2 + 2] = p.z;
      FW.col[o2] = p.c[0] * f; FW.col[o2 + 1] = p.c[1] * f; FW.col[o2 + 2] = p.c[2] * f;
    }
    for (; w < FW.n && w < FW.MAX; w++) { var o3 = w * 3; FW.col[o3] = FW.col[o3 + 1] = FW.col[o3 + 2] = 0; }
    FW.n = Math.min(FW.MAX, FW.rockets.length + FW.parts.length);
    geo.attributes.position.needsUpdate = true;
    geo.attributes.color.needsUpdate = true;
  });
  return FW;
}

self.onmessage = function (e) {
  var d = e.data || {};
  if (d.type === 'init') {
    __canvas = d.canvas;
    __env.w = d.w; __env.h = d.h; __env.dpr = d.dpr;
    __env.night = d.night; __env.dread = d.dread; __env.boardGeo = d.boardGeo; __env.bloom = d.bloom;
    __env.future = !!d.future;   // Glass theme: build the futuristic city (see FUTURE notes below)
    if (d.fps != null) __env.fps = d.fps;
    try { __canvas.style = {}; } catch (e2) {}
    // The backdrop fades in by adding class 'on' to the canvas; forward that to the real element.
    __canvas.classList = { add: function () { self.postMessage({ type: 'shown' }); },
                           remove: function () {}, contains: function () { return false; }, toggle: function () {} };
    try { initCity3D(); }
    catch (err) { self.postMessage({ type: 'error', message: String((err && err.stack) || err) }); }
  } else if (d.type === 'env') {
    if ('w' in d) { __env.w = d.w; __env.h = d.h; __env.dpr = d.dpr; }
    if ('night' in d) __env.night = d.night;
    if ('dread' in d) __env.dread = d.dread;
    if ('boardGeo' in d) __env.boardGeo = d.boardGeo;
    if ('hidden' in d) __env.hidden = d.hidden;
  } else if (d.type === 'fps') {
    __env.fps = d.fps;
    if (self.__setBackdropFps) self.__setBackdropFps(d.fps);
  } else if (d.type === 'fireworks') {
    var fw = fireworksInit();
    if (fw) {
      fw.on = !!d.on;
      if (d.side && FW_PALETTES[d.side]) fw.pal = FW_PALETTES[d.side];
      if (!fw.on && d.clear) { fw.parts.length = 0; fw.rockets.length = 0; }
    }
    self.postMessage({ type: 'fireworks', ok: !!fw, on: fw ? fw.on : false });
  } else if (d.type === 'fwprobe') {
    var f = FW, pt = null;
    if (f) { f.pts.geometry.computeBoundingSphere(); var bs = f.pts.geometry.boundingSphere;
      pt = { on: f.on, rockets: f.rockets.length, sparks: f.parts.length, drawn: f.n,
             visible: f.pts.visible, inScene: !!f.pts.parent,
             sampleY: f.parts.length ? +f.parts[0].y.toFixed(1) : null,
             radius: bs ? +bs.radius.toFixed(1) : null }; }
    self.postMessage({ type: 'fwprobe', fw: pt });
  } else if (d.type === 'uvprobe') {
    var c = self.__city, r = c.renderer, n = 0, patched = 0, keys = [];
    c.scene.traverse(function (o) {
      var ms = o.material ? (Array.isArray(o.material) ? o.material : [o.material]) : [];
      for (var i = 0; i < ms.length; i++) { n++; if (ms[i].userData && ms[i].userData.worldUV) patched++; }
    });
    // Any program whose cache key carries our marker actually COMPILED with the injection.
    try { (r.info.programs || []).forEach(function (p) { if (String(p.cacheKey || '').indexOf('wsuv|') >= 0) keys.push(p.cacheKey.slice(0, 30)); }); } catch (e) {}
    self.postMessage({ type: 'uvprobe', materials: n, worldUVMaterials: patched,
                       compiledWorldUVPrograms: keys.length, sample: keys.slice(0, 3),
                       totalPrograms: (r.info.programs || []).length });
  } else if (d.type === 'lmprobe') {
    var c = self.__city, seen = {}, n = 0, tallest = 0;
    c.scene.traverse(function (o) {
      if (o.userData && o.userData.landmark) {
        n++; seen[o.userData.landmark] = (seen[o.userData.landmark] || 0) + 1;
        var b = new self.THREE.Box3().setFromObject(o);
        if (b.max.y > tallest) tallest = b.max.y;
      }
    });
    self.postMessage({ type: 'lmprobe', placed: n, byBuilder: seen, tallestY: Math.round(tallest) });
  } else if (d.type === 'roadcheck') {
    // For every placed landmark, test its ACTUAL world bounding box against every road band.
    var c = self.__city, plan = c.ctx.plan || {}, R = plan.roads || {}, bad = [], all = [];
    c.scene.traverse(function (o) {
      if (!(o.userData && o.userData.landmark)) return;
      var b = new self.THREE.Box3().setFromObject(o);
      var hx = (b.max.x - b.min.x) / 2, hz = (b.max.z - b.min.z) / 2;
      var cx = (b.max.x + b.min.x) / 2, cz = (b.max.z + b.min.z) / 2;
      var hit = null, q, ln;
      for (q = 0; q < (R.ns || []).length && !hit; q++) {
        ln = R.ns[q];
        if (Math.abs(cx - ln.pos) < (ln.width / 2 + hx)) hit = 'NS road x=' + ln.pos.toFixed(0);
      }
      for (q = 0; q < (R.ew || []).length && !hit; q++) {
        ln = R.ew[q];
        if (Math.abs(cz - ln.pos) < (ln.width / 2 + hz)) hit = 'EW road z=' + ln.pos.toFixed(0);
      }
      var rec = { b: o.userData.landmark, cx: Math.round(cx), cz: Math.round(cz),
                  w: Math.round(hx * 2), d: Math.round(hz * 2) };
      all.push(rec);
      if (hit) { rec.hit = hit; bad.push(rec); }
    });
    self.postMessage({ type: 'roadcheck', placed: all.length, onRoad: bad.length, offenders: bad.slice(0, 8),
                       names: all.map(function (x) { return x.b; }) });
  } else if (d.type === 'bench') {
    // Time N frames with subsystems toggled off, flushing the GPU each pass (readPixels
    // blocks until the queue drains) so the numbers approximate GPU time, not queue-submit time.
    var c = self.__city, r = c.renderer, gl = r.getContext(), px = new Uint8Array(4);
    var byName = {}; c.scene.traverse(function (o) { if (o.name) byName[o.name] = o; });
    function flush() { r.setRenderTarget(null); gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px); }
    function timeit(n) { c.step(0.016); flush(); var t = performance.now();
                         for (var i = 0; i < n; i++) c.step(0.016); flush();
                         return +((performance.now() - t) / n).toFixed(2); }
    function vis(names, v) { for (var i = 0; i < names.length; i++) if (byName[names[i]]) byName[names[i]].visible = v; }
    var N = d.n || 30, out = {};
    out.baseline = timeit(N);
    var bloomWas = c.bloomOn; c.setBloom(false); out.no_bloom = timeit(N); c.setBloom(bloomWas);
    var sets = {
      no_cars:      ['cars','carBeams'],
      no_water:     ['ocean','river'],
      no_lamps:     ['lampPoles','lampHeads','wetReflections'],
      no_sprawl:    ['outskirtsSprawl'],
      no_trees:     ['forestFoliage','parkFoliage','parkTrunks'],
      no_roofstuff: ['roofAC','roofAntennas','roofTanks']
    };
    for (var k in sets) { vis(sets[k], false); out[k] = timeit(N); vis(sets[k], true); }
    out.recheck = timeit(N);
    self.postMessage({ type: 'bench', ms: out });
  } else if (d.type === 'flickerprobe') {
    // Measures strobing. Renders n real frames (the orbit advancing 1/30 s each, bloom and all),
    // reads each final frame back, sums luminance per 16x16 tile, and scores each tile by its
    // temporal SECOND difference |L[t+1] - 2L[t] + L[t-1]|: steady motion (a line sliding
    // smoothly across a tile) scores ~0, popping in and out of the raster scores high. Reported
    // as the mean over tiles and frames, relative to mean tile luminance, plus the worst decile.
    // `hide` lists object names to hide for the run, to see what a given layer contributes.
    var cF = self.__city, rF = cF.renderer, glF = rF.getContext();
    var WF = glF.drawingBufferWidth, HF = glF.drawingBufferHeight, NF = d.n || 30, TF = 16;
    var tw = (WF / TF) | 0, th = (HF / TF) | 0, bufF = new Uint8Array(WF * HF * 4), framesF = [];
    var hidden = [], bloomWasF = cF.bloomOn;
    if (d.nobloom && cF.setBloom) cF.setBloom(false);
    cF.scene.traverse(function (o) { if (o.name && (d.hide || []).indexOf(o.name) >= 0 && o.visible) { o.visible = false; hidden.push(o); } });
    for (var fi = 0; fi < NF + 2; fi++) {
      cF.step(1 / 30);
      rF.setRenderTarget(null);
      glF.readPixels(0, 0, WF, HF, glF.RGBA, glF.UNSIGNED_BYTE, bufF);
      var tl = new Float32Array(tw * th);
      for (var yy = 0; yy < th * TF; yy++) {
        var row = ((yy / TF) | 0) * tw, base = yy * WF * 4;
        for (var xx = 0; xx < tw * TF; xx++) {
          var ii = base + xx * 4;
          tl[row + ((xx / TF) | 0)] += bufF[ii] * 0.2126 + bufF[ii + 1] * 0.7152 + bufF[ii + 2] * 0.0722;
        }
      }
      if (fi >= 2) framesF.push(tl); else if (fi === 1) framesF.push(tl);   // keep from frame 1 on
    }
    hidden.forEach(function (o) { o.visible = true; });
    if (d.nobloom && cF.setBloom) cF.setBloom(bloomWasF);
    var nT = tw * th, scores = [], meanL = 0, k2, q;
    for (q = 0; q < nT; q++) meanL += framesF[0][q];
    meanL = meanL / nT + 1;
    var perTile = new Float32Array(nT);
    for (k2 = 1; k2 < framesF.length - 1; k2++)
      for (q = 0; q < nT; q++) perTile[q] += Math.abs(framesF[k2 + 1][q] - 2 * framesF[k2][q] + framesF[k2 - 1][q]);
    for (q = 0; q < nT; q++) scores.push(perTile[q] / (framesF.length - 2) / meanL);
    scores.sort(function (a, b) { return a - b; });
    var meanS = scores.reduce(function (a, b) { return a + b; }, 0) / scores.length;
    self.postMessage({ type: 'flickerprobe', mean: +(meanS * 100).toFixed(3), p90: +(scores[(scores.length * 0.9) | 0] * 100).toFixed(3),
                       p99: +(scores[(scores.length * 0.99) | 0] * 100).toFixed(3), tiles: nT, frames: framesF.length });
  } else if (d.type === 'bufprobe') {
    self.postMessage({ type: 'bufprobe', state: self.__bufState ? self.__bufState() : null });
  } else if (d.type === 'fpsprobe') {
    self.postMessage({ type: 'fpsprobe', frames: self.__frameCount ? self.__frameCount() : -1,
                       hidden: __env.hidden, now: performance.now() });
  } else if (d.type === 'memprobe') {
    // Where is the VRAM going? Walk every material on the scene, collect UNIQUE texture
    // objects, and size each one (w*h*4 bytes, x1.33 if mipmapped).
    var seen = new Set(), byKind = {}, total = 0, biggest = [];
    function note(tex, slot) {
      if (!tex || seen.has(tex)) return;
      seen.add(tex);
      var im = tex.image || {}, w = im.width || 0, h = im.height || 0;
      if (!w || !h) return;
      var bytes = w * h * 4 * (tex.generateMipmaps === false ? 1 : 1.333);
      total += bytes;
      byKind[slot] = (byKind[slot] || 0) + bytes;
      biggest.push({ slot: slot, w: w, h: h, mb: +(bytes / 1048576).toFixed(2) });
    }
    var SLOTS = ['map','emissiveMap','normalMap','roughnessMap','metalnessMap','aoMap','alphaMap','envMap','lightMap','bumpMap','displacementMap','specularMap'];
    try {
      self.__city.scene.traverse(function (o) {
        var mats = o.material ? (Array.isArray(o.material) ? o.material : [o.material]) : [];
        for (var i = 0; i < mats.length; i++)
          for (var k = 0; k < SLOTS.length; k++) note(mats[i][SLOTS[k]], SLOTS[k]);
      });
    } catch (e) {}
    biggest.sort(function (a, b) { return b.mb - a.mb; });
    var inf = self.__city.renderer.info;
    self.postMessage({ type: 'memprobe',
      rendererGeometries: inf.memory.geometries, rendererTextures: inf.memory.textures,
      programs: inf.programs ? inf.programs.length : null,
      uniqueTexturesOnScene: seen.size, estTextureMB: +(total / 1048576).toFixed(1),
      byKindMB: Object.keys(byKind).reduce(function (a, k) { a[k] = +(byKind[k] / 1048576).toFixed(1); return a; }, {}),
      biggest: biggest.slice(0, 12) });
  } else if (d.type === 'shadowprobe') {
    var c2 = self.__city, rr2 = c2.renderer, o2 = { autoUpdate: rr2.shadowMap.autoUpdate,
      needsUpdate: rr2.shadowMap.needsUpdate, casters: {} };
    c2.scene.traverse(function (o) {
      var n = o.name || '';
      if (n === 'cars' || n === 'boats' || n === 'ocean' || n === 'lampPoles' || n === 'cityGround')
        o2.casters[n] = !!o.castShadow;
    });
    // flip night->day->render and see whether the dawn re-bake arms
    self.postMessage({ type: 'shadowprobe', probe: o2 });
  } else if (d.type === 'crownprobe') {
    // Debug hook: report the Chrysler crown's cross-section and its night emissive.
    var found = [];
    try {
      if (__env.night !== undefined) {}
      self.__city.scene.traverse(function (o) {
        if (o.isMesh && o.geometry && o.geometry.type === 'CylinderGeometry') {
          var pr = o.geometry.parameters || {};
          if (Math.abs(pr.height - 1) < 1e-6 && o.scale.y === 18) {
            found.push({ radialSegments: pr.radialSegments,
                         rotY: +(o.rotation.y).toFixed(4),
                         emissive: o.material.emissive ? o.material.emissive.getHexString() : null,
                         emissiveIntensity: +(o.material.emissiveIntensity || 0).toFixed(3) });
          }
        }
      });
    } catch (e) { found = [{ err: String(e) }]; }
    self.postMessage({ type: 'crownprobe', tiers: found.slice(0, 6), count: found.length });
  } else if (d.type === 'getlogs') {
    self.postMessage({ type: 'logs', logs: __logs, hasCity: !!self.__city });
  } else if (d.type === 'diag') {
    var o = { type: 'diag', THREE: typeof THREE, rev: (typeof THREE !== 'undefined' ? THREE.REVISION : null),
              canvasCtor: __canvas ? __canvas.constructor.name : null, hasCity: !!self.__city,
              hasRAF: (typeof requestAnimationFrame !== 'undefined') };
    try {
      var rr = new THREE.WebGLRenderer({ canvas: new OffscreenCanvas(64, 64), alpha: true, antialias: true });
      o.rendererOK = true; o.isWebGL2 = !!(rr.capabilities && rr.capabilities.isWebGL2);
      if (rr.dispose) rr.dispose();
    } catch (err) { o.rendererErr = String((err && err.stack) || err); }
    self.postMessage(o);
  } else if (d.type === 'framing') {
    var fo = { type: 'framing', err: null };
    try {
      var cty = self.__city, cx = cty && cty.ctx;
      if (cx && cx.updateCamera) cx.updateCamera(d.t);
      fo.project = (cx && cx.projectTower) ? cx.projectTower() : null;
      fo.fov = cty && cty.camera ? cty.camera.fov : null;
      fo.camPos = cty && cty.camera ? {
        x: Math.round(cty.camera.position.x * 100) / 100,
        y: Math.round(cty.camera.position.y * 100) / 100,
        z: Math.round(cty.camera.position.z * 100) / 100
      } : null;
    } catch (err) { fo.err = String((err && err.stack) || err); }
    self.postMessage(fo);
  } else if (d.type === 'stats') {
    var out = { type: 'stats', hasCity: !!self.__city, err: null };
    try {
      if (self.__city && self.__city.step) { for (var k = 0; k < (d.steps || 5); k++) self.__city.step(0.05); }
      var r = self.__city && self.__city.renderer;
      out.info = r ? { calls: r.info.render.calls, tris: r.info.render.triangles } : null;
    } catch (err) { out.err = String((err && err.stack) || err); }
    self.postMessage(out);
  }
};
self.postMessage({ type: 'ready' });
