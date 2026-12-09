import { useState, useRef } from "react";
import { testClockOcrImage, testClockOcrFrame } from "../services/api";
import styles from "./ClockOcrTest.module.css";

const fmt = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

/**
 * Lets the user check that the broadcast-clock OCR works: test an uploaded
 * screenshot, or (when a video is loaded) the frame currently on screen.
 */
export default function ClockOcrTest({ videoFilename, currentTime }) {
  const [open, setOpen]       = useState(false);
  const [busy, setBusy]       = useState(false);
  const [error, setError]     = useState(null);
  const [result, setResult]   = useState(null);
  const fileRef = useRef(null);

  const run = async (request) => {
    setBusy(true);
    setError(null);
    setResult(null);
    try {
      const { data } = await request();
      setResult(data);
    } catch (err) {
      setError(err.response?.data?.error ?? err.message ?? "OCR test failed");
    } finally {
      setBusy(false);
    }
  };

  const onFile = (e) => {
    const file = e.target.files?.[0];
    e.target.value = "";
    if (file) run(() => testClockOcrImage(file));
  };

  return (
    <section className={styles.panel}>
      <button className={styles.toggle} onClick={() => setOpen((o) => !o)} aria-expanded={open}>
        <span className={styles.label}>Test</span>
        <span className={styles.title}>Clock OCR test</span>
        <span className={styles.chevron}>{open ? "▾" : "▸"}</span>
      </button>

      {open && (
        <>
          <p className={styles.hint}>
            Check that the clock reader works: upload a broadcast screenshot
            {videoFilename ? ", or read the frame currently on screen" : ""}.
            The server finds the clock, isolates the digits and runs Tesseract on them.
          </p>

          <div className={styles.actions}>
            {videoFilename && (
              <button
                className={styles.primary}
                disabled={busy}
                onClick={() => run(() => testClockOcrFrame(videoFilename, currentTime))}
              >
                Read current frame ({fmt(currentTime || 0)})
              </button>
            )}
            <button
              className={videoFilename ? styles.secondary : styles.primary}
              disabled={busy}
              onClick={() => fileRef.current?.click()}
            >
              Upload screenshot…
            </button>
            <input ref={fileRef} type="file" accept="image/*" hidden onChange={onFile} />
          </div>

          {busy && <p className={styles.status}>Running OCR… (first request may wait for the server to wake)</p>}
          {error && <p className={styles.error}>{error}</p>}

          {result && (
            <div className={styles.result}>
              <div className={result.clock ? styles.ok : styles.fail}>
                {result.clock
                  ? <>Read clock: <strong>{result.clock}</strong></>
                  : "No clock read from this frame"}
                <span className={styles.meta}>
                  {result.source} · {result.frame_size}
                  {result.method ? ` · located by ${result.method}` : ""}
                  {` · ${result.candidates.length} candidate${result.candidates.length === 1 ? "" : "s"}`}
                </span>
              </div>

              <img
                className={styles.frame}
                src={`data:image/jpeg;base64,${result.annotated}`}
                alt="Frame with detected clock boxes"
              />
              <p className={styles.legend}>
                <span className={styles.swGreen} /> read OK
                <span className={styles.swRed} /> candidate, no reading
                <span className={styles.swLine} /> search limit (top strip)
              </p>

              {result.crop && (
                <div className={styles.steps}>
                  <figure>
                    <img src={`data:image/png;base64,${result.crop}`} alt="Clock crop" />
                    <figcaption>Crop</figcaption>
                  </figure>
                  {result.glyphs.map((g, i) => (
                    <figure key={i}>
                      <img src={`data:image/png;base64,${g}`} alt={`Cleaned image ${i + 1}`} />
                      <figcaption>
                        Tesseract: <code>{result.ocr_text[i] || "∅"}</code>
                      </figcaption>
                    </figure>
                  ))}
                </div>
              )}

              {!result.clock && (
                <p className={styles.hint}>
                  Single frames can miss where a full scan succeeds (the scan checks
                  24 frames to locate the clock). Try a frame with the scoreboard clearly visible.
                </p>
              )}
            </div>
          )}
        </>
      )}
    </section>
  );
}
