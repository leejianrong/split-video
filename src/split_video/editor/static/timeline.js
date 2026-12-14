// The timeline: a ruler + a row of segment "bands" + draggable split
// markers, rendered as plain positioned DOM nodes (not canvas/SVG) so that
// drag/click/hover hit-testing is free via native pointer events.
//
// Gesture map (kept deliberately non-overlapping):
//   - ruler or band-row click/drag -> seek the video (and deselect)
//   - Split button / "S" key   -> add a split point at the playhead
//   - Delete-split button / Delete/Backspace -> remove the selected split
//   - marker drag (its tab)   -> move that split point
//   - marker hover            -> reveal a delete "x"
//   - marker click             -> select it (arrow keys nudge it +-0.1s,
//                                 +-1s with Shift)
//   - mouse wheel / trackpad pinch -> zoom, centered on the cursor
//   - Shift+wheel, a horizontal trackpad swipe, or the scrollbar -> pan
//     (native browser behavior, no JS)
//
// Splits are deliberately a two-step gesture (position the playhead, then
// commit) rather than click-to-add: a single misclick used to be enough to
// litter the timeline with unwanted splits.

import {
  state,
  derivedSegments,
  addSplitPoint,
  canAddSplitPoint,
  removeSplitPointAt,
  moveSplitPointAt,
  formatTime,
} from "./state.js";

const MAX_PX_PER_SEC = 200;
// Trackpads report a continuous stream of small wheel deltas rather than a
// mouse's discrete ~100-per-notch ticks, including a few tiny trailing
// events as a two-finger swipe decelerates to a stop. WHEEL_DEADZONE drops
// those as noise; ZOOM_SENSITIVITY scales the zoom step to the delta's own
// size (tuned so a typical mouse wheel notch, deltaY ~= 100, still lands
// close to the old fixed 1.2x-per-tick feel) so a real zoom gesture is
// smooth instead of jumping a fixed amount per wheel event.
const WHEEL_DEADZONE = 2;
const ZOOM_SENSITIVITY = 0.0018;
const TICK_INTERVALS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200];
const MIN_LABEL_SPACING_PX = 70;

export function createTimeline({
  viewport,
  track,
  ruler,
  bands,
  playhead,
  waveformCanvas,
  classificationRow,
  player,
  splitBtn,
  deleteSplitBtn,
  onChange,
}) {
  let pxPerSec = 1;
  let selectedIndex = null;
  let dragging = null; // { index, pointerId, tabEl }
  let waveformBuckets = [];
  let classificationRegions = [];
  let classificationLanes = {};
  let classificationThresholds = {};
  // Detail (one lane per bucket) is the default: with YAMNet analysis
  // available, seeing every label at once is more useful than the
  // collapsed single-row coarse view — see setClassificationMode.
  let classificationMode = "detail";
  viewport.classList.toggle("detail-mode", classificationMode === "detail");

  function notifyChange() {
    if (onChange) onChange();
  }

  function updateActionButtons() {
    if (splitBtn) splitBtn.disabled = !canAddSplitPoint(player.currentTime);
    if (deleteSplitBtn) deleteSplitBtn.disabled = selectedIndex === null;
  }

  function addAtPlayhead() {
    const idx = addSplitPoint(player.currentTime);
    if (idx === null) return;
    selectedIndex = idx;
    render();
    notifyChange();
  }

  function deleteSelected() {
    if (selectedIndex === null) return;
    removeSplitPointAt(selectedIndex);
    selectedIndex = null;
    render();
    notifyChange();
  }

  function minPxPerSec() {
    const width = viewport.clientWidth || 1;
    return Math.max(width / Math.max(state.duration, 1), 0.001);
  }

  function timeFromClientX(clientX) {
    const rect = track.getBoundingClientRect();
    const x = clientX - rect.left;
    return Math.min(Math.max(x / pxPerSec, 0), state.duration);
  }

  function pickTickInterval() {
    for (const interval of TICK_INTERVALS) {
      if (interval * pxPerSec >= MIN_LABEL_SPACING_PX) return interval;
    }
    return TICK_INTERVALS[TICK_INTERVALS.length - 1];
  }

  function updateZoomLabel() {
    const label = document.getElementById("zoom-label");
    if (!label) return;
    label.textContent = Math.abs(pxPerSec - minPxPerSec()) < 0.01 ? "Fit" : `${pxPerSec.toFixed(1)} px/s`;
  }

  function renderRuler() {
    ruler.innerHTML = "";
    const interval = pickTickInterval();
    for (let t = 0; t <= state.duration + 0.001; t += interval) {
      const tick = document.createElement("div");
      tick.className = "tick";
      tick.style.left = `${t * pxPerSec}px`;
      tick.textContent = formatTime(t, state.duration);
      ruler.appendChild(tick);
    }
  }

  function makeBand(startT, endT, cls, seg) {
    const div = document.createElement("div");
    div.className = `band ${cls}`;
    div.style.left = `${startT * pxPerSec}px`;
    div.style.width = `${Math.max(0, (endT - startT) * pxPerSec)}px`;
    if (seg) {
      if (seg.color) div.style.background = seg.color;
      if (!seg.included) div.classList.add("user-excluded");
      if (seg.label) {
        const label = document.createElement("span");
        label.className = "band-label";
        label.textContent = seg.label;
        div.appendChild(label);
      }
    }
    return div;
  }

  function makeMarker(t, index) {
    const marker = document.createElement("div");
    marker.className = "marker" + (index === selectedIndex ? " selected" : "");
    marker.style.left = `${t * pxPerSec}px`;
    marker.dataset.splitIndex = String(index);

    const tab = document.createElement("div");
    tab.className = "marker-tab";
    marker.appendChild(tab);

    const del = document.createElement("div");
    del.className = "marker-delete";
    del.textContent = "×";
    del.title = "Delete this split";
    del.addEventListener("pointerdown", (e) => e.stopPropagation());
    del.addEventListener("click", (e) => {
      e.stopPropagation();
      selectedIndex = index;
      deleteSelected();
    });
    marker.appendChild(del);

    marker.addEventListener("click", (e) => {
      e.stopPropagation();
      selectedIndex = index;
      render();
    });

    tab.addEventListener("pointerdown", (e) => startDrag(e, index, tab));

    return marker;
  }

  function startDrag(e, index, tabEl) {
    e.stopPropagation();
    e.preventDefault();
    const pointerId = e.pointerId;
    dragging = { index, pointerId, tabEl };
    selectedIndex = index;

    const onMove = (ev) => {
      if (!dragging || ev.pointerId !== pointerId) return;
      const t = timeFromClientX(ev.clientX);
      moveSplitPointAt(dragging.index, t);
      render();
    };
    // render() rebuilds the markers, so the tab under the pointer is detached on the first move. Listen on the
    // window instead of the tab so the drag survives the re-render (SPL-102).
    const onUp = (ev) => {
      if (ev.pointerId !== pointerId) return;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      dragging = null;
      notifyChange();
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  }

  // A real (non-native) hover tooltip for the classification row: every
  // bucket's score for the hovered region, not just its winner, since the
  // underlying classification is multi-label even where the coarse view
  // only draws one color.
  const BUCKET_DISPLAY_NAME = {
    music: "Music",
    singing: "Singing",
    speech: "Speech",
    applause_crowd: "Applause/crowd",
    laughter: "Laughter",
    silence_other: "Silence/other",
  };

  function showClassificationTooltip(anchorEl, region) {
    const tooltip = document.getElementById("classification-tooltip");
    if (!tooltip) return;
    const rows = Object.entries(region.scores)
      .filter(([bucket]) => bucket !== "silence_other")
      .sort((a, b) => b[1] - a[1]);

    let html = `<div class="tt-time">${formatTime(region.start, state.duration)} – ${formatTime(region.end, state.duration)}</div>`;
    for (const [bucket, score] of rows) {
      const cleared = score >= (classificationThresholds[bucket] ?? 0);
      html += `<div class="tt-row${cleared ? " cleared" : ""}">
        <span class="swatch bucket-${bucket}"></span>
        <span class="tt-name">${BUCKET_DISPLAY_NAME[bucket] || bucket}</span>
        <span class="tt-pct">${Math.round(score * 100)}%</span>
      </div>`;
    }
    tooltip.innerHTML = html;
    tooltip.classList.add("visible");

    const anchorRect = anchorEl.getBoundingClientRect();
    const tooltipRect = tooltip.getBoundingClientRect();
    let left = anchorRect.left + anchorRect.width / 2 - tooltipRect.width / 2;
    left = Math.max(8, Math.min(left, window.innerWidth - tooltipRect.width - 8));
    tooltip.style.left = `${left}px`;

    // Prefer above the bar; flip below if there isn't room (e.g. hovering
    // a region near the top of the page).
    const above = anchorRect.top - tooltipRect.height - 10;
    tooltip.style.top = `${above < 8 ? anchorRect.bottom + 10 : above}px`;
  }

  function hideClassificationTooltip() {
    const tooltip = document.getElementById("classification-tooltip");
    if (tooltip) tooltip.classList.remove("visible");
  }

  function attachClassificationTooltip(el, region) {
    el.addEventListener("mouseenter", () => showClassificationTooltip(el, region));
    el.addEventListener("mouseleave", hideClassificationTooltip);
  }

  // Unlike the waveform, classification regions are coarse (merged
  // contiguous same-bucket spans — tens to low hundreds, not thousands), so
  // plain positioned DOM nodes work fine here: no canvas size limits to
  // worry about, and they scroll/zoom "for free" the same way ruler ticks
  // and bands do, since they live inside the scrolled `#timeline-track`.
  function makeClassificationRegion(region) {
    const div = document.createElement("div");
    div.className = `classification-region bucket-${region.bucket}`;
    div.style.left = `${region.start * pxPerSec}px`;
    div.style.width = `${Math.max(0, (region.end - region.start) * pxPerSec)}px`;
    // A small corner dot hints that another bucket also clears its own
    // threshold somewhere in this region (singing over music, crowd noise
    // during a song) without needing a lane of its own — hover for detail.
    if (region.secondary) {
      const marker = document.createElement("div");
      marker.className = `secondary-marker bucket-${region.secondary}`;
      div.appendChild(marker);
    }
    attachClassificationTooltip(div, region);
    return div;
  }

  // Detail view: one independent lane per bucket (excluding the
  // silence/other fallback), each judged only against its own threshold —
  // so overlapping labels are visible simultaneously instead of collapsing
  // to a single winner per frame.
  const LANE_BUCKETS = ["music", "singing", "speech", "applause_crowd", "laughter"];
  const LANE_HEIGHT = 7;
  const LANE_GAP = 2;
  const LANE_TOP_MARGIN = 4;

  function makeLaneSegment(bucket, region, laneIndex) {
    const div = document.createElement("div");
    div.className = `lane-segment bucket-${bucket}`;
    div.style.left = `${region.start * pxPerSec}px`;
    div.style.width = `${Math.max(0, (region.end - region.start) * pxPerSec)}px`;
    div.style.top = `${LANE_TOP_MARGIN + laneIndex * (LANE_HEIGHT + LANE_GAP)}px`;
    div.style.height = `${LANE_HEIGHT}px`;
    attachClassificationTooltip(div, region);
    return div;
  }

  function renderLanes() {
    const wrap = document.createElement("div");
    wrap.className = "lanes-wrap";
    LANE_BUCKETS.forEach((bucket, laneIndex) => {
      for (const region of classificationLanes[bucket] || []) {
        wrap.appendChild(makeLaneSegment(bucket, region, laneIndex));
      }
    });
    classificationRow.appendChild(wrap);
  }

  function renderClassification() {
    if (!classificationRow) return;
    classificationRow.innerHTML = "";
    if (classificationMode === "detail") {
      renderLanes();
      return;
    }
    for (const region of classificationRegions) {
      // The fallback bucket (nothing confidently classified) is left blank
      // rather than drawn, so it reads as "no signal" instead of a 6th color.
      if (region.bucket === "silence_other") continue;
      classificationRow.appendChild(makeClassificationRegion(region));
    }
  }

  function renderBands() {
    bands.innerHTML = "";

    if (state.firstStart > 0.001) {
      bands.appendChild(makeBand(0, state.firstStart, "excluded"));
    }

    derivedSegments().forEach((seg) => {
      bands.appendChild(makeBand(seg.start, seg.end, "segment", seg));
    });

    if (state.lastEnd < state.duration - 0.001) {
      bands.appendChild(makeBand(state.lastEnd, state.duration, "excluded"));
    }

    state.splitPoints.forEach((t, i) => {
      bands.appendChild(makeMarker(t, i));
    });
  }

  // Unlike the ruler/bands (plain DOM nodes laid out across the full,
  // potentially huge, track width and simply revealed by native scrolling),
  // a canvas that wide would blow past browsers' canvas size limits at
  // typical zoom levels. So this canvas instead stays viewport-sized and
  // redraws its content — which slice of `waveformBuckets` maps to which
  // pixel — from `pxPerSec` and the current scroll position, on every
  // render() (zoom/fit/resize) and on scroll.
  //
  // The canvas element is a positioned child of the *scrolling*
  // `#timeline-viewport`, so — like any other absolutely-positioned
  // descendant of a scroll container (only `fixed`/`sticky` are exempt) —
  // it physically scrolls along with the content instead of staying put.
  // It's counter-translated by `scrollLeft` here so it stays visually
  // pinned over the viewport while its bitmap is redrawn for whatever time
  // range that now puts on screen.
  function renderWaveform() {
    if (!waveformCanvas) return;
    const dpr = window.devicePixelRatio || 1;
    const cssWidth = viewport.clientWidth || 0;
    const cssHeight = 78;
    const scrollLeft = viewport.scrollLeft;
    waveformCanvas.style.width = `${cssWidth}px`;
    waveformCanvas.style.height = `${cssHeight}px`;
    waveformCanvas.style.transform = `translateX(${scrollLeft}px)`;
    waveformCanvas.width = Math.max(1, Math.round(cssWidth * dpr));
    waveformCanvas.height = Math.max(1, Math.round(cssHeight * dpr));

    const ctx = waveformCanvas.getContext("2d");
    ctx.clearRect(0, 0, waveformCanvas.width, waveformCanvas.height);
    if (!waveformBuckets.length || state.duration <= 0) return;

    const bucketCount = waveformBuckets.length;
    const mid = waveformCanvas.height / 2;
    const barWidth = Math.max(1, Math.round(dpr));
    ctx.fillStyle = "rgba(230, 232, 236, 0.4)";

    for (let px = 0; px < cssWidth; px++) {
      const t0 = (scrollLeft + px) / pxPerSec;
      const t1 = (scrollLeft + px + 1) / pxPerSec;
      const bi0 = Math.max(0, Math.min(bucketCount - 1, Math.floor((t0 / state.duration) * bucketCount)));
      const bi1 = Math.max(bi0 + 1, Math.min(bucketCount, Math.ceil((t1 / state.duration) * bucketCount)));

      let lo = 1;
      let hi = -1;
      for (let bi = bi0; bi < bi1; bi++) {
        const [mn, mx] = waveformBuckets[bi];
        if (mn < lo) lo = mn;
        if (mx > hi) hi = mx;
      }
      if (hi < lo) continue;

      const x = Math.round(px * dpr);
      const yTop = mid - hi * mid;
      const yBot = mid - lo * mid;
      // A silent (or near-silent) stretch collapses yTop/yBot to about the
      // same value, and flooring at 1 *device* pixel is too thin to see on
      // a high-DPI screen (half a CSS pixel at 2x) — it reads as a gap in
      // the waveform rather than the flat, quiet region it actually is. Floor
      // at a couple of CSS pixels instead, centered on the midline, so quiet
      // audio still draws a clearly visible flat line.
      const minHeight = 2 * dpr;
      const rawHeight = yBot - yTop;
      const height = Math.max(minHeight, rawHeight);
      const y = rawHeight >= minHeight ? yTop : mid - minHeight / 2;
      ctx.fillRect(x, y, barWidth, height);
    }
  }

  function render() {
    const width = Math.max(state.duration * pxPerSec, viewport.clientWidth || 0);
    track.style.width = `${width}px`;
    renderRuler();
    renderClassification();
    renderBands();
    renderWaveform();
    updateZoomLabel();
    updateActionButtons();
  }

  function setZoom(newPxPerSec, anchorClientX) {
    const minPx = minPxPerSec();
    const clamped = Math.min(Math.max(newPxPerSec, minPx), MAX_PX_PER_SEC);

    if (anchorClientX != null) {
      const anchorTime = timeFromClientX(anchorClientX);
      pxPerSec = clamped;
      render(); // must run first: it's what widens the track enough for the scrollLeft below to land
      const rect = viewport.getBoundingClientRect();
      viewport.scrollLeft = Math.max(0, anchorTime * pxPerSec - (anchorClientX - rect.left));
      renderWaveform(); // the canvas draws from scrollLeft, so it needs a second pass once that's settled
    } else {
      pxPerSec = clamped;
      render();
    }
  }

  function fit() {
    pxPerSec = minPxPerSec();
    render();
    viewport.scrollLeft = 0;
    renderWaveform();
  }

  function maybeAutoScroll(t) {
    const x = t * pxPerSec;
    const left = viewport.scrollLeft;
    const right = left + viewport.clientWidth;
    if (x < left || x > right) {
      viewport.scrollLeft = Math.max(0, x - viewport.clientWidth / 2);
    }
  }

  // --- ruler + bands: click/drag to seek (and deselect any split) ---
  function seekFromEvent(e) {
    player.seek(timeFromClientX(e.clientX));
  }
  function attachScrubbing(el) {
    el.addEventListener("pointerdown", (e) => {
      if (e.target.closest(".marker")) return;
      seekFromEvent(e);
      selectedIndex = null;
      render();
      const onMove = (ev) => seekFromEvent(ev);
      const onUp = () => {
        el.removeEventListener("pointermove", onMove);
        el.removeEventListener("pointerup", onUp);
      };
      el.addEventListener("pointermove", onMove);
      el.addEventListener("pointerup", onUp);
    });
  }
  attachScrubbing(ruler);
  attachScrubbing(bands);

  // --- explicit split add/delete ---
  if (splitBtn) splitBtn.addEventListener("click", addAtPlayhead);
  if (deleteSplitBtn) deleteSplitBtn.addEventListener("click", deleteSelected);

  // --- wheel: zoom (mouse wheel / pinch), pan (shift, horizontal swipe, scrollbar) ---
  viewport.addEventListener(
    "wheel",
    (e) => {
      if (e.shiftKey) return; // let native horizontal scroll happen
      const absX = Math.abs(e.deltaX);
      const absY = Math.abs(e.deltaY);
      // A stray trailing event right as a trackpad gesture ends (fingers
      // lifting is rarely perfectly clean) used to register as a small
      // but jarring zoom blip — ignore anything this tiny outright.
      if (!e.ctrlKey && Math.max(absX, absY) < WHEEL_DEADZONE) return;
      // A two-finger trackpad swipe fires a wheel event with both axes
      // populated; a swipe that's mostly horizontal means "pan", not
      // "zoom", even without Shift held — only a vertical-dominant
      // gesture (a mouse wheel, or pinch-to-zoom, which browsers report
      // with ctrlKey set) should zoom. Returning here (no preventDefault)
      // lets the browser scroll the viewport horizontally on its own,
      // same as the Shift+wheel/scrollbar case above.
      if (!e.ctrlKey && absX > absY) return;
      e.preventDefault();
      const factor = Math.exp(-e.deltaY * ZOOM_SENSITIVITY);
      setZoom(pxPerSec * factor, e.clientX);
    },
    { passive: false }
  );

  // --- keyboard: add/delete/nudge splits ---
  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) || "";
    if (tag === "INPUT" || tag === "TEXTAREA") return;

    if (e.key === "s" || e.key === "S") {
      e.preventDefault();
      addAtPlayhead();
      return;
    }

    if (selectedIndex === null) return;

    if (e.key === "Delete" || e.key === "Backspace") {
      e.preventDefault();
      deleteSelected();
    } else if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
      e.preventDefault();
      const step = e.shiftKey ? 1 : 0.1;
      const delta = e.key === "ArrowLeft" ? -step : step;
      moveSplitPointAt(selectedIndex, state.splitPoints[selectedIndex] + delta);
      render();
      notifyChange();
    }
  });

  player.onTimeUpdate((t) => {
    playhead.style.transform = `translateX(${t * pxPerSec}px)`;
    maybeAutoScroll(t);
    updateActionButtons();
  });

  viewport.addEventListener("scroll", () => renderWaveform(), { passive: true });

  window.addEventListener("resize", () => {
    // Re-clamp zoom in case "Fit" is currently active and the window resized.
    if (Math.abs(pxPerSec - minPxPerSec()) < 0.5) fit();
    else renderWaveform();
  });

  return {
    render,
    fit,
    setZoom,
    getPxPerSec: () => pxPerSec,
    setWaveform: (buckets) => {
      waveformBuckets = buckets || [];
      renderWaveform();
    },
    setClassification: (data) => {
      classificationRegions = (data && data.regions) || [];
      classificationLanes = (data && data.lanes) || {};
      classificationThresholds = (data && data.thresholds) || {};
      renderClassification();
    },
    setClassificationMode: (mode) => {
      classificationMode = mode;
      viewport.classList.toggle("detail-mode", mode === "detail");
      renderClassification();
    },
    getClassificationMode: () => classificationMode,
  };
}
