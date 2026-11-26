import React, { useEffect, useRef, useState } from "react";
import * as pdfjs from "pdfjs-dist";
import workerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";

// Rendered in-page: the SPCS ingress sends X-Frame-Options: DENY and CSP object-src 'none',
// so the browser's own PDF viewer cannot be framed. The worker is bundled (served from 'self').
pdfjs.GlobalWorkerOptions.workerSrc = workerUrl;

export default function PdfView({ src }) {
  const box = useRef(null);
  const [state, setState] = useState("loading");
  useEffect(() => {
    let dead = false;
    const el = box.current;
    el.innerHTML = "";
    setState("loading");
    (async () => {
      try {
        const r = await fetch(src);
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const doc = await pdfjs.getDocument({ data: new Uint8Array(await r.arrayBuffer()) }).promise;
        const width = el.clientWidth || 700;
        for (let i = 1; i <= doc.numPages && !dead; i++) {
          const page = await doc.getPage(i);
          const vp1 = page.getViewport({ scale: 1 });
          const scale = width / vp1.width;
          const dpr = window.devicePixelRatio || 1;
          const vp = page.getViewport({ scale: scale * dpr });
          const c = document.createElement("canvas");
          c.width = vp.width; c.height = vp.height;
          c.style.width = `${width}px`; c.style.height = `${vp.height / dpr}px`;
          el.appendChild(c);
          await page.render({ canvasContext: c.getContext("2d"), viewport: vp }).promise;
        }
        if (!dead) setState(`${doc.numPages} page${doc.numPages > 1 ? "s" : ""}`);
      } catch (e) {
        if (!dead) setState(`Could not render: ${e.message || e}`);
      }
    })();
    return () => { dead = true; };
  }, [src]);
  return (
    <div className="pdf-view">
      <div ref={box} className="pdf-pages" />
      <div className="pdf-state">{state}</div>
    </div>
  );
}
