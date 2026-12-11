/* 6-Planet Deep Cosmic Obsidian 3D Star Constellation (Serial 1 -> 6 Connection) */
(function () {
  "use strict";

  const PLANET_SPECS = [
    { id: "news_expert", name: "1. News", role: "MACRO", color: "#06B6D4", radius: 0.36, pos: [-4.4, 1.3, 0.8] },
    { id: "entry_expert", name: "2. Entry", role: "MTF", color: "#22C55E", radius: 0.40, pos: [-2.5, -1.1, -1.5] },
    { id: "risk_officer", name: "3. Risk", role: "AUDIT", color: "#A855F7", radius: 0.38, pos: [-0.5, 1.25, -0.4] },
    { id: "trade_council", name: "4. Council", role: "VOTE", color: "#38BDF8", radius: 0.46, pos: [1.35, -0.65, 1.2] },
    { id: "execution", name: "5. Exec", role: "CAPITAL", color: "#F59E0B", radius: 0.40, pos: [3.0, 1.2, -0.5] },
    { id: "management_expert", name: "6. Mgmt", role: "TRADES", color: "#14B8A6", radius: 0.38, pos: [4.45, -0.95, 0.85] },
  ];

  // Primary serial execution chain 1 -> 2 -> 3 -> 4 -> 5 -> 6
  const PRIMARY_LINKS = [
    ["news_expert", "entry_expert"],
    ["entry_expert", "risk_officer"],
    ["risk_officer", "trade_council"],
    ["trade_council", "execution"],
    ["execution", "management_expert"],
  ];

  // Secondary subtle star constellation filaments
  const CONSTELLATION_WEB = [
    ["news_expert", "risk_officer"],
    ["entry_expert", "trade_council"],
    ["risk_officer", "execution"],
    ["trade_council", "management_expert"],
  ];

  let THREE = null;
  let renderer = null;
  let scene = null;
  let camera = null;
  let controls = null;
  let containerEl = null;
  let labelsLayer = null;
  let nodes = [];
  let beams = [];
  let stars = null;
  let raycaster = null;
  let pointer = null;
  let isInit = false;
  let initFailed = false;
  let currentStageMap = {};
  let currentSelectedId = null;
  let lastInteractionAt = 0;

  const HOME_CAM = { x: 0, y: 1.6, z: 11.2 };
  let desiredCam = null;
  let desiredTarget = null;
  let WORLD_UP = null;
  let flying = false;
  let inView = true;
  let spinYaw = 0;
  let spinPitch = 0;
  const activePointers = new Map();

  // Trackball rotation around the camera's own axes: no pole lock, so the scene turns freely
  // left, right, up and down (and all the way over) instead of stopping at the top/bottom.
  function rotateView(yaw, pitch) {
    const offset = camera.position.clone().sub(controls.target);
    const forward = offset.clone().normalize().negate();
    const right = new THREE.Vector3().crossVectors(forward, camera.up).normalize();
    const up = new THREE.Vector3().crossVectors(right, forward).normalize();
    const q = new THREE.Quaternion()
      .setFromAxisAngle(up, yaw)
      .multiply(new THREE.Quaternion().setFromAxisAngle(right, pitch));
    offset.applyQuaternion(q);
    camera.up.copy(up).applyQuaternion(q).normalize();
    camera.position.copy(controls.target).add(offset);
    camera.lookAt(controls.target);
  }

  function checkWebGL() {
    try {
      const c = document.createElement("canvas");
      return Boolean(window.WebGLRenderingContext && (c.getContext("webgl2") || c.getContext("webgl")));
    } catch (_) {
      return false;
    }
  }

  function loadScript(src) {
    return new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = src;
      s.async = true;
      s.onload = resolve;
      s.onerror = reject;
      document.head.appendChild(s);
    });
  }

  async function ensureThree() {
    if (THREE) return true;
    try {
      if (!window.THREE) await loadScript("https://cdn.jsdelivr.net/npm/three@0.128.0/build/three.min.js");
      THREE = window.THREE;
      return Boolean(THREE);
    } catch (_) {
      return false;
    }
  }

  function createGlowTexture(hexColor) {
    const c = document.createElement("canvas");
    c.width = 128;
    c.height = 128;
    const ctx = c.getContext("2d");
    const grad = ctx.createRadialGradient(64, 64, 4, 64, 64, 64);
    grad.addColorStop(0, "#ffffff");
    grad.addColorStop(0.28, hexColor);
    grad.addColorStop(0.65, hexColor + "44");
    grad.addColorStop(1, "rgba(0,0,0,0)");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, 128, 128);
    return new THREE.CanvasTexture(c);
  }

  function createAtmosphereShader(hexColor) {
    return new THREE.ShaderMaterial({
      uniforms: {
        uColor: { value: new THREE.Color(hexColor) },
        uIntensity: { value: 0.72 },
      },
      vertexShader: `
        varying vec3 vNormal;
        varying vec3 vViewDir;
        void main() {
          vec4 mvPos = modelViewMatrix * vec4(position, 1.0);
          vNormal = normalize(normalMatrix * normal);
          vViewDir = normalize(-mvPos.xyz);
          gl_Position = projectionMatrix * mvPos;
        }
      `,
      fragmentShader: `
        uniform vec3 uColor;
        uniform float uIntensity;
        varying vec3 vNormal;
        varying vec3 vViewDir;
        void main() {
          float fresnel = pow(1.0 - max(0.0, dot(vNormal, vViewDir)), 2.5);
          gl_FragColor = vec4(uColor, fresnel * uIntensity);
        }
      `,
      transparent: true,
      blending: THREE.AdditiveBlending,
      depthWrite: false,
    });
  }

  async function init(canvas, onStageClick) {
    if (isInit || initFailed) return !initFailed;
    if (!canvas || !checkWebGL() || !(await ensureThree())) {
      initFailed = true;
      return false;
    }

    try {
      containerEl = canvas.parentElement;
      const w = containerEl.clientWidth || 420;
      const h = containerEl.clientHeight || 420;

      renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, powerPreference: "high-performance" });
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
      renderer.setSize(w, h, false);

      scene = new THREE.Scene();
      scene.background = new THREE.Color(0x04060a);
      scene.fog = new THREE.FogExp2(0x04060a, 0.032);

      const aspect = w / Math.max(1, h);
      HOME_CAM.z = aspect < 1.05 ? 14.2 : 11.2;
      camera = new THREE.PerspectiveCamera(45, aspect, 0.1, 100);
      camera.position.set(HOME_CAM.x, HOME_CAM.y, HOME_CAM.z);

      if (typeof ResizeObserver !== "undefined" && containerEl) {
        new ResizeObserver(() => resize()).observe(containerEl);
      }

      if (typeof IntersectionObserver !== "undefined") {
        new IntersectionObserver((entries) => {
          inView = entries[0].isIntersecting;
        }).observe(canvas);
      }

      controls = {
        target: new THREE.Vector3(0, 0, 0),
        minDistance: 3.2,
        maxDistance: 24,
        update() {
          camera.lookAt(this.target);
        },
      };
      canvas.style.cursor = "grab";

      scene.add(new THREE.AmbientLight(0xffffff, 0.52));
      const keyLight = new THREE.PointLight(0x38bdf8, 3.0, 32);
      keyLight.position.set(0, 5, 6);
      scene.add(keyLight);

      const starCount = 1400;
      const starPos = new Float32Array(starCount * 3);
      for (let i = 0; i < starCount; i++) {
        const r = 16 + Math.random() * 42;
        const theta = Math.random() * Math.PI * 2;
        const phi = Math.acos(2 * Math.random() - 1);
        starPos[i * 3] = r * Math.sin(phi) * Math.cos(theta);
        starPos[i * 3 + 1] = r * Math.sin(phi) * Math.sin(theta);
        starPos[i * 3 + 2] = r * Math.cos(phi);
      }
      const starGeo = new THREE.BufferGeometry();
      starGeo.setAttribute("position", new THREE.BufferAttribute(starPos, 3));
      stars = new THREE.Points(starGeo, new THREE.PointsMaterial({ color: 0xcbd5e1, size: 0.09, transparent: true, opacity: 0.72 }));
      scene.add(stars);

      labelsLayer = document.getElementById("constellation3dLabels");
      if (!labelsLayer && containerEl) {
        labelsLayer = document.createElement("div");
        labelsLayer.id = "constellation3dLabels";
        labelsLayer.className = "c3d-labels";
        containerEl.appendChild(labelsLayer);
      }
      if (labelsLayer) labelsLayer.innerHTML = "";

      nodes = [];
      const nodeMap = {};
      PLANET_SPECS.forEach((spec, idx) => {
        const group = new THREE.Group();
        group.position.set(spec.pos[0], spec.pos[1], spec.pos[2]);

        const baseColor = new THREE.Color(spec.color);
        const core = new THREE.Mesh(
          new THREE.SphereGeometry(spec.radius, 36, 36),
          new THREE.MeshStandardMaterial({
            color: baseColor,
            emissive: baseColor,
            emissiveIntensity: 0.9,
            roughness: 0.24,
            metalness: 0.34,
          })
        );
        core.userData = { stageId: spec.id, index: idx };
        group.add(core);

        const atmoMat = createAtmosphereShader(spec.color);
        const atmo = new THREE.Mesh(new THREE.SphereGeometry(spec.radius * 1.2, 32, 32), atmoMat);
        group.add(atmo);

        const halo = new THREE.Sprite(
          new THREE.SpriteMaterial({
            map: createGlowTexture(spec.color),
            color: baseColor,
            transparent: true,
            opacity: 0.65,
            blending: THREE.AdditiveBlending,
            depthWrite: false,
          })
        );
        halo.scale.set(spec.radius * 4.4, spec.radius * 4.4, 1);
        group.add(halo);

        const ring = new THREE.Mesh(
          new THREE.RingGeometry(spec.radius * 1.38, spec.radius * 1.48, 48),
          new THREE.MeshBasicMaterial({ color: baseColor, side: THREE.DoubleSide, transparent: true, opacity: 0.42 })
        );
        ring.rotation.x = Math.PI * 0.42;
        group.add(ring);

        scene.add(group);

        let labelEl = null;
        if (labelsLayer) {
          labelEl = document.createElement("div");
          labelEl.className = "c3d-label c3d-label-compact";
          labelEl.innerHTML = `<span class="c3d-name">${spec.name}</span> <span class="c3d-role">${spec.role}</span>`;
          labelsLayer.appendChild(labelEl);
        }

        const item = { spec, group, core, atmoMat, halo, ring, basePos: new THREE.Vector3(...spec.pos), labelEl };
        nodes.push(item);
        nodeMap[spec.id] = item;
      });

      CONSTELLATION_WEB.forEach(([fromId, toId]) => {
        const a = nodeMap[fromId];
        const b = nodeMap[toId];
        if (!a || !b) return;
        scene.add(
          new THREE.Line(
            new THREE.BufferGeometry().setFromPoints([a.basePos, b.basePos]),
            new THREE.LineBasicMaterial({ color: 0x38bdf8, transparent: true, opacity: 0.13 })
          )
        );
      });

      beams = [];
      PRIMARY_LINKS.forEach(([fromId, toId], idx) => {
        const a = nodeMap[fromId];
        const b = nodeMap[toId];
        if (!a || !b) return;
        const line = new THREE.Line(
          new THREE.BufferGeometry().setFromPoints([a.basePos, b.basePos]),
          new THREE.LineDashedMaterial({ color: new THREE.Color(a.spec.color), dashSize: 0.24, gapSize: 0.12, transparent: true, opacity: 0.56 })
        );
        line.computeLineDistances();
        scene.add(line);

        const pkt = new THREE.Mesh(new THREE.SphereGeometry(0.075, 12, 12), new THREE.MeshBasicMaterial({ color: 0xe0f2fe }));
        scene.add(pkt);
        beams.push({ from: a.basePos, to: b.basePos, fromId, toId, line, pkt, progress: idx * 0.18 });
      });

      raycaster = new THREE.Raycaster();
      pointer = new THREE.Vector2();
      desiredCam = new THREE.Vector3(HOME_CAM.x, HOME_CAM.y, HOME_CAM.z);
      desiredTarget = new THREE.Vector3(0, 0, 0);
      WORLD_UP = new THREE.Vector3(0, 1, 0);

      let downPos = { x: 0, y: 0 };
      let dragged = false;
      let pinchDist = 0;
      const pointerGap = () => {
        const [a, b] = [...activePointers.values()];
        return Math.hypot(a.x - b.x, a.y - b.y);
      };

      canvas.addEventListener("pointerdown", (e) => {
        activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        try { canvas.setPointerCapture(e.pointerId); } catch (_) {}
        if (activePointers.size === 1) {
          downPos = { x: e.clientX, y: e.clientY };
          dragged = false;
        }
        pinchDist = activePointers.size === 2 ? pointerGap() : 0;
        spinYaw = 0;
        spinPitch = 0;
        lastInteractionAt = performance.now();
      });

      canvas.addEventListener("pointermove", (e) => {
        const prev = activePointers.get(e.pointerId);
        if (!prev) return;
        activePointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
        lastInteractionAt = performance.now();
        if (activePointers.size === 2) {
          const gap = pointerGap();
          if (pinchDist > 0 && gap > 0) zoomBy(pinchDist / gap);
          pinchDist = gap;
          dragged = true;
          return;
        }
        if (!dragged && Math.hypot(e.clientX - downPos.x, e.clientY - downPos.y) < 5) return;
        dragged = true;
        flying = false;
        canvas.style.cursor = "grabbing";
        const k = (Math.PI * 2) / Math.max(1, canvas.clientHeight);
        spinYaw = -(e.clientX - prev.x) * k;
        spinPitch = -(e.clientY - prev.y) * k;
        rotateView(spinYaw, spinPitch);
      });

      canvas.addEventListener("pointercancel", (e) => {
        activePointers.delete(e.pointerId);
        pinchDist = 0;
        canvas.style.cursor = "grab";
      });

      canvas.addEventListener("wheel", (e) => {
        e.preventDefault();
        zoomBy(e.deltaY > 0 ? 1.1 : 0.9);
      }, { passive: false });

      canvas.addEventListener("pointerup", (e) => {
        activePointers.delete(e.pointerId);
        pinchDist = 0;
        canvas.style.cursor = "grab";
        if (dragged || activePointers.size > 0) return;
        const rect = canvas.getBoundingClientRect();
        pointer.x = ((e.clientX - rect.left) / rect.width) * 2 - 1;
        pointer.y = -((e.clientY - rect.top) / rect.height) * 2 + 1;
        raycaster.setFromCamera(pointer, camera);
        const hits = raycaster.intersectObjects(nodes.map((n) => n.core));
        if (hits.length > 0 && onStageClick) {
          const id = hits[0].object.userData.stageId;
          flyToStage(id);
          onStageClick(id);
        } else {
          flyHome();
        }
      });

      isInit = true;
      animate();
      return true;
    } catch (_) {
      initFailed = true;
      return false;
    }
  }

  function flyToStage(stageId) {
    if (!THREE) return;
    const node = nodes.find((n) => n.spec.id === stageId);
    if (!node) return;
    desiredTarget.copy(node.basePos);
    desiredCam.copy(node.basePos).add(new THREE.Vector3(node.basePos.x * 0.16, 0.9, 4.3));
    flying = true;
  }

  function flyHome() {
    if (!THREE) return;
    desiredTarget.set(0, 0, 0);
    desiredCam.set(HOME_CAM.x, HOME_CAM.y, HOME_CAM.z);
    flying = true;
  }

  function animate() {
    if (!renderer || !scene || !camera) return;
    requestAnimationFrame(animate);
    if (!inView) return;
    const t = performance.now() * 0.001;
    const reduced = document.body.classList.contains("reduced-motion");

    if (stars && !reduced) stars.rotation.y = t * 0.01;

    const w = renderer.domElement.clientWidth;
    const h = renderer.domElement.clientHeight;
    const projVec = new THREE.Vector3();

    nodes.forEach((n, idx) => {
      const st = currentStageMap[n.spec.id]?.status || "idle";
      const isSelected = currentSelectedId === n.spec.id;
      const isRunning = st === "running";
      const isDone = st === "done";

      if (!reduced) {
        n.group.position.y = n.basePos.y + Math.sin(t * 1.2 + idx * 1.05) * 0.11;
        n.ring.rotation.z = t * (isRunning ? 2.1 : 0.45);
      }

      const pulse = 0.5 + 0.5 * Math.sin(t * 4.5);
      const scale = isRunning ? 1.25 + pulse * 0.14 : isSelected ? 1.18 : 1.0;
      n.core.scale.setScalar(scale);
      n.core.material.emissiveIntensity = isRunning ? 4.0 + pulse * 2.8 : isSelected ? 1.85 : isDone ? 1.3 : 0.72;
      n.atmoMat.uniforms.uIntensity.value = isRunning ? 1.45 : isSelected ? 1.05 : 0.7;
      n.halo.scale.setScalar(n.spec.radius * (isRunning ? 8.2 + pulse * 2.0 : isSelected ? 5.6 : 4.2));
      n.halo.material.opacity = isRunning ? 0.95 : isSelected ? 0.78 : 0.48;

      if (n.labelEl) {
        n.labelEl.classList.toggle("running", isRunning);
        n.labelEl.classList.toggle("selected", isSelected);
      }

      if (n.labelEl && w > 0 && h > 0) {
        projVec.copy(n.group.position);
        projVec.y -= n.spec.radius + 0.62;
        projVec.project(camera);
        if (projVec.z < 1) {
          const x = Math.max(46, Math.min(w - 46, (projVec.x * 0.5 + 0.5) * w));
          const y = Math.max(20, Math.min(h - 48, (-projVec.y * 0.5 + 0.5) * h));
          n.labelEl.style.transform = `translate(-50%, -50%) translate(${x.toFixed(1)}px, ${y.toFixed(1)}px)`;
          n.labelEl.style.opacity = "1";
        } else {
          n.labelEl.style.opacity = "0";
        }
      }
    });

    beams.forEach((b) => {
      const active = currentStageMap[b.toId]?.status === "running" || currentStageMap[b.fromId]?.status === "running";
      if (!reduced) b.progress = (b.progress + (active ? 0.025 : 0.008)) % 1;
      b.pkt.position.lerpVectors(b.from, b.to, b.progress);
      b.pkt.visible = !reduced;
      b.line.material.opacity = active ? 0.9 : 0.45;
    });

    if (controls) {
      if (flying) {
        const step = reduced ? 1 : 0.08;
        camera.position.lerp(desiredCam, step);
        controls.target.lerp(desiredTarget, step);
        camera.up.lerp(WORLD_UP, step).normalize();
        if (camera.position.distanceTo(desiredCam) < 0.06) flying = false;
      } else if (activePointers.size === 0) {
        if (Math.abs(spinYaw) + Math.abs(spinPitch) > 0.0004) {
          rotateView(spinYaw, spinPitch);
          spinYaw *= 0.92;
          spinPitch *= 0.92;
        } else if (!reduced && performance.now() - lastInteractionAt > 5000) {
          rotateView(0.001, 0);
        }
      }
      controls.update();
    }

    renderer.render(scene, camera);
  }

  function resize() {
    if (!renderer || !camera) return;
    const parent = renderer.domElement.parentElement;
    if (!parent) return;
    const w = parent.clientWidth || 400;
    const h = parent.clientHeight || 420;
    const aspect = w / Math.max(1, h);
    HOME_CAM.z = aspect < 1.05 ? 14.2 : 11.2;
    camera.aspect = aspect;
    camera.updateProjectionMatrix();
    renderer.setSize(w, h, false);
  }

  function update(stageMap, selectedId) {
    currentStageMap = stageMap || {};
    currentSelectedId = selectedId || null;
  }

  function zoomBy(factor) {
    if (!camera || !controls) return;
    flying = false;
    lastInteractionAt = performance.now();
    const offset = camera.position.clone().sub(controls.target);
    offset.setLength(Math.max(controls.minDistance, Math.min(controls.maxDistance, offset.length() * factor)));
    camera.position.copy(controls.target).add(offset);
    controls.update();
  }

  function resetView() {
    lastInteractionAt = performance.now();
    flyHome();
  }

  window.Constellation3D = { init, update, resize, zoomBy, resetView, flyToStage };
})();
