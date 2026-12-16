// All times discussed here are milliseconds on one recording's local timeline.
export function floorIndex(rows, time) {
  let a = 0,
    b = rows.length;
  while (a < b) {
    const m = (a + b) >> 1;
    if (rows[m].t <= time) a = m + 1;
    else b = m;
  }
  return a - 1;
}
export function closest(rows, time) {
  let i = floorIndex(rows, time);
  if (i < 0) return rows[0] ?? null;
  if (i + 1 < rows.length && rows[i + 1].t - time < time - rows[i].t) i++;
  return rows[i];
}
export function stateAt(data, t) {
  const i = floorIndex(data.frames, t);
  const frame = data.frames[i],
    next = data.frames[i + 1];
  const missing =
    frame &&
    t > frame.t &&
    (next
      ? next.t - frame.t >= 500 || frame.tracking_epoch !== next.tracking_epoch
      : t - frame.t > 100);
  const f = frame && !missing ? frame : null;
  const near = closest(data.pressure, t);
  const p = near && Math.abs(near.t - t) <= 50 ? near : null;
  const event = data.events[floorIndex(data.events, t)];
  return {
    t,
    frame: f,
    pressure: p,
    event: event && event.end >= t ? event : null,
    gap: !!frame && !f,
    // Display only this frame's recorded estimates, even when seeking backwards.
    objects: f?.objects ? f.objects.concat(f.continued ?? []) : null,
  };
}
export function snapshot(data, name, t) {
  const s = stateAt(data, t);
  const events = data.events.filter((e) => e.t === t || (e.t < t && t < e.end));
  return {
    schema: "flex.observation.v1",
    recording: name,
    kind: data.kind,
    origin_utc: data.origin,
    elapsed_ms: t,
    clock_half_width_ms: data.stats?.clock_half_width_ms ?? null,
    pressure_units: "driver output",
    frame_index: s.frame?.index ?? null,
    tracking_epoch: s.frame?.tracking_epoch ?? null,
    frame_time_ms: s.frame?.t ?? null,
    camera_span_ms: s.frame?.span ?? null,
    camera_times_ms: s.frame?.times ?? null,
    image_files: s.frame?.images ?? {},
    frame_gap: s.gap,
    pressure: s.pressure,
    event: events.find((e) => e.t === e.end) ?? events[0] ?? s.event,
    events,
    nearest_read_index: s.frame?.read ?? null,
    nearest_read_minus_top_ms: s.frame?.gap ?? null,
    read_minus_top_ms: s.frame && s.pressure ? s.pressure.t - s.frame.t : null,
    measured_surfaces: s.frame?.surfaces ?? null,
    registered_views: s.frame?.registered_views ?? null,
    command_window: data.kind === "actions" ? s.event : null,
    lost: s.frame?.lost ?? null,
    inferred_objects: s.frame?.objects ?? null,
    continued_objects: s.frame?.continued ?? null,
    unverified_track_ids: s.frame?.unverified_ids ?? [],
    physical_pose_verified: false,
    observation_only: true,
  };
}
