// Optional visual benchmark. Start sim.web_player with flex_model_inspection.py,
// then pass its viewer URL and an empty output directory to this script.
const { mkdir, writeFile } = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");

const views = [
  { name: "cabin", mode: "machine", position: [.69, -1.58, .77], target: [.05, .14, .284], fov: 38 },
  { name: "tool", mode: "deck", position: [.125, -.245, .225], target: [-.014, .109, .136], fov: 35 },
  { name: "modules", mode: "deck", position: [-.31, -.46, .43], target: [-.1, .156, .055], fov: 33 },
];

async function measure(page, pose, output) {
  await page.locator("#view").selectOption(pose.mode);
  await page.evaluate(({ position, target, fov }) => {
    const { camera, controls } = window.__flex;
    camera.position.fromArray(position);
    controls.target.fromArray(target);
    camera.fov = fov;
    camera.updateProjectionMatrix();
    controls.update();
  }, pose);
  await page.waitForTimeout(350);
  await page.locator("#stage canvas").screenshot({ path: path.join(output, pose.name + ".png") });
  return page.evaluate(async ({ position }) => {
    const { renderer, camera, controls } = window.__flex;
    const gl = renderer.getContext();
    const debug = gl.getExtension("WEBGL_debug_renderer_info");
    const intervals = [];
    let previous;
    for (let frame = 0; frame < 106; frame++) {
      const offset = camera.position.clone().fromArray(position).sub(controls.target);
      offset.applyAxisAngle(camera.up, .08 * Math.sin(frame / 15));
      camera.position.copy(controls.target).add(offset);
      controls.update();
      const now = await new Promise(requestAnimationFrame);
      if (frame >= 10) intervals.push(now - previous);
      previous = now;
    }
    const elapsed = intervals.reduce((a, b) => a + b, 0);
    intervals.sort((a, b) => a - b);
    return {
      samples: intervals.length, fps: 1000 * intervals.length / elapsed,
      p50_ms: intervals[48], p95_ms: intervals[91],
      draw_calls: renderer.info.render.calls, triangles: renderer.info.render.triangles,
      gpu: debug ? gl.getParameter(debug.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER),
      framebuffer: [renderer.domElement.width, renderer.domElement.height],
    };
  }, pose);
}

async function main(url, output) {
  if (!url || !output) throw new Error("Usage: node measure_model_preview.cjs VIEWER_URL OUTPUT_DIRECTORY");
  await mkdir(output, { recursive: true });
  const browser = await chromium.launch({
    executablePath: process.env.CHROME_BIN,
    args: process.platform === "darwin" ? ["--enable-gpu", "--use-angle=metal"] : [],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 880 }, deviceScaleFactor: 1 });
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("console", message => {
      if (message.type() === "error" && /shader|WebGL/i.test(message.text())) errors.push(message.text());
    });
    await page.goto(url);
    await page.waitForFunction(() => window.__flex && !window.__flexError);
    await page.addStyleTag({ content: "#stage{width:960px!important;height:600px!important;min-height:0!important;}" });
    await page.evaluate(() => window.dispatchEvent(new Event("resize")));
    await page.locator("#time").fill("3.86");
    const report = { browser: browser.version(), time_s: 3.86, views: {} };
    for (const pose of views) report.views[pose.name] = await measure(page, pose, output);
    report.idle = await page.evaluate(async () => {
      const { renderer } = window.__flex;
      const start = renderer.info.render.frame;
      for (let i = 0; i < 60; i++) await new Promise(requestAnimationFrame);
      return { display_intervals: 60, scene_redraws: renderer.info.render.frame - start };
    });
    const renderError = await page.evaluate(() => window.__flexError);
    if (renderError) errors.push(renderError);
    if (errors.length) throw new Error(errors.join("\n"));
    await writeFile(path.join(output, "performance.json"), JSON.stringify(report, null, 2) + "\n");
  } finally {
    await browser.close();
  }
}

main(...process.argv.slice(2)).catch(error => { console.error(error); process.exitCode = 1; });
