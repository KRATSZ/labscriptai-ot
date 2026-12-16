import test from "node:test";
import assert from "node:assert/strict";
import { snapshot } from "./state.mjs";

const sample = {
  t: 300,
  value: 1,
  can: 311,
  start: "1797403627734319806",
  end: "1797403627747887723",
};
const recording = {
  kind: "pressure",
  pressure: [sample],
  frames: [
    { index: 1, t: 0, objects: [{ id: 10 }], images: { top: "a.jpg" } },
    { index: 2, t: 600, objects: [], images: {} },
  ],
  events: [{ label: "Frame gap", t: 0, end: 600 }],
};
test("never carry an old frame, mesh or image across a known gap", () => {
  const s = snapshot(recording, "test", 300);
  assert.equal(s.frame_gap, true);
  assert.equal(s.frame_index, null);
  assert.equal(s.pressure.start, sample.start);
  assert.equal(s.inferred_objects, null);
  assert.deepEqual(s.image_files, {});
  assert.deepEqual(snapshot(recording, "test", 600).inferred_objects, []);
});
test("current difference and nearest sampled difference are distinct", () => {
  const data = {
    ...recording,
    frames: [{ t: 194, read: 0, gap: -3 }, { t: 325 }],
    events: [],
  };
  const s = snapshot(data, "test", 300);
  assert.equal(s.read_minus_top_ms, 106);
  assert.equal(s.nearest_read_minus_top_ms, -3);
  assert.equal(snapshot(data, "test", 194).pressure, null);
});
test("command records remain separate from pressure and images", () => {
  const data = {
    kind: "actions",
    frames: [],
    pressure: [],
    events: [{ t: 1, end: 7, label: "Command 01" }],
  };
  const s = snapshot(data, "test", 5);
  assert.equal(s.command_window.label, "Command 01");
  assert.equal(s.pressure, null);
  assert.equal(s.frame_index, null);
  assert.equal(snapshot(data, "test", 10).command_window, null);
});
test("preserve concurrent gap, track and pressure landmarks in JSON", () => {
  const events = ["Track change", "Frame gap", "Highest pressure"].map(
    (label) => ({ t: 300, end: label === "Frame gap" ? 900 : 300, label }),
  );
  const data = { ...recording, events };
  assert.deepEqual(snapshot(data, "test", 300).events, events);
  assert.equal(snapshot(data, "test", 400).events[0].label, "Frame gap");
});
