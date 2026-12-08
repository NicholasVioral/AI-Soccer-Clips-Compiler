import { createContext, useContext, useEffect, useState } from "react";
import { checkHealth } from "./api";

// The backend runs on Render's free tier, which sleeps after ~15 min idle and
// takes ~50 s to wake. This pings /api/health once on load so the wake-up
// starts in the background, and exposes the result to any component.

export const SERVER_WAKING = "waking";
export const SERVER_READY  = "ready";
export const SERVER_ERROR  = "error";

const PING_TIMEOUT_MS = 90_000;
const RETRY_DELAY_MS  = 2_000;

const ServerStatusContext = createContext({
  status: SERVER_WAKING,
  startedAt: Date.now(),
});

export function ServerStatusProvider({ children }) {
  const [status, setStatus]       = useState(SERVER_WAKING);
  const [startedAt, setStartedAt] = useState(() => Date.now());

  useEffect(() => {
    const controller = new AbortController();
    setStatus(SERVER_WAKING);
    setStartedAt(Date.now());

    const ping = () => checkHealth(PING_TIMEOUT_MS, controller.signal);

    (async () => {
      try {
        await ping();
      } catch {
        if (controller.signal.aborted) return;
        // Retry once — Render sometimes answers 502/503 mid-boot.
        await new Promise((r) => setTimeout(r, RETRY_DELAY_MS));
        if (controller.signal.aborted) return;
        try {
          await ping();
        } catch {
          if (!controller.signal.aborted) setStatus(SERVER_ERROR);
          return;
        }
      }
      if (!controller.signal.aborted) setStatus(SERVER_READY);
    })();

    return () => controller.abort();
  }, []);

  return (
    <ServerStatusContext.Provider value={{ status, startedAt }}>
      {children}
    </ServerStatusContext.Provider>
  );
}

export const useServerStatus = () => useContext(ServerStatusContext);
