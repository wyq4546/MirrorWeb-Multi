/* MirrorWeb 前端：WebSocket 指令 + 二进制帧渲染 + 音频播放 + 反控输入。 */
(() => {
  'use strict';

  const { HID_USAGE_BY_CODE, PREVENT_DEFAULT_CODES } = window.MirrorKeymap;

  const FRAME_VIDEO = 0x01;
  const FRAME_AUDIO = 0x02;
  const FRAME_SCREENSHOT = 0x03;

  const $ = (id) => document.getElementById(id);

  const el = {
    chipWs: $('chip-ws'),
    chipSession: $('chip-session'),
    chipBridge: $('chip-bridge'),
    chipAirplay: $('chip-airplay'),
    stats: $('stats'),
    devices: $('devices'),
    deviceHint: $('device-hint'),
    log: $('log'),
    env: $('env'),
    stage: $('stage'),
    canvas: $('screen'),
    placeholder: $('placeholder'),
    toolbar: $('toolbar'),
    clipboard: $('clipboard'),
    optAirName: $('opt-air-name'),
    optAirPort: $('opt-air-port'),
    optCtlMode: $('opt-ctl-mode'),
    optCtlTouch: $('opt-ctl-touch'),
    optCtlKeys: $('opt-ctl-keys'),
    optPaste: $('opt-paste'),
    btnRefresh: $('btn-refresh'),
    btnRefreshMeta: $('btn-refresh-meta'),
    btnToggle: $('btn-toggle'),
    btnShot: $('btn-shot'),
    btnFull: $('btn-full'),
    btnAirStart: $('btn-air-start'),
    btnAirStop: $('btn-air-stop'),
    btnCtlStart: $('btn-ctl-start'),
    btnCtlStop: $('btn-ctl-stop'),
    btnPaste: $('btn-paste'),
    btnReadClip: $('btn-read-clip'),
    btnEnv: $('btn-env'),
    btnDriver: $('btn-driver'),
    btnMute: $('btn-mute')
  };

  const ctx2d = el.canvas.getContext('2d', { alpha: false });

  const state = {
    ws: null,
    reconnectTimer: null,
    connected: false,
    devices: [],
    selected: null,
    server: null,
    session: null,
    bridge: null,
    receiver: null,
    audio: { ctx: null, node: null, gain: null, rate: 0, muted: false, loading: false },
    counters: { frames: 0, bytes: 0, dropped: 0, windowStart: performance.now(), windowFrames: 0, windowBytes: 0 },
    fps: 0,
    kbps: 0,
    decoding: 0,
    pointers: new Map(),
    touchQueued: false,
    keys: new Set(),
    lastFrameSize: null
  };

  // ------------------------------------------------------------------ //
  // 日志
  // ------------------------------------------------------------------ //
  function log(message, tone) {
    const now = new Date();
    const stamp = now.toTimeString().slice(0, 8);
    const line = document.createElement('div');
    line.textContent = `${stamp} ${message}`;
    if (tone === 'bad') line.style.color = 'var(--bad)';
    if (tone === 'warn') line.style.color = 'var(--warn)';
    el.log.appendChild(line);
    while (el.log.childElementCount > 200) el.log.removeChild(el.log.firstElementChild);
    el.log.scrollTop = el.log.scrollHeight;
  }

  // ------------------------------------------------------------------ //
  // 连接
  // ------------------------------------------------------------------ //
  function connect() {
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${protocol}//${location.host}/ws`);
    ws.binaryType = 'arraybuffer';
    state.ws = ws;

    ws.onopen = () => {
      state.connected = true;
      setChip(el.chipWs, '已连接', 'good');
      log('WebSocket 已连接');
      refreshDevices(false);
      requestEnvironment();
    };

    ws.onclose = () => {
      state.connected = false;
      state.ws = null;
      setChip(el.chipWs, '已断开，重连中', 'bad');
      clearPointerAndKeys();
      teardownAudio();
      if (!state.reconnectTimer) {
        state.reconnectTimer = setTimeout(() => {
          state.reconnectTimer = null;
          connect();
        }, 1500);
      }
    };

    ws.onerror = () => { /* onclose 会接手 */ };

    ws.onmessage = (event) => {
      if (typeof event.data === 'string') {
        let message;
        try {
          message = JSON.parse(event.data);
        } catch (error) {
          log(`无法解析服务端消息: ${error.message}`, 'bad');
          return;
        }
        handleMessage(message);
        return;
      }
      handleBinary(event.data);
    };
  }

  function send(message) {
    const ws = state.ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      log('未连接，指令未发送', 'warn');
      return false;
    }
    ws.send(JSON.stringify(message));
    return true;
  }

  // ------------------------------------------------------------------ //
  // 二进制帧
  // ------------------------------------------------------------------ //
  function handleBinary(buffer) {
    if (buffer.byteLength < 1) return;
    const view = new DataView(buffer);
    const type = view.getUint8(0);

    if (type === FRAME_VIDEO) {
      if (buffer.byteLength < 13) return;
      const width = view.getUint16(1, true);
      const height = view.getUint16(3, true);
      const payload = buffer.slice(13);
      state.counters.frames += 1;
      state.counters.bytes += payload.byteLength;
      state.counters.windowFrames += 1;
      state.counters.windowBytes += payload.byteLength;
      state.lastFrameSize = { width, height };
      drawFrame(new Blob([payload], { type: 'image/jpeg' }));
      return;
    }

    if (type === FRAME_AUDIO) {
      if (buffer.byteLength < 17) return;
      const rate = view.getUint32(1, true);
      const channels = view.getUint16(5, true);
      const payload = buffer.slice(17);
      pushAudio(payload, rate, channels);
      return;
    }

    if (type === FRAME_SCREENSHOT) {
      if (buffer.byteLength < 5) return;
      const width = view.getUint16(1, true);
      const height = view.getUint16(3, true);
      const payload = buffer.slice(5);
      downloadBlob(new Blob([payload], { type: 'image/jpeg' }),
        `mirrorweb-${width}x${height}-${Date.now()}.jpg`);
      log(`已保存截图 ${width}×${height}`);
    }
  }

  async function drawFrame(blob) {
    if (state.decoding >= 2) {
      state.counters.dropped += 1;
      return;
    }
    state.decoding += 1;
    try {
      const bitmap = await createImageBitmap(blob);
      if (el.canvas.width !== bitmap.width || el.canvas.height !== bitmap.height) {
        el.canvas.width = bitmap.width;
        el.canvas.height = bitmap.height;
      }
      ctx2d.drawImage(bitmap, 0, 0);
      bitmap.close();
      el.canvas.classList.add('live');
      el.placeholder.classList.add('hidden');
    } catch (error) {
      log(`解码画面失败: ${error.message}`, 'warn');
    } finally {
      state.decoding -= 1;
    }
  }

  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 4000);
  }

  // ------------------------------------------------------------------ //
  // 音频
  // ------------------------------------------------------------------ //
  async function ensureAudio(rate, channels) {
    const audio = state.audio;
    if (audio.ctx && audio.rate === rate && audio.node) return true;
    if (audio.loading) return false;
    audio.loading = true;
    try {
      if (audio.ctx) await teardownAudio();
      const context = new AudioContext({ sampleRate: rate, latencyHint: 'interactive' });
      await context.audioWorklet.addModule('/audio-worklet.js');
      const node = new AudioWorkletNode(context, 'pcm-ring', {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [channels]
      });
      const gain = context.createGain();
      gain.gain.value = audio.muted ? 0 : 1;
      node.connect(gain).connect(context.destination);
      node.port.onmessage = (event) => {
        const data = event.data;
        if (data && data.type === 'stats' && data.underruns > 0 && data.underruns % 30 === 0) {
          log(`音频欠载 ${data.underruns} 次（缓冲 ${data.available} 帧）`, 'warn');
        }
      };
      node.port.postMessage({ type: 'config', channels });
      await context.resume();
      audio.ctx = context;
      audio.node = node;
      audio.gain = gain;
      audio.rate = rate;
      log(`音频已启用 ${rate} Hz / ${channels} 声道`);
      return true;
    } catch (error) {
      log(`音频初始化失败: ${error.message}`, 'warn');
      return false;
    } finally {
      audio.loading = false;
    }
  }

  function pushAudio(buffer, rate, channels) {
    const audio = state.audio;
    if (!audio.ctx || audio.rate !== rate) {
      ensureAudio(rate, channels).then((ok) => {
        if (ok) audio.node.port.postMessage({ type: 'pcm', buffer, channels });
      });
      return;
    }
    audio.node.port.postMessage({ type: 'pcm', buffer, channels });
  }

  async function teardownAudio() {
    const audio = state.audio;
    if (audio.node) {
      try { audio.node.port.postMessage({ type: 'flush' }); } catch (error) { /* ignore */ }
      try { audio.node.disconnect(); } catch (error) { /* ignore */ }
    }
    if (audio.ctx) {
      try { await audio.ctx.close(); } catch (error) { /* ignore */ }
    }
    audio.ctx = null;
    audio.node = null;
    audio.gain = null;
    audio.rate = 0;
  }

  // ------------------------------------------------------------------ //
  // 状态消息
  // ------------------------------------------------------------------ //
  function handleMessage(message) {
    switch (message.type) {
      case 'hello':
        state.server = message.config;
        applyConfig(message.config);
        applyState(message.state);
        log(`运行时就绪，核心 API v${message.state.apiVersion}`);
        break;
      case 'devices':
        state.devices = message.devices || [];
        renderDevices();
        if (message.message) {
          el.deviceHint.textContent = message.message;
        }
        break;
      case 'environment':
        renderEnvironment(message.environment);
        break;
      case 'state':
        applyState(message.state);
        break;
      case 'session':
        applyState(message.state);
        log(`会话已创建: ${message.udid}`);
        break;
      case 'bridge':
        handleBridgeEvent(message.event || {});
        break;
      case 'screenshot':
        break;
      case 'log':
        log(message.message || '');
        break;
      case 'error':
        log(`${message.cmd ? `[${message.cmd}] ` : ''}${message.message}`, 'bad');
        break;
      case 'pong':
        break;
      default:
        break;
    }
  }

  function applyConfig(config) {
    if (!config) return;
    if (config.airplay) {
      el.optAirName.value = config.airplay.name;
      el.optAirPort.value = String(config.airplay.raop_port);
    }
    if (config.control) el.optCtlMode.value = config.control.mode;
  }

  function applyState(snapshot) {
    if (!snapshot) return;
    state.session = snapshot.session || null;
    state.receiver = snapshot.receiver || null;
    state.bridge = snapshot.bridge || null;

    const session = state.session;
    const status = session && session.status;
    if (!session) {
      setChip(el.chipSession, '未投屏', 'idle');
      el.btnToggle.textContent = '开始投屏';
      el.btnToggle.disabled = !state.selected;
      el.btnToggle.classList.add('primary');
      el.btnShot.disabled = true;
      el.placeholder.classList.remove('hidden');
      el.canvas.classList.remove('live');
    } else {
      const tone = status && status.state === 'error' ? 'bad'
        : status && status.state === 'streaming' ? 'good' : 'warn';
      const label = status ? `投屏: ${status.state}` : '投屏中';
      setChip(el.chipSession, label, tone);
      el.btnToggle.textContent = '停止投屏';
      el.btnToggle.disabled = false;
      el.btnToggle.classList.remove('primary');
      el.btnShot.disabled = false;
    }

    const receiver = state.receiver;
    if (receiver && receiver.running) {
      setChip(el.chipAirplay, receiver.ready ? 'AirPlay 就绪' : 'AirPlay 启动中',
        receiver.ready ? 'good' : 'warn');
      el.btnAirStart.disabled = true;
      el.btnAirStop.disabled = false;
    } else {
      setChip(el.chipAirplay, 'AirPlay 关闭', 'idle');
      el.btnAirStart.disabled = false;
      el.btnAirStop.disabled = true;
    }

    const bridge = state.bridge;
    if (bridge && bridge.running) {
      setChip(el.chipBridge, bridge.ready ? '反控就绪' : '反控准备中', bridge.ready ? 'good' : 'warn');
      el.btnCtlStart.disabled = true;
      el.btnCtlStop.disabled = false;
    } else {
      setChip(el.chipBridge, '反控未启动', 'idle');
      el.btnCtlStart.disabled = false;
      el.btnCtlStop.disabled = true;
    }
    const canInput = !!(bridge && bridge.ready);
    el.btnPaste.disabled = !canInput;
    el.btnReadClip.disabled = !canInput;
    updateToolbar(canInput);
  }

  function setChip(node, text, tone) {
    node.textContent = text;
    node.dataset.tone = tone;
  }

  // ------------------------------------------------------------------ //
  // 设备列表
  // ------------------------------------------------------------------ //
  function renderDevices() {
    el.devices.textContent = '';
    if (state.devices.length === 0) {
      const empty = document.createElement('li');
      empty.className = 'hint';
      empty.textContent = '没有发现设备。';
      el.devices.appendChild(empty);
      return;
    }
    for (const device of state.devices) {
      const item = document.createElement('li');
      item.className = 'device' + (state.selected === device.udid ? ' selected' : '');
      const name = document.createElement('div');
      name.className = 'name';
      name.textContent = device.name || device.productType || '未命名设备';
      const meta = document.createElement('div');
      meta.className = 'meta';
      const parts = [device.connectionType || 'USB', device.productType, device.osVersion,
        device.state].filter(Boolean);
      meta.textContent = `${parts.join(' · ')}  ${device.udid}`;
      item.append(name, meta);
      item.addEventListener('click', () => {
        state.selected = device.udid;
        state.selectedWireless = (device.connectionType || '').toLowerCase().includes('airplay')
          || (device.connectionType || '').toLowerCase().includes('network');
        renderDevices();
        el.btnToggle.disabled = !!state.session;
        log(`已选择 ${device.name || device.udid}`);
      });
      el.devices.appendChild(item);
    }
  }

  function refreshDevices(refreshMetadata) {
    send({ cmd: 'devices', refreshMetadata: !!refreshMetadata });
  }

  function requestEnvironment() {
    send({ cmd: 'environment' });
  }

  function renderEnvironment(env) {
    el.env.textContent = '';
    if (!env) return;
    const rows = [
      ['Apple 服务', env.serviceRunning ? '运行中' : env.serviceInstalled ? '已安装未运行' : '未安装'],
      ['标准 usbmux', env.standardMuxAvailable ? '可用' : '不可用'],
      ['采集 mux', env.captureMuxAvailable ? '可用' : '不可用'],
      ['物理 Apple USB 设备', env.physicalAppleUsbDevices],
      ['libusb 运行时', env.libusbRuntimeAvailable ? `可用 (${env.libusbVersion || '未知版本'})` : '不可用'],
      ['libusb Apple 设备', env.libusbAppleDevicesKnown ? env.libusbAppleDevices : '未探测'],
      ['诊断', env.diagnostic || '—']
    ];
    for (const [key, value] of rows) {
      const dt = document.createElement('dt');
      dt.textContent = key;
      const dd = document.createElement('dd');
      dd.textContent = String(value);
      el.env.append(dt, dd);
    }
  }

  // ------------------------------------------------------------------ //
  // 桥接事件
  // ------------------------------------------------------------------ //
  function handleBridgeEvent(event) {
    const kind = event.event;
    if (kind === 'ready') {
      log(`反控就绪 udid=${event.udid || ''} transport=${event.transport || ''} auth=${event.authMode || ''}`);
    } else if (kind === 'error') {
      log(`反控错误: ${event.code || ''} ${event.message || ''}`, 'bad');
    } else if (kind === 'clipboard_text') {
      el.clipboard.textContent = event.text || '(空)';
      log('已读取手机剪贴板');
      return;
    } else if (kind === 'status' || kind === 'warning') {
      log(`反控: ${event.code || kind} ${event.message || ''}`, kind === 'warning' ? 'warn' : undefined);
    } else {
      log(`反控事件: ${JSON.stringify(event)}`);
    }
  }

  function updateToolbar(enabled) {
    for (const button of el.toolbar.querySelectorAll('[data-button]')) {
      button.disabled = !enabled;
    }
  }

  // ------------------------------------------------------------------ //
  // 触控
  // ------------------------------------------------------------------ //
  function normalizedPoint(event) {
    const rect = el.canvas.getBoundingClientRect();
    const x = (event.clientX - rect.left) / Math.max(1, rect.width);
    const y = (event.clientY - rect.top) / Math.max(1, rect.height);
    return { x: Math.min(1, Math.max(0, x)), y: Math.min(1, Math.max(0, y)) };
  }

  function touchEnabled() {
    return el.optCtlTouch.checked && state.bridge && state.bridge.ready;
  }

  function queueTouch() {
    if (state.touchQueued) return;
    state.touchQueued = true;
    requestAnimationFrame(() => {
      state.touchQueued = false;
      const points = [];
      for (const [id, point] of state.pointers) {
        points.push({
          pointerId: id,
          action: point.action,
          normalizedX: point.x,
          normalizedY: point.y
        });
      }
      if (points.length === 0) return;
      send({ cmd: 'touch', points: points.slice(0, 5) });
      // down / up 只发一次，后续帧统一降级为 move。
      for (const point of state.pointers.values()) {
        if (point.action !== 'move') point.action = 'move';
      }
    });
  }

  function onPointerDown(event) {
    if (!touchEnabled()) return;
    if (event.pointerType === 'mouse' && event.button !== 0) return;
    el.canvas.setPointerCapture(event.pointerId);
    const point = normalizedPoint(event);
    state.pointers.set(event.pointerId, { x: point.x, y: point.y, action: 'down' });
    queueTouch();
    event.preventDefault();
  }

  function onPointerMove(event) {
    const entry = state.pointers.get(event.pointerId);
    if (!entry) return;
    const point = normalizedPoint(event);
    entry.x = point.x;
    entry.y = point.y;
    if (entry.action === 'down') return; // 同一帧内刚按下
    queueTouch();
    event.preventDefault();
  }

  function onPointerUp(event) {
    const entry = state.pointers.get(event.pointerId);
    if (!entry) return;
    const point = normalizedPoint(event);
    entry.x = point.x;
    entry.y = point.y;
    entry.action = 'up';
    state.pointers.delete(event.pointerId);
    // 松手帧必须带上该触点，其余活动触点保持 move。
    const points = [{
      pointerId: event.pointerId,
      action: 'up',
      normalizedX: entry.x,
      normalizedY: entry.y
    }];
    for (const [id, other] of state.pointers) {
      points.push({ pointerId: id, action: 'move', normalizedX: other.x, normalizedY: other.y });
    }
    send({ cmd: 'touch', points: points.slice(0, 5) });
    event.preventDefault();
  }

  function clearPointerAndKeys() {
    state.pointers.clear();
    if (state.keys.size > 0) {
      state.keys.clear();
      send({ cmd: 'keys', usages: [] });
    }
  }

  // ------------------------------------------------------------------ //
  // 键盘
  // ------------------------------------------------------------------ //
  function keysEnabled() {
    return el.optCtlKeys.checked && state.bridge && state.bridge.ready;
  }

  function isEditableTarget(target) {
    if (!target) return false;
    const tag = target.tagName;
    return tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA' || target.isContentEditable;
  }

  function sendKeys() {
    send({ cmd: 'keys', usages: Array.from(state.keys) });
  }

  async function onKeyDown(event) {
    if (!keysEnabled() || isEditableTarget(event.target)) return;
    const usage = HID_USAGE_BY_CODE[event.code];
    if (usage === undefined) return;
    if (event.ctrlKey && event.code === 'KeyV') {
      event.preventDefault();
      try {
        const text = await navigator.clipboard.readText();
        if (text) {
          send({ cmd: 'paste', text });
          log('已请求粘贴剪贴板文本');
        }
      } catch (error) {
        log(`读取本机剪贴板失败: ${error.message}`, 'warn');
      }
      return;
    }
    if (PREVENT_DEFAULT_CODES.has(event.code)) event.preventDefault();
    if (state.keys.has(usage)) return;
    state.keys.add(usage);
    sendKeys();
  }

  function onKeyUp(event) {
    if (!state.keys.size) return;
    const usage = HID_USAGE_BY_CODE[event.code];
    if (usage === undefined || !state.keys.has(usage)) return;
    state.keys.delete(usage);
    sendKeys();
  }

  // ------------------------------------------------------------------ //
  // 统计
  // ------------------------------------------------------------------ //
  function tickStats() {
    const counters = state.counters;
    const now = performance.now();
    const elapsed = now - counters.windowStart;
    if (elapsed >= 1000) {
      state.fps = (counters.windowFrames * 1000) / elapsed;
      state.kbps = (counters.windowBytes * 8) / elapsed; // bits per ms = kbps
      counters.windowStart = now;
      counters.windowFrames = 0;
      counters.windowBytes = 0;
      const size = state.lastFrameSize;
      const parts = [];
      if (state.session) {
        parts.push(`${state.fps.toFixed(1)} fps`);
        if (size) parts.push(`${size.width}×${size.height}`);
        parts.push(`${state.kbps.toFixed(0)} kbps`);
        if (counters.dropped) parts.push(`丢帧 ${counters.dropped}`);
      } else {
        parts.push('待机');
      }
      el.stats.textContent = parts.join(' · ');
    }
    requestAnimationFrame(tickStats);
  }

  // ------------------------------------------------------------------ //
  // 事件绑定
  // ------------------------------------------------------------------ //
  el.btnRefresh.addEventListener('click', () => refreshDevices(false));
  el.btnRefreshMeta.addEventListener('click', () => refreshDevices(true));
  el.btnEnv.addEventListener('click', requestEnvironment);
  el.btnDriver.addEventListener('click', () => send({ cmd: 'driver_open' }));

  el.btnToggle.addEventListener('click', () => {
    if (state.session) {
      send({ cmd: 'stop' });
      return;
    }
    if (!state.selected) return;
    send({ cmd: 'start', udid: state.selected, wireless: !!state.selectedWireless });
  });

  el.btnShot.addEventListener('click', () => send({ cmd: 'screenshot' }));

  el.btnFull.addEventListener('click', () => {
    if (document.fullscreenElement) document.exitFullscreen();
    else el.stage.requestFullscreen().catch((error) => log(`全屏失败: ${error.message}`, 'warn'));
  });

  el.btnAirStart.addEventListener('click', () => {
    send({
      cmd: 'airplay_start',
      name: el.optAirName.value.trim() || 'MirrorWeb',
      raopPort: Number(el.optAirPort.value) || 5001
    });
  });
  el.btnAirStop.addEventListener('click', () => send({ cmd: 'airplay_stop' }));

  el.btnCtlStart.addEventListener('click', () => {
    send({ cmd: 'bridge_start', mode: el.optCtlMode.value, udid: state.selected || '' });
  });
  el.btnCtlStop.addEventListener('click', () => {
    clearPointerAndKeys();
    send({ cmd: 'bridge_stop' });
  });

  el.btnPaste.addEventListener('click', () => {
    const text = el.optPaste.value;
    if (!text) return;
    send({ cmd: 'paste', text });
    el.optPaste.value = '';
    log('已请求粘贴文本到手机');
  });

  el.btnReadClip.addEventListener('click', () => send({ cmd: 'read_clipboard' }));

  el.btnMute.addEventListener('click', () => {
    state.audio.muted = !state.audio.muted;
    if (state.audio.gain) state.audio.gain.gain.value = state.audio.muted ? 0 : 1;
    el.btnMute.textContent = state.audio.muted ? '取消静音' : '静音';
  });

  for (const button of el.toolbar.querySelectorAll('[data-button]')) {
    button.addEventListener('click', () => {
      send({ cmd: 'button', name: button.dataset.button, state: 'press' });
    });
  }

  el.canvas.addEventListener('pointerdown', onPointerDown);
  el.canvas.addEventListener('pointermove', onPointerMove);
  el.canvas.addEventListener('pointerup', onPointerUp);
  el.canvas.addEventListener('pointercancel', onPointerUp);
  el.canvas.addEventListener('contextmenu', (event) => event.preventDefault());
  window.addEventListener('keydown', onKeyDown);
  window.addEventListener('keyup', onKeyUp);
  window.addEventListener('blur', clearPointerAndKeys);
  el.stage.addEventListener('click', () => el.stage.focus());

  // ------------------------------------------------------------------ //
  updateToolbar(false);
  renderDevices();
  requestAnimationFrame(tickStats);
  connect();
})();
