import { useState } from "react";
import styles from "./DemoSection.module.css";

// Static files served from frontend/public/demo/. Missing files show a
// placeholder instead of a broken player.
const DEMOS = [
  {
    key: "walkthrough",
    title: "Walkthrough",
    body: "Upload, clock sync, event timeline and clip export, start to finish.",
    src: "/demo/demo-reel.mp4",
    poster: "/demo/demo-poster.jpg",
  },
  {
    key: "sample",
    title: "Sample reel",
    body: "A highlight reel compiled by the app, straight from FFmpeg.",
    src: "/demo/sample-reel.mp4",
    poster: "/demo/sample-reel-poster.jpg",
  },
];

function DemoVideo({ src, poster, title }) {
  const [missing, setMissing] = useState(false);

  if (missing) {
    return (
      <div className={styles.placeholder}>
        <span>{title} video coming soon</span>
      </div>
    );
  }

  return (
    <video
      className={styles.video}
      src={src}
      poster={poster}
      muted
      controls
      playsInline
      preload="metadata"
      onError={() => setMissing(true)}
    />
  );
}

export default function DemoSection() {
  return (
    <section id="demo" className={styles.demo}>
      <h2 className={styles.heading}>See it in action</h2>
      <div className={styles.grid}>
        {DEMOS.map((d) => (
          <figure key={d.key} className={styles.item}>
            <DemoVideo src={d.src} poster={d.poster} title={d.title} />
            <figcaption>
              <h3>{d.title}</h3>
              <p>{d.body}</p>
            </figcaption>
          </figure>
        ))}
      </div>
    </section>
  );
}
