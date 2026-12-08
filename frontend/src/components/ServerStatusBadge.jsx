import { useEffect, useRef, useState } from "react";
import {
  useServerStatus,
  SERVER_WAKING,
  SERVER_READY,
  SERVER_ERROR,
} from "../services/serverStatus";
import styles from "./ServerStatusBadge.module.css";

const READY_VISIBLE_MS = 2500; // how long "Server ready" stays before fading
const FADE_MS          = 600;  // matches the CSS transition

const DEFAULT_ERROR = (
  <>
    Server unavailable right now. <a href="#demo">Watch the demo below.</a>
  </>
);

/**
 * Small pill showing whether the free-tier backend is awake. Never blocks
 * anything — it's informational only. "Server ready" only shows if this badge
 * saw the waking state first, so badges mounted later stay hidden.
 */
export default function ServerStatusBadge({ errorMessage = DEFAULT_ERROR }) {
  const { status, startedAt } = useServerStatus();
  const [elapsed, setElapsed] = useState(0);
  const [phase, setPhase]     = useState("shown"); // shown → fading → hidden
  const sawWaking = useRef(status === SERVER_WAKING);

  // Tick the elapsed-seconds counter while waking.
  useEffect(() => {
    if (status !== SERVER_WAKING) return;
    sawWaking.current = true;
    const tick = () => setElapsed(Math.floor((Date.now() - startedAt) / 1000));
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [status, startedAt]);

  // Show "Server ready" briefly, then fade out and unmount.
  useEffect(() => {
    if (status !== SERVER_READY) { setPhase("shown"); return; }
    const fade = setTimeout(() => setPhase("fading"), READY_VISIBLE_MS);
    const hide = setTimeout(() => setPhase("hidden"), READY_VISIBLE_MS + FADE_MS);
    return () => { clearTimeout(fade); clearTimeout(hide); };
  }, [status]);

  if (status === SERVER_READY && (!sawWaking.current || phase === "hidden")) {
    return null;
  }

  return (
    <div
      className={`${styles.badge} ${styles[status]} ${phase === "fading" ? styles.fading : ""}`}
      role="status"
      aria-live="polite"
    >
      {status === SERVER_WAKING && (
        <>
          <span className={styles.spinner} aria-hidden="true" />
          <span>Waking up the server (free hosting, about 50s)</span>
          <span className={styles.elapsed}>{elapsed}s</span>
        </>
      )}
      {status === SERVER_READY && (
        <>
          <span className={styles.dot} aria-hidden="true" />
          <span>Server ready</span>
        </>
      )}
      {status === SERVER_ERROR && (
        <>
          <span className={styles.dot} aria-hidden="true" />
          <span>{errorMessage}</span>
        </>
      )}
    </div>
  );
}
