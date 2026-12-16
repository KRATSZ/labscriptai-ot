import { floorIndex, stateAt, snapshot } from "./state.mjs";
const $ = (id) => document.getElementById(id);
const kind = {
  vision: "Deck observations",
  pressure: "Pressure",
  actions: "Command windows",
};
let library,
  data,
  key,
  epoch = 0,
  scene,
  sceneReady,
  angle = "top",
  time = 0,
  playing = false,
  prior = 0,
  cycle = 0,
  rows = [],
  lastFrame,
  shown = "",
  marks = [],
  loadId = 0;
const fmt = (t) => {
  let m = Math.round(t);
  return (
    String(Math.floor(m / 60000)).padStart(2, "0") +
    ":" +
    ((m % 60000) / 1000).toFixed(3).padStart(6, "0")
  );
};
const ms = (v) => (Number.isFinite(v) ? v.toFixed(1) + " ms" : "—");
let detail = false;
const tagNames = {
  opentrons_flex_96_tiprack_1000ul: "1000 µL",
  pe_50a_1_ts_96_tiprack_50ul: "PE50",
  opentrons_flex_96_tiprack_50ul: "50 µL",
  insert6: "24-well block",
  magneticBlockV1: "Magnetic block",
};
function node(name, text) {
  const el = document.createElement(name);
  el.textContent = text;
  return el;
}
function trackTags(objects) {
  // Keep the badges in a stable order as a track changes evidence source.
  return [...(objects || [])]
    .sort((a, b) => a.id - b.id)
    .map((o) => {
      const label = tagNames[o.model] || o.model || "Unknown";
      const tag = node(
        "span",
        (o.slot || "?") + " · " + label + " #" + (o.id ?? "?"),
      );
      if (o.refinement) tag.title = "Detected with a refined spatial search";
      if (data.hasContinuity) {
        const held = o.continuity;
        if (held) {
          tag.className = "continued";
          tag.title = "Stationary in " + held.views.join(", ") + " views";
        }
        tag.append(
          node(
            "small",
            held
              ? "Continued · " + held.age_ms + " ms"
              : o.refinement
                ? "Detected · refined"
                : "Detected",
          ),
        );
      }
      return tag;
    });
}
function metrics(items) {
  $("metrics").replaceChildren(
    ...items.map(([name, value]) => {
      const el = node("div", name);
      el.className = "metric";
      el.append(node("strong", value));
      return el;
    }),
  );
}
function clearPhoto(message) {
  $("photo").hidden = true;
  $("placeholder").hidden = false;
  $("placeholder").textContent = message;
}
function photo(frame, gap) {
  const link = frame?.images?.[angle];
  const src = link ? (library.prefix || "") + "/media/" + key + "/" + link : "";
  if (!src) {
    shown = "";
    loadId++;
    clearPhoto(
      gap
        ? "Recording gap · no current frame"
        : data.kind === "actions"
          ? "No camera recording in this session"
          : !data.frames.length
            ? "No camera data in this session"
            : !data.stats.image_count
              ? "Timestamps only · no images recorded"
              : !frame
                ? "Waiting for the first camera group"
                : "Frame missing in this view",
    );
    return;
  }
  if (src === shown) return;
  shown = src;
  const ticket = ++loadId;
  const img = new Image();
  img.id = "photo";
  img.alt = angle + " · group " + frame.index;
  img.onload = () => {
    if (ticket !== loadId) return;
    $("photo").replaceWith(img);
    $("placeholder").hidden = true;
  };
  img.onerror = () => {
    if (ticket !== loadId) return;
    clearPhoto("Image unavailable · choose another view or retry");
    const retry = node("button", "Retry");
    retry.onclick = () => {
      shown = "";
      photo(frame, gap);
    };
    $("placeholder").append(retry);
  };
  clearPhoto("Loading frame…");
  img.src = src;
}
function bounds(large) {
  const span =
    large && detail && data.kind === "pressure"
      ? Math.min(2000, data.duration)
      : data.duration || 1;
  return [Math.max(0, Math.min(data.duration - span, time - span / 2)), span];
}
function graph(canvas, large) {
  const w = canvas.clientWidth,
    h = canvas.clientHeight;
  if (!w || !h) return;
  const dpr = window.devicePixelRatio || 1;
  if (
    canvas.width !== Math.round(w * dpr) ||
    canvas.height !== Math.round(h * dpr)
  ) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  const left = large ? 62 : 7,
    right = large ? 19 : 7,
    top = large ? 29 : 2,
    bottom = large ? h - 54 : h - 4;
  const [lo, span] = bounds(large);
  const x = (t) => left + ((w - left - right) * (t - lo)) / span;
  const rect = (t, y, width, height, color) => {
    ctx.fillStyle = color;
    ctx.fillRect(x(t), y, width, height);
  };
  const label = (text, x, y) => {
    ctx.fillStyle = "#526581";
    ctx.font = "14px system-ui";
    ctx.fillText(text, x, y);
  };
  if (large) {
    const values =
      data.kind === "pressure"
        ? data.pressure.map((r) => r.value)
        : data.events.map(total);
    let min = data.kind === "pressure" ? Math.min(...values) : 0,
      max = Math.max(...values);
    if (max === min) {
      min -= 0.5;
      max += 0.5;
    }
    const y = (v) => bottom - ((bottom - top) * (v - min)) / (max - min);
    for (let i = 0; i < 5; i++) {
      const v = min + (i * (max - min)) / 4;
      rect(lo, y(v), w - left - right, 1, "#dce3ed");
      label(v.toFixed(data.kind === "pressure" ? 2 : 0), 6, y(v) + 5);
    }
    if (data.kind === "pressure") {
      ctx.beginPath();
      ctx.strokeStyle = "#1864d5";
      ctx.lineWidth = 1.6;
      let last = -Infinity;
      for (const r of data.pressure) {
        if (r.t < lo || r.t > lo + span) continue;
        if (r.t - last > 100) ctx.moveTo(x(r.t), y(r.value));
        else ctx.lineTo(x(r.t), y(r.value));
        last = r.t;
        if (r.can !== null && r.can >= lo && r.can <= lo + span)
          rect(r.can, bottom + 8, 1, 10, "#337e88");
      }
      ctx.stroke();
      const p = stateAt(data, time).pressure;
      if (p) {
        ctx.fillStyle = "#00388d";
        ctx.beginPath();
        ctx.arc(x(p.t), y(p.value), 5, 0, 2 * Math.PI);
        ctx.fill();
      }
    } else
      for (const e of data.events)
        rect(
          e.t,
          y(total(e)),
          Math.max(1, x(e.end) - x(e.t) - 1),
          bottom - y(total(e)),
          e.t <= time && e.end >= time ? "#155ed3" : "#82b0f7",
        );
    for (let i = 0; i <= 4; i++)
      label(
        ((lo + (span * i) / 4) / 1000).toFixed(1) + "s",
        x(lo + (span * i) / 4) - (i === 4 ? 30 : 8),
        h - 9,
      );
  } else {
    if (data.frames.length)
      for (const f of data.frames) rect(f.t, 6, 1.4, 14, "#729ad2");
    for (const p of data.pressure) rect(p.t, 27, 1.2, 12, "#267e8c");
    for (const e of data.events) {
      if (e.label === "Frame gap")
        rect(e.t, 3, x(e.end) - x(e.t), 22, "#f9d8ad");
      else rect(e.t, 24, Math.max(3, x(e.end) - x(e.t) - 1), 15, "#165bcc");
    }
  }
  rect(time, 0, 2, h, "#112942");
}
function total(e) {
  return Object.values(e?.counts || {}).reduce((a, b) => a + b, 0);
}
function seek(t) {
  if (!data) return;
  time = Math.min(data.duration, Math.max(0, t));
  const s = stateAt(data, time),
    f = s.frame,
    p = s.pressure;
  $("scrub").value = time;
  $("now").textContent = fmt(time);
  $("scrub").setAttribute("aria-valuetext", fmt(time));
  const idx = floorIndex(rows, time);
  $("prev").disabled = time <= 0;
  $("next").disabled = idx >= rows.length - 1 && time >= data.duration;
  $("index").textContent =
    stepUnit() + " " + (idx < 0 || s.gap ? "—" : idx + 1) + " / " + rows.length;
  if (f !== lastFrame) {
    lastFrame = f;
    if (data.kind === "vision" || data.hasInference)
      scene?.update(s.objects || [], f?.surfaces || []);
  }
  photo(f, s.gap);
  if (data.kind === "vision") {
    const objects = s.objects;
    metrics([
      ["Source frame", f ? "#" + f.index : "—"],
      ["Three-view span", ms(f?.span)],
      ["Tracked arrays", objects?.length ?? "—"],
      ["Recording gaps", data.stats.gaps],
    ]);
    $("tags").replaceChildren(...trackTags(objects));
    if (!objects?.length)
      $("tags").textContent = s.gap
        ? "Gap · observations unavailable"
        : "No array identified at this time";
    if (f?.unverified_ids?.length) {
      if (!objects?.length) $("tags").replaceChildren();
      $("tags").append(
        node(
          "span",
          "Missing source frame · hidden " +
            f.unverified_ids.map((id) => "#" + id).join(", "),
        ),
      );
    }
    $("note").textContent = s.gap
      ? "Recording gap. Dynamic objects hidden."
      : "Fixed modules are references. Tracked objects are visual estimates. Drag to orbit and scroll to zoom.";
  } else if (data.kind === "pressure") {
    const delay =
      p?.can != null
        ? p.can - Number(BigInt(p.end) - BigInt(p.start)) / 2e6 - p.t
        : null;
    metrics([
      ["Driver value", p ? p.value.toFixed(4) : "—"],
      ["CAN log minus return", ms(delay)],
      ["Three-view span", ms(f?.span)],
      ["Read minus top frame", ms(f && p ? p.t - f.t : null)],
    ]);
    $("tags").textContent =
      data.stats.hz.toFixed(2) +
      " Hz · " +
      (data.stats.can_matches != null
        ? data.stats.can_matches + " CAN values verified"
        : "CAN unverified") +
      (f ? " · Frame #" + f.index : "");
    if (data.hasInference) {
      $("tags").append(...trackTags(s.objects));
      if (!s.objects?.length)
        $("tags").append(
          node("span", s.objects ? "No arrays detected" : "No observations"),
        );
    }
    $("note").textContent =
      "Blue · pressure at read midpoint. Teal ticks · CAN log times. " +
      (data.stats.clock_half_width_ms != null
        ? "Clock interval ±" +
          ms(data.stats.clock_half_width_ms) +
          ". Physical alignment unverified."
        : "No camera alignment.");
  } else {
    metrics([
      ["Window", s.event?.label || "Between"],
      ["Messages", s.event ? total(s.event) : "—"],
      ["Position feedback", s.event ? s.event.counts.position || 0 : "—"],
      ["Completion messages", s.event ? s.event.counts.completed || 0 : "—"],
    ]);
    $("tags").textContent = s.event?.detail || "No current command window";
  }
  const active =
    marks.find((m) => m.t === time && m.end === time) ??
    marks[floorIndex(marks, time)];
  const cur = $("list").querySelector("[aria-current=true]");
  const next = active && active.end >= time ? active.button : null;
  if (cur !== next) {
    cur?.removeAttribute("aria-current");
    next?.setAttribute("aria-current", "true");
  }
  if (data.kind !== "vision") graph($("signal"), true);
  graph($("rail"), false);
}
function stepUnit() {
  return data.frames.length
    ? "Group"
    : data.pressure.length
      ? "Read"
      : "Window";
}
function jump(dir) {
  if (!data) return;
  pause();
  const idx = floorIndex(rows, time);
  const k = dir < 0 && idx >= 0 && time > rows[idx].t + 0.01 ? idx : idx + dir;
  seek(rows[k]?.t ?? (dir < 0 ? 0 : data.duration));
}
function pause() {
  playing = false;
  cycle++;
  $("play").textContent = "▶ Play";
}
function toggle() {
  if (!data) return;
  if (playing) {
    pause();
    return;
  }
  if (time >= data.duration) seek(0);
  playing = true;
  const ticket = ++cycle;
  prior = performance.now();
  $("play").textContent = "Ⅱ Pause";
  function step(now) {
    if (!playing || cycle !== ticket) return;
    if (now - prior >= 30) {
      seek(time + (now - prior) * Number($("speed").value));
      prior = now;
    }
    if (time >= data.duration) pause();
    else requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
}
function list() {
  $("filter").hidden = !(data.pressure.length && data.events.length);
  $("pressureOnly").checked = false;
  marks = data.events.map((e) => ({ ...e }));
  if (data.pressure.length) {
    for (const [field, label] of [
      ["min", "Lowest pressure"],
      ["max", "Highest pressure"],
      ["lag", "Longest log delay"],
    ]) {
      const calc = (r) =>
        field === "lag"
          ? r.can == null
            ? -Infinity
            : r.can - r.t - Number(BigInt(r.end) - BigInt(r.start)) / 2e6
          : r.value * (field === "min" ? -1 : 1);
      const p = data.pressure.reduce((a, b) => (calc(a) >= calc(b) ? a : b));
      if (Number.isFinite(calc(p)))
        marks.push({
          t: p.t,
          end: p.t,
          label,
          detail:
            field === "lag"
              ? ms(calc(p)) + " after response"
              : p.value.toFixed(5) + " · driver output",
        });
    }
  }
  marks.sort((a, b) => a.t - b.t);
  // Preserve all simultaneous observations before adding DOM references.
  data.events = marks.map((mark) => ({ ...mark }));
  $("eventTitle").textContent = "Jump to a moment · " + marks.length;
  $("list").replaceChildren();
  for (const mark of marks) {
    const b = node("button", fmt(mark.t));
    b.append(
      node("b", mark.label),
      node(
        "span",
        Object.entries(tagNames).reduce(
          (v, [k, name]) => v.replaceAll(k, name),
          mark.detail,
        ),
      ),
    );
    mark.button = b;
    b.onclick = () => {
      pause();
      seek(mark.label === "Frame gap" ? (mark.t + mark.end) / 2 : mark.t);
    };
    $("list").append(b);
  }
  if (!marks.length) $("list").append(node("p", "No changes detected."));
  $("list").scrollTop = 0;
}
$("pressureOnly").onchange = () => {
  let count = 0;
  for (const m of marks) {
    m.button.hidden =
      $("pressureOnly").checked &&
      ["Track change", "Frame gap"].includes(m.label);
    if (!m.button.hidden) count++;
  }
  $("eventTitle").textContent = "Jump to a moment · " + count;
  $("list").scrollTop = 0;
};
function reportError(text, retry) {
  const box = $("alert");
  box.hidden = false;
  box.textContent = text;
  const button = node("button", "Retry");
  button.onclick = retry;
  box.append(button);
}
async function fetchJSON(path) {
  const r = await fetch(path);
  if (!r.ok) throw new Error("Recording unavailable");
  return r.json();
}
async function select(id) {
  const ticket = ++epoch;
  pause();
  $("alert").hidden = true;
  let next;
  try {
    next = await fetchJSON((library.prefix || "") + "/session/" + id + ".json");
  } catch {
    if (ticket !== epoch) return;
    $("session").value = String(key ?? id);
    reportError(
      "Could not load the selected recording. Check the replay server.",
      () => select(id),
    );
    return;
  }
  if (ticket !== epoch) return;
  key = id;
  data = next;
  loadId++;
  shown = "";
  clearPhoto("Loading frame…");
  $("session").value = id;
  lastFrame = null;
  const vision = data.kind === "vision",
    pressure = data.kind === "pressure";
  data.hasInference = pressure && data.frames.some((f) => f.objects !== null);
  data.hasContinuity = data.frames.some((f) => f.continued?.length);
  $("tags").classList.toggle("with-continuity", data.hasContinuity);
  rows = data.frames.length
    ? data.frames
    : pressure
      ? data.pressure
      : data.events;
  $("scrub").max = data.duration;
  $("end").textContent = fmt(data.duration);
  $("origin").textContent = data.origin
    ? data.origin.slice(0, 19).replace("T", " ") + " UTC · local replay"
    : "Relative time · no absolute clock";
  $("mode").textContent =
    (data.hasInference ? "3D estimates + pressure" : kind[data.kind]) +
    (pressure && data.frames.length
      ? data.stats.image_count
        ? " + camera images"
        : " + camera timestamps"
      : "");
  $("title").textContent = vision
    ? "3D deck · inferred"
    : pressure
      ? "Pressure · driver output"
      : "CAN messages per window";
  $("stage").classList.toggle("joint", data.hasInference);
  detail = false;
  $("zoom").hidden = !pressure || data.duration <= 2000;
  $("zoom").textContent = "2 s detail";
  $("quality").textContent = data.hasContinuity
    ? "Continued · time since last detection. Multiple views still match. Poses and IDs unverified. Fixed modules are references."
    : data.hasInference
      ? "Estimated from recorded frames. Identity and pose unverified. Fixed modules are references."
      : vision
        ? "IDs follow the tracker. A lost ID does not establish removal."
        : pressure
          ? "Idle capture. No motion or exposure timing measured."
          : "Window counts only. No position or pressure samples.";
  $("scene").hidden = $("reset").hidden = !(vision || data.hasInference);
  $("signal").hidden = vision;
  if (data.hasInference) $("title").textContent = "Inferred deck & pressure";
  $("cameraTitle").textContent =
    data.kind === "actions" ? "Command record" : "Camera";
  $("angles").hidden = !data.stats.image_count;
  $("empty").hidden = true;
  $("legend").textContent = vision
    ? "Camera groups in blue · Amber spans mark intervals of 0.5 s or longer · Dark ticks mark track changes"
    : pressure
      ? "Camera groups in blue · Pressure reads in teal · Select a point to seek"
      : "Bars represent recorded command windows. Click to seek.";
  if (data.kind === "actions")
    $("note").textContent =
      "Messages are counted over each window. Individual message times, pressure and motion trajectories are unavailable.";
  list();
  seek(pressure && data.frames[0]?.t < 100 ? data.frames[0].t : 0);
  if (vision || data.hasInference) await loadModel(ticket);
}
async function loadModel(ticket) {
  $("empty").hidden = false;
  $("empty").textContent = "Loading the deck model…";
  try {
    if (!library.model)
      throw new Error("Model not provided. Camera replay is available.");
    sceneReady ??= import("./scene.mjs").then((m) =>
      m.createScene($("scene"), library.prefix),
    );
    scene = await sceneReady;
    if (ticket !== epoch) return;
    $("empty").hidden = true;
    $("reset").hidden = false;
    lastFrame = null;
    seek(time);
  } catch (error) {
    sceneReady = null;
    if (ticket !== epoch) return;
    $("empty").textContent = error.message;
    if (library.model) {
      const b = node("button", "Retry 3D");
      b.onclick = () => loadModel(epoch);
      $("empty").append(b);
    }
    $("reset").hidden = true;
  }
}
async function init() {
  try {
    library = await fetchJSON("/library.json");
    $("session").replaceChildren(
      ...library.sessions.map(
        (s, i) => new Option(i + 1 + " · " + kind[s.kind] + " · " + s.name, i),
      ),
    );
    await select(0);
  } catch {
    reportError(
      "Recordings could not be opened. Check the local server.",
      init,
    );
  }
}
function save(all) {
  if (!data) return;
  const name = library.sessions[key].name;
  const at = (t) => snapshot(data, name, t);
  const ticks = all
    ? [
        ...new Set([...rows, ...data.pressure, ...data.events].map((r) => r.t)),
      ].sort((a, b) => a - b)
    : [time];
  const payload = all
    ? ticks.map((t) => JSON.stringify(at(t))).join("\n") + "\n"
    : JSON.stringify(at(time), null, 2);
  const link = document.createElement("a");
  link.href = URL.createObjectURL(
    new Blob([payload], { type: "application/octet-stream" }),
  );
  link.download = all
    ? name + "-timeline.jsonl"
    : name + "-" + time.toFixed(3) + "ms.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 3000);
}
$("session").onchange = (e) => select(Number(e.target.value));
$("zoom").onclick = () => {
  detail = !detail;
  $("zoom").textContent = detail ? "Full trace" : "2 s detail";
  seek(time);
};
$("save").onclick = () => save(false);
$("export").onclick = () => save(true);
$("prev").onclick = () => jump(-1);
$("next").onclick = () => jump(1);
$("play").onclick = toggle;
$("reset").onclick = () => scene?.reset();
$("scrub").oninput = (e) => {
  pause();
  seek(Number(e.target.value));
};
function setAngle(view) {
  angle = view;
  for (const b of $("angles").children)
    b.setAttribute("aria-pressed", String(b.dataset.angle === view));
  if (data) seek(time);
}
for (const b of $("angles").children)
  b.onclick = () => setAngle(b.dataset.angle);
setAngle("top");
for (const id of ["signal", "rail"])
  $(id).onclick = (e) => {
    if (!data) return;
    const large = id === "signal";
    pause();
    const [lo, span] = bounds(large);
    seek(
      lo +
        ((e.offsetX - (large ? 62 : 7)) /
          ($(id).clientWidth - (large ? 81 : 14))) *
          span,
    );
  };
window.addEventListener("keydown", (e) => {
  if (e.altKey || e.ctrlKey || e.metaKey || e.target.tagName === "SELECT")
    return;
  if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
    e.preventDefault();
    jump(e.key === "ArrowLeft" ? -1 : 1);
  }
  if (e.key === " " && e.target.tagName !== "BUTTON") {
    e.preventDefault();
    toggle();
  }
});
window.addEventListener("resize", () => seek(time));
document.addEventListener("visibilitychange", () => {
  if (document.hidden) pause();
});
init();
