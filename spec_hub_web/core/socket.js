export function connectTerminal(entry, { onOpen, onMessage, onRaw, onGone }) {
  const { sessionId } = entry;
  let connected = false;
  function clearTimers() {
    if (entry.reconnectTimer) {
      clearTimeout(entry.reconnectTimer);
      entry.reconnectTimer = null;
    }
    if (entry.heartbeatTimer) {
      clearInterval(entry.heartbeatTimer);
      entry.heartbeatTimer = null;
    }
    entry.awaitingPong = false;
  }

  function flushPendingInput() {
    if (!entry.ws || entry.ws.readyState !== WebSocket.OPEN) return;
    while (entry.pendingInput.length > 0) {
      const chunk = entry.pendingInput.shift();
      try {
        entry.ws.send(JSON.stringify({ type: "input", data: chunk }));
      } catch {
        entry.pendingInput.unshift(chunk);
        break;
      }
    }
  }

  function scheduleReconnect(immediate = false) {
    if (entry.disposed || entry.exited) return;
    if (entry.reconnectTimer) {
      if (!immediate) return;
      clearTimeout(entry.reconnectTimer);
      entry.reconnectTimer = null;
    }
    const delay = immediate
      ? 0
      : Math.min(8000, 400 * Math.pow(1.6, Math.min(entry.reconnectAttempts, 6)));
    entry.reconnectAttempts += 1;
    entry.reconnectTimer = setTimeout(() => {
      entry.reconnectTimer = null;
      connectWs();
    }, delay);
  }

  function ensureConnected() {
    if (entry.disposed || entry.exited) return;
    const rs = entry.ws ? entry.ws.readyState : WebSocket.CLOSED;
    if (rs === WebSocket.OPEN) {
      // Probe liveness immediately after wake/focus so half-open sockets recover fast
      if (!entry.awaitingPong) {
        try {
          entry.awaitingPong = true;
          entry.ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          try {
            entry.ws.close();
          } catch {}
          scheduleReconnect(true);
        }
      }
      return;
    }
    if (rs === WebSocket.CONNECTING) return;
    scheduleReconnect(true);
  }

  entry.ensureConnected = ensureConnected;
  entry.clearTimers = clearTimers;

  entry.send = (data) => {
    if (entry.disposed || entry.exited) return;
    if (entry.ws && entry.ws.readyState === WebSocket.OPEN) {
      try {
        entry.ws.send(JSON.stringify({ type: "input", data }));
        return;
      } catch {
        // Fall through to queue + reconnect
      }
    }
    // Queue keystrokes briefly while WebSocket auto-reconnects instead of silently dropping them
    entry.pendingInput.push(data);
    if (entry.pendingInput.length > 256) {
      entry.pendingInput.splice(0, entry.pendingInput.length - 256);
    }
    scheduleReconnect(true);
  };

  function connectWs() {
    if (entry.disposed || entry.exited) return;
    if (entry.ws && (entry.ws.readyState === WebSocket.OPEN || entry.ws.readyState === WebSocket.CONNECTING)) {
      return;
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const sinceParam = entry.lastSeq > 0 ? `?since=${entry.lastSeq}` : "";
    const ws = new WebSocket(`${proto}//${location.host}/ws/terminal/${sessionId}${sinceParam}`);
    entry.ws = ws;

    ws.onopen = () => {
      if (entry.ws !== ws) return;
      entry.reconnectAttempts = 0;
      entry.awaitingPong = false;
      // Force resize sync on reconnect so PTY dimensions always match xterm
      entry.lastSentCols = 0;
      entry.lastSentRows = 0;
      onOpen(connected);
      connected = true;
      flushPendingInput();
      if (entry.heartbeatTimer) clearInterval(entry.heartbeatTimer);
      entry.heartbeatTimer = setInterval(() => {
        if (entry.disposed || entry.exited || entry.ws !== ws) return;
        if (ws.readyState !== WebSocket.OPEN) return;
        if (entry.awaitingPong) {
          // Missed prior pong: force close so onclose triggers clean reconnect
          try {
            ws.close();
          } catch {}
          return;
        }
        try {
          entry.awaitingPong = true;
          ws.send(JSON.stringify({ type: "ping" }));
        } catch {
          try {
            ws.close();
          } catch {}
        }
      }, 25000);
    };

    ws.onmessage = (evt) => {
      if (entry.ws !== ws) return;
      let msg;
      try {
        msg = JSON.parse(evt.data);
      } catch {
        onRaw(evt.data);
        return;
      }
      if (msg.type === "pong") entry.awaitingPong = false;
      else onMessage(msg);
    };

    ws.onerror = () => {
      if (entry.ws !== ws) return;
      try {
        ws.close();
      } catch {}
    };

    ws.onclose = (evt) => {
      if (entry.ws !== ws) return;
      if (entry.heartbeatTimer) {
        clearInterval(entry.heartbeatTimer);
        entry.heartbeatTimer = null;
      }
      entry.awaitingPong = false;
      if (entry.disposed || entry.exited) return;
      // 4404 means the backend session no longer exists (e.g. server restarted or session killed)
      if (evt && evt.code === 4404) {
        entry.exited = true;
        onGone();
        return;
      }
      scheduleReconnect(false);
    };
  }

  connectWs();
}
