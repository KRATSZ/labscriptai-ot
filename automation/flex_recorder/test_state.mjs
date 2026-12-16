import test from "node:test";
import assert from "node:assert/strict";
import { snapshot, stateAt } from "./state.mjs";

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
  assert.equal(s.continued_objects, null);
  assert.deepEqual(s.image_files, {});
  assert.deepEqual(snapshot(recording, "test", 600).inferred_objects, []);
});
test("only playback combines raw and continued tracks and only for that frame", () => {
  const direct = { id: 1, refinement: { method: "spatial" } };
  const held = { id: 2, supported: 0, continuity: { age_ms: 60 } };
  const data = {
    ...recording,
    frames: [
      { t: 0, objects: [{ id: 2 }] },
      {
        t: 60,
        objects: [direct],
        continued: [held],
        lost: ["C3"],
        unverified_ids: [12],
      },
      { t: 120, objects: [direct], continued: [] },
    ],
    events: [],
  };
  assert.deepEqual(stateAt(data, 60).objects, [direct, held]);
  assert.deepEqual(stateAt(data, 120).objects, [direct]);
  const s = snapshot(data, "example", 60);
  assert.deepEqual(s.inferred_objects, [direct]);
  assert.deepEqual(s.continued_objects, [held]);
  assert.deepEqual(s.unverified_track_ids, [12]);
  assert.deepEqual(snapshot(data, "example", 120).unverified_track_ids, []);
  assert.deepEqual(s.lost, ["C3"]);
  assert.equal(snapshot(data, "example", 0).continued_objects, null);
  assert.deepEqual(snapshot(data, "example", 120).continued_objects, []);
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

test("never carry a displayed pose across a short stream restart", () => {
  const data = {
    ...recording,
    frames: [
      { index: 1, t: 0, tracking_epoch: 1, objects: [{ id: 10 }] },
      { index: 2, t: 200, tracking_epoch: 2, objects: [{ id: 11 }] },
    ],
  };
  assert.equal(snapshot(data, "clip", 0).tracking_epoch, 1);
  assert.equal(snapshot(data, "clip", 100).frame_gap, true);
  assert.equal(stateAt(data, 100).objects, null);
  assert.equal(snapshot(data, "clip", 200).tracking_epoch, 2);
});
