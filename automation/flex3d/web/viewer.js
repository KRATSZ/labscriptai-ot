import * as THREE from "three";
import { OrbitControls } from "/vendor/OrbitControls.js";

const UI = {
  zh: {
    help: "本地预览，未连接机器人。拖动旋转，滚轮缩放，右键平移；点步骤查看动作。",
    viewLabel: "视角", deck: "台面", machine: "整机", reset: "重置视角", details: "查看步骤参数",
    play: "播放",
    pause: "暂停",
    lang: "English",
    figure: "实验配置图",
    liquids: "液体标注",
    unknownLiquid: n => `未知液体${n}`,
    unknownVolume: "起始体积未声明 · 液位示意",
    liquidNote: "未知来源的液位为示意；吸排液按指令量显示，实际余量与混合比例未确定。",
    time: "时间",
    empty: "还没有命令。",
    fail: "打不开",
    noKey: "地址里没有 key，服务上也没有已加载的协议。",
    linked: (n, c, type) => `步骤 ${n} → 命令 ${c} ${type}`,
    matched: "与分析 JSON 对得上",
    mismatched: "commandId 对不上",
    noCommand: (n) => `步骤 ${n} 没有对应命令`,
    stepOnly: (n) => `步骤 ${n}`,
    home: "回原点",
    pickUpTip: "取枪头",
    aspirate: "吸液",
    mixAspirate: "混匀·吸",
    dispense: "分液",
    mixDispense: "混匀·打",
    moveToAddressableAreaForDropTip: "移到垃圾桶",
    moveToAddressableArea: "移到",
    dropTip: "放回枪头",
    moveGrip: "夹爪搬运",
    moveHand: "手动移动",
    loadLiquid: "加载液体",
    waitForDuration: "等待",
    waitDuration: seconds => `等待 ${seconds} 秒`,
  },
  en: {
    help: "Local preview; no robot connection. Drag to rotate, scroll to zoom, right-drag to pan; select a step to inspect it.",
    viewLabel: "View", deck: "Deck", machine: "Machine", reset: "Reset view", details: "Step parameters",
    play: "Play",
    pause: "Pause",
    lang: "中文",
    figure: "Experiment setup image",
    liquids: "Liquid annotations",
    unknownLiquid: n => `Unknown liquid ${n}`,
    unknownVolume: "Initial volume unspecified · schematic level",
    liquidNote: "Unknown source levels are schematic. Transfers use command volumes; actual remaining volumes and mixture ratios are undetermined.",
    time: "Time",
    empty: "No command yet.",
    fail: "Could not open",
    noKey: "The address has no key and the server has no loaded protocol.",
    linked: (n, c, type) => `Step ${n} → command ${c} ${type}`,
    matched: "Matches the analysis JSON",
    mismatched: "commandId does not match",
    noCommand: (n) => `Step ${n} has no command`,
    stepOnly: (n) => `Step ${n}`,
    home: "Home",
    pickUpTip: "Pick up tip",
    aspirate: "Aspirate",
    mixAspirate: "Mix, aspirate",
    dispense: "Dispense",
    mixDispense: "Mix, dispense",
    moveToAddressableAreaForDropTip: "Move to trash",
    moveToAddressableArea: "Move to",
    dropTip: "Return tip",
    moveGrip: "Move with gripper",
    moveHand: "Move by hand",
    loadLiquid: "Load liquid",
    waitForDuration: "Wait",
    waitDuration: seconds => `Wait ${seconds} s`,
  },
};

const params = new URLSearchParams(location.search);
// Reassignable: when the address arrives without ?key= the page adopts the
// model the server has loaded (see adoptRegisteredKey) instead of failing.
let key = params.get("key");
const stepsEl = document.getElementById("steps");
const commandEl = document.getElementById("command");
const timeEl = document.getElementById("time");
const stage = document.getElementById("stage");
const titleEl = document.getElementById("title");
const playBtn = document.getElementById("play");
const langBtn = document.getElementById("lang");

let lang = "zh";
let info = null;
let commands = [];
let view = null;
let selected = 0;
let detailed = true;
let broken = null;
let t = 0;
let playing = false;
let needsRender = true;
function invalidate() { needsRender = true; }
let lastNow = 0;
const bodyMatrix = new Map();
const dynObjects = [];

function ui() {
  return UI[lang];
}

function renderChrome() {
  const text = ui();
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  document.body.classList.toggle("en", lang === "en");
  document.getElementById("help").textContent = text.help;
  document.getElementById("time-label").textContent = text.time;
  langBtn.textContent = text.lang;
  document.getElementById("experiment-figure").textContent = text.figure;
  document.querySelector('#view option[value="deck"]').textContent = text.deck;
  document.querySelector('#view option[value="machine"]').textContent = text.machine;
  document.getElementById("reset-view").textContent = text.reset;
  document.getElementById("view").setAttribute("aria-label", text.viewLabel);
  document.getElementById("details-label").textContent = text.details;
  playBtn.textContent = playing ? text.pause : text.play;
  paintLiquids();
  if (broken === "nokey") {
    titleEl.textContent = text.fail;
    commandEl.textContent = text.noKey;
    commandEl.className = "bad";
  } else if (broken) {
    titleEl.textContent = text.fail;
    commandEl.textContent = broken;
    commandEl.className = "bad";
  } else if (!info) {
    commandEl.textContent = text.empty;
    commandEl.className = "";
  } else {
    paintSteps();
    writeCommand(selected, detailed);
  }
}

function paintLiquids() {
  const liquids = info?.liquids || [];
  document.getElementById("liquid-annotations").hidden = !liquids.length;
  document.getElementById("liquid-label").textContent = ui().liquids;
  const list = document.getElementById("liquid-list");
  list.replaceChildren();
  for (const liquid of liquids) {
    const row = document.createElement("li");
    const swatch = document.createElement("span");
    swatch.className = "liquid-swatch";
    if (/^#[0-9a-f]{6}$/i.test(liquid.color)) swatch.style.backgroundColor = liquid.color;
    const name = document.createElement("span");
    name.textContent = liquid.unknown_index ? ui().unknownLiquid(liquid.unknown_index) : liquid.name;
    row.append(swatch, name);
    if (liquid.source_label) {
      const source = document.createElement("span");
      source.className = "liquid-source";
      source.textContent = `${liquid.source_label} · ${ui().unknownVolume}`;
      row.append(source);
    }
    list.append(row);
  }
  const note = document.getElementById("liquid-note");
  note.hidden = !liquids.some(item => item.origin === "operation_inferred");
  note.textContent = ui().liquidNote;
}

function stepVerb(step) {
  const text = ui();
  const raw = step.text || "";
  const mixing = raw.includes("混匀") || raw.includes("Mix");
  if (step.kind === "aspirate") return mixing ? text.mixAspirate : text.aspirate;
  if (step.kind === "dispense") return mixing ? text.mixDispense : text.dispense;
  if (step.kind === "moveLabware") return raw.includes("夹爪") || raw.includes("Gripper") ? text.moveGrip : text.moveHand;
  if (step.kind === "dropTip") return text.dropTip;
  if (step.kind === "dropTipInPlace") return lang === "zh" ? "丢弃枪头" : "Discard tip";
  return text[step.kind] || step.kind;
}

function stepTail(step) {
  const raw = (step.text || "").trim();
  const cut = {
    home: /^(?:Home|回原点(?:\s*\(home\))?)/,
    pickUpTip: /^(?:Pick up tip|取枪头)/,
    aspirate: /^(?:Mix asp|Aspirate|混匀·吸|吸液)/,
    dispense: /^(?:Mix dis|Dispense|混匀·打|分液)/,
    moveToAddressableAreaForDropTip: /^(?:Move to trash bin|Move to waste chute|移到垃圾桶)/,
    moveToAddressableArea: /^(?:Move to|移到)/,
    dropTipInPlace: /^(?:Drop tip|弃枪头)/,
    dropTip: /^(?:Return tip to|Drop tip in|Drop tip|放回枪头|弃枪头)/,
    moveLabware: /^(?:Gripper carry|Manual move|夹爪搬运|手动移动)/,
    loadLiquid: /^(?:Load liquid|加载液体)/,
    waitForDuration: /^(?:waitForDuration|Wait|等待)/,
  }[step.kind];
  // The captions double-space around arrows for the JPEG title card; the list shows single spaces.
  return (cut ? raw.replace(cut, "") : raw).replace(/\s+/g, " ").trim();
}

function stepLine(step) {
  if (step.kind === "waitForDuration") {
    // Protocol time, not the (potentially compressed) playback step length.
    const seconds = commands[step.cmd]?.params?.seconds;
    if (Number.isFinite(seconds) && seconds >= 0) return ui().waitDuration(seconds);
  }
  const verb = stepVerb(step);
  const tail = stepTail(step);
  return tail && tail !== verb ? `${verb} ${tail}` : verb;
}

function paintSteps() {
  if (!info) return;
  [...stepsEl.children].forEach((item, index) => {
    item.firstChild.textContent = stepLine(info.steps[index]);
  });
}

function fail(text) {
  broken = text;
  renderChrome();
}

function mark(index) {
  selected = index;
  [...stepsEl.children].forEach((item, i) => {
    const on = i === index;
    item.classList.toggle("on", on);
    if (on) item.scrollIntoView({ block: "nearest" });
  });
}

function writeCommand(index, withMatch) {
  detailed = withMatch;
  const text = ui();
  const step = info.steps[index];
  const command = commands[step ? step.cmd : -1];
  const n = index + 1;
  if (!command) {
    commandEl.className = withMatch ? "bad" : "";
    commandEl.textContent = withMatch ? text.noCommand(n) : text.stepOnly(n);
    return;
  }
  const same = !step.commandId || command.id === step.commandId;
  let body = `${text.linked(n, step.cmd + 1, command.commandType)}\nid ${command.id || "-"}\n${JSON.stringify(command.params || {}, null, 2)}`;
  if (withMatch) body += `\n${same ? text.matched : text.mismatched}`;
  commandEl.className = withMatch && !same ? "bad" : "";
  commandEl.textContent = body;
}

function quat(mesh, q) {
  mesh.quaternion.set(q[1], q[2], q[3], q[0]);
}

function geometry(geom, meshes) {
  const s = geom.size;
  if (geom.type === "box") return new THREE.BoxGeometry(s[0] * 2, s[1] * 2, s[2] * 2);
  if (geom.type === "sphere") return new THREE.SphereGeometry(s[0], 24, 16);
  if (geom.type === "plane") return new THREE.PlaneGeometry(s[0] * 2, s[1] * 2);
  if (geom.type === "cylinder" || geom.type === "capsule") {
    const geom3 = new THREE.CylinderGeometry(s[0], s[0], s[1] * 2, geom.type === "capsule" ? 16 : 24);
    geom3.rotateX(Math.PI / 2);
    return geom3;
  }
  const src = meshes[geom.mesh];
  const mesh = new THREE.BufferGeometry();
  mesh.setAttribute("position", new THREE.Float32BufferAttribute(src.positions, 3));
  if (src.uv) mesh.setAttribute("uv", new THREE.Float32BufferAttribute(src.uv, 2));
  mesh.setIndex(src.indices);
  mesh.computeVertexNormals();
  return mesh;
}

function bodyMatrixFrom(twelve) {
  const m = new THREE.Matrix4();
  const x = twelve;
  m.set(
    x[3], x[4], x[5], x[0],
    x[6], x[7], x[8], x[1],
    x[9], x[10], x[11], x[2],
    0, 0, 0, 1,
  );
  return m;
}

function applyFrame(frame) {
  invalidate();
  for (const [id, twelve] of Object.entries(frame.bodies)) {
    const holder = bodyMatrix.get(Number(id));
    if (holder) holder.matrix.copy(bodyMatrixFrom(twelve));
  }
  frame.dyn.forEach((pack, index) => {
    const mesh = dynObjects[index];
    if (!mesh) return;
    mesh.position.set(pack[0], pack[1], pack[2]);
    if (pack.length >= 14) quat(mesh, pack.slice(10, 14));
    const alpha = pack[9];
    mesh.visible = alpha > 0.02;
    const ratio = (next, base) => (Math.abs(base) > 1e-8 ? next / base : 1);
    if (mesh.userData.kind === "box") mesh.scale.set(ratio(pack[3], mesh.userData.base[0]), ratio(pack[4], mesh.userData.base[1]), ratio(pack[5], mesh.userData.base[2]));
    else if (mesh.userData.kind === "cylinder" || mesh.userData.kind === "capsule") {
      const radial = ratio(pack[3], mesh.userData.base[0]);
      mesh.scale.set(radial, radial, ratio(pack[4], mesh.userData.base[1]));
    } else if (mesh.userData.kind === "sphere") {
      const k = pack[3] / mesh.userData.base[0];
      mesh.scale.set(k, k, k);
    }
    if (mesh.material) {
      mesh.material.color.setRGB(pack[6], pack[7], pack[8], THREE.SRGBColorSpace);
      mesh.material.opacity = alpha;
      mesh.material.transparent = alpha < 0.99;
    }
  });
}

function interpolateBody(left, right, u, mode) {
  if (u === 0) return left;
  if (u === 1) return right;
  const smooth = mode === "smoothstep";
  const travel = smooth ? u * u * (3 - 2 * u) : u;
  const pose = left.map((value, i) => value + (right[i] - value) * travel);
  if (smooth && left.some((v, i) => i >= 3 && v !== right[i])) {
    // Averaging rotation matrix entries makes a hinged lid shrink mid-turn.
    const rotation = values => new THREE.Quaternion().setFromRotationMatrix(bodyMatrixFrom(values)).normalize();
    const q = rotation(left).slerp(rotation(right), travel);
    const m = new THREE.Matrix4().makeRotationFromQuaternion(q).elements;
    // Three stores columns first. The export stores rows first.
    pose.splice(3, 9, m[0], m[4], m[8], m[1], m[5], m[9], m[2], m[6], m[10]);
  }
  return pose;
}

function poseAt(time) {
  const frames = view.frames;
  if (!frames.length) return;
  if (time <= frames[0].t) {
    applyFrame(frames[0]);
    return;
  }
  const last = frames[frames.length - 1];
  if (time >= last.t) {
    applyFrame(last);
    return;
  }
  let hi = 1;
  while (hi < frames.length && frames[hi].t < time) hi += 1;
  const a = frames[hi - 1];
  const b = frames[hi];
  const span = b.t - a.t;
  const u = span > 1e-6 ? (time - a.t) / span : 1;
  const mixed = { bodies: {}, dyn: [] };
  const ids = new Set([...Object.keys(a.bodies), ...Object.keys(b.bodies)]);
  for (const id of ids) {
    const left = a.bodies[id] || view.home[id];
    const right = b.bodies[id] || left;
    mixed.bodies[id] = interpolateBody(left, right, u, view.body_interpolation);
  }
  for (let i = 0; i < a.dyn.length; i += 1) {
    const pack = a.dyn[i].map((value, k) => value + (b.dyn[i][k] - value) * u);
    if (pack.length >= 14) {
      const left = a.dyn[i];
      const right = b.dyn[i];
      const rotation = new THREE.Quaternion(left[11], left[12], left[13], left[10]);
      rotation.slerp(new THREE.Quaternion(right[11], right[12], right[13], right[10]), u);
      pack.splice(10, 4, rotation.w, rotation.x, rotation.y, rotation.z);
    }
    mixed.dyn.push(pack);
  }
  applyFrame(mixed);
}

function select(index) {
  playing = false;
  lastNow = 0;
  const step = info.steps[index];
  t = step ? step.t0 : 0;
  timeEl.value = String(t);
  mark(index);
  writeCommand(index, true);
  playBtn.textContent = ui().play;
  poseAt(t);
}

function followTime() {
  let index = 0;
  info.steps.forEach((step, i) => {
    if (step.kind !== "loadLiquid" && step.t0 <= t + 1e-3) index = i;
  });
  if (index !== selected) {
    mark(index);
    writeCommand(index, false);
  }
  poseAt(t);
}

// Long softbox reflections make bevels, glass and brushed metal legible as the
// operator orbits the enclosure. The emitters only appear in reflections.
function lightFlexStudio(renderer, scene) {
  const studio = new THREE.Scene();
  studio.background = new THREE.Color(0x858a91);
  for (const [position, size, tint, strength] of [
    [[-3, -2, 4], [4.5, 1.4], 0xfff2df, 4],
    [[-0.6, -4, 1.2], [4.8, 0.65], 0xfff2dd, 3.5],
    [[-1.2, -3, -0.75], [3.2, 0.55], 0xf2eee8, 1.9],
    [[3, 1, 2], [1.3, 3.6], 0xe1efff, 3],
    [[0, 3, 3], [4, 1], 0xfff8ef, 2],
  ]) {
    const lamp = new THREE.Mesh(new THREE.PlaneGeometry(...size), new THREE.MeshBasicMaterial({
      color: new THREE.Color(tint).multiplyScalar(strength), toneMapped: false,
    }));
    lamp.position.set(...position);
    lamp.lookAt(0, 0, 0);
    studio.add(lamp);
  }
  const generator = new THREE.PMREMGenerator(renderer);
  scene.environment = generator.fromScene(studio, 0.035).texture;
  generator.dispose();
  for (const lamp of studio.children) {
    lamp.geometry.dispose();
    lamp.material.dispose();
  }
  // Approximate the light inside the enclosure even when the roof blocks
  // the studio key. Local falloff also gives the flat deck some depth.
  for (const x of [-0.23, 0.33]) {
    const light = new THREE.PointLight(0xf1f7ff, 0.115, 1.05, 2);
    light.position.set(x, 0.04, 0.565);
    scene.add(light);
  }
  scene.environmentIntensity = 0.76;
  scene.background.setHex(0xe3e6e8);
}

function mount(payload) {
  if (payload.schema_version != null && payload.schema_version !== 1) throw new Error("Unsupported 3D scene format. Update the plugin and reopen the preview.");
  if (payload.body_interpolation != null && !["linear", "smoothstep"].includes(payload.body_interpolation)) {
    throw new Error("Unsupported body interpolation. Update the plugin and reopen the preview.");
  }
  view = payload;
  const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true });
  renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  stage.appendChild(renderer.domElement);
  const scene = new THREE.Scene();
  scene.background = new THREE.Color(0xffffff);
  const camera = new THREE.PerspectiveCamera(38, 1, 0.02, 30);
  const target = new THREE.Vector3(...payload.camera.target);
  camera.up.set(0, 0, 1);
  camera.position.set(...payload.camera.position);
  camera.lookAt(target);
  const controls = new OrbitControls(camera, renderer.domElement);
  controls.target.copy(target);
  controls.enableDamping = true;
  controls.addEventListener("change", invalidate);
  const isFlex = info.robot_type === "OT-3 Standard";
  if (isFlex) lightFlexStudio(renderer, scene);
  scene.add(new THREE.AmbientLight(0xffffff, isFlex ? 0.23 : 1.4));
  const sun = new THREE.DirectionalLight(isFlex ? 0xfff5e9 : 0xffffff, isFlex ? 1.55 : 2.0);
  sun.position.set(1, -1.2, 2);
  sun.castShadow = true;
  sun.shadow.mapSize.set(2048, 2048);
  Object.assign(sun.shadow.camera, { left: -0.9, right: 0.9, top: 0.9, bottom: -0.9, near: 0.1, far: 6 });
  sun.shadow.bias = -0.0002;
  sun.shadow.normalBias = 0.0008;
  sun.shadow.radius = 3;
  scene.add(sun);
  const maps = (payload.textures || []).map((item) => {
    const map = new THREE.TextureLoader().load(`/flex3d/${key}/assets/${item.file}`, invalidate);
    map.colorSpace = THREE.SRGBColorSpace;
    if (item.file !== "deck.png") {
      map.wrapT = THREE.RepeatWrapping;
      map.repeat.y = -1;
      map.offset.y = 1;
    }
    return map;
  });

  for (const [id, twelve] of Object.entries(payload.home)) {
    const holder = new THREE.Group();
    holder.matrixAutoUpdate = false;
    holder.matrix.copy(bodyMatrixFrom(twelve));
    bodyMatrix.set(Number(id), holder);
    scene.add(holder);
  }
  const dynIndex = new Map(payload.dynamic.map((gid, index) => [gid, index]));
  const geometryCache = new Map();
  const materialCache = new Map();
  const batches = new Map();
  for (const geom of payload.geoms) {
    const holder = bodyMatrix.get(geom.body);
    if (!holder || geom.rgba[3] <= 0.01 && !dynIndex.has(geom.gid)) continue;
    const map = geom.tex == null ? null : maps[geom.tex];
    const dynamic = dynIndex.has(geom.gid);
    const glass = isFlex && geom.group === 2;
    // These meshes already have separate outer and inner walls and an open rim.
    const clip = isFlex && ["clip_blue", "clip_clear"].includes(geom.material);
    const mouldedShell = isFlex && (clip || geom.material === "plate_clear_pp" ||
      ["labware_pe_tip", "labware_official_tip", "labware_official_filter_tip"].includes(geom.material));
    const materialKey = JSON.stringify([geom.rgba, geom.tex, geom.emission, geom.roughness, geom.metalness,
      glass, mouldedShell, clip && geom.material]);
    let material = dynamic ? null : materialCache.get(materialKey);
    if (!material) {
      const Surface = glass ? THREE.MeshPhysicalMaterial : THREE.MeshStandardMaterial;
      material = new Surface({
        color: new THREE.Color().setRGB(geom.rgba[0], geom.rgba[1], geom.rgba[2], THREE.SRGBColorSpace),
        map,
        emissive: new THREE.Color(geom.emission > 0.05 ? 0xffffff : 0x000000),
        emissiveMap: geom.emission > 0.05 ? map : null,
        emissiveIntensity: geom.emission || 0,
        opacity: geom.rgba[3],
        transparent: geom.rgba[3] < 0.99,
        depthWrite: geom.rgba[3] > 0.9,
        roughness: geom.roughness ?? (geom.rgba[3] < 0.5 ? 0.05 : 0.55),
        metalness: geom.metalness ?? 0.04,
        side: mouldedShell ? THREE.FrontSide : THREE.DoubleSide,
      });
      if (clip) {
        // Approximate transmission through the thin ribs by alpha blending.
        // Keep specular reflections visible on edge without repeatedly
        // blending a white diffuse layer over the metal below each rib.
        material.roughness = 0.12;
        material.color.multiplyScalar(geom.material === "clip_blue" ? 1.05 : 0.055);
        material.onBeforeCompile = shader => {
          shader.fragmentShader = shader.fragmentShader.replace("#include <opaque_fragment>", `
            float cosine = clamp(dot(normalize(vViewPosition), normal), 0.0, 1.0);
            float grazing = pow(1.0 - cosine, 2.0);
            float rim = abs(inverseTransformDirection(normal, viewMatrix).z);
            diffuseColor.a = mix(opacity, 0.90, grazing);
            vec3 reflection = 1.7 * totalSpecular + vec3(0.36 * rim * opacity);
            outgoingLight = (reflection + opacity * diffuseColor.rgb) / max(diffuseColor.a, 0.001);
            #include <opaque_fragment>
          `);
        };
      } else if (mouldedShell) {
        // Retain the tint and opacity of each part face-on. At a grazing
        // angle a moulded rim catches a narrow, brighter reflection.
        material.onBeforeCompile = shader => {
          shader.fragmentShader = shader.fragmentShader.replace("#include <opaque_fragment>", `
            float edge = pow(1.0 - clamp(dot(normalize(vViewPosition), normal), 0.0, 1.0), 3.0);
            diffuseColor.a = mix(diffuseColor.a, 1.0, edge * 0.55);
            outgoingLight += vec3(0.34 * edge);
            #include <opaque_fragment>
          `);
        };
      }
      if (glass) {
        // A pane is a closed box. Shade just the near surface because the
        // reflection below already accounts for both interfaces.
        material.side = THREE.FrontSide;
        material.roughness = 0.07;
        material.clearcoat = 1;
        material.clearcoatRoughness = 0.045;
        material.forceSinglePass = true;
        // Approximate two air/glass interfaces without a full-screen transmission pass.
        material.onBeforeCompile = shader => {
          shader.fragmentShader = shader.fragmentShader.replace("#include <opaque_fragment>", `
            float facing = clamp(dot(normalize(vViewPosition), normal), 0.0, 1.0);
            float fresnel = 0.04 + 0.96 * pow(1.0 - facing, 5.0);
            diffuseColor.a = opacity + (1.0 - opacity) * 2.0 * fresnel / (1.0 + fresnel);
            outgoingLight = (2.0 * totalSpecular + opacity * diffuseColor.rgb * 0.18) / max(diffuseColor.a, 0.001);
            #include <opaque_fragment>
          `);
        };
      }
      if (!dynamic) materialCache.set(materialKey, material);
    }
    const shapeKey = geom.mesh != null ? `mesh:${geom.mesh}` : `${geom.type}:${geom.size}`;
    let shape = geometryCache.get(shapeKey);
    if (!shape) {
      shape = geometry(geom, payload.meshes);
      geometryCache.set(shapeKey, shape);
    }
    const mesh = new THREE.Mesh(shape, material);
    mesh.name = geom.name || "";
    mesh.position.set(...geom.pos);
    quat(mesh, geom.quat);
    mesh.userData.kind = geom.type;
    mesh.userData.base = geom.size.slice();
    mesh.userData.sceneGroup = geom.group || 0;
    mesh.castShadow = geom.rgba[3] > 0.95 && (isFlex || mesh.userData.sceneGroup === 0);
    mesh.receiveShadow = geom.rgba[3] > 0.95;
    if (!isFlex && mesh.userData.sceneGroup === 0 && geom.type === "box" && geom.rgba[3] > 0.95) {
      mesh.add(new THREE.LineSegments(new THREE.EdgesGeometry(mesh.geometry, 35),
        new THREE.LineBasicMaterial({ color: 0x24313b, transparent: true, opacity: 0.12 })));
    }
    // The small guides of one colour do not overlap on the deck. Other
    // transparent parts still need per-object sorting, and dynamic tips
    // need individual visibility changes at each pickup.
    if (isFlex && !dynamic && (!material.transparent || clip) && !geom.group) {
      const key = `${geom.body}:${shape.uuid}:${material.uuid}`;
      if (!batches.has(key)) batches.set(key, { holder, meshes: [] });
      batches.get(key).meshes.push(mesh);
    } else {
      holder.add(mesh);
    }
    if (dynIndex.has(geom.gid)) dynObjects[dynIndex.get(geom.gid)] = mesh;
    mesh.visible = geom.rgba[3] > 0.02;
  }
  for (const { holder, meshes } of batches.values()) {
    const [first] = meshes;
    if (meshes.length === 1) {
      holder.add(first);
      continue;
    }
    const instances = new THREE.InstancedMesh(first.geometry, first.material, meshes.length);
    instances.userData = { ...first.userData, geomNames: meshes.map(mesh => mesh.name) };
    instances.castShadow = first.castShadow;
    instances.receiveShadow = first.receiveShadow;
    meshes.forEach((mesh, index) => {
      mesh.updateMatrix();
      instances.setMatrixAt(index, mesh.matrix);
    });
    holder.add(instances);
  }
  const fit = new THREE.Box3();
  scene.traverse((obj) => {
    if (obj.isMesh && obj.userData.kind !== "plane" && obj.visible) fit.expandByObject(obj);
  });
  const center = fit.getCenter(new THREE.Vector3());
  const radius = fit.isEmpty() ? 1 : fit.getSize(new THREE.Vector3()).length() * 0.55;
  if (isFlex && !fit.isEmpty()) {
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(20, 20),
      new THREE.ShadowMaterial({ opacity: 0.22, depthWrite: false }));
    floor.position.set(center.x, center.y, fit.min.z - 0.001);
    floor.receiveShadow = true;
    floor.userData.sceneGroup = 1;
    scene.add(floor);
  }
  // In perspective the nearest bottom corner projects much farther from
  // the centre than the far edge of the roof. Keep both in the reset view.
  const machineOffset = isFlex ? new THREE.Vector3(1, -2.05, 0.72) : new THREE.Vector3(0.75, -1.55, 0.55);
  const machinePose = {
    position: center.clone().addScaledVector(machineOffset, radius).toArray(),
    target: [center.x, center.y - radius * 0.08, center.z - (isFlex ? radius * 0.105 : 0)], fov: 38,
  };
  function fitWidth() {
    // Leave room for the full front edge (including raised staging slots)
    // when the step list makes the canvas narrower. Preserve orbit and pan.
    if (isFlex) {
      const deck = document.getElementById("view").value === "deck";
      camera.zoom = Math.min(1, camera.aspect / (deck ? 1.6 : 1.18));
    }
    camera.updateProjectionMatrix();
  }
  function resetView() {
    invalidate();
    const mode = document.getElementById("view").value;
    const pose = mode === "deck" ? payload.cameras?.deck || machinePose : machinePose;
    camera.position.set(...pose.position);
    camera.fov = pose.fov;
    camera.near = 0.005;
    camera.far = Math.max(10, radius * 20);
    controls.target.set(...pose.target);
    scene.traverse((obj) => {
      if (obj.isMesh && obj.userData.sceneGroup > 0) obj.visible = mode === "machine";
    });
    fitWidth();
    controls.update();
  }
  document.getElementById("view").addEventListener("change", resetView);
  document.getElementById("reset-view").addEventListener("click", resetView);
  resetView();

  function resize() {
    invalidate();
    const width = stage.clientWidth || 800;
    const height = stage.clientHeight || 640;
    renderer.setSize(width, height, false);
    camera.aspect = width / Math.max(height, 1);
    fitWidth();
  }
  resize();
  window.addEventListener("resize", resize);
  function frame(now) {
    try {
      if (playing) {
        const end = Number(timeEl.max) || 0;
        const dt = lastNow ? Math.min(0.1, (now - lastNow) / 1000) : 0;
        lastNow = now || 0;
        t = Math.min(end, t + dt);
        timeEl.value = String(t);
        followTime();
        if (t >= end) {
          playing = false;
          lastNow = 0;
          playBtn.textContent = ui().play;
        }
      }
      controls.update();
      if (!isFlex || needsRender) {
        renderer.render(scene, camera);
        needsRender = false;
      }
    } catch (error) {
      window.__flexError = String(error && error.stack || error);
      playing = false;
      lastNow = 0;
      playBtn.textContent = ui().play;
    }
    requestAnimationFrame(frame);
  }
  frame();
  poseAt(0);
  window.__flex = { camera, controls, scene, renderer };
}

async function adoptRegisteredKey() {
  // The address is easy to hand over without ?key=. Ask which model is loaded
  // and adopt it, so a bare /viewer.html (or an old bookmark) still works.
  try {
    const res = await fetch("/flex3d/health");
    if (!res.ok) return false;
    const health = await res.json();
    const models = Array.isArray(health.models) ? health.models : [];
    if (!models.length) return false;
    key = models[models.length - 1];
    const url = new URL(location.href);
    url.searchParams.set("key", key);
    history.replaceState(null, "", url);
    return true;
  } catch {
    return false;
  }
}

async function boot() {
  if (!key && !(await adoptRegisteredKey())) {
    broken = "nokey";
    renderChrome();
    return;
  }
  const figureLink = document.getElementById("experiment-figure");
  figureLink.href = `/flex3d/${key}/setup.html`;
  const [infoRes, analysisRes, viewRes] = await Promise.all([
    fetch(`/flex3d/${key}/info`),
    fetch(`/flex3d/${key}/analysis.json`),
    fetch(`/flex3d/${key}/view.json`),
  ]);
  if (!infoRes.ok) {
    fail(await infoRes.text());
    return;
  }
  if (!viewRes.ok) {
    fail(await viewRes.text());
    return;
  }
  info = await infoRes.json();
  figureLink.hidden = !info.experiment_figure;
  const analysis = await analysisRes.json();
  commands = analysis.commands || [];
  titleEl.textContent = info.title || "Flex 3D";
  timeEl.max = String(info.duration || 0);
  info.steps.forEach((step, index) => {
    const item = document.createElement("li");
    const text = document.createElement("span");
    item.appendChild(text);
    item.onclick = () => select(index);
    stepsEl.appendChild(item);
  });
  paintSteps();
  mount(await viewRes.json());
  select(0);
}

playBtn.addEventListener("click", () => {
  if (!info || !view) return;
  if (playing) {
    playing = false;
    lastNow = 0;
  } else {
    const end = Number(timeEl.max) || 0;
    if (end <= 0) return;
    if (t >= end - 1e-4) {
      t = 0;
      timeEl.value = "0";
      followTime();
    }
    playing = true;
    lastNow = 0;
  }
  playBtn.textContent = playing ? ui().pause : ui().play;
});

langBtn.addEventListener("click", () => {
  lang = lang === "zh" ? "en" : "zh";
  renderChrome();
});

timeEl.addEventListener("input", () => {
  if (!info) return;
  if (playing) {
    playing = false;
    lastNow = 0;
    playBtn.textContent = ui().play;
  }
  t = Number(timeEl.value);
  followTime();
});

renderChrome();
boot().catch((error) => fail(String(error)));
