"use strict";

const byId = (id) => document.getElementById(id);
const setup = byId("setup");
const overlay = byId("overlay");
const video = byId("camera");
const frameCanvas = document.createElement("canvas");
const frameContext = frameCanvas.getContext("2d", { alpha: false });
const qualityCanvas = document.createElement("canvas");
const qualityContext = qualityCanvas.getContext("2d", { willReadFrequently: true });
const FRAME_MS = 500;
const NO_GEOMETRY = { pose: null, K: null, depth: null, hits: null };

let socket, audioContext, microphone, audioInput, audioProcessor, videoStream, xrSession;
let frameTimer, sweepTimer, encoding = false, capturing = false, ended = false;
let playbackTime = 0;
const playback = new Set();

function send(message) {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
}

function base64(buffer) {
  const bytes = new Uint8Array(buffer);
  const chunks = [];
  for (let i = 0; i < bytes.length; i += 32768) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, i + 32768)));
  }
  return btoa(chunks.join(""));
}

function resamplePcm16(samples, rate) {
  const ratio = rate / 16000;
  const pcm = new Int16Array(Math.floor(samples.length / ratio));
  for (let i = 0; i < pcm.length; i++) {
    const offset = i * ratio;
    const left = Math.floor(offset);
    const weight = offset - left;
    const sample = samples[left] * (1 - weight) + samples[Math.min(left + 1, samples.length - 1)] * weight;
    const clipped = Math.max(-1, Math.min(1, sample));
    pcm[i] = clipped < 0 ? clipped * 32768 : clipped * 32767;
  }
  return pcm;
}

function connectMicrophone() {
  if (!microphone) return;
  audioInput = audioContext.createMediaStreamSource(microphone);
  // shortcut: reuse the reference's main-thread audio callback, switch to an AudioWorklet if it drops chunks on phones.
  audioProcessor = audioContext.createScriptProcessor(4096, 1, 1);
  audioProcessor.onaudioprocess = (event) => {
    event.outputBuffer.getChannelData(0).fill(0);
    if (!capturing || socket?.bufferedAmount > 3 * 1024 * 1024) return;
    const pcm = resamplePcm16(event.inputBuffer.getChannelData(0), audioContext.sampleRate);
    send({ type: "audio", data: base64(pcm.buffer) });
  };
  audioInput.connect(audioProcessor);
  audioProcessor.connect(audioContext.destination);
}

function playAudio(data) {
  const bytes = Uint8Array.from(atob(data), (char) => char.charCodeAt(0));
  if (!bytes.length || bytes.length % 2) return;
  const pcm = new Int16Array(bytes.buffer);
  const buffer = audioContext.createBuffer(1, pcm.length, 24000);
  const channel = buffer.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
  const source = audioContext.createBufferSource();
  source.buffer = buffer;
  source.connect(audioContext.destination);
  playback.add(source);
  source.onended = () => {
    playback.delete(source);
    source.disconnect();
  };
  const start = Math.max(audioContext.currentTime, playbackTime);
  source.start(start);
  playbackTime = start + buffer.duration;
}

function stopPlayback() {
  for (const source of playback) source.stop();
  playback.clear();
  playbackTime = 0;
}

function setFrameSize(w, h) {
  if (frameCanvas.width !== w || frameCanvas.height !== h) {
    frameCanvas.width = w;
    frameCanvas.height = h;
  }
}

function frameQuality() {
  const w = 320;
  const h = Math.max(3, Math.round(w * frameCanvas.height / frameCanvas.width));
  if (qualityCanvas.width !== w || qualityCanvas.height !== h) {
    qualityCanvas.width = w;
    qualityCanvas.height = h;
  }
  qualityContext.drawImage(frameCanvas, 0, 0, w, h);
  const rgba = qualityContext.getImageData(0, 0, w, h).data;
  const grey = new Float32Array(w * h);
  let bright = 0;
  for (let i = 0; i < grey.length; i++) {
    const index = i * 4;
    grey[i] = 0.2126 * rgba[index] + 0.7152 * rgba[index + 1] + 0.0722 * rgba[index + 2];
    if (grey[i] >= 250) bright++;
  }
  let sum = 0;
  let squared = 0;
  for (let y = 1; y < h - 1; y++) {
    for (let x = 1; x < w - 1; x++) {
      const i = y * w + x;
      const value = grey[i - w] + grey[i + w] + grey[i - 1] + grey[i + 1] - 4 * grey[i];
      sum += value;
      squared += value * value;
    }
  }
  const count = (w - 2) * (h - 2);
  return { blur: Math.max(0, squared / count - (sum / count) ** 2), glare: bright / grey.length };
}

function canCapture() {
  return capturing && !encoding && socket?.readyState === WebSocket.OPEN && socket.bufferedAmount < 1024 * 1024;
}

function sendFrame(geometry) {
  const captureSocket = socket;
  const meta = { ...frameQuality(), ...geometry };
  encoding = true;
  frameCanvas.toBlob(async (blob) => {
    try {
      if (!capturing || socket !== captureSocket || !blob) return;
      const bytes = await blob.arrayBuffer();
      if (capturing && socket === captureSocket) send({ type: "frame", jpeg: base64(bytes), meta });
    } catch (error) {
      byId("message").textContent = "Could not send a camera frame.";
    } finally {
      encoding = false;
    }
  }, "image/jpeg", 0.85);
}

function cameraBlit(gl) {
  function shader(type, source) {
    const handle = gl.createShader(type);
    gl.shaderSource(handle, source);
    gl.compileShader(handle);
    if (!gl.getShaderParameter(handle, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(handle));
    return handle;
  }

  const vertex = shader(gl.VERTEX_SHADER, `#version 300 es
    out vec2 uv;
    void main() {
      vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2);
      uv = p;
      gl_Position = vec4(2.0 * p - 1.0, 0.0, 1.0);
    }`);
  const fragment = shader(gl.FRAGMENT_SHADER, `#version 300 es
    precision highp float;
    uniform sampler2D cameraImage;
    in vec2 uv;
    out vec4 color;
    void main() { color = vec4(texture(cameraImage, uv).rgb, 1.0); }`);
  const program = gl.createProgram();
  gl.attachShader(program, vertex);
  gl.attachShader(program, fragment);
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program));
  gl.deleteShader(vertex);
  gl.deleteShader(fragment);

  const framebuffer = gl.createFramebuffer();
  const target = gl.createTexture();
  const sampler = gl.createSampler();
  gl.samplerParameteri(sampler, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
  gl.samplerParameteri(sampler, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
  gl.samplerParameteri(sampler, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
  gl.samplerParameteri(sampler, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
  let rgba, topDown;

  return (camera, w, h) => {
    gl.bindFramebuffer(gl.FRAMEBUFFER, framebuffer);
    gl.activeTexture(gl.TEXTURE0);
    if (!topDown || topDown.width !== w || topDown.height !== h) {
      gl.bindTexture(gl.TEXTURE_2D, target);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, target, 0);
      if (gl.checkFramebufferStatus(gl.FRAMEBUFFER) !== gl.FRAMEBUFFER_COMPLETE) {
        throw new Error("Camera framebuffer is unavailable");
      }
      rgba = new Uint8Array(w * h * 4);
      topDown = new ImageData(w, h);
    }
    // Sample the XR-owned texture into a readable framebuffer without modifying it.
    gl.useProgram(program);
    gl.bindTexture(gl.TEXTURE_2D, camera);
    gl.bindSampler(0, sampler);
    gl.viewport(0, 0, w, h);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    gl.readPixels(0, 0, w, h, gl.RGBA, gl.UNSIGNED_BYTE, rgba);
    gl.bindTexture(gl.TEXTURE_2D, null);
    const rowBytes = w * 4;
    for (let y = 0; y < h; y++) {
      const source = (h - 1 - y) * rowBytes;
      topDown.data.set(rgba.subarray(source, source + rowBytes), y * rowBytes);
    }
    setFrameSize(w, h);
    frameContext.putImageData(topDown, 0, 0);
  };
}

function intrinsics(view, w, h) {
  const matrix = view.projectionMatrix;
  // JPEG y is down, whereas normalized device y is up.
  return {
    fx: matrix[0] * w / 2, fy: matrix[5] * h / 2,
    cx: (1 - matrix[8]) * w / 2, cy: (1 + matrix[9]) * h / 2,
  };
}

function readDepth(frame, view, width, height) {
  let information;
  try {
    information = frame.getDepthInformation?.(view);
  } catch (error) {
    if (error.name !== "InvalidStateError" && error.name !== "NotSupportedError") throw error;
  }
  if (!information) return null;
  const scale = 160 / Math.max(width, height);
  const w = Math.max(1, Math.round(width * scale));
  const h = Math.max(1, Math.round(height * scale));
  const m = new Array(w * h);
  // The API maps normalized top-left view coordinates into the native depth buffer.
  for (let y = 0; y < h; y++) {
    for (let x = 0; x < w; x++) {
      const value = information.getDepthInMeters((x + 0.5) / w, (y + 0.5) / h);
      m[y * w + x] = Number.isFinite(value) && value > 0 ? Math.round(value * 100) / 100 : 0;
    }
  }
  return { w, h, m };
}

const xyz = (point) => [point.x, point.y, point.z];

function hitGrid(session, viewerSpace, viewerPose, view, K, w, h) {
  const viewerFromFloor = new DOMMatrix(viewerPose.transform.inverse.matrix);
  const floorFromCamera = new DOMMatrix(view.transform.matrix);
  const viewerFromCamera = viewerFromFloor.multiply(floorFromCamera);
  const origin = new DOMPoint(0, 0, 0, 1).matrixTransform(viewerFromCamera);
  const positions = [1 / 6, 1 / 2, 5 / 6];
  return Promise.allSettled(positions.flatMap((v) => positions.map(async (u) => {
    const direction = new DOMPoint((u * w - K.cx) / K.fx, (K.cy - v * h) / K.fy, -1, 0);
    const offsetRay = new XRRay(origin, direction.matrixTransform(viewerFromCamera));
    const source = await session.requestHitTestSource({ space: viewerSpace, offsetRay });
    return { u, v, source };
  }))).then((results) => results.filter((result) => result.status === "fulfilled").map((result) => result.value));
}

async function startXR() {
  if (!navigator.xr || !window.XRWebGLBinding?.prototype.getCameraImage) {
    byId("message").textContent = "No AR camera access in this browser, so sizes will have no metric scale.";
    return false;
  }
  let session;
  try {
    session = await navigator.xr.requestSession("immersive-ar", {
      requiredFeatures: ["camera-access", "hit-test", "local-floor"],
      optionalFeatures: ["depth-sensing", "dom-overlay"],
      depthSensing: { usagePreference: ["cpu-optimized"], dataFormatPreference: ["luminance-alpha", "float32"] },
      domOverlay: { root: overlay },
    });
    if (!session.domOverlayState) throw new Error("DOM overlay is unavailable");
    const gl = document.createElement("canvas").getContext("webgl2", { xrCompatible: true, alpha: true });
    if (!gl) throw new Error("WebGL2 is unavailable");
    await gl.makeXRCompatible();
    const layer = new XRWebGLLayer(session, gl);
    session.updateRenderState({ baseLayer: layer });
    const binding = new XRWebGLBinding(session, gl);
    const blit = cameraBlit(gl);
    const [floor, viewer] = await Promise.all([
      session.requestReferenceSpace("local-floor"), session.requestReferenceSpace("viewer"),
    ]);
    let sources = [], projectionKey = "", lastFrame = -Infinity;
    xrSession = session;
    session.addEventListener("end", () => {
      if (xrSession !== session) return;
      xrSession = null;
      if (capturing) requestEnd();
      else if (!ended) {
        byId("message").textContent = "AR capture ended before the sweep could start.";
        socket?.close();
      }
    }, { once: true });

    function capture(now, frame) {
      if (xrSession !== session) return;
      session.requestAnimationFrame(capture);
      gl.bindFramebuffer(gl.FRAMEBUFFER, layer.framebuffer);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      if (!canCapture() || now - lastFrame < FRAME_MS) return;
      try {
        const viewerPose = frame.getViewerPose(floor);
        const view = viewerPose?.views.find((candidate) => candidate.camera);
        if (!view) return;
        const camera = binding.getCameraImage(view.camera);
        if (!camera) return;
        const { width: w, height: h } = view.camera;
        const K = intrinsics(view, w, h);
        // Only a new image size rebuilds the rays: autofocus nudges the projection nearly every frame, and rebuilding
        // then cancelled each request before it resolved, so a whole sweep got zero hit-test points.
        const key = `${w}x${h}`;
        if (projectionKey !== key) {
          projectionKey = key;
          for (const hit of sources) hit.source.cancel();
          sources = [];
          hitGrid(session, viewer, viewerPose, view, K, w, h).then((next) => {
            if (xrSession === session && projectionKey === key) sources = next;
            else if (xrSession === session) for (const hit of next) hit.source.cancel();
          });
        }
        const hits = [];
        for (const { u, v, source } of sources) {
          const hit = frame.getHitTestResults(source)[0]?.getPose(floor)?.transform;
          if (hit) hits.push({ u, v, p: xyz(hit.position), n: Array.from(hit.matrix.slice(4, 7)) });
        }
        const { position, orientation } = view.transform;
        const pose = { p: xyz(position), q: [...xyz(orientation), orientation.w] };
        const depth = readDepth(frame, view, w, h);
        blit(camera, w, h);
        lastFrame = now;
        sendFrame({ pose, K, depth, hits });
      } catch (error) {
        byId("message").textContent = `AR capture failed: ${error.message}`;
        requestEnd();
      }
    }
    session.requestAnimationFrame(capture);
    return true;
  } catch (error) {
    if (session) await session.end().catch(() => {});
    byId("message").textContent = `AR unavailable (${error.message}), so sizes will have no metric scale.`;
    return false;
  }
}

async function startVideo() {
  videoStream = await navigator.mediaDevices.getUserMedia({
    video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } },
  });
  video.srcObject = videoStream;
  video.hidden = false;
  await video.play();
  videoStream.getVideoTracks()[0].addEventListener("ended", requestEnd, { once: true });
  frameTimer = setInterval(() => {
    if (!canCapture() || !video.videoWidth) return;
    setFrameSize(video.videoWidth, video.videoHeight);
    frameContext.drawImage(video, 0, 0, frameCanvas.width, frameCanvas.height);
    sendFrame(NO_GEOMETRY);
  }, FRAME_MS);
}

function stopCapture() {
  capturing = false;
  clearTimeout(sweepTimer);
  clearInterval(frameTimer);
  audioProcessor?.disconnect();
  audioInput?.disconnect();
  for (const stream of [videoStream, microphone]) {
    for (const track of stream?.getTracks() ?? []) track.stop();
  }
  videoStream = microphone = audioProcessor = audioInput = null;
  video.srcObject = null;
  video.hidden = true;
  const session = xrSession;
  xrSession = null;
  if (session) session.end().catch(() => {});
  byId("end").disabled = true;
  byId("speak").hidden = true;
}

function requestEnd() {
  if (!capturing) return;
  send({ type: "end_sweep" });
  stopCapture();
}

function updateQuality(quality) {
  const badge = byId("quality");
  const labels = { good: "Capture clear", blurry: "Blurry · slow down", glare: "Glare · change angle" };
  badge.textContent = labels[quality];
  badge.dataset.alert = String(quality !== "good");
}

function handleMessage(message) {
  if (message.type === "ready") {
    if (!xrSession && !videoStream) {  // AR ended during startup (e.g. a permission prompt): never sweep with no camera
      byId("message").textContent ||= "The camera stopped before the sweep started. Tap Start sweep again.";
      socket.close();
      return;
    }
    capturing = true;
    setup.hidden = true;
    byId("end").disabled = false;
    byId("speak").hidden = Boolean(xrSession);
    byId("status").textContent = xrSession ? "AR capture" : "Camera capture";
    updateQuality("good");
    connectMicrophone();
    sweepTimer = setTimeout(requestEnd, 180000);
  } else if (message.type === "transcript" && message.speaker === "agent") {
    byId("caption").textContent = message.text;
  } else if (message.type === "audio") {
    playAudio(message.data);
  } else if (message.type === "interrupted") {
    stopPlayback();
  } else if (message.type === "quality") {
    updateQuality(message.quality);
  } else if (message.type === "inventory") {
    const item = document.createElement("li");
    item.textContent = message.entry.text;
    const inventory = byId("inventory");
    inventory.append(item);
    inventory.scrollTop = inventory.scrollHeight;
  } else if (message.type === "sweep_ended") {
    ended = true;
    stopCapture();
    byId("end").hidden = true;
    byId("quality").hidden = true;
    byId("status").textContent = "Building claim packet…";
  } else if (message.type === "progress") {
    const progress = byId("progress");
    progress.hidden = false;
    let item = Array.from(progress.children).find((child) => child.dataset.stage === message.stage);
    if (!item) {
      item = document.createElement("li");
      item.dataset.stage = message.stage;
      progress.append(item);
    }
    item.textContent = `${message.stage} · ${message.status}`;
  } else if (message.type === "packet") {
    byId("packet-json").href = message.json;
    byId("packet-report").href = message.report;
    byId("packet").hidden = false;
    byId("status").textContent = "Claim packet ready";
  } else if (message.type === "error") {
    byId("message").textContent = message.message;
    if (ended && byId("packet").hidden) byId("status").textContent = "Packet build ended";
  }
}

setup.addEventListener("submit", async (event) => {
  event.preventDefault();
  byId("start").disabled = true;
  byId("message").textContent = "";
  overlay.hidden = false;
  const params = new URLSearchParams();
  for (const [key, value] of new FormData(setup)) params.set(key, value.toUpperCase());
  try {
    if (!navigator.mediaDevices) throw new Error("Open ClaimSight over HTTPS or localhost to use the camera.");
    audioContext ||= new AudioContext();
    const resumed = audioContext.resume();
    const useXR = await startXR();
    if (!useXR) await startVideo();
    await resumed;
    try {
      microphone = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
    } catch (error) {
      byId("message").textContent = "Microphone unavailable. Allow microphone access for voice corrections.";
    }
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const connection = new WebSocket(`${scheme}://${location.host}/ws/live?${params}`);
    socket = connection;
    const timeout = setTimeout(() => {
      byId("message").textContent = "Gemini Live did not connect in time.";
      connection.close();
    }, 20000);
    connection.onmessage = (event) => {
      const message = JSON.parse(event.data);
      if (message.type === "ready") clearTimeout(timeout);
      handleMessage(message);
    };
    connection.onclose = () => {
      clearTimeout(timeout);
      stopCapture();
      stopPlayback();
      if (ended) {
        if (byId("packet").hidden && !byId("message").textContent) {
          byId("message").textContent = "Live connection closed. Packet building continues on the server.";
        }
      } else {
        if (!byId("message").textContent) byId("message").textContent = "Live connection closed.";
        setup.hidden = false;
        overlay.hidden = true;
        byId("inventory").replaceChildren();
        byId("caption").textContent = "";
        byId("status").textContent = "";
        byId("start").disabled = false;
      }
    };
  } catch (error) {
    stopCapture();
    overlay.hidden = true;
    byId("start").disabled = false;
    byId("message").textContent = error.message;
  }
});

byId("end").addEventListener("click", requestEnd);
byId("speak").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = event.currentTarget.elements.text;
  if (!capturing || !input.value.trim()) return;
  stopPlayback();
  send({ type: "text", text: input.value.trim() });
  input.value = "";
});
window.addEventListener("pagehide", () => {
  stopCapture();
  socket?.close();
});
