// Minimal interactive 3D preview for glb / gltf / obj, WebGL2, no libraries.
// Shows geometry with base-colour textures and factors; drag to orbit, wheel to zoom.

const TYPE_SIZE = { SCALAR: 1, VEC2: 2, VEC3: 3, VEC4: 4, MAT4: 16 };
const COMP = {
  5120: [Int8Array, 1, 127], 5121: [Uint8Array, 1, 255], 5122: [Int16Array, 2, 32767],
  5123: [Uint16Array, 2, 65535], 5125: [Uint32Array, 4, 0], 5126: [Float32Array, 4, 0],
};

export function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function dataUrlToBytes(url) {
  return b64ToBytes(url.slice(url.indexOf(",") + 1));
}

function bytesToDataUrl(bytes, mime) {
  let s = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) s += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  return `data:${mime || "image/png"};base64,${btoa(s)}`;
}

// ---- math ----
function mul(a, b) {
  const o = new Float32Array(16);
  for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++) {
    let s = 0;
    for (let k = 0; k < 4; k++) s += a[k * 4 + r] * b[c * 4 + k];
    o[c * 4 + r] = s;
  }
  return o;
}
function ident() { const m = new Float32Array(16); m[0] = m[5] = m[10] = m[15] = 1; return m; }
function trs(t = [0, 0, 0], q = [0, 0, 0, 1], s = [1, 1, 1]) {
  const [x, y, z, w] = q;
  const m = new Float32Array([
    (1 - 2 * (y * y + z * z)) * s[0], 2 * (x * y + z * w) * s[0], 2 * (x * z - y * w) * s[0], 0,
    2 * (x * y - z * w) * s[1], (1 - 2 * (x * x + z * z)) * s[1], 2 * (y * z + x * w) * s[1], 0,
    2 * (x * z + y * w) * s[2], 2 * (y * z - x * w) * s[2], (1 - 2 * (x * x + y * y)) * s[2], 0,
    t[0], t[1], t[2], 1,
  ]);
  return m;
}
function perspective(fov, aspect, near, far) {
  const f = 1 / Math.tan(fov / 2), m = new Float32Array(16);
  m[0] = f / aspect; m[5] = f; m[10] = (far + near) / (near - far); m[11] = -1; m[14] = (2 * far * near) / (near - far);
  return m;
}
function lookAt(eye, c, up) {
  const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
  const norm = (v) => { const l = Math.hypot(...v) || 1; return v.map((x) => x / l); };
  const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
  const z = norm(sub(eye, c)), x = norm(cross(up, z)), y = cross(z, x);
  const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
  return new Float32Array([x[0], y[0], z[0], 0, x[1], y[1], z[1], 0, x[2], y[2], z[2], 0, -dot(x, eye), -dot(y, eye), -dot(z, eye), 1]);
}

// ---- glTF ----
function readAccessor(doc, buffers, idx) {
  const acc = doc.accessors[idx];
  const n = TYPE_SIZE[acc.type];
  const [Arr, bytes, maxv] = COMP[acc.componentType];
  const out = new Float32Array(acc.count * n);
  if (acc.bufferView === undefined) return out;
  const bv = doc.bufferViews[acc.bufferView];
  const buf = buffers[bv.buffer || 0];
  const base = (bv.byteOffset || 0) + (acc.byteOffset || 0);
  const stride = bv.byteStride || n * bytes;
  const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
  const get = {
    5120: (o) => dv.getInt8(o), 5121: (o) => dv.getUint8(o), 5122: (o) => dv.getInt16(o, true),
    5123: (o) => dv.getUint16(o, true), 5125: (o) => dv.getUint32(o, true), 5126: (o) => dv.getFloat32(o, true),
  }[acc.componentType];
  for (let i = 0; i < acc.count; i++) {
    for (let j = 0; j < n; j++) {
      let v = get(base + i * stride + j * bytes);
      if (acc.normalized && maxv) v = Math.max(v / maxv, -1);
      out[i * n + j] = v;
    }
  }
  void Arr;
  return out;
}

async function resolveUri(uri, resolver) {
  if (uri.startsWith("data:")) return dataUrlToBytes(uri);
  return await resolver(decodeURIComponent(uri));
}

export function parseGlb(bytes) {
  const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  if (dv.getUint32(0, true) !== 0x46546c67) throw new Error("not a GLB file");
  let off = 12, doc = null, bin = null;
  while (off + 8 <= bytes.byteLength) {
    const len = dv.getUint32(off, true), type = dv.getUint32(off + 4, true);
    const chunk = bytes.subarray(off + 8, off + 8 + len);
    if (type === 0x4e4f534a) doc = JSON.parse(new TextDecoder().decode(chunk));
    else if (type === 0x004e4942 && !bin) bin = chunk;
    off += 8 + len;
  }
  return { doc, bin };
}

async function gltfMeshes(doc, bin, resolver) {
  const buffers = [];
  for (const [i, b] of (doc.buffers || []).entries()) {
    buffers.push(b.uri ? await resolveUri(b.uri, resolver) : (i === 0 ? bin : new Uint8Array(0)));
  }
  const images = [];
  for (const img of doc.images || []) {
    if (img.bufferView !== undefined) {
      const bv = doc.bufferViews[img.bufferView];
      const buf = buffers[bv.buffer || 0];
      images.push(bytesToDataUrl(buf.subarray(bv.byteOffset || 0, (bv.byteOffset || 0) + bv.byteLength), img.mimeType));
    } else if (img.uri) {
      images.push(img.uri.startsWith("data:") ? img.uri : bytesToDataUrl(await resolver(decodeURIComponent(img.uri)), img.uri.endsWith(".jpg") || img.uri.endsWith(".jpeg") ? "image/jpeg" : "image/png"));
    } else images.push(null);
  }
  const out = [];
  const visit = (ni, parent) => {
    const node = doc.nodes[ni];
    const local = node.matrix ? new Float32Array(node.matrix) : trs(node.translation, node.rotation, node.scale);
    const world = mul(parent, local);
    if (node.mesh !== undefined) {
      for (const p of doc.meshes[node.mesh].primitives) {
        if ((p.mode ?? 4) !== 4 || p.attributes.POSITION === undefined) continue;
        const pos = readAccessor(doc, buffers, p.attributes.POSITION);
        const nrm = p.attributes.NORMAL !== undefined ? readAccessor(doc, buffers, p.attributes.NORMAL) : null;
        const uv = p.attributes.TEXCOORD_0 !== undefined ? readAccessor(doc, buffers, p.attributes.TEXCOORD_0) : null;
        const idx = p.indices !== undefined ? readAccessor(doc, buffers, p.indices) : null;
        const mat = (doc.materials || [])[p.material] || {};
        const pbr = mat.pbrMetallicRoughness || {};
        const texIdx = pbr.baseColorTexture ? pbr.baseColorTexture.index : undefined;
        const src = texIdx !== undefined ? (doc.textures[texIdx] || {}).source : undefined;
        out.push({ world, pos, nrm, uv, idx, color: pbr.baseColorFactor || [0.8, 0.8, 0.8, 1], image: src !== undefined ? images[src] : null });
      }
    }
    for (const c of node.children || []) visit(c, world);
  };
  const scene = (doc.scenes || [])[doc.scene || 0];
  const roots = scene ? scene.nodes : (doc.nodes || []).map((_, i) => i);
  for (const r of roots) visit(r, ident());
  return out;
}

function parseObj(text) {
  const v = [], vt = [], vn = [], P = [], T = [], N = [];
  for (const line of text.split("\n")) {
    const p = line.trim().split(/\s+/);
    if (p[0] === "v") v.push(p.slice(1, 4).map(Number));
    else if (p[0] === "vt") vt.push(p.slice(1, 3).map(Number));
    else if (p[0] === "vn") vn.push(p.slice(1, 4).map(Number));
    else if (p[0] === "f") {
      const corners = p.slice(1).map((c) => c.split("/").map((x) => (x ? parseInt(x, 10) : 0)));
      const at = (arr, i) => arr[i < 0 ? arr.length + i : i - 1];
      for (let i = 1; i + 1 < corners.length; i++) {
        for (const c of [corners[0], corners[i], corners[i + 1]]) {
          P.push(...(at(v, c[0]) || [0, 0, 0]));
          T.push(...(c[1] ? at(vt, c[1]) || [0, 0] : [0, 0]));
          if (c[2]) N.push(...(at(vn, c[2]) || [0, 1, 0]));
        }
      }
    }
  }
  return [{ world: ident(), pos: new Float32Array(P), uv: T.length ? new Float32Array(T) : null, nrm: N.length === P.length ? new Float32Array(N) : null, idx: null, color: [0.75, 0.75, 0.78, 1], image: null }];
}

// bake world transform, expand indices, compute missing normals
function bake(m) {
  const count = m.idx ? m.idx.length : m.pos.length / 3;
  const P = new Float32Array(count * 3), N = new Float32Array(count * 3), T = new Float32Array(count * 2);
  const w = m.world;
  for (let i = 0; i < count; i++) {
    const k = m.idx ? m.idx[i] : i;
    const x = m.pos[k * 3], y = m.pos[k * 3 + 1], z = m.pos[k * 3 + 2];
    P[i * 3] = w[0] * x + w[4] * y + w[8] * z + w[12];
    P[i * 3 + 1] = w[1] * x + w[5] * y + w[9] * z + w[13];
    P[i * 3 + 2] = w[2] * x + w[6] * y + w[10] * z + w[14];
    if (m.nrm) {
      const a = m.nrm[k * 3], b = m.nrm[k * 3 + 1], c = m.nrm[k * 3 + 2];
      N[i * 3] = w[0] * a + w[4] * b + w[8] * c; N[i * 3 + 1] = w[1] * a + w[5] * b + w[9] * c; N[i * 3 + 2] = w[2] * a + w[6] * b + w[10] * c;
    }
    if (m.uv) { T[i * 2] = m.uv[k * 2]; T[i * 2 + 1] = m.uv[k * 2 + 1]; }
  }
  if (!m.nrm) {
    for (let i = 0; i + 2 < count; i += 3) {
      const a = [P[i * 3], P[i * 3 + 1], P[i * 3 + 2]], b = [P[i * 3 + 3], P[i * 3 + 4], P[i * 3 + 5]], c = [P[i * 3 + 6], P[i * 3 + 7], P[i * 3 + 8]];
      const u = [b[0] - a[0], b[1] - a[1], b[2] - a[2]], v = [c[0] - a[0], c[1] - a[1], c[2] - a[2]];
      const n = [u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]];
      for (let j = 0; j < 3; j++) N.set(n, (i + j) * 3);
    }
  }
  return { P, N, T, count, color: m.color, image: m.image, hasUv: !!m.uv };
}

const VS = `#version 300 es
in vec3 p; in vec3 n; in vec2 t; uniform mat4 mvp; out vec3 vn; out vec2 vt;
void main(){ vn=n; vt=t; gl_Position=mvp*vec4(p,1.0); }`;
const FS = `#version 300 es
precision mediump float; in vec3 vn; in vec2 vt; uniform vec4 color; uniform sampler2D tex; uniform bool useTex; out vec4 o;
void main(){ vec3 n=normalize(vn); float l=0.35+0.55*max(dot(n,normalize(vec3(0.4,0.8,0.6))),0.0)+0.25*max(dot(n,normalize(vec3(-0.6,-0.2,-0.7))),0.0);
 vec4 c=color; if(useTex) c*=texture(tex,vt); o=vec4(c.rgb*l,1.0); }`;

export async function mountViewer(container, file) {
  // file: {format: "glb"|"gltf"|"obj", bytes: Uint8Array, resolve: async (uri) => Uint8Array}
  let meshes;
  if (file.format === "glb") {
    const { doc, bin } = parseGlb(file.bytes);
    meshes = await gltfMeshes(doc, bin, file.resolve);
  } else if (file.format === "gltf") {
    meshes = await gltfMeshes(JSON.parse(new TextDecoder().decode(file.bytes)), null, file.resolve);
  } else if (file.format === "obj") {
    meshes = parseObj(new TextDecoder().decode(file.bytes));
  } else throw new Error("unsupported 3D format");
  const baked = meshes.map(bake);
  let lo = [Infinity, Infinity, Infinity], hi = [-Infinity, -Infinity, -Infinity], tris = 0;
  for (const b of baked) {
    tris += b.count / 3;
    for (let i = 0; i < b.count; i++) for (let j = 0; j < 3; j++) { lo[j] = Math.min(lo[j], b.P[i * 3 + j]); hi[j] = Math.max(hi[j], b.P[i * 3 + j]); }
  }
  if (!isFinite(lo[0])) { lo = [-1, -1, -1]; hi = [1, 1, 1]; }
  const cam = {
    center: [(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, (lo[2] + hi[2]) / 2],
    radius: Math.max(Math.hypot(hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]) / 2, 1e-3),
    yaw: 0.7, pitch: 0.35, dist: 0,
  };
  cam.dist = cam.radius * 2.6;
  const canvas = document.createElement("canvas");
  canvas.className = "viewer3d";
  container.appendChild(canvas);
  const gl = canvas.getContext("webgl2", { antialias: true });
  const backend = gl ? glBackend(gl, canvas, baked, cam) : softBackend(canvas, baked, cam);
  let dirty = true;
  backend.onTexture = () => { dirty = true; };
  const frame = () => {
    if (!canvas.isConnected) return;
    const w = Math.round(canvas.clientWidth * devicePixelRatio), hh = Math.round(canvas.clientHeight * devicePixelRatio);
    if (canvas.width !== w || canvas.height !== hh) { canvas.width = w; canvas.height = hh; dirty = true; }
    if (dirty) {
      dirty = false;
      const eye = [cam.center[0] + cam.dist * Math.cos(cam.pitch) * Math.sin(cam.yaw), cam.center[1] + cam.dist * Math.sin(cam.pitch), cam.center[2] + cam.dist * Math.cos(cam.pitch) * Math.cos(cam.yaw)];
      const mvp = mul(perspective(0.8, canvas.width / Math.max(canvas.height, 1), cam.radius / 100, cam.radius * 100), lookAt(eye, cam.center, [0, 1, 0]));
      backend.draw(mvp, bgColor(canvas));
    }
    requestAnimationFrame(frame);
  };
  let drag = null;
  canvas.addEventListener("pointerdown", (e) => { drag = [e.clientX, e.clientY]; canvas.setPointerCapture(e.pointerId); });
  canvas.addEventListener("pointermove", (e) => {
    if (!drag) return;
    cam.yaw -= (e.clientX - drag[0]) * 0.01;
    cam.pitch = Math.max(-1.5, Math.min(1.5, cam.pitch + (e.clientY - drag[1]) * 0.01));
    drag = [e.clientX, e.clientY]; dirty = true;
  });
  canvas.addEventListener("pointerup", () => { drag = null; });
  canvas.addEventListener("wheel", (e) => { e.preventDefault(); cam.dist = Math.max(cam.radius * 0.3, Math.min(cam.radius * 20, cam.dist * (e.deltaY > 0 ? 1.1 : 0.9))); dirty = true; }, { passive: false });
  requestAnimationFrame(frame);
  return { triangles: Math.round(tris), meshes: baked.length, renderer: gl ? "webgl2" : "canvas2d" };
}

function bgColor(canvas) {
  const bg = getComputedStyle(canvas).getPropertyValue("--viewer-bg").trim() || "#1f2228";
  const c = bg.match(/[0-9a-f]{2}/gi) || ["1f", "22", "28"];
  return c.slice(0, 3).map((x) => parseInt(x, 16) / 255);
}

const LIGHT1 = [0.4, 0.8, 0.6].map((x) => x / Math.hypot(0.4, 0.8, 0.6));
const LIGHT2 = [-0.6, -0.2, -0.7].map((x) => x / Math.hypot(0.6, 0.2, 0.7));

function glBackend(gl, canvas, baked, cam) {
  const sh = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s; };
  const prog = gl.createProgram();
  gl.attachShader(prog, sh(gl.VERTEX_SHADER, VS)); gl.attachShader(prog, sh(gl.FRAGMENT_SHADER, FS)); gl.linkProgram(prog);
  gl.useProgram(prog);
  const U = { mvp: gl.getUniformLocation(prog, "mvp"), color: gl.getUniformLocation(prog, "color"), useTex: gl.getUniformLocation(prog, "useTex"), tex: gl.getUniformLocation(prog, "tex") };
  const self = { onTexture: () => {} };
  const draws = baked.map((b) => {
    const vao = gl.createVertexArray(); gl.bindVertexArray(vao);
    for (const [name, data, size] of [["p", b.P, 3], ["n", b.N, 3], ["t", b.T, 2]]) {
      const buf = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, buf); gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW);
      const l = gl.getAttribLocation(prog, name); if (l >= 0) { gl.enableVertexAttribArray(l); gl.vertexAttribPointer(l, size, gl.FLOAT, false, 0, 0); }
    }
    const d = { vao, count: b.count, color: b.color, tex: null };
    if (b.image && b.hasUv) {
      const img = new Image();
      img.onload = () => {
        d.tex = gl.createTexture(); gl.bindTexture(gl.TEXTURE_2D, d.tex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, img); gl.generateMipmap(gl.TEXTURE_2D);
        gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
        self.onTexture();
      };
      img.src = b.image;
    }
    return d;
  });
  gl.enable(gl.DEPTH_TEST);
  self.draw = (mvp, bg) => {
    gl.viewport(0, 0, canvas.width, canvas.height);
    gl.clearColor(bg[0], bg[1], bg[2], 1);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.uniformMatrix4fv(U.mvp, false, mvp);
    for (const d of draws) {
      gl.bindVertexArray(d.vao);
      gl.uniform4fv(U.color, d.color);
      gl.uniform1i(U.useTex, d.tex ? 1 : 0);
      if (d.tex) { gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, d.tex); gl.uniform1i(U.tex, 0); }
      gl.drawArrays(gl.TRIANGLES, 0, d.count);
    }
  };
  void cam;
  return self;
}

// Software fallback: depth-sorted flat-shaded triangles, colour sampled from the
// texture at each triangle's centre. Large meshes are thinned to stay interactive.
function softBackend(canvas, baked, cam) {
  const ctx = canvas.getContext("2d");
  const self = { onTexture: () => {} };
  const MAX = 60000;
  const total = baked.reduce((s, b) => s + b.count / 3, 0);
  const step = Math.max(1, Math.ceil(total / MAX));
  const tris = [];
  for (const b of baked) {
    const tri = { b, sampler: null };
    if (b.image && b.hasUv) {
      const img = new Image();
      img.onload = () => {
        const c = document.createElement("canvas");
        c.width = img.width; c.height = img.height;
        const x = c.getContext("2d"); x.drawImage(img, 0, 0);
        const px = x.getImageData(0, 0, c.width, c.height).data;
        tri.sampler = (u, v) => {
          const xx = Math.min(c.width - 1, Math.max(0, Math.floor((u - Math.floor(u)) * c.width)));
          const yy = Math.min(c.height - 1, Math.max(0, Math.floor((v - Math.floor(v)) * c.height)));
          const o = (yy * c.width + xx) * 4;
          return [px[o] / 255, px[o + 1] / 255, px[o + 2] / 255];
        };
        self.onTexture();
      };
      img.src = b.image;
    }
    for (let i = 0; i + 2 < b.count; i += 3 * step) tris.push([tri, i]);
  }
  self.draw = (mvp, bg) => {
    const W = canvas.width, H = canvas.height;
    ctx.fillStyle = `rgb(${bg.map((x) => Math.round(x * 255)).join(",")})`;
    ctx.fillRect(0, 0, W, H);
    const out = [];
    for (const [tri, i] of tris) {
      const P = tri.b.P, pts = [];
      let zsum = 0, ok = true;
      for (let k = 0; k < 3; k++) {
        const x = P[(i + k) * 3], y = P[(i + k) * 3 + 1], z = P[(i + k) * 3 + 2];
        const cw = mvp[3] * x + mvp[7] * y + mvp[11] * z + mvp[15];
        if (cw <= 1e-6) { ok = false; break; }
        const cx = (mvp[0] * x + mvp[4] * y + mvp[8] * z + mvp[12]) / cw;
        const cy = (mvp[1] * x + mvp[5] * y + mvp[9] * z + mvp[13]) / cw;
        zsum += (mvp[2] * x + mvp[6] * y + mvp[10] * z + mvp[14]) / cw;
        pts.push([(cx * 0.5 + 0.5) * W, (1 - (cy * 0.5 + 0.5)) * H]);
      }
      if (!ok) continue;
      const N = tri.b.N;
      let nx = N[i * 3] + N[i * 3 + 3] + N[i * 3 + 6], ny = N[i * 3 + 1] + N[i * 3 + 4] + N[i * 3 + 7], nz = N[i * 3 + 2] + N[i * 3 + 5] + N[i * 3 + 8];
      const nl = Math.hypot(nx, ny, nz) || 1; nx /= nl; ny /= nl; nz /= nl;
      const light = 0.35 + 0.55 * Math.max(nx * LIGHT1[0] + ny * LIGHT1[1] + nz * LIGHT1[2], 0) + 0.25 * Math.max(nx * LIGHT2[0] + ny * LIGHT2[1] + nz * LIGHT2[2], 0);
      let col = tri.b.color.slice(0, 3);
      if (tri.sampler) {
        const T = tri.b.T;
        const t = tri.sampler((T[i * 2] + T[i * 2 + 2] + T[i * 2 + 4]) / 3, (T[i * 2 + 1] + T[i * 2 + 3] + T[i * 2 + 5]) / 3);
        col = [col[0] * t[0], col[1] * t[1], col[2] * t[2]];
      }
      out.push([zsum / 3, pts, col.map((c) => Math.min(255, Math.round(c * light * 255)))]);
    }
    out.sort((a, b) => b[0] - a[0]);
    for (const [, p, c] of out) {
      ctx.fillStyle = ctx.strokeStyle = `rgb(${c[0]},${c[1]},${c[2]})`;
      ctx.beginPath(); ctx.moveTo(p[0][0], p[0][1]); ctx.lineTo(p[1][0], p[1][1]); ctx.lineTo(p[2][0], p[2][1]); ctx.closePath();
      ctx.fill(); ctx.stroke();
    }
  };
  void cam;
  return self;
}
