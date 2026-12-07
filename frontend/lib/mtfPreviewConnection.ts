import type { PreviewEvent } from './mtfLivePreview';

type PreviewSocket = Pick<WebSocket, 'send' | 'close' | 'onopen' | 'onmessage' | 'onerror' | 'onclose'>;

interface PreviewConnectionOptions {
  getUrl: (signal: AbortSignal) => Promise<string>;
  createSocket: (url: string) => PreviewSocket;
  authentication: () => unknown;
  accept: (event: PreviewEvent) => boolean;
  recover: (reason: string) => void;
  retryInitialMs: number;
  retryMaxMs: number;
  silenceMs: number;
  requestTimeoutMs: number;
  now?: () => number;
}

// MTF_PREVIEW_AUTO_RECOVERY: only accepted, current diagnostics renew the
// connection lease. An open but silent socket must not suppress REST recovery.
export function connectMTFPreview(options: PreviewConnectionOptions): () => void {
  let disposed = false;
  let failures = 0;
  let generation = 0;
  let socket: PreviewSocket | null = null;
  let request: AbortController | null = null;
  let retryTimer: ReturnType<typeof setTimeout>;
  let watchdog: ReturnType<typeof setTimeout>;

  const disconnect = () => {
    clearTimeout(watchdog);
    request?.abort();
    if (socket) {
      socket.onopen = socket.onmessage = socket.onerror = socket.onclose = null;
      socket.close();
      socket = null;
    }
  };
  const fail = (reason: string) => {
    if (disposed) return;
    generation++;
    disconnect();
    options.recover(reason);
    clearTimeout(retryTimer);
    const delay = Math.min(options.retryMaxMs, options.retryInitialMs * 2 ** failures++);
    retryTimer = setTimeout(connect, delay);
  };
  const watch = (delay: number, reason: string) => {
    clearTimeout(watchdog);
    watchdog = setTimeout(() => fail(reason), delay);
  };
  const connect = async () => {
    if (disposed) return;
    const attempt = ++generation;
    request = new AbortController();
    watch(options.requestTimeoutMs, 'STREAM_TIMEOUT');
    try {
      const url = await options.getUrl(request.signal);
      if (disposed || attempt !== generation) return;
      socket = options.createSocket(url);
      const current = socket;
      // Covers a handshake that never completes as well as a silent connection.
      watch(options.silenceMs, 'STREAM_TIMEOUT');
      current.onopen = () => {
        if (disposed || attempt !== generation) return;
        current.send(JSON.stringify(options.authentication()));
      };
      current.onmessage = message => {
        if (disposed || attempt !== generation) return;
        try {
          const event = JSON.parse(String(message.data)) as PreviewEvent | {type: 'resync'};
          if (event.type === 'resync') { fail('STREAM_RESYNC'); return; }
          if (event.type !== 'preview') return;
          const accepted = options.accept(event);
          if (accepted && event.preview.state === 'AVAILABLE') {
            failures = 0;
            watch(Math.min(options.silenceMs, Date.parse(event.preview.valid_until) - (options.now ?? Date.now)()), 'STREAM_TIMEOUT');
          } else if (accepted) {
            fail(event.preview.reason ?? 'PREVIEW_DATA_UNAVAILABLE');
          }
        } catch { fail('STREAM_INVALID_MESSAGE'); }
      };
      current.onerror = () => { if (attempt === generation) fail('STREAM_DISCONNECTED'); };
      current.onclose = () => { if (attempt === generation) fail('STREAM_DISCONNECTED'); };
    } catch {
      if (!disposed && attempt === generation) fail('STREAM_DISCONNECTED');
    }
  };
  void connect();
  return () => {
    disposed = true;
    generation++;
    clearTimeout(retryTimer);
    disconnect();
  };
}
