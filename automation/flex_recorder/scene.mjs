// Passive replay of the Flex cutaway. All browser dependencies are local.
const vector = (v) =>
  Array.isArray(v) && v.length === 3 && v.every(Number.isFinite);
const meters = (xyz) => xyz.map((v) => v / 1000);

export async function createScene(container, base = "") {
  const canvas = document.createElement("canvas");
  const context = canvas.getContext("webgl2", { antialias: true });
  if (!context)
    throw new Error(
      "The 3D view requires WebGL 2. Camera playback is still available.",
    );
  const [THREE, { OrbitControls }, response] = await Promise.all([
    import(base + "/model/three.module.js"),
    import(base + "/model/OrbitControls.js"),
    fetch(base + "/model/deck.json"),
  ]);
  if (!response.ok) throw new Error("The Flex model is unavailable.");
  const data = await response.json();
  const point = (xyz) => meters(xyz.map((v, i) => v + data.offset[i]));
  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(35, 1, 0.005, 8);
  camera.up.set(0, 0, 1);
  const renderer = new THREE.WebGLRenderer({ canvas, context });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
  renderer.toneMapping = THREE.ACESFilmicToneMapping;
  scene.background = new THREE.Color(0xe8ecf1);
  scene.add(
    new THREE.HemisphereLight(0xe8f5ff, 0x172026, 0.95),
    new THREE.AmbientLight(0xffffff, 0.42),
  );
  const key = new THREE.DirectionalLight(0xfff4df, 2.05);
  key.position.set(0.55, -0.8, 1.7);
  const fill = new THREE.DirectionalLight(0x9cc9ff, 0.62);
  fill.position.set(-1.1, 0.7, 0.9);
  scene.add(key, fill);

  const controls = new OrbitControls(camera, canvas);
  controls.minDistance = 0.08;
  controls.maxDistance = 3;
  controls.maxPolarAngle = Math.PI * 0.49;
  const resources = new Set();
  function keep(resource) {
    resources.add(resource);
    return resource;
  }
  const textures = new Map(),
    meshes = new Map(),
    prototypes = new Map();
  const loader = new THREE.TextureLoader();

  function geometry(g) {
    if (g.type === "box")
      return keep(new THREE.BoxGeometry(...g.size.map((x) => 2 * x)));
    if (g.type === "cylinder") {
      const [r, h] = g.size;
      return keep(
        new THREE.CylinderGeometry(r, r, h * 2, 24).rotateX(Math.PI / 2),
      );
    }
    if (meshes.has(g.mesh)) return meshes.get(g.mesh);
    const source = g.vertices ? g : data.meshes[g.mesh];
    const geo = keep(new THREE.BufferGeometry());
    geo.setAttribute(
      "position",
      new THREE.Float32BufferAttribute(source.positions || source.vertices, 3),
    );
    if (source.uv?.length)
      geo.setAttribute("uv", new THREE.Float32BufferAttribute(source.uv, 2));
    geo.setIndex(source.indices || source.faces);
    geo.computeVertexNormals();
    if (g.mesh != null) meshes.set(g.mesh, geo);
    return geo;
  }

  function build(items) {
    const group = new THREE.Group();
    for (const g of items) {
      const [r, green, b, opacity] = g.rgba;
      const material = keep(
        new THREE.MeshStandardMaterial({
          color: new THREE.Color(r, green, b),
          map: textures.get(g.tex) || null,
          opacity,
          transparent: opacity < 0.99,
          depthWrite: opacity > 0.9,
          roughness: g.roughness ?? 0.42,
          metalness: g.metalness ?? (r > 0.4 ? 0.28 : 0.08),
          side: THREE.DoubleSide,
        }),
      );
      const mesh = new THREE.Mesh(geometry(g), material);
      if (g.pos) {
        mesh.position.set(...g.pos);
        const [w, x, y, z] = g.quat;
        mesh.quaternion.set(x, y, z, w);
      }
      group.add(mesh);
    }
    return group;
  }

  // Use the same top-center anchor and undirected lattice angle as PR #15.
  function prototype(name) {
    if (!prototypes.has(name)) {
      const spec = data.models[name];
      const obj = build(spec.geoms || spec.pieces);
      obj.position.set(...meters(spec.origin));
      const pivot = new THREE.Group();
      pivot.add(obj);
      prototypes.set(name, pivot);
    }
    return prototypes.get(name);
  }

  const active = new Map();
  const cloud = new THREE.Points(
    new THREE.BufferGeometry(),
    keep(
      new THREE.PointsMaterial({
        color: 0x096aff,
        size: 4,
        sizeAttenuation: false,
        toneMapped: false,
      }),
    ),
  );
  cloud.visible = false;
  scene.add(cloud);
  let pending = 0,
    disposed = false;
  function render() {
    if (disposed || pending) return;
    pending = requestAnimationFrame(() => {
      pending = 0;
      renderer.render(scene, camera);
    });
  }
  function update(objects, surfaces = []) {
    if (disposed) return;
    const visible = new Set();
    for (const g of objects || []) {
      if (
        !["matched", "confirmed"].includes(g?.status) ||
        !Object.hasOwn(data.models, g.model) ||
        !vector(g.center) ||
        !Number.isFinite(g.yaw)
      )
        continue;
      const id = JSON.stringify([g.id, g.model]);
      if (!active.has(id)) {
        const obj = prototype(g.model).clone();
        scene.add(obj);
        active.set(id, obj);
      }
      const obj = active.get(id);
      obj.position.set(...point(g.center));
      obj.rotation.z = THREE.MathUtils.degToRad(((g.yaw + 90) % 180) - 90);
      visible.add(id);
    }
    for (const [id, obj] of active) {
      if (!visible.has(id)) {
        scene.remove(obj);
        active.delete(id);
      }
    }
    const points = (surfaces || [])
      .flatMap((s) => s.points_mm || [])
      .filter(vector)
      .flatMap(point);
    cloud.visible = points.length > 0;
    if (cloud.visible) {
      cloud.geometry.dispose();
      cloud.geometry = new THREE.BufferGeometry();
      cloud.geometry.setAttribute(
        "position",
        new THREE.Float32BufferAttribute(points, 3),
      );
    }
    render();
  }

  function reset() {
    camera.position.set(0.19, -0.57, 0.8);
    controls.target.set(0.033, 0.055, 0.01);
    controls.update();
    render();
  }
  function resize() {
    const w = Math.max(1, container.clientWidth),
      h = Math.max(1, container.clientHeight);
    renderer.setSize(w, h, false);
    camera.aspect = w / h;
    camera.fov =
      2 *
      THREE.MathUtils.radToDeg(
        Math.atan(Math.max(0.326, 0.472 / camera.aspect)),
      );
    camera.updateProjectionMatrix();
    render();
  }
  const observer = new ResizeObserver(resize);
  function dispose() {
    disposed = true;
    cancelAnimationFrame(pending);
    observer.disconnect();
    controls.removeEventListener("change", render);
    controls.dispose();
    for (const resource of resources) resource.dispose();
    cloud.geometry.dispose();
    renderer.dispose();
    canvas.remove();
  }

  try {
    await Promise.all(
      Object.entries(data.textures).map(async ([index, file]) => {
        const map = keep(
          await loader.loadAsync(base + "/model/" + encodeURIComponent(file)),
        );
        map.colorSpace = THREE.SRGBColorSpace;
        if (file !== "deck.png") {
          map.wrapT = THREE.RepeatWrapping;
          map.repeat.y = -1;
          map.offset.y = 1;
        }
        textures.set(Number(index), map);
      }),
    );
    for (const [body, transform] of Object.entries(data.home)) {
      const obj = build(data.fixed.filter((g) => g.body === Number(body)));
      const [x, y, z, a, b, c, d, e, f, g, h, i] = transform;
      obj.matrixAutoUpdate = false;
      obj.matrix.set(a, b, c, x, d, e, f, y, g, h, i, z, 0, 0, 0, 1);
      scene.add(obj);
    }
    for (const fixture of data.fixtures) {
      const obj = build(fixture.pieces);
      obj.position.set(...point(fixture.anchor));
      scene.add(obj);
    }
    canvas.style.cssText =
      "display:block;width:100%;height:100%;touch-action:none";
    canvas.setAttribute(
      "aria-label",
      "Flex deck. Drag to rotate, scroll or pinch to zoom.",
    );
    container.append(canvas);
    controls.addEventListener("change", render);
    observer.observe(container);
    resize();
    reset();
    return { update, dispose, reset };
  } catch (error) {
    dispose();
    throw new Error("Could not display the Flex model.", { cause: error });
  }
}
