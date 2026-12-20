'use strict';

const BASE = 'http://127.0.0.1:43127';
let runtimeContractCache = null;
const injectionInFlight = new Map();
let isTransportLoopRunning = false;
let lastHeartbeatSentAt = 0;
let lastHeartbeatError = '';
let heartbeatInFlight = null;
const HEARTBEAT_ALARM_NAME = 'nfa_heartbeat_keepalive';
const HEARTBEAT_INTERVAL_MS = 5000;

async function getRuntimeContract() {
  if (runtimeContractCache) return runtimeContractCache;
  const url = chrome.runtime.getURL('runtime_contract.json');
  const res = await fetch(url, { cache: 'no-store' });
  if (!res.ok) throw new Error(`runtime_contract_http_${res.status}`);
  runtimeContractCache = await res.json();
  return runtimeContractCache;
}

async function bridgeFetch(path, method = 'GET', body = null, timeoutMs = 20000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(`${BASE}${path}`, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: body ? JSON.stringify(body) : undefined,
      signal: controller.signal
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || data.reason || `http_${response.status}`);
    return data;
  } catch (error) {
    const msg = String(error?.message || error);
    if (/permission|blocked|denied|security/i.test(msg)) throw new Error('local_network_access_blocked');
    if (/fetch|connect|network|econnrefused|aborted/i.test(msg)) throw new Error('loopback_bridge_unreachable');
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

async function pingRuntime(tabId, timeoutMs = 2000) {
  return new Promise(resolve => {
    let settled = false;
    const finish = (result) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(result);
    };
    const timer = setTimeout(() => finish({ ok: false, error: 'ping_timeout' }), timeoutMs);
    try {
      chrome.tabs.sendMessage(tabId, { type: 'NFA_RUNTIME_PING' }, response => {
        if (chrome.runtime.lastError || !response?.alive) {
          finish({ ok: false, error: chrome.runtime.lastError?.message || 'no_response' });
        } else {
          finish({
            ok: true,
            build: response.build,
            status: response.status,
            instanceId: response.instanceId,
            url: response.url,
            title: response.title,
            busyRequestId: response.busyRequestId || null,
            busySince: response.busySince || null,
            busyDeadlineAt: response.busyDeadlineAt || null
          });
        }
      });
    } catch (e) {
      finish({ ok: false, error: String(e?.message || e) });
    }
  });
}

async function ensureGeminiRuntime(tabId) {
  if (typeof tabId !== 'number') return { ok: false, status: 'missing_tab_id' };
  if (injectionInFlight.has(tabId)) return injectionInFlight.get(tabId);
  let timeoutId;
  const task = Promise.race([
    (async () => {
      const contract = await getRuntimeContract();
      const ping = await pingRuntime(tabId);
      if (ping.ok && ping.build === contract.runtimeBuild) return { ok: true, status: 'already_loaded', build: ping.build };
      await chrome.scripting.executeScript({ target: { tabId }, files: ['content.js'] });
      await new Promise(resolve => setTimeout(resolve, 300));
      const verify = await pingRuntime(tabId);
      return verify.ok
        ? { ok: true, status: 'injected', build: verify.build }
        : { ok: false, status: 'injected_unverified', error: verify.error };
    })(),
    new Promise(resolve => {
      timeoutId = setTimeout(() => resolve({ ok: false, status: 'inject_timeout', error: 'inject_timeout' }), 4000);
    })
  ]).catch(error => ({ ok: false, status: 'inject_failed', error: String(error?.message || error) }))
    .finally(() => {
      clearTimeout(timeoutId);
      injectionInFlight.delete(tabId);
    });
  injectionInFlight.set(tabId, task);
  return task;
}

async function ensureAllGeminiTabs() {
  const tabs = await chrome.tabs.query({ url: '*://gemini.google.com/*' });
  const results = [];
  for (const tab of tabs) {
    if (typeof tab.id !== 'number') continue;
    results.push({ tabId: tab.id, ...(await ensureGeminiRuntime(tab.id)) });
  }
  return { tabsFound: tabs.length, results };
}

async function findActiveGeminiRuntime(targetTabId = null) {
  if (targetTabId !== null && (!Number.isSafeInteger(targetTabId) || targetTabId <= 0)) return null;
  const tabs = await chrome.tabs.query({ url: '*://gemini.google.com/*' });
  const contract = await getRuntimeContract();
  for (const tab of tabs) {
    if (typeof tab.id !== 'number') continue;
    if (tab.discarded) continue;
    if (targetTabId !== null && tab.id !== targetTabId) continue;
    let ping = await pingRuntime(tab.id);
    if (!ping.ok || ping.build !== contract.runtimeBuild) {
      await ensureGeminiRuntime(tab.id);
      ping = await pingRuntime(tab.id);
    }
    if (ping.ok) return { tabId: tab.id, ping, contract };
  }
  return null;
}

async function sendHeartbeatOnce() {
  if (heartbeatInFlight) return heartbeatInFlight;
  heartbeatInFlight = (async () => {
    try {
      const contract = await getRuntimeContract();
      const activeRuntime = await findActiveGeminiRuntime();
      const now = Date.now();
      let bridgeStatus = null;
      try { bridgeStatus = await bridgeFetch('/v1/status', 'GET', null, 3000); } catch (_) {}
      if (activeRuntime && activeRuntime.ping.status === 'busy' && activeRuntime.ping.busyRequestId) {
        if (bridgeStatus && (bridgeStatus.bridgeSessionId || bridgeStatus.status) && typeof bridgeStatus.activeRequestId !== 'undefined') {
          const pythonActiveReqId = bridgeStatus.activeRequestId;
          const busyReqId = activeRuntime.ping.busyRequestId;
          if (pythonActiveReqId === null || (typeof pythonActiveReqId === 'string' && pythonActiveReqId !== busyReqId)) {
            try {
              trackCancelledRequestId(busyReqId);
              chrome.tabs.sendMessage(activeRuntime.tabId, { type: 'NFA_CANCEL_COMMAND', requestId: busyReqId }, () => {});
            } catch (_) {}
          }
        }
      }
      await bridgeFetch('/v1/heartbeat', 'POST', {
        status: activeRuntime ? (activeRuntime.ping.status || 'ready') : 'gemini_tab_not_found',
        transportAlive: true,
        runtimeAlive: Boolean(activeRuntime),
        runtimeStatus: activeRuntime ? activeRuntime.ping.status : 'disconnected',
        title: activeRuntime?.ping.title || 'Google Gemini',
        url: activeRuntime?.ping.url || 'https://gemini.google.com/app',
        extensionVersion: contract.extensionVersion,
        contentBuild: contract.runtimeBuild,
        buildId: contract.runtimeBuild,
        protocolVersion: contract.protocolVersion,
        bridgeSchemaVersion: contract.bridgeSchemaVersion,
        consumerId: 'background-r17',
        lastRuntimePingAt: now,
        busyRequestId: activeRuntime?.ping.busyRequestId || null,
        busySince: activeRuntime?.ping.busySince || null,
        busyDeadlineAt: activeRuntime?.ping.busyDeadlineAt || null
      }, 5000);
      lastHeartbeatSentAt = now;
      lastHeartbeatError = '';
      return { ok: true, sentAt: now, status: activeRuntime ? (activeRuntime.ping.status || 'ready') : 'gemini_tab_not_found' };
    } catch (error) {
      const errMsg = String(error?.message || error || 'heartbeat_failed');
      if (errMsg !== lastHeartbeatError) {
        console.warn('[GEMINI][BACKGROUND] heartbeat failed:', errMsg);
      }
      lastHeartbeatError = errMsg;
      return { ok: false, error: errMsg };
    } finally {
      heartbeatInFlight = null;
    }
  })();
  return heartbeatInFlight;
}

function ensureHeartbeatAlarm() {
  try {
    chrome.alarms?.create?.(HEARTBEAT_ALARM_NAME, { periodInMinutes: 0.5 });
  } catch (_) {}
}

async function startHeartbeatLoop() {
  ensureHeartbeatAlarm();
  while (true) {
    await sendHeartbeatOnce();
    await new Promise(r => setTimeout(r, HEARTBEAT_INTERVAL_MS));
  }
}

async function confirmStableFreshChat(tabId, first) {
  if (!first?.fresh || !first.composerEmpty) return false;
  await new Promise(resolve => setTimeout(resolve, 650));
  const second = await new Promise(resolve => {
    try {
      chrome.tabs.sendMessage(tabId, { type: 'NFA_CHECK_FRESH_CHAT' }, res => {
        resolve(chrome.runtime.lastError ? null : res);
      });
    } catch (_) { resolve(null); }
  });
  return Boolean(second?.ok && second.fresh && second.composerEmpty
    && second.contentInstanceId === first.contentInstanceId
    && second.conversationEpoch === first.conversationEpoch);
}

// 같은 Gemini 대화를 이어서 쓴다. 대화 목록이 무한히 늘어나는 것을 막기 위한 모드.
// 입력창이 비어 있고, 대화 경로가 정상이며, 누적 질문 수가 한도 미만일 때만 재사용한다.
async function tryReuseGeminiConversation(tabId, maxTurns) {
  if (typeof tabId !== 'number') return { ok: false, error: 'missing_tab_id' };
  const limit = Number.isFinite(maxTurns) && maxTurns > 0 ? maxTurns : 30;
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  let path = '';
  try { path = new URL(tab?.url || '').pathname; } catch (_) {}
  if (!/^\/app(?:\/[a-zA-Z0-9_-]+)?\/?$/.test(path)) return { ok: false, error: 'reuse_route_unsupported' };
  const res = await new Promise(resolve => {
    try {
      chrome.tabs.sendMessage(tabId, { type: 'NFA_CHECK_FRESH_CHAT' }, r => {
        if (chrome.runtime.lastError || !r?.ok) resolve(null); else resolve(r);
      });
    } catch (_) { resolve(null); }
  });
  if (!res || !res.composerAvailable || !res.composerEmpty) return { ok: false, error: 'reuse_composer_unavailable' };
  const turns = Math.max(res.userQueryCount || 0, res.userUniqueTurns || 0);
  if (turns >= limit) {
    console.log('[GEMINI][BACKGROUND] REUSE_LIMIT_REACHED -> starting new chat', { tabId, turns, limit });
    return { ok: false, error: 'reuse_turn_limit' };
  }
  console.log('[GEMINI][BACKGROUND] REUSE_CHAT_READY', { tabId, turns, limit });
  return { ok: true, reason: 'reuse_chat', tabId, contentInstanceId: res.contentInstanceId, conversationEpoch: res.conversationEpoch };
}

async function ensureFreshGeminiConversation(tabId) {
  if (typeof tabId !== 'number') return { ok: false, error: 'missing_tab_id' };
  const contract = await getRuntimeContract();
  for (let attempt = 0; attempt < 2; attempt++) {
    const checkRes = await new Promise(resolve => {
      try {
        chrome.tabs.sendMessage(tabId, { type: 'NFA_CHECK_FRESH_CHAT' }, res => {
          if (chrome.runtime.lastError || !res?.ok) resolve(null); else resolve(res);
        });
      } catch (_) { resolve(null); }
    });
    if (await confirmStableFreshChat(tabId, checkRes)) {
      console.log('[GEMINI][BACKGROUND] FRESH_CHAT_READY (verified empty)', { tabId, contentInstanceId: checkRes.contentInstanceId, conversationEpoch: checkRes.conversationEpoch });
      try { await bridgeFetch('/v1/event', 'POST', { type: 'FRESH_CHAT_RUNTIME_READY', tab: tabId, instance: checkRes.contentInstanceId, epoch: checkRes.conversationEpoch }, 3000); } catch (_) {}
      try {
        await bridgeFetch('/v1/heartbeat', 'POST', {
          status: 'ready', transportAlive: true, runtimeAlive: true, runtimeStatus: 'ready', title: 'Google Gemini',
          url: 'https://gemini.google.com/app', extensionVersion: contract.extensionVersion, contentBuild: contract.runtimeBuild,
          buildId: contract.runtimeBuild, protocolVersion: contract.protocolVersion, bridgeSchemaVersion: contract.bridgeSchemaVersion,
          consumerId: 'background-r17', lastRuntimePingAt: Date.now(), tabId, contentInstanceId: checkRes.contentInstanceId,
          conversationEpoch: checkRes.conversationEpoch
        }, 5000);
      } catch (_) {}
      return { ok: true, reason: 'already_fresh', tabId, contentInstanceId: checkRes.contentInstanceId, conversationEpoch: checkRes.conversationEpoch };
    }
    if (attempt === 0) {
      await new Promise(resolve => {
        try { chrome.tabs.sendMessage(tabId, { type: 'NFA_RESET_FRESH_CHAT' }, () => resolve()); } catch (_) { resolve(); }
      });
      await new Promise(r => setTimeout(r, 1000));
    }
  }
  console.log('[GEMINI][BACKGROUND] Navigating tab to fresh https://gemini.google.com/app');
  try { await chrome.tabs.update(tabId, { url: 'https://gemini.google.com/app' }); } catch (navErr) { return { ok: false, error: String(navErr?.message || navErr) }; }
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 1000));
    const tab = await chrome.tabs.get(tabId).catch(() => null);
    if (!tab || tab.status !== 'complete') continue;
    await ensureGeminiRuntime(tabId);
    const ping = await pingRuntime(tabId);
    if (!ping.ok || ping.status !== 'ready') continue;
    const checkRes = await new Promise(resolve => {
      try {
        chrome.tabs.sendMessage(tabId, { type: 'NFA_CHECK_FRESH_CHAT' }, res => {
          if (chrome.runtime.lastError || !res?.ok) resolve(null); else resolve(res);
        });
      } catch (_) { resolve(null); }
    });
    if (await confirmStableFreshChat(tabId, checkRes)) {
      console.log('[GEMINI][BACKGROUND] FRESH_CHAT_READY (navigated and verified)', { tabId, contentInstanceId: checkRes.contentInstanceId, conversationEpoch: checkRes.conversationEpoch });
      try { await bridgeFetch('/v1/event', 'POST', { type: 'FRESH_CHAT_RUNTIME_READY', tab: tabId, instance: checkRes.contentInstanceId, epoch: checkRes.conversationEpoch }, 3000); } catch (_) {}
      try {
        await bridgeFetch('/v1/heartbeat', 'POST', {
          status: ping.status || 'ready', transportAlive: true, runtimeAlive: true, runtimeStatus: ping.status,
          title: ping.title || 'Google Gemini', url: ping.url || 'https://gemini.google.com/app', extensionVersion: contract.extensionVersion,
          contentBuild: contract.runtimeBuild, buildId: contract.runtimeBuild, protocolVersion: contract.protocolVersion,
          bridgeSchemaVersion: contract.bridgeSchemaVersion, consumerId: 'background-r17', lastRuntimePingAt: Date.now(), tabId,
          contentInstanceId: checkRes.contentInstanceId, conversationEpoch: checkRes.conversationEpoch
        }, 5000);
      } catch (_) {}
      return { ok: true, reason: 'navigated_fresh', tabId, contentInstanceId: checkRes.contentInstanceId, conversationEpoch: checkRes.conversationEpoch };
    }
  }
  return { ok: false, error: 'fresh_chat_not_verified' };
}

const inFlightCommandResolvers = new Map();
const cancelledRequestIds = new Set();
const resultDeliveryRegistry = new Map();
const pageWorldSubmissions = new Map();

async function ensureGeminiForeground(tabId) {
  let timer;
  let timedOut = false;
  let stage = 'lookup_tab';
  const startedAt = Date.now();
  const diagnostic = { activationAttempts: 1 };
  const trace = [];
  let lastObservation;
  let targetWindowId;
  let pendingApi = null;
  const record = event => {
    if (timedOut) return;
    trace.push(`${Date.now() - startedAt}ms:${event}`);
    if (trace.length > 16) trace.shift();
  };
  const onFocusChanged = id => record(id === -1 ? 'window:none' :
    targetWindowId === undefined ? 'window:target_unknown' :
    id === targetWindowId ? 'window:target' : 'window:other');
  const evidence = () => ({ ...diagnostic, elapsedMs: Date.now() - startedAt, pendingApi, focusTrace: trace.join(' | ') });
  const timeoutError = () => ({ ok: false, error: 'gemini_foreground_unavailable', stage, detail: 'foreground_timeout', ...evidence() });
  const activate = async () => {
    pendingApi = 'tabs.get';
    const tab = await chrome.tabs.get(tabId);
    if (timedOut) return timeoutError();
    if (!/^https:\/\/gemini\.google\.com(?:\/|$)/.test(tab.url || '') || !Number.isInteger(tab.windowId)) {
      return { ok: false, error: 'invalid_gemini_tab', stage, detail: 'invalid_target', ...evidence(), pendingApi: null };
    }
    targetWindowId = tab.windowId;
    stage = 'lookup_window';
    pendingApi = 'windows.get';
    const win = await chrome.windows.get(tab.windowId);
    if (timedOut) return timeoutError();
    stage = 'restore_window';
    record(`initial:active=${tab.active},focused=${win.focused},state=${win.state}`);
    pendingApi = 'windows.update:restore';
    if (win.state === 'minimized') await chrome.windows.update(tab.windowId, { state: 'normal' });
    if (timedOut) return timeoutError();
    stage = 'activate_tab';
    pendingApi = 'tabs.update';
    await chrome.tabs.update(tabId, { active: true, autoDiscardable: false });
    if (timedOut) return timeoutError();
    stage = 'focus_window';
    pendingApi = 'windows.update:focus';
    await chrome.windows.update(tab.windowId, { focused: true });
    if (timedOut) return timeoutError();
    stage = 'verify_focus';
    record('activation:1:ack');
    while (!timedOut) {
      pendingApi = 'tabs.get';
      const current = await chrome.tabs.get(tabId);
      if (timedOut) return timeoutError();
      pendingApi = 'windows.get';
      const currentWindow = await chrome.windows.get(tab.windowId);
      if (timedOut) return timeoutError();
      if (current.windowId !== tab.windowId || !/^https:\/\/gemini\.google\.com(?:\/|$)/.test(current.url || '')) {
        return { ok: false, error: 'invalid_gemini_tab', stage, detail: 'target_changed', ...evidence(), pendingApi: null };
      }
      Object.assign(diagnostic, { tabActive: current.active, windowFocused: currentWindow.focused, windowState: currentWindow.state });
      if (current.active && currentWindow.focused) return { ok: true, error: '' };
      if (current.active && chrome.scripting?.executeScript) {
        try {
          pendingApi = 'scripting.executeScript:focus_probe';
          const results = await chrome.scripting.executeScript({
            target: { tabId, frameIds: [0] },
            func: () => ({ url: location.href, visibilityState: document.visibilityState, documentFocused: document.hasFocus() }),
          });
          if (timedOut) return timeoutError();
          const actual = results[0]?.result;
          diagnostic.visibilityState = actual?.visibilityState;
          diagnostic.documentFocused = actual?.documentFocused;
          // A focused visible document is stronger evidence than a stale window flag.
          if (actual?.url === current.url && actual.visibilityState === 'visible' && actual.documentFocused === true) {
            return { ok: true, error: '', evidence: 'document_focus', ...diagnostic };
          }
        } catch (error) {
          diagnostic.probeError = String(error?.message || error).slice(0, 120);
          diagnostic.visibilityState = undefined;
          diagnostic.documentFocused = undefined;
        }
      } else {
        diagnostic.visibilityState = undefined;
        diagnostic.documentFocused = undefined;
      }
      if (timedOut) return timeoutError();
      pendingApi = null;
      const observation = `tab:${current.active},window:${currentWindow.focused}:${currentWindow.state},document:${diagnostic.visibilityState ?? 'unknown'}:${diagnostic.documentFocused ?? 'unknown'}`;
      if (observation !== lastObservation) {
        record(observation);
        lastObservation = observation;
      }
      if (diagnostic.activationAttempts === 1 && Date.now() - startedAt >= 1000) {
        diagnostic.activationAttempts = 2;
        stage = 'reactivate_tab';
        record('activation:2:start');
        pendingApi = 'tabs.update';
        await chrome.tabs.update(tabId, { active: true, autoDiscardable: false });
        if (timedOut) return timeoutError();
        stage = 'refocus_window';
        pendingApi = 'windows.update:focus';
        await chrome.windows.update(tab.windowId, { focused: true });
        if (timedOut) return timeoutError();
        stage = 'verify_focus';
        pendingApi = null;
        record('activation:2:ack');
      }
      await new Promise(resolve => setTimeout(resolve, 100));
    }
    return timeoutError();
  };
  try {
    chrome.windows.onFocusChanged?.addListener(onFocusChanged);
    return await Promise.race([
      activate(),
      new Promise(resolve => { timer = setTimeout(() => { timedOut = true; resolve(timeoutError()); }, 5000); }),
    ]);
  } catch (error) {
    return { ok: false, error: 'gemini_foreground_unavailable', stage, detail: String(error?.message || error).slice(0, 200), ...evidence() };
  } finally {
    clearTimeout(timer);
    chrome.windows.onFocusChanged?.removeListener(onFocusChanged);
  }
}

function submitMarkedPrompt(requestId, expectedPath, expectedText, deadlineAtMs) {
  const fail = error => ({ clicked: false, keyed: false, world: 'MAIN', error });
  if (!Number.isFinite(deadlineAtMs) || deadlineAtMs <= 0 || Date.now() >= deadlineAtMs || location.pathname !== expectedPath) return fail('send_state_lost');
  if (document.visibilityState === 'hidden' || (typeof document.hasFocus === 'function' && !document.hasFocus())) return fail('gemini_foreground_lost');
  const selector = `[data-nfa-submit="${requestId}"]`;
  const nodes = [...document.querySelectorAll(selector)];
  const input = nodes.find(n => n.isContentEditable || n.tagName === 'TEXTAREA');
  const button = nodes.find(n => n.tagName === 'BUTTON');
  const text = () => input?.tagName === 'TEXTAREA' ? input.value : input?.textContent;
  const ready = () => input?.isConnected && button?.isConnected && !button.disabled
    && button.getAttribute('aria-disabled') !== 'true' && text() === expectedText;
  if (!ready()) return fail('prompt_or_button_changed');
  // Events created in the page realm share the application's event prototypes.
  input.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: null }));
  if (typeof button.focus === 'function') button.focus();
  if (!ready() || Date.now() >= deadlineAtMs || location.pathname !== expectedPath) return fail('send_state_lost');
  button.click();
  return { clicked: true, keyed: false, world: 'MAIN' };
}

async function reportForegroundFailure(requestId, tabId, foreground, focusPhase) {
  await bridgeFetch('/v1/event', 'POST', {
    type: 'FOREGROUND_FAILED', rid: requestId, tabId,
    error: foreground.error, stage: foreground.stage, detail: foreground.detail,
    tabActive: foreground.tabActive, windowFocused: foreground.windowFocused,
    windowState: foreground.windowState, visibilityState: foreground.visibilityState,
    documentFocused: foreground.documentFocused, activationAttempts: foreground.activationAttempts,
    probeError: foreground.probeError,
    focusPhase, elapsedMs: foreground.elapsedMs, pendingApi: foreground.pendingApi,
    focusTrace: foreground.focusTrace,
  }, 1000).catch(() => {});
}

async function submitInPageWorld(message, sender) {
  const rid = message.requestId;
  const inFlight = inFlightCommandResolvers.get(rid);
  const meta = inFlight?.commandMetadata;
  if (!meta || meta.tabId !== sender.tab?.id || sender.frameId !== 0 || cancelledRequestIds.has(rid)) {
    return { clicked: false, error: 'invalid_submission_identity' };
  }
  if (!/^[a-zA-Z0-9_-]{1,128}$/.test(rid) || !Number.isFinite(meta.generationDeadlineAtMs) || meta.generationDeadlineAtMs <= 0 || Date.now() >= meta.generationDeadlineAtMs) {
    return { clicked: false, error: 'submission_expired' };
  }
  if (pageWorldSubmissions.has(rid)) return await pageWorldSubmissions.get(rid);
  const pending = Promise.resolve().then(async () => {
    const foreground = await ensureGeminiForeground(meta.tabId);
    if (!foreground.ok) {
      await reportForegroundFailure(rid, meta.tabId, foreground, 'before_submit');
      return { clicked: false, error: foreground.error };
    }
    if (cancelledRequestIds.has(rid) || inFlightCommandResolvers.get(rid) !== inFlight || Date.now() >= meta.generationDeadlineAtMs) {
      return { clicked: false, error: 'submission_expired' };
    }
    const results = await chrome.scripting.executeScript({
    target: { tabId: meta.tabId, frameIds: [0] }, world: 'MAIN',
    func: submitMarkedPrompt,
    args: [rid, message.expectedPath, message.expectedText, meta.generationDeadlineAtMs],
    });
    return results[0]?.result || { clicked: false, error: 'submission_no_ack' };
  })
    .catch(() => ({ clicked: false, error: 'submission_transport_unknown' }));
  pageWorldSubmissions.set(rid, pending);
  while (pageWorldSubmissions.size > 200) pageWorldSubmissions.delete(pageWorldSubmissions.keys().next().value);
  return await pending;
}

function trackCancelledRequestId(rid) {
  if (!rid) return;
  cancelledRequestIds.add(rid);
  if (cancelledRequestIds.size > 100) cancelledRequestIds.delete(cancelledRequestIds.values().next().value);
}

function resultEnvelope(message, fallbackMeta = null) {
  const meta = fallbackMeta || {};
  const rid = String(message?.requestId || meta.requestId || '').trim();
  const postKey = String(message?.postKey || meta.postKey || '').trim();
  const navigationVersion = Number(message?.navigationVersion || meta.navigationVersion || 0);
  const status = message?.result?.status || message?.status || 'failed';
  const text = message?.result?.text || message?.text || '';
  const error = message?.result?.error || message?.error || '';
  const deliveryId = message?.deliveryId || (rid ? `${rid}:${status}:${text.length}` : '');
  return {
    requestId: rid,
    postKey,
    navigationVersion,
    status,
    text,
    error,
    deliveryId
  };
}

function computeResultFingerprint(body) {
  const status = body?.status || '';
  const postKey = body?.postKey || '';
  const navVer = String(body?.navigationVersion || 0);
  const text = body?.text || '';
  const error = body?.error || '';
  let hash = 0;
  for (let i = 0; i < text.length; i++) {
    hash = (Math.imul(31, hash) + text.charCodeAt(i)) | 0;
  }
  const textHash = (hash >>> 0).toString(16);
  return `${body?.requestId || ''}|${postKey}|${navVer}|${status}|${textHash}:${text.length}|${error}`;
}

function pruneResultDeliveryRegistry() {
  const now = Date.now();
  const TTL_MS = 10 * 60 * 1000;
  for (const [rid, entry] of resultDeliveryRegistry.entries()) {
    if (entry?.lastAttemptAt && (now - entry.lastAttemptAt > TTL_MS)) {
      resultDeliveryRegistry.delete(rid);
    }
  }
  while (resultDeliveryRegistry.size > 200) {
    const oldestKey = resultDeliveryRegistry.keys().next().value;
    resultDeliveryRegistry.delete(oldestKey);
  }
}

async function forwardResultToPython(message, fallbackMeta = null, timeoutMs = 3500) {
  const body = resultEnvelope(message, fallbackMeta);
  if (!body.requestId || !body.postKey || !Number.isInteger(Number(body.navigationVersion)) || Number(body.navigationVersion) <= 0) {
    return { ok: false, received: true, accepted: false, reason: 'invalid_result_identity' };
  }
  const fingerprint = computeResultFingerprint(body);
  const existing = resultDeliveryRegistry.get(body.requestId);
  if (existing?.state === 'accepted') {
    if (existing.fingerprint && existing.fingerprint !== fingerprint) {
      console.warn('[GEMINI][BACKGROUND] Duplicate result conflict for accepted RID:', body.requestId);
      return {
        ok: false,
        received: true,
        accepted: false,
        reason: 'duplicate_result_conflict'
      };
    }
    return {
      ok: true,
      received: true,
      accepted: true,
      reason: existing.reason || 'already_accepted'
    };
  }
  if (existing?.state === 'forwarding' && existing.promise) {
    if (existing.fingerprint && existing.fingerprint !== fingerprint) {
      console.warn('[GEMINI][BACKGROUND] Duplicate result conflict for in-flight RID:', body.requestId);
      return {
        ok: false,
        received: true,
        accepted: false,
        reason: 'duplicate_result_conflict'
      };
    }
    return await existing.promise;
  }

  const promise = (async () => {
    try {
      const res = await bridgeFetch('/v1/result', 'POST', body, timeoutMs);
      const accepted = Boolean(res && (res.accepted === true || res.reason === 'already_accepted'));
      if (accepted) {
        resultDeliveryRegistry.set(body.requestId, {
          state: 'accepted',
          fingerprint,
          lastAttemptAt: Date.now(),
          reason: res?.reason || 'accepted'
        });
      } else {
        resultDeliveryRegistry.set(body.requestId, {
          state: 'failed',
          fingerprint,
          lastAttemptAt: Date.now(),
          reason: res?.reason || 'python_rejected'
        });
      }
      return { ok: accepted, received: true, accepted, reason: res?.reason || (accepted ? 'accepted' : 'python_rejected') };
    } catch (error) {
      resultDeliveryRegistry.set(body.requestId, {
        state: 'failed',
        fingerprint,
        lastAttemptAt: Date.now(),
        reason: String(error?.message || error)
      });
      return { ok: false, received: true, accepted: false, reason: String(error?.message || error) };
    }
  })();

  pruneResultDeliveryRegistry();
  resultDeliveryRegistry.set(body.requestId, {
    state: 'forwarding',
    promise,
    fingerprint,
    lastAttemptAt: Date.now()
  });

  return await promise;
}

async function runCommandCycle() {
  const contract = await getRuntimeContract();
  let activeRuntime = await findActiveGeminiRuntime();
  if (!activeRuntime || activeRuntime.ping.status !== 'ready') { await new Promise(r => setTimeout(r, 2000)); return; }
  let cmdData = null;
  try { cmdData = await bridgeFetch('/v1/command/wait?timeout=15', 'GET', null, 20000); } catch (_) { return; }
  const command = cmdData?.command;
  if (!command) return;
  if (Object.prototype.hasOwnProperty.call(command, 'targetTabId')) {
    if (!Number.isSafeInteger(command.targetTabId) || command.targetTabId <= 0) return;
    activeRuntime = await findActiveGeminiRuntime(command.targetTabId);
    if (!activeRuntime || activeRuntime.ping.status !== 'ready') return;
  }
  try {
    const claim = await bridgeFetch('/v1/claim', 'POST', { requestId: command.requestId, claimant: `${contract.runtimeBuild}_tab_${activeRuntime.tabId}` }, 5000);
    if (!claim.claimed) return;
  } catch (_) { return; }
  const foreground = await ensureGeminiForeground(activeRuntime.tabId);
  if (!foreground.ok) {
    await reportForegroundFailure(command.requestId, activeRuntime.tabId, foreground, 'before_prepare');
    await bridgeFetch('/v1/result', 'POST', { requestId: command.requestId, postKey: command.postKey, navigationVersion: command.navigationVersion, status: 'failed', text: '', error: foreground.error }, 10000).catch(() => {});
    return;
  }
  let freshCheck = null;
  if (command.reuseChat === true) {
    freshCheck = await tryReuseGeminiConversation(activeRuntime.tabId, command.maxReuseTurns);
  }
  if (!freshCheck?.ok) freshCheck = await ensureFreshGeminiConversation(activeRuntime.tabId);
  if (!freshCheck.ok) {
    console.warn('[GEMINI][BACKGROUND] fresh chat verification failed:', freshCheck.error);
    await bridgeFetch('/v1/result', 'POST', { requestId: command.requestId, postKey: command.postKey, navigationVersion: command.navigationVersion, status: 'dom_unsupported', text: '', error: 'fresh_chat_not_verified' }, 10000).catch(() => {});
    return;
  }
  let execResult = null;
  const dispatchPromise = new Promise(resolve => {
    const accDeadlineAtMs = command.acceptanceDeadlineAtMs || command.acceptance_deadline_at_ms || (typeof command.acceptance_deadline_at === 'number' ? command.acceptance_deadline_at * 1000 : 0);
    const targetDeadlineAtMs = accDeadlineAtMs || (typeof command.deadlineAtMs === 'number' && command.deadlineAtMs > 0 ? command.deadlineAtMs : (typeof command.deadlineAt === 'number' && command.deadlineAt > 1e11 ? command.deadlineAt : (typeof command.deadlineAt === 'number' && command.deadlineAt > 0 ? command.deadlineAt * 1000 : 0)));
    const deadlineMs = targetDeadlineAtMs > 0 ? targetDeadlineAtMs - Date.now() : 60000;
    const timeoutMs = Math.max(5000, deadlineMs);
    const keepAliveInterval = setInterval(() => {
      if (!inFlightCommandResolvers.has(command.requestId)) { clearInterval(keepAliveInterval); return; }
      try { chrome.runtime.getPlatformInfo(() => {}); } catch (_) {}
    }, 4500);
    let cancelCheckInterval = null;
    const cleanupAndResolve = (result) => {
      if (cancelCheckInterval) { clearInterval(cancelCheckInterval); cancelCheckInterval = null; }
      if (keepAliveInterval) { clearInterval(keepAliveInterval); }
      if (timer) { clearTimeout(timer); }
      inFlightCommandResolvers.delete(command.requestId);
      resolve(result);
    };
    const timer = setTimeout(() => {
      if (inFlightCommandResolvers.has(command.requestId)) {
        trackCancelledRequestId(command.requestId);
        try { chrome.tabs.sendMessage(activeRuntime.tabId, { type: 'NFA_CANCEL_COMMAND', requestId: command.requestId }, () => {}); } catch (_) {}
        cleanupAndResolve({ status: 'timeout', text: '', error: 'command_deadline_exceeded' });
      }
    }, timeoutMs);
    cancelCheckInterval = setInterval(async () => {
      if (!inFlightCommandResolvers.has(command.requestId)) {
        if (cancelCheckInterval) clearInterval(cancelCheckInterval);
        return;
      }
      try {
        const cancelCheck = await bridgeFetch(`/v1/cancel?requestId=${encodeURIComponent(command.requestId)}`, 'GET', null, 800);
        if (cancelCheck?.cancelled && inFlightCommandResolvers.has(command.requestId)) {
          trackCancelledRequestId(command.requestId);
          try {
            chrome.tabs.sendMessage(activeRuntime.tabId, { type: 'NFA_CANCEL_COMMAND', requestId: command.requestId }, () => {});
          } catch (_) {}
          cleanupAndResolve({ status: 'failed', text: '', error: 'cancelled' });
        }
      } catch (_) {}
    }, 400);
    inFlightCommandResolvers.set(command.requestId, { resolve: cleanupAndResolve, timer, keepAliveInterval, cancelCheckInterval, commandMetadata: { requestId: command.requestId, postKey: command.postKey, navigationVersion: command.navigationVersion, tabId: activeRuntime.tabId, generationDeadlineAtMs: command.generationDeadlineAtMs || command.generation_deadline_at_ms || (command.generation_deadline_at ? command.generation_deadline_at * 1000 : targetDeadlineAtMs) } });
    command.tabId = freshCheck.tabId || activeRuntime.tabId;
    command.contentInstanceId = freshCheck.contentInstanceId;
    command.conversationEpoch = freshCheck.conversationEpoch;
    chrome.tabs.sendMessage(activeRuntime.tabId, { type: 'NFA_EXECUTE_COMMAND', command }, res => {
      if (chrome.runtime.lastError || !res?.ok) {
        cleanupAndResolve({ status: 'failed', text: '', error: chrome.runtime.lastError?.message || 'failed_to_start_command' });
      }
    });
  });
  try { execResult = await dispatchPromise; } catch (e) { execResult = { status: 'failed', text: '', error: String(e?.message || e) }; }
  const existingDelivery = resultDeliveryRegistry.get(command.requestId);
  if (existingDelivery && existingDelivery.state === 'accepted') {
    console.log('[GEMINI][BACKGROUND] Result delivery already accepted:', command.requestId);
  } else if (existingDelivery && existingDelivery.state === 'forwarding' && existingDelivery.promise) {
    console.log('[GEMINI][BACKGROUND] Result delivery handled by primary handler (in-flight):', command.requestId);
    try { await existingDelivery.promise; } catch (_) {}
  } else {
    const fwdResult = await forwardResultToPython({
      requestId: command.requestId,
      postKey: command.postKey,
      navigationVersion: command.navigationVersion,
      result: execResult,
      deliveryId: `${command.requestId}:cycle:0`
    }, null, 10000);
    if (fwdResult.accepted) {
      console.log('[GEMINI][BACKGROUND][RESULT_ACCEPTED]', command.requestId, fwdResult.reason || 'accepted');
    } else {
      console.warn('[GEMINI][BACKGROUND][RESULT_DELIVERY_UNCONFIRMED]', command.requestId, fwdResult.reason);
    }
  }
  try {
    const postExecRuntime = await findActiveGeminiRuntime();
    const now = Date.now();
    await bridgeFetch('/v1/heartbeat', 'POST', {
      status: postExecRuntime ? (postExecRuntime.ping.status || 'ready') : 'gemini_tab_not_found', transportAlive: true,
      runtimeAlive: Boolean(postExecRuntime), runtimeStatus: postExecRuntime ? postExecRuntime.ping.status : 'disconnected',
      title: postExecRuntime?.ping.title || 'Google Gemini', url: postExecRuntime?.ping.url || 'https://gemini.google.com/app',
      extensionVersion: contract.extensionVersion, contentBuild: contract.runtimeBuild, buildId: contract.runtimeBuild,
      protocolVersion: contract.protocolVersion, bridgeSchemaVersion: contract.bridgeSchemaVersion, consumerId: 'background-r17',
      lastRuntimePingAt: now, busyRequestId: postExecRuntime?.ping.busyRequestId || null, busySince: postExecRuntime?.ping.busySince || null,
      busyDeadlineAt: postExecRuntime?.ping.busyDeadlineAt || null
    }, 5000);
    lastHeartbeatSentAt = now;
  } catch (_) {}
}

async function startTransportEngine() {
  if (isTransportLoopRunning) return;
  isTransportLoopRunning = true;
  startHeartbeatLoop();
  while (true) {
    try { await runCommandCycle(); } catch (cycleErr) { console.debug('[GEMINI][BACKGROUND] cycle error:', cycleErr); await new Promise(r => setTimeout(r, 1000)); }
  }
}

async function diagnose() {
  const injection = await ensureAllGeminiTabs();
  if (injection.tabsFound === 0) return { ok: false, status: 'gemini_tab_not_found', injection };
  await new Promise(resolve => setTimeout(resolve, 500));
  try { const bridge = await bridgeFetch('/v1/status', 'GET', null, 3000); return { ok: true, status: bridge.status || 'unknown', bridge, injection }; }
  catch (error) { return { ok: false, status: 'loopback_bridge_unreachable', error: String(error?.message || error), injection }; }
}

chrome.alarms?.onAlarm?.addListener?.((alarm) => {
  if (alarm?.name === HEARTBEAT_ALARM_NAME) {
    startTransportEngine().catch(() => {});
    sendHeartbeatOnce().catch(() => {});
  }
});
chrome.runtime?.onInstalled?.addListener?.(() => {
  ensureHeartbeatAlarm();
  ensureAllGeminiTabs().then(() => sendHeartbeatOnce()).catch(() => {});
});
chrome.runtime?.onStartup?.addListener?.(() => {
  ensureHeartbeatAlarm();
  ensureAllGeminiTabs().then(() => sendHeartbeatOnce()).catch(() => {});
});
chrome.tabs?.onUpdated?.addListener?.((tabId, changeInfo, tab) => {
  const url = changeInfo.url || tab.url || '';
  if ((changeInfo.status === 'complete' || changeInfo.url) && /^https:\/\/gemini\.google\.com\//.test(url)) {
    ensureGeminiRuntime(tabId).then(() => sendHeartbeatOnce()).catch(() => {});
  }
});
if (!globalThis.__NFA_SKIP_AUTO_START__) {
  startTransportEngine().catch(() => {});
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (message?.type === 'getRuntimeContract') {
    getRuntimeContract().then(data => sendResponse({ ok: true, data })).catch(error => sendResponse({ ok: false, error: String(error?.message || error) }));
    return true;
  }
  if (message?.type === 'sendHeartbeatNow') {
    ensureHeartbeatAlarm();
    startTransportEngine().catch(() => {});
    sendHeartbeatOnce().then(data => sendResponse(data)).catch(error => sendResponse({ ok: false, error: String(error?.message || error) }));
    return true;
  }
  if (message?.type === 'ensureGeminiRuntime' || message?.type === 'reconnectGemini') {
    ensureHeartbeatAlarm();
    startTransportEngine().catch(() => {});
    const tabId = sender.tab?.id;
    const ensureTask = tabId
      ? ensureGeminiRuntime(tabId)
      : ensureAllGeminiTabs().then(data => ({ ok: true, data }));
    ensureTask
      .then(async (res) => {
        await sendHeartbeatOnce().catch(() => {});
        sendResponse(res);
      })
      .catch(error => sendResponse({ ok: false, status: 'inject_failed', error: String(error?.message || error) }));
    return true;
  }
  if (message?.type === 'diagnoseExtension') {
    diagnose().then(data => sendResponse(data)).catch(error => sendResponse({ ok: false, status: 'diagnostic_failed', error: String(error?.message || error) }));
    return true;
  }
  if (message?.type === 'NFA_EXECUTION_RESULT' || message?.type === 'NFA_COMMAND_RESULT') {
    if (cancelledRequestIds.has(message.requestId)) {
      console.log('[GEMINI][BACKGROUND] Dropping late execution result for cancelled rid:', message.requestId);
      sendResponse({ ok: true, received: true, accepted: false, reason: 'request_cancelled' });
      return true;
    }
    const inFlight = inFlightCommandResolvers.get(message.requestId);
    const fallbackMeta = inFlight?.commandMetadata || null;
    if (inFlight) {
      if (inFlight.timer) clearTimeout(inFlight.timer);
      if (inFlight.keepAliveInterval) clearInterval(inFlight.keepAliveInterval);
      if (inFlight.cancelCheckInterval) clearInterval(inFlight.cancelCheckInterval);
      inFlightCommandResolvers.delete(message.requestId);
      inFlight.resolve(message.result);
    } else {
      console.log('[GEMINI][BACKGROUND] resolver_missing_result_recovered', message.requestId);
    }
    forwardResultToPython(message, fallbackMeta, 3500)
      .then(ack => sendResponse(ack))
      .catch(error => sendResponse({ ok: false, received: true, accepted: false, reason: String(error?.message || error) }));
    return true;
  }
  if (message?.type === 'NFA_WAIT_DIAG') {
    if (message.diag?.rid && cancelledRequestIds.has(message.diag.rid)) { sendResponse({ ok: false, error: 'cancelled' }); return true; }
    if (message.diag) bridgeFetch('/v1/diag', 'POST', message.diag, 4000).catch(() => {});
    sendResponse({ ok: true }); return true;
  }
  if (message?.type === 'NFA_EVENT') {
    if (message.event?.rid && cancelledRequestIds.has(message.event.rid)) { sendResponse({ ok: false, error: 'cancelled' }); return true; }
    if (message.event) bridgeFetch('/v1/event', 'POST', message.event, 4000).catch(() => {});
    sendResponse({ ok: true }); return true;
  }
  if (message?.type === 'NFA_SUBMIT_PAGE_WORLD') {
    submitInPageWorld(message, sender).then(sendResponse).catch(() => sendResponse({ clicked: false, error: 'submission_transport_unknown' }));
    return true;
  }
  if (message?.type === 'bridgeFetch') {
    bridgeFetch(message.path, message.method || 'GET', message.body || null).then(data => sendResponse({ ok: true, data })).catch(error => sendResponse({ ok: false, error: String(error?.message || error) }));
    return true;
  }
  return false;
});

globalThis.__NFA_BACKGROUND__ = {
  forwardResultToPython,
  resultDeliveryRegistry,
  resultEnvelope,
  computeResultFingerprint,
  pruneResultDeliveryRegistry,
  bridgeFetch,
  runCommandCycle
};
Object.assign(globalThis.__NFA_BACKGROUND__, { submitMarkedPrompt, submitInPageWorld, inFlightCommandResolvers, ensureGeminiForeground, sendHeartbeatOnce, ensureHeartbeatAlarm });
