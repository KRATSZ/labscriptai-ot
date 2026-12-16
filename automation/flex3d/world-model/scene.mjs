import * as THREE from "three";
import { OrbitControls } from "flex/orbit";

// The world-model page deliberately keeps the renderer independent from the
// page chrome.  The caller owns the labels, timeline and source controls; this
// module only owns the Three.js scene and returns projected anchor points.

const APP_SECONDS = 48;
const PIPETTE_BODY_FALLBACK = 10;
const PLATE_BODY_FALLBACK = 6;

function number(value, fallback = 0) {
  return Number.isFinite(Number(value)) ? Number(value) : fallback;
}

function clamp(value, low, high) {
  return Math.max(low, Math.min(high, value));
}

function asVector(value) {
  if (value == null) return null;
  if (Array.isArray(value) && value.length >= 3) {
    return new THREE.Vector3(number(value[0]), number(value[1]), number(value[2]));
  }
  if (typeof value === "object") {
    if (Array.isArray(value.position)) return asVector(value.position);
    if (Array.isArray(value.pos)) return asVector(value.pos);
    if (Array.isArray(value.xyz)) return asVector(value.xyz);
    if (["x", "y", "z"].every((key) => Number.isFinite(Number(value[key])))) {
      return new THREE.Vector3(number(value.x), number(value.y), number(value.z));
    }
  }
  return null;
}

function firstVector(...values) {
  for (const value of values) {
    const result = asVector(value);
    if (result) return result;
  }
  return null;
}

function bodyMatrixFrom(twelve) {
  const x = Array.isArray(twelve) ? twelve : [];
  const m = new THREE.Matrix4();
  m.set(
    number(x[3], 1), number(x[4]), number(x[5]), number(x[0]),
    number(x[6]), number(x[7], 1), number(x[8]), number(x[1]),
    number(x[9]), number(x[10]), number(x[11], 1), number(x[2]),
    0, 0, 0, 1,
  );
  return m;
}

function setQuaternion(object, q) {
  if (!Array.isArray(q) || q.length < 4) return;
  // Scene JSON stores quaternions as w, x, y, z.
  object.quaternion.set(number(q[1]), number(q[2]), number(q[3]), number(q[0]));
}

function geometryFor(geom, meshes) {
  const size = Array.isArray(geom.size) ? geom.size : [0.01, 0.01, 0.01];
  if (geom.type === "box") {
    return new THREE.BoxGeometry(Math.max(1e-5, size[0] * 2), Math.max(1e-5, size[1] * 2), Math.max(1e-5, size[2] * 2));
  }
  if (geom.type === "sphere") return new THREE.SphereGeometry(Math.max(1e-5, size[0]), 24, 16);
  if (geom.type === "plane") return new THREE.PlaneGeometry(Math.max(1e-5, size[0] * 2), Math.max(1e-5, size[1] * 2));
  if (geom.type === "cylinder" || geom.type === "capsule") {
    const cylinder = new THREE.CylinderGeometry(
      Math.max(1e-5, size[0]),
      Math.max(1e-5, size[0]),
      Math.max(1e-5, size[1] * 2),
      geom.type === "capsule" ? 16 : 24,
    );
    cylinder.rotateX(Math.PI / 2);
    return cylinder;
  }

  const source = meshes && meshes[geom.mesh];
  if (!source || !Array.isArray(source.positions) || !Array.isArray(source.indices)) {
    return new THREE.BoxGeometry(Math.max(1e-5, size[0] * 2), Math.max(1e-5, size[1] * 2), Math.max(1e-5, size[2] * 2));
  }
  const mesh = new THREE.BufferGeometry();
  mesh.setAttribute("position", new THREE.Float32BufferAttribute(source.positions, 3));
  if (Array.isArray(source.uv) && source.uv.length) {
    mesh.setAttribute("uv", new THREE.Float32BufferAttribute(source.uv, 2));
  }
  mesh.setIndex(source.indices);
  mesh.computeVertexNormals();
  return mesh;
}

function resolveAsset(assetUrl, file) {
  if (!file) return null;
  if (typeof assetUrl === "function") {
    try { return assetUrl(file); } catch { return null; }
  }
  if (assetUrl && typeof assetUrl === "object" && assetUrl[file]) return assetUrl[file];
  if (typeof assetUrl === "string" && assetUrl) return `${assetUrl.replace(/\/$/, "")}/${file}`;
  return `./assets/${file}`;
}

function payloadFrame(frame, home) {
  return {
    t: number(frame && frame.t),
    bodies: frame && frame.bodies ? frame.bodies : (home || {}),
    dyn: Array.isArray(frame && frame.dyn) ? frame.dyn : [],
  };
}

function poseAt(frames, home, seconds) {
  if (!frames.length) return payloadFrame({ bodies: home }, home);
  const first = payloadFrame(frames[0], home);
  const last = payloadFrame(frames[frames.length - 1], home);
  if (seconds <= first.t) return first;
  if (seconds >= last.t) return last;

  let high = 1;
  while (high < frames.length && number(frames[high].t) < seconds) high += 1;
  const a = payloadFrame(frames[high - 1], home);
  const b = payloadFrame(frames[high], home);
  const span = b.t - a.t;
  const u = span > 1e-6 ? clamp((seconds - a.t) / span, 0, 1) : 1;
  const bodies = {};
  const ids = new Set([...Object.keys(a.bodies || {}), ...Object.keys(b.bodies || {}), ...Object.keys(home || {})]);
  for (const id of ids) {
    const left = a.bodies[id] || home[id];
    const right = b.bodies[id] || left;
    if (!left) continue;
    bodies[id] = left.map((value, index) => number(value) + (number(right && right[index], number(value)) - number(value)) * u);
  }

  const dyn = [];
  const count = Math.max(a.dyn.length, b.dyn.length);
  for (let index = 0; index < count; index += 1) {
    const left = a.dyn[index] || b.dyn[index];
    const right = b.dyn[index] || left;
    if (!left) { dyn.push([]); continue; }
    const pack = left.map((value, offset) => number(value) + (number(right && right[offset], number(value)) - number(value)) * u);
    if (left.length >= 14 && right && right.length >= 14) {
      const rotation = new THREE.Quaternion(number(left[11]), number(left[12]), number(left[13]), number(left[10]));
      rotation.slerp(new THREE.Quaternion(number(right[11]), number(right[12]), number(right[13]), number(right[10])), u);
      pack.splice(10, 4, rotation.w, rotation.x, rotation.y, rotation.z);
    }
    dyn.push(pack);
  }
  return { t: seconds, bodies, dyn };
}

function normalizeMetaPosition(meta, key) {
  if (!meta || typeof meta !== "object") return null;
  const discrepancy = meta.discrepancy && typeof meta.discrepancy === "object" ? meta.discrepancy : {};
  const slots = meta.slotCenters || meta.slots || meta.slotMap || {};
  const candidate = firstVector(
    meta[`${key}Position`],
    meta[`${key}World`],
    meta[key],
    discrepancy[`${key}Position`],
    discrepancy[`${key}World`],
    discrepancy[key],
    slots[key],
  );
  return candidate;
}

function slotWorldPosition(meta, slot) {
  if (!meta || !slot) return null;
  const table = meta.deck && meta.deck.slot_centers;
  const item = table && table[slot];
  return firstVector(item && item.center_world_m, item && item.centerWorld, item && item.position);
}

function projectedPoint(world, camera, stage) {
  if (!world) return { x: 0, y: 0, visible: false };
  const point = world.clone().project(camera);
  const width = stage.clientWidth || stage.offsetWidth || 1;
  const height = stage.clientHeight || stage.offsetHeight || 1;
  return {
    x: (point.x + 1) * 0.5 * width,
    y: (1 - point.y) * 0.5 * height,
    visible: point.z >= -1 && point.z <= 1 && point.x >= -1.1 && point.x <= 1.1 && point.y >= -1.1 && point.y <= 1.1,
  };
}

function cameraPose(value, fallback) {
  const source = value && Array.isArray(value.position) && Array.isArray(value.target) ? value : fallback;
  return {
    position: firstVector(source && source.position, fallback.position) || new THREE.Vector3(0.7, -1, 0.7),
    target: firstVector(source && source.target, fallback.target) || new THREE.Vector3(0, 0, 0),
    fov: number(source && source.fov, number(fallback.fov, 38)),
  };
}

function orbitPose(pose, orbit) {
  if (orbit == null) return pose;
  const angle = typeof orbit === "number" ? orbit : number(orbit.azimuth, 0);
  const elevation = typeof orbit === "object" ? number(orbit.elevation, 0) : 0;
  const distanceScale = typeof orbit === "object" ? number(orbit.distance, 1) : 1;
  const offset = pose.position.clone().sub(pose.target);
  const radius = Math.max(0.05, Math.sqrt(offset.x * offset.x + offset.y * offset.y) * distanceScale);
  const z = offset.z * distanceScale;
  const baseAngle = Math.atan2(offset.y, offset.x) + angle;
  const position = pose.target.clone().add(new THREE.Vector3(Math.cos(baseAngle) * radius, Math.sin(baseAngle) * radius, z + elevation));
  return { ...pose, position };
}

function drawFeedPixels(canvas, pixels, width, height) {
  if (!canvas || !pixels || !width || !height) return;
  const context = canvas.getContext && canvas.getContext("2d");
  if (!context) return;
  if (canvas.width !== width) canvas.width = width;
  if (canvas.height !== height) canvas.height = height;
  const image = context.createImageData(width, height);
  // WebGL readback starts at the bottom-left; a canvas starts at the top-left.
  for (let row = 0; row < height; row += 1) {
    const from = (height - row - 1) * width * 4;
    image.data.set(pixels.subarray(from, from + width * 4), row * width * 4);
  }
  context.putImageData(image, 0, 0);
}

export async function createWorldScene({ stage, payload, meta = {}, assetUrl, feeds = {} } = {}) {
  if (!stage) throw new Error("createWorldScene requires a stage element");
  if (!payload || !Array.isArray(payload.geoms)) throw new Error("createWorldScene requires a Flex scene payload");

  const frames = Array.isArray(payload.frames) ? payload.frames : [];
  const home = payload.home || {};
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0x0d1519);

  const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true, powerPreference: "high-performance" });
  renderer.setPixelRatio(Math.min(globalThis.devicePixelRatio || 1, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  if ("outputColorSpace" in renderer) renderer.outputColorSpace = THREE.SRGBColorSpace;
  if ("toneMapping" in renderer) renderer.toneMapping = THREE.ACESFilmicToneMapping;
  if ("toneMappingExposure" in renderer) renderer.toneMappingExposure = 1.0;
  stage.appendChild(renderer.domElement);

  const fallbackTarget = new THREE.Vector3(0, 0, 0.16);
  const fallbackPose = {
    position: new THREE.Vector3(0.72, -0.94, 0.68),
    target: fallbackTarget.clone(),
    fov: 38,
  };
  const machinePose = cameraPose(payload.cameras && payload.cameras.machine || payload.camera, fallbackPose);
  const deckPose = cameraPose(payload.cameras && payload.cameras.deck, machinePose);
  const camera = new THREE.PerspectiveCamera(machinePose.fov, 1, 0.005, 30);
  camera.up.set(0, 0, 1);
  camera.position.copy(machinePose.position);
  camera.lookAt(machinePose.target);

  const controls = new OrbitControls(camera, renderer.domElement);
  controls.target.copy(machinePose.target);
  controls.enableDamping = true;
  controls.dampingFactor = 0.08;
  controls.minDistance = 0.08;
  controls.maxDistance = 4;
  controls.maxPolarAngle = Math.PI * 0.49;

  scene.add(new THREE.HemisphereLight(0xe8f5ff, 0x172026, 0.95));
  scene.add(new THREE.AmbientLight(0xffffff, 0.42));
  const keyLight = new THREE.DirectionalLight(0xfff4df, 2.05);
  keyLight.position.set(0.55, -0.8, 1.7);
  keyLight.castShadow = true;
  keyLight.shadow.mapSize.set(2048, 2048);
  Object.assign(keyLight.shadow.camera, { left: -1.2, right: 1.2, top: 1.2, bottom: -1.2, near: 0.05, far: 5 });
  keyLight.shadow.bias = -0.00015;
  keyLight.shadow.normalBias = 0.0008;
  scene.add(keyLight);
  const fillLight = new THREE.DirectionalLight(0x9cc9ff, 0.62);
  fillLight.position.set(-1.1, 0.7, 0.9);
  scene.add(fillLight);

  const bodyGroups = new Map();
  for (const [id, transform] of Object.entries(home)) {
    const holder = new THREE.Group();
    holder.name = `body-${id}`;
    holder.matrixAutoUpdate = false;
    holder.matrix.copy(bodyMatrixFrom(transform));
    holder.userData.bodyId = Number(id);
    bodyGroups.set(Number(id), holder);
    scene.add(holder);
  }

  const textures = new Map();
  const textureLoader = new THREE.TextureLoader();
  for (const [index, item] of (payload.textures || []).entries()) {
    const file = item && item.file;
    if (!file) continue;
    const source = resolveAsset(assetUrl || meta.textures || meta.assets, file);
    if (!source) continue;
    const texture = textureLoader.load(source);
    texture.colorSpace = THREE.SRGBColorSpace;
    // Keep the same orientation as the original Flex 3D viewer.  The
    // browser texture default (flipY=true) is intentional here; forcing false
    // mirrors the screen/deck labels in the generated world model.
    if (file !== "deck.png") {
      texture.wrapT = THREE.RepeatWrapping;
      texture.repeat.y = -1;
      texture.offset.y = 1;
    }
    textures.set(index, texture);
  }

  const dynamicIndex = new Map((payload.dynamic || []).map((gid, index) => [gid, index]));
  const dynamicObjects = [];
  const disposableGeometries = [];
  const disposableMaterials = [];
  let objectBounds = new THREE.Box3();
  for (const geom of payload.geoms) {
    const holder = bodyGroups.get(Number(geom.body));
    const alpha = number(geom.rgba && geom.rgba[3], 1);
    if (!holder || (alpha <= 0.01 && !dynamicIndex.has(geom.gid))) continue;
    const material = new THREE.MeshStandardMaterial({
      color: new THREE.Color(number(geom.rgba && geom.rgba[0], 0.7), number(geom.rgba && geom.rgba[1], 0.7), number(geom.rgba && geom.rgba[2], 0.7)),
      map: geom.tex == null ? null : textures.get(geom.tex) || null,
      emissive: number(geom.emission) > 0.05 ? new THREE.Color(0xffffff) : new THREE.Color(0x000000),
      emissiveMap: number(geom.emission) > 0.05 ? textures.get(geom.tex) || null : null,
      emissiveIntensity: number(geom.emission),
      opacity: alpha,
      transparent: alpha < 0.99,
      depthWrite: alpha > 0.9,
      roughness: geom.roughness == null ? (alpha < 0.5 ? 0.08 : 0.52) : number(geom.roughness),
      metalness: geom.metalness == null ? 0.04 : number(geom.metalness),
      side: THREE.DoubleSide,
    });
    const meshGeometry = geometryFor(geom, payload.meshes || []);
    const mesh = new THREE.Mesh(meshGeometry, material);
    disposableGeometries.push(meshGeometry);
    disposableMaterials.push(material);
    mesh.name = `geom-${geom.gid}`;
    mesh.position.set(...(Array.isArray(geom.pos) ? geom.pos : [0, 0, 0]));
    setQuaternion(mesh, geom.quat);
    mesh.userData.kind = geom.type;
    mesh.userData.base = Array.isArray(geom.size) ? geom.size.slice() : [1, 1, 1];
    mesh.userData.sceneGroup = Number(geom.group || 0);
    mesh.userData.gid = geom.gid;
    mesh.castShadow = alpha > 0.95 && mesh.userData.sceneGroup === 0;
    mesh.receiveShadow = alpha > 0.9;
    if (mesh.userData.sceneGroup === 0 && geom.type === "box" && alpha > 0.95) {
      const edgeMaterial = new THREE.LineBasicMaterial({ color: 0x1f2b31, transparent: true, opacity: 0.13 });
      const edges = new THREE.LineSegments(new THREE.EdgesGeometry(meshGeometry, 35), edgeMaterial);
      edges.userData.worldSceneAuxiliary = true;
      mesh.add(edges);
      disposableGeometries.push(edges.geometry);
      disposableMaterials.push(edgeMaterial);
    }
    holder.add(mesh);
    if (dynamicIndex.has(geom.gid)) dynamicObjects[dynamicIndex.get(geom.gid)] = mesh;
  }

  scene.updateMatrixWorld(true);
  scene.traverse((object) => {
    if (object.isMesh && object.userData.sceneGroup !== undefined && object.userData.sceneGroup > 2) object.visible = false;
    if (object.isMesh && !object.userData.worldSceneAuxiliary) objectBounds.expandByObject(object);
  });
  const boundsCenter = objectBounds.isEmpty() ? fallbackTarget.clone() : objectBounds.getCenter(new THREE.Vector3());
  const boundsSize = objectBounds.isEmpty() ? new THREE.Vector3(0.8, 0.8, 0.8) : objectBounds.getSize(new THREE.Vector3());
  const boundsRadius = Math.max(boundsSize.length() * 0.5, 0.25);

  // A restrained matte bench makes the exported Flex geometry feel grounded
  // without hiding the deck.  It is intentionally not part of the observed
  // body state and can therefore never be mistaken for robot truth.
  const benchGeometry = new THREE.PlaneGeometry(Math.max(2.2, boundsSize.x * 3), Math.max(2.2, boundsSize.y * 3));
  const benchMaterial = new THREE.MeshStandardMaterial({ color: 0x344349, roughness: 0.86, metalness: 0.02 });
  const bench = new THREE.Mesh(benchGeometry, benchMaterial);
  bench.name = "world-model-bench";
  bench.position.set(boundsCenter.x, boundsCenter.y, Math.min(-0.17, objectBounds.min.z - 0.012));
  bench.receiveShadow = true;
  scene.add(bench);
  disposableGeometries.push(benchGeometry);
  disposableMaterials.push(benchMaterial);

  // export_scene.py uses the explicit metadata aliases below.  Keep the
  // shorter names as overrides so a caller can provide another scene layout.
  const semanticFocus = meta.semantic_focus && typeof meta.semantic_focus === "object" ? meta.semantic_focus : {};
  const pipetteBodyId = number(meta.pipetteBodyId, number(meta.pipette_moving_body_id, number(semanticFocus.pipette && semanticFocus.pipette.body_id, PIPETTE_BODY_FALLBACK)));
  const routeMaterial = new THREE.MeshBasicMaterial({ color: 0x4fc9ff, transparent: true, opacity: 0.84, depthTest: false });
  const routeGroup = new THREE.Group();
  routeGroup.name = "planned-route";
  routeGroup.renderOrder = 20;
  routeGroup.frustumCulled = false;
  scene.add(routeGroup);
  disposableMaterials.push(routeMaterial);
  let routeTube = null;
  let routeArrow = null;
  let routeSignature = "";

  const pulseGeometry = new THREE.SphereGeometry(0.013, 16, 10);
  const pulseMaterial = new THREE.MeshBasicMaterial({ color: 0x77e2ff, transparent: true, opacity: 0.92, depthTest: false });
  const pulse = new THREE.Mesh(pulseGeometry, pulseMaterial);
  pulse.name = "planned-route-pulse";
  pulse.renderOrder = 21;
  scene.add(pulse);
  disposableGeometries.push(pulseGeometry);
  disposableMaterials.push(pulseMaterial);

  const deckSlotSize = meta.deck && Array.isArray(meta.deck.slot_size_mm)
    ? new THREE.Vector3(number(meta.deck.slot_size_mm[0]) / 1000, number(meta.deck.slot_size_mm[1]) / 1000, 0.008)
    : null;
  const markerSize = firstVector(meta.markerSize, meta.discrepancy && meta.discrepancy.markerSize) || deckSlotSize || new THREE.Vector3(0.12, 0.075, 0.008);
  function markerFor(name, color, dashed) {
    const geometry = new THREE.BoxGeometry(markerSize.x, markerSize.y, markerSize.z);
    const edges = new THREE.EdgesGeometry(geometry);
    const material = dashed
      ? new THREE.LineDashedMaterial({ color, dashSize: 0.012, gapSize: 0.008, transparent: true, opacity: 0.98, depthTest: false })
      : new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.98, depthTest: false });
    const line = new THREE.LineSegments(edges, material);
    line.name = `${name}-marker`;
    line.renderOrder = 22;
    line.frustumCulled = false;
    if (dashed) line.computeLineDistances();
    scene.add(line);
    disposableGeometries.push(geometry, edges);
    disposableMaterials.push(material);
    line.visible = false;
    return line;
  }
  const plannedMarker = markerFor("planned", 0xffb648, true);
  const observedMarker = markerFor("observed", 0x59e5a9, false);

  const plannedSlot = meta.plannedPlateSlot || semanticFocus.planned_plate_slot;
  const observedSlot = meta.comparisonEmptySlot || semanticFocus.comparison_empty_slot;
  const explicitPlanned = normalizeMetaPosition(meta, "planned") || slotWorldPosition(meta, plannedSlot);
  const explicitObserved = normalizeMetaPosition(meta, "observed") || slotWorldPosition(meta, observedSlot);
  const inferredObservedOffset = explicitObserved && explicitPlanned ? explicitObserved.clone().sub(explicitPlanned) : null;
  const observedOffset = firstVector(meta.observedOffset, meta.discrepancy && meta.discrepancy.observedOffset)
    || inferredObservedOffset
    || new THREE.Vector3(0.115, 0.012, 0);
  const bodyShiftIds = [];
  const explicitObservedBody = meta.observedBodyId ?? (meta.discrepancy && meta.discrepancy.observedBodyId);
  const inferredObservedBody = semanticFocus.plate && semanticFocus.plate.body_id;
  const shiftObservedMesh = meta.shiftObservedMesh !== false && explicitObserved && explicitPlanned && inferredObservedBody != null;
  if (explicitObservedBody != null) bodyShiftIds.push(Number(explicitObservedBody));
  else if (shiftObservedMesh) bodyShiftIds.push(Number(inferredObservedBody));
  const bodyBases = new Map();
  for (const id of bodyShiftIds) {
    const group = bodyGroups.get(id);
    if (group) bodyBases.set(id, group.matrix.clone());
  }

  function platePosition() {
    if (explicitPlanned) return explicitPlanned.clone();
    const group = bodyGroups.get(number(meta.plannedBodyId, number(semanticFocus.plate && semanticFocus.plate.body_id, PLATE_BODY_FALLBACK)));
    if (group) return new THREE.Vector3().setFromMatrixPosition(group.matrixWorld);
    return boundsCenter.clone();
  }

  function setDiscrepancyGeometry(on) {
    for (const [id, base] of bodyBases) {
      const group = bodyGroups.get(id);
      if (!group) continue;
      if (on) group.matrix.copy(new THREE.Matrix4().makeTranslation(observedOffset.x, observedOffset.y, observedOffset.z).multiply(base));
      else group.matrix.copy(base);
    }
  }

  let viewMode = "overview";
  let orbit = null;
  let lastClipTime = -Infinity;
  let lastFeedClip = -Infinity;
  let disposed = false;
  let currentDiscrepancy = false;
  const feedCameras = [new THREE.PerspectiveCamera(28, 2, 0.005, 30), new THREE.PerspectiveCamera(38, 2, 0.005, 30)];
  for (const feedCamera of feedCameras) feedCamera.up.set(0, 0, 1);
  let feedTarget = null;
  const feedPixels = new Map();

  function mapAppTime(time) {
    const appTime = number(time);
    const clipDuration = frames.length ? number(frames[frames.length - 1].t) : 0;
    if (!clipDuration) return 0;
    if (appTime > APP_SECONDS + 1e-6) return clamp(appTime, 0, clipDuration);
    const freeze = meta.freezeObservation !== false;
    const freezeStart = number(meta.freezeStart, 28);
    const freezeEnd = number(meta.freezeEnd, 43);
    if (freeze && freezeEnd > freezeStart && appTime >= freezeStart && appTime <= freezeEnd) {
      return clipDuration * freezeStart / APP_SECONDS;
    }
    if (freeze && freezeEnd > freezeStart && appTime > freezeEnd) {
      const held = clipDuration * freezeStart / APP_SECONDS;
      return held + (clipDuration - held) * ((appTime - freezeEnd) / Math.max(0.001, APP_SECONDS - freezeEnd));
    }
    return clamp(appTime / APP_SECONDS * clipDuration, 0, clipDuration);
  }

  function applyFrame(frame) {
    for (const [id, group] of bodyGroups) {
      const transform = frame.bodies[String(id)] || home[String(id)];
      if (transform) group.matrix.copy(bodyMatrixFrom(transform));
    }
    for (let index = 0; index < frame.dyn.length; index += 1) {
      const pack = frame.dyn[index];
      const mesh = dynamicObjects[index];
      if (!mesh || !Array.isArray(pack) || pack.length < 4) continue;
      mesh.position.set(number(pack[0]), number(pack[1]), number(pack[2]));
      if (pack.length >= 14) setQuaternion(mesh, [pack[10], pack[11], pack[12], pack[13]]);
      const alpha = pack.length > 9 ? number(pack[9], 1) : 1;
      mesh.visible = alpha > 0.02;
      const base = mesh.userData.base || [1, 1, 1];
      const ratio = (next, initial) => Math.abs(initial) > 1e-8 ? next / initial : 1;
      if (mesh.userData.kind === "box") mesh.scale.set(ratio(pack[3], base[0]), ratio(pack[4], base[1]), ratio(pack[5], base[2]));
      else if (mesh.userData.kind === "cylinder" || mesh.userData.kind === "capsule") mesh.scale.set(ratio(pack[3], base[0]), ratio(pack[3], base[0]), ratio(pack[4], base[1]));
      else if (mesh.userData.kind === "sphere") {
        const scale = ratio(pack[3], base[0]);
        mesh.scale.set(scale, scale, scale);
      }
      if (mesh.material && mesh.material.color) {
        mesh.material.color.setRGB(number(pack[6], 1), number(pack[7], 1), number(pack[8], 1));
        mesh.material.opacity = alpha;
        mesh.material.transparent = alpha < 0.99;
      }
    }
    scene.updateMatrixWorld(true);
  }

  function framePipetteXY(frame, z = 0.014) {
    const transform = frame && frame.bodies && frame.bodies[String(pipetteBodyId)];
    if (!Array.isArray(transform) || transform.length < 3) return null;
    return new THREE.Vector3(number(transform[0]), number(transform[1]), z);
  }

  function updatePlannedRoute(clipTime) {
    if (!frames.length) {
      routeGroup.visible = false;
      return;
    }
    let index = 0;
    while (index < frames.length - 1 && number(frames[index + 1].t) < clipTime) index += 1;
    const points = [];
    const current = framePipetteXY(frames[index]);
    if (current) points.push(current);
    const routeZ = 0.014;
    const lastTime = clipTime + 4.2;
    const minMove = 0.012;
    let lastPoint = current;
    for (let next = index + 1; next < frames.length; next += 1) {
      if (number(frames[next].t) > lastTime && points.length >= 2) break;
      const point = framePipetteXY(frames[next], routeZ);
      if (!point) continue;
      if (!lastPoint || point.distanceTo(lastPoint) >= minMove || next === frames.length - 1) {
        points.push(point);
        lastPoint = point;
        if (points.length >= 7) break;
      }
    }
    if (points.length < 2) {
      routeGroup.visible = false;
      return;
    }
    const signature = points.map((point) => point.toArray().map((value) => value.toFixed(4)).join(",")).join(";");
    if (signature !== routeSignature) {
      routeSignature = signature;
      if (routeTube) {
        routeGroup.remove(routeTube);
        routeTube.geometry.dispose();
        routeTube = null;
      }
      if (routeArrow) {
        routeGroup.remove(routeArrow);
        routeArrow.geometry.dispose();
        routeArrow = null;
      }
      const curve = new THREE.CatmullRomCurve3(points, false, "centripetal", 0.15);
      const tubeGeometry = new THREE.TubeGeometry(curve, Math.max(16, (points.length - 1) * 10), 0.0026, 8, false);
      routeTube = new THREE.Mesh(tubeGeometry, routeMaterial);
      routeTube.renderOrder = 20;
      routeTube.frustumCulled = false;
      routeGroup.add(routeTube);
      disposableGeometries.push(tubeGeometry);

      const previous = points[points.length - 2];
      const last = points[points.length - 1];
      const direction = last.clone().sub(previous).normalize();
      const arrowGeometry = new THREE.ConeGeometry(0.0105, 0.037, 8);
      routeArrow = new THREE.Mesh(arrowGeometry, routeMaterial);
      routeArrow.position.copy(last);
      routeArrow.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), direction);
      routeArrow.renderOrder = 21;
      routeArrow.frustumCulled = false;
      routeGroup.add(routeArrow);
      disposableGeometries.push(arrowGeometry);
    }
    routeGroup.visible = !currentDiscrepancy;
  }

  function followPose() {
    const group = bodyGroups.get(pipetteBodyId);
    const pipette = group ? new THREE.Vector3().setFromMatrixPosition(group.matrixWorld) : boundsCenter.clone();
    const tip = pipette.clone().add(new THREE.Vector3(0, -0.032, 0.095));
    return {
      // The front screen is at negative Y.  Stay above/behind the moving
      // pipette so the follow shot sees the tip and deck rather than the
      // inside of the shell.
      position: tip.clone().add(new THREE.Vector3(0.36, 0.42, 0.15)),
      target: tip.clone().add(new THREE.Vector3(-0.03, -0.06, -0.05)),
      fov: 34,
    };
  }

  function poseFor(mode) {
    if (mode === "top") return deckPose;
    if (mode === "follow") return followPose();
    return machinePose;
  }

  function applyCamera(mode, requestedOrbit) {
    const pose = orbitPose(poseFor(mode), requestedOrbit);
    camera.position.copy(pose.position);
    camera.fov = pose.fov;
    camera.near = 0.005;
    camera.far = Math.max(8, boundsRadius * 18);
    controls.target.copy(pose.target);
    camera.lookAt(pose.target);
    camera.updateProjectionMatrix();
  }

  function setShellVisibility(mode) {
    // Group 1 is the opaque shell/frame and group 2 is the transparent window
    // set in the exported Flex scene.  The hero view keeps the complete robot;
    // deck/top and follow views are cutaway views so the working area remains
    // legible instead of being hidden behind the front touchscreen.
    const showShell = mode === "overview";
    scene.traverse((object) => {
      if (!object.isMesh || object.userData.sceneGroup === undefined) return;
      if (object.userData.sceneGroup === 1 || object.userData.sceneGroup === 2) object.visible = showShell;
    });
  }

  function setView(mode = "overview", requestedOrbit = null) {
    viewMode = ["overview", "follow", "top"].includes(mode) ? mode : "overview";
    if (requestedOrbit !== undefined) orbit = requestedOrbit;
    setShellVisibility(viewMode);
    applyCamera(viewMode, orbit);
    controls.update();
  }

  function resize() {
    if (disposed) return;
    const width = Math.max(1, stage.clientWidth || stage.offsetWidth || 800);
    const height = Math.max(1, stage.clientHeight || stage.offsetHeight || 600);
    renderer.setSize(width, height, false);
    camera.aspect = width / height;
    camera.updateProjectionMatrix();
  }

  function renderFeedViews(clipTime) {
    const canvases = [feeds.A, feeds.B];
    if (!canvases.some(Boolean)) return;
    // Evidence feeds represent fixed physical cameras and keep the complete
    // enclosure even when the main canvas is in a cutaway follow view.
    setShellVisibility("overview");
    const widths = canvases.map((canvas) => canvas && Math.max(1, canvas.width || 320));
    const heights = canvases.map((canvas) => canvas && Math.max(1, canvas.height || 160));
    const width = Math.max(...widths.filter(Boolean), 320);
    const height = Math.max(...heights.filter(Boolean), 160);
    if (!feedTarget || feedTarget.width !== width || feedTarget.height !== height) {
      if (feedTarget) feedTarget.dispose();
      feedTarget = new THREE.WebGLRenderTarget(width, height, { depthBuffer: true, stencilBuffer: false });
      feedTarget.texture.colorSpace = THREE.SRGBColorSpace;
    }
    const pixels = new Uint8Array(width * height * 4);
    const feedPoses = [deckPose, machinePose];
    for (let index = 0; index < canvases.length; index += 1) {
      const canvas = canvases[index];
      if (!canvas) continue;
      const pose = feedPoses[index];
      feedCameras[index].aspect = width / height;
      feedCameras[index].position.copy(pose.position);
      feedCameras[index].fov = pose.fov;
      feedCameras[index].lookAt(pose.target);
      feedCameras[index].updateProjectionMatrix();
      renderer.setRenderTarget(feedTarget);
      renderer.clear();
      renderer.render(scene, feedCameras[index]);
      renderer.readRenderTargetPixels(feedTarget, 0, 0, width, height, pixels);
      drawFeedPixels(canvas, pixels, width, height);
    }
    renderer.setRenderTarget(null);
    setShellVisibility(viewMode);
    lastFeedClip = clipTime;
  }

  function markerPositions() {
    const planned = platePosition().add(new THREE.Vector3(0, 0, 0.009));
    const observed = (explicitObserved ? explicitObserved.clone() : planned.clone().add(observedOffset)).add(new THREE.Vector3(0, 0, 0.009));
    return { planned, observed };
  }

  function projectSlot(slot) {
    const point = slotWorldPosition(meta, slot);
    return projectedPoint(point?.add(new THREE.Vector3(0, 0, 0.025)), camera, stage);
  }

  function render({ time = 0, discrepancy = false, showMarkers = discrepancy, showFeeds = true, forceFeeds = false, orbit: requestedOrbit } = {}) {
    if (disposed) return { planned: { x: 0, y: 0, visible: false }, observed: { x: 0, y: 0, visible: false } };
    if (requestedOrbit !== undefined) orbit = requestedOrbit;
    const clipTime = mapAppTime(time);
    const frame = poseAt(frames, home, clipTime);
    applyFrame(frame);
    currentDiscrepancy = Boolean(discrepancy);
    setDiscrepancyGeometry(currentDiscrepancy);
    updatePlannedRoute(clipTime);
    const routeBody = bodyGroups.get(pipetteBodyId);
    if (routeBody) pulse.position.copy(new THREE.Vector3().setFromMatrixPosition(routeBody.matrixWorld)).add(new THREE.Vector3(0, 0, 0.014));
    const marker = markerPositions();
    plannedMarker.position.copy(marker.planned);
    observedMarker.position.copy(marker.observed);
    plannedMarker.visible = currentDiscrepancy && showMarkers;
    observedMarker.visible = currentDiscrepancy && showMarkers;
    if (viewMode === "follow") applyCamera(viewMode, orbit);
    controls.update();
    camera.updateMatrixWorld(true);
    renderer.render(scene, camera);
    if (showFeeds && (forceFeeds || Math.abs(clipTime - lastFeedClip) > 0.08)) renderFeedViews(clipTime);
    lastClipTime = clipTime;
    return {
      planned: projectedPoint(marker.planned, camera, stage),
      observed: projectedPoint(marker.observed, camera, stage),
    };
  }

  const depthMaterial = new THREE.ShaderMaterial({
    uniforms: { nearMeters: { value: 0.18 }, farMeters: { value: 1.35 } },
    vertexShader: `
      varying float viewDepth;
      void main() {
        vec4 viewPosition = modelViewMatrix * vec4(position, 1.0);
        viewDepth = -viewPosition.z;
        gl_Position = projectionMatrix * viewPosition;
      }
    `,
    fragmentShader: `
      varying float viewDepth;
      uniform float nearMeters;
      uniform float farMeters;
      void main() {
        float shade = 1.0 - clamp((viewDepth - nearMeters) / (farMeters - nearMeters), 0.0, 1.0);
        gl_FragColor = vec4(vec3(shade), 1.0);
      }
    `,
    side: THREE.DoubleSide,
  });

  function captureConditioning({ nearMeters = 0.18, farMeters = 1.35 } = {}) {
    if (!(nearMeters >= 0 && farMeters > nearMeters)) throw new RangeError('Invalid depth range');
    const overlays = [plannedMarker, observedMarker, routeGroup, pulse];
    const visibility = overlays.map(object => object.visible);
    const previousBackground = scene.background;
    const previousOverride = scene.overrideMaterial;
    try {
      overlays.forEach(object => { object.visible = false; });
      renderer.render(scene, camera);
      const rgb = renderer.domElement.toDataURL('image/png');
      depthMaterial.uniforms.nearMeters.value = nearMeters;
      depthMaterial.uniforms.farMeters.value = farMeters;
      scene.background = new THREE.Color(0);
      scene.overrideMaterial = depthMaterial;
      renderer.render(scene, camera);
      return { rgb, depth: renderer.domElement.toDataURL('image/png') };
    } finally {
      scene.background = previousBackground;
      scene.overrideMaterial = previousOverride;
      overlays.forEach((object, index) => { object.visible = visibility[index]; });
      renderer.render(scene, camera);
    }
  }

  function captureRenderPose(time) {
    const clipTime = mapAppTime(time);
    applyFrame(poseAt(frames, home, clipTime));
    const pipette = bodyGroups.get(pipetteBodyId);
    const origin = pipette ? new THREE.Vector3().setFromMatrixPosition(pipette.matrixWorld) : boundsCenter.clone();
    return {
      time: clipTime,
      cameraPosition: origin.clone().add(new THREE.Vector3(0.229, 0.258, 0.245)).toArray(),
      cameraTarget: origin.clone().add(new THREE.Vector3(-0.016, -0.053, 0.031)).toArray(),
      fov: 49,
      bodies: [...bodyGroups].map(([id, object]) => [id, object.matrixWorld.toArray()]),
      dynamic: dynamicObjects.flatMap(object => object ? [{
        id: object.userData.gid, visible: object.visible, matrix: object.matrixWorld.toArray(),
      }] : []),
    };
  }

  function dispose() {
    disposed = true;
    if (feedTarget) feedTarget.dispose();
    depthMaterial.dispose();
    controls.dispose();
    for (const geometry of disposableGeometries) geometry.dispose();
    for (const material of disposableMaterials) material.dispose();
    for (const texture of textures.values()) texture.dispose();
    renderer.dispose();
    if (renderer.domElement.parentNode === stage) stage.removeChild(renderer.domElement);
  }

  resize();
  setView("overview");
  // Render a first deterministic frame so the page never flashes a blank
  // viewport while the parent app wires up its timeline listeners.
  render({ time: 0, discrepancy: false, showFeeds: true, forceFeeds: true });

  return { setView, render, projectSlot, captureConditioning, captureRenderPose, resize, dispose, renderer, scene, camera, controls };
}

export default createWorldScene;
