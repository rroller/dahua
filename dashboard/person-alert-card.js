/*
 * Person alert card - shows the snapshot a person alert was about.
 *
 * Optional, and used with the "Person alert with a snapshot" blueprint. The
 * README says how to install it.
 *
 * The alert's notification opens this card's page with ?file=<snapshot name>,
 * so an older alert still opens its own picture rather than the newest one.
 * With no file named, the newest snapshot for the camera is shown. Tapping the
 * picture opens it full screen to zoom, the button opens the live camera, and
 * the day list, its arrows and a swipe go through every snapshot still saved.
 *
 *   type: custom:person-alert-card
 *   name: Driveway
 *   camera: camera.driveway_main
 *   prefix: person_driveway_main_
 */

const FOLDER = "media-source://media_source/local";
const CLOCK = { hour: "numeric", minute: "2-digit", second: "2-digit" };
const DATE = { weekday: "short", day: "numeric", month: "long" };

class PersonAlertCard extends HTMLElement {
  setConfig(config) {
    for (const key of ["name", "camera", "prefix"]) {
      if (!config[key]) throw new Error(`person-alert-card needs "${key}"`);
    }
    if (!/^[a-z0-9_]+_$/.test(config.prefix)) throw new Error("Invalid prefix");
    this._config = config;
    this._build();
    if (this._hass) this._open();
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first && this._config) this._open();
  }

  connectedCallback() {
    // Another alert tapped while this page is open changes only the address.
    this._moved = () => this._open();
    window.addEventListener("location-changed", this._moved);
    window.addEventListener("popstate", this._moved);
    if (this._opened) this._open();
  }

  disconnectedCallback() {
    window.removeEventListener("location-changed", this._moved);
    window.removeEventListener("popstate", this._moved);
  }

  getCardSize() {
    return 8;
  }

  _build() {
    const root = this.shadowRoot || this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>
        .picture { display: block; width: 100%; padding: 0; border: 0; background: none; cursor: zoom-in; touch-action: pan-y; }
        img { display: block; width: 100%; border-radius: var(--ha-card-border-radius, 12px) var(--ha-card-border-radius, 12px) 0 0; }
        [hidden] { display: none !important; }
        .body { padding: 16px; }
        h2 { margin: 0; font-size: 1.25rem; font-weight: 500; }
        p { margin: 4px 0 0; color: var(--secondary-text-color); }
        button { font: inherit; }
        .live { width: 100%; min-height: 48px; margin: 16px 0; border: 0; border-radius: 24px; cursor: pointer;
          font-weight: 500; background: var(--primary-color); color: var(--text-primary-color, #fff); }
        select { font: inherit; min-height: 44px; width: 100%; margin-top: 4px; padding: 0 12px; border-radius: 12px;
          border: 1px solid var(--divider-color); background: var(--card-background-color, #fff); color: var(--primary-text-color); }
        select:focus-visible { outline: 3px solid var(--primary-color); outline-offset: 2px; }
        .days { display: flex; align-items: center; gap: 8px; margin-top: 4px; }
        .days select { flex: 1; min-width: 0; margin-top: 0; }
        .days button, .close { flex: none; width: 44px; height: 44px; padding: 0; border-radius: 50%; cursor: pointer; }
        .days button { border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); }
        .days button:disabled { opacity: 0.35; cursor: default; }
        svg { display: block; width: 24px; height: 24px; margin: auto; fill: currentColor; }
        dialog { width: 100vw; height: 100vh; height: 100dvh; max-width: none; max-height: none; margin: 0; padding: 0;
          border: 0; background: #000; overflow: hidden; }
        .stage { display: flex; align-items: center; justify-content: center; width: 100%; height: 100%;
          overflow: hidden; touch-action: none; cursor: grab; }
        .stage img { width: auto; max-width: 100%; max-height: 100%; border-radius: 0; user-select: none;
          -webkit-user-drag: none; pointer-events: none; }
        .caption { position: absolute; left: 50%; bottom: calc(16px + env(safe-area-inset-bottom, 0px)); transform: translateX(-50%);
          margin: 0; padding: 6px 14px; border-radius: 16px; background: rgba(0, 0, 0, 0.6); color: #fff;
          white-space: nowrap; pointer-events: none; }
        .close { position: absolute; top: calc(12px + env(safe-area-inset-top, 0px)); right: calc(12px + env(safe-area-inset-right, 0px));
          border: 0; background: rgba(0, 0, 0, 0.6); color: #fff; }
        .close:focus-visible { outline-color: #fff; }
        .times { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
        .times button { min-height: 44px; padding: 0 14px; border-radius: 22px; cursor: pointer;
          border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); }
        .times button[aria-current] { border: 2px solid var(--primary-color); }
        button:focus-visible { outline: 3px solid var(--primary-color); outline-offset: 2px; }
      </style>
      <ha-card>
        <button class="picture" aria-label="Zoom the picture" hidden><img alt="" draggable="false"></button>
        <div class="body">
          <h2></h2>
          <p class="when" role="status"></p>
          <button class="live">Live view</button>
          <div class="earlier" hidden><p><label for="day">Alerts by day</label></p>
            <div class="days">
              <button class="older" aria-label="Previous day" title="Previous day"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15.41 16.58 10.83 12l4.58-4.59L14 6l-6 6 6 6z"/></svg></button>
              <select id="day"></select>
              <button class="newer" aria-label="Next day" title="Next day"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M8.59 16.58 13.17 12 8.59 7.41 10 6l6 6-6 6z"/></svg></button>
            </div>
            <div class="times"></div></div>
        </div>
      </ha-card>
      <dialog aria-label="Zoomed picture">
        <div class="stage"><img alt="" draggable="false"></div>
        <p class="caption" role="status"></p>
        <button class="close" aria-label="Close" title="Close"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg></button>
      </dialog>`;
    const $ = (selector) => root.querySelector(selector);
    this._el = {
      picture: $(".picture"), img: $("img"), when: $(".when"),
      earlier: $(".earlier"), times: $(".times"), day: $("select"),
      older: $(".older"), newer: $(".newer"),
      dialog: $("dialog"), stage: $(".stage"), big: $(".stage img"), caption: $(".caption"),
    };
    $("h2").textContent = this._config.name;
    const live = () =>
      this.dispatchEvent(
        new CustomEvent("hass-more-info", {
          detail: { entityId: this._config.camera },
          bubbles: true,
          composed: true,
        })
      );
    const openDay = () => {
      const newest = this._files.find((file) => this._dayOf(file) === this._el.day.value);
      if (newest) this._show(newest);
    };
    // The list runs newest first, so the previous day is the next one down.
    const step = (by) => {
      const { day } = this._el;
      if (!day.options[day.selectedIndex + by]) return;
      day.selectedIndex += by;
      openDay();
    };
    this._el.day.addEventListener("change", openDay);
    this._el.older.addEventListener("click", () => step(1));
    this._el.newer.addEventListener("click", () => step(-1));
    $(".live").addEventListener("click", live);
    this._watchSwipe($(".picture"));
    $(".close").addEventListener("click", () => this._el.dialog.close());
    this._watchZoom();
  }

  /** A tap on the picture zooms it, and a sideways swipe changes it. */
  _watchSwipe(picture) {
    let from = null;
    let swiped = false;
    picture.addEventListener("pointerdown", (event) => {
      if (!event.isPrimary) return (from = null); // two fingers are not a swipe
      swiped = false;
      from = event;
      picture.setPointerCapture(event.pointerId);
    });
    picture.addEventListener("pointerup", (event) => {
      if (!from || event.pointerId !== from.pointerId) return;
      const way = this._swipe(event.clientX - from.clientX, event.clientY - from.clientY);
      from = null;
      swiped = way !== 0;
      if (swiped) this._step(way);
    });
    // The page scrolling up or down takes the finger over.
    picture.addEventListener("pointercancel", () => (from = null));
    picture.addEventListener("click", () => {
      if (!swiped) this._zoom();
      swiped = false;
    });
  }

  /** 1 for a swipe left (newer), -1 for a swipe right (older), else 0. */
  _swipe(dx, dy) {
    return Math.abs(dx) < 50 || Math.abs(dx) < Math.abs(dy) * 1.5 ? 0 : dx < 0 ? 1 : -1;
  }

  /** Show the next newer (1) or older (-1) snapshot, whatever its day. */
  _step(way) {
    const files = this._files || [];
    const here = files.indexOf(this._file);
    const next = here < 0 ? undefined : files[here - way]; // newest first
    if (next) this._show(next);
  }

  /** Open the picture over the whole screen, fitted, ready to zoom. */
  _zoom() {
    this._fill();
    this._el.dialog.showModal();
  }

  /** Put the picture being shown in the full screen view. */
  _fill() {
    const { big, img, caption } = this._el;
    big.src = img.src;
    big.alt = img.alt;
    caption.textContent = this._time(this._shown);
    this._place(1, 0, 0);
  }

  /** Scale and offset from the middle, never past the picture's own edges. */
  _place(scale, x, y) {
    const { big, stage } = this._el;
    const s = Math.min(8, Math.max(1, scale));
    const spareX = Math.max(0, (big.offsetWidth * s - stage.clientWidth) / 2);
    const spareY = Math.max(0, (big.offsetHeight * s - stage.clientHeight) / 2);
    this._view = {
      s,
      x: Math.min(spareX, Math.max(-spareX, x)),
      y: Math.min(spareY, Math.max(-spareY, y)),
    };
    big.style.transform = `translate(${this._view.x}px, ${this._view.y}px) scale(${s})`;
  }

  /** Zoom so that what is under `at` stays under it. */
  _scaleTo(scale, at) {
    const { s, x, y } = this._view;
    const by = Math.min(8, Math.max(1, scale)) / s;
    this._place(s * by, at.x - (at.x - x) * by, at.y - (at.y - y) * by);
  }

  /**
   * Pinch, drag, double tap, wheel and keys. Home Assistant's page turns the
   * browser's own pinch zoom off, so the card has to do it.
   */
  _watchZoom() {
    const { stage, dialog } = this._el;
    const fingers = new Map();
    let moved = 0;
    let lastTap = null;
    let drag = null; // where one finger went down, and the view it found
    const at = (event) => {
      const box = stage.getBoundingClientRect();
      return { x: event.clientX - box.left - box.width / 2, y: event.clientY - box.top - box.height / 2 };
    };
    const middle = ([a, b]) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });
    const apart = ([a, b]) => Math.hypot(a.x - b.x, a.y - b.y) || 1;
    stage.addEventListener("pointerdown", (event) => {
      if (!fingers.size) moved = 0;
      stage.setPointerCapture(event.pointerId);
      fingers.set(event.pointerId, at(event));
      drag = fingers.size === 1 ? { ...at(event), view: this._view } : null;
      if (fingers.size > 1) moved = Infinity; // a pinch is never a tap
    });
    stage.addEventListener("pointermove", (event) => {
      const from = fingers.get(event.pointerId);
      if (!from || fingers.size > 2) return;
      const before = [...fingers.values()];
      const to = at(event);
      fingers.set(event.pointerId, to);
      const after = [...fingers.values()];
      moved += Math.hypot(to.x - from.x, to.y - from.y);
      if (after.length === 2) {
        const [old, now] = [middle(before), middle(after)];
        this._place(this._view.s, this._view.x + now.x - old.x, this._view.y + now.y - old.y);
        this._scaleTo((this._view.s * apart(after)) / apart(before), now);
      } else {
        this._place(this._view.s, this._view.x + to.x - from.x, this._view.y + to.y - from.y);
      }
    });
    const lift = (event) => {
      if (!fingers.delete(event.pointerId) || event.type !== "pointerup") return;
      if (drag && moved > 10) {
        const to = at(event);
        const way = this._swipe(to.x - drag.x, to.y - drag.y);
        // Zoomed in, a drag moves the picture. Only one that began with the
        // picture already against that edge goes on to the next.
        const { s, x } = drag.view;
        const spare = Math.max(0, (this._el.big.offsetWidth * s - stage.clientWidth) / 2);
        if (way && spare + way * x < 1) this._step(way);
      }
      if (moved > 10) return;
      const tap = { ...at(event), time: event.timeStamp };
      const twice =
        lastTap && tap.time - lastTap.time < 350 && Math.hypot(tap.x - lastTap.x, tap.y - lastTap.y) < 40;
      lastTap = twice ? null : tap;
      if (twice) this._scaleTo(this._view.s > 1 ? 1 : 3, tap);
    };
    stage.addEventListener("pointerup", lift);
    stage.addEventListener("pointercancel", lift);
    stage.addEventListener(
      "wheel",
      (event) => {
        event.preventDefault();
        this._scaleTo(this._view.s * Math.exp(-event.deltaY / 400), at(event));
      },
      { passive: false }
    );
    dialog.addEventListener("keydown", (event) => {
      // Home Assistant has single-key shortcuts of its own.
      event.stopPropagation();
      const { s, x, y } = this._view;
      const keys = {
        "+": () => this._scaleTo(s * 1.5, { x: 0, y: 0 }),
        "=": () => this._scaleTo(s * 1.5, { x: 0, y: 0 }),
        "-": () => this._scaleTo(s / 1.5, { x: 0, y: 0 }),
        0: () => this._place(1, 0, 0),
        ArrowLeft: () => (s > 1 ? this._place(s, x + 80, y) : this._step(-1)),
        ArrowRight: () => (s > 1 ? this._place(s, x - 80, y) : this._step(1)),
        ArrowUp: () => this._place(s, x, y + 80),
        ArrowDown: () => this._place(s, x, y - 80),
      };
      if (!Object.hasOwn(keys, event.key)) return;
      event.preventDefault();
      keys[event.key]();
    });
    dialog.addEventListener("close", () => fingers.clear());
    // Turning the phone changes how the picture fits.
    new ResizeObserver(() => dialog.open && this._place(this._view.s, this._view.x, this._view.y)).observe(stage);
  }

  /** "20261216" from a snapshot's name. */
  _dayOf(file) {
    return file.slice(this._config.prefix.length, this._config.prefix.length + 8);
  }

  /** "16 Dec, 2:39:43 pm" from a snapshot's name, or null if it is not ours. */
  _time(file, options = { day: "numeric", month: "short", ...CLOCK }) {
    const { prefix } = this._config;
    const m = /^(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)(?:_[0-9a-z]+)?\.jpg$/.exec(
      file.startsWith(prefix) ? file.slice(prefix.length) : ""
    );
    if (!m) return null;
    // The name is already in the house's time, so it is shown unconverted.
    return new Date(Date.UTC(m[1], m[2] - 1, m[3], m[4], m[5], m[6])).toLocaleString(
      this._hass.locale?.language,
      { timeZone: "UTC", ...options }
    );
  }

  async _open() {
    this._opened = true;
    this._el.dialog.close();
    const asked = new URLSearchParams(window.location.search).get("file");
    const wanted = asked && this._time(asked) ? asked : null;
    // Another alert can be tapped, or a picture picked, while this is loading.
    const turn = (this._turn = (this._turn || 0) + 1);
    const before = this._file;
    const listing = this._list(turn);
    if (wanted) {
      // Shown at once: the list is only for the buttons underneath.
      this._show(wanted);
      await listing;
      return;
    }
    const files = await listing;
    if (turn !== this._turn || this._file !== before) return;
    if (files === null) this._say("Could not read the saved snapshots.");
    else if (!files.length) this._say("No alerts saved yet.");
    else await this._show(files[0]);
  }

  /** Newest first, or null when Home Assistant would not say. */
  async _list(turn) {
    let files = null;
    try {
      const folder = await this._hass.callWS({
        type: "media_source/browse_media",
        media_content_id: FOLDER,
      });
      files = (folder.children || [])
        .map((child) => child.title)
        .filter((title) => this._time(title))
        .sort()
        .reverse();
    } catch (err) {
      console.warn("person-alert-card: listing failed", err);
    }
    if (turn !== this._turn) return files; // a newer listing has the say
    this._files = files || [];
    const days = new Map();
    for (const file of this._files) {
      const day = this._dayOf(file);
      days.set(day, [...(days.get(day) || []), file]);
    }
    this._el.day.replaceChildren(
      ...[...days].map(([day, seen]) => {
        const option = document.createElement("option");
        option.value = day;
        option.textContent = `${this._time(seen[0], DATE)} (${seen.length})`;
        return option;
      })
    );
    this._el.times.replaceChildren();
    this._el.earlier.hidden = !files || files.length < 2;
    this._mark();
    return files;
  }

  async _show(file) {
    // Each request has its own number. The file alone cannot tell two requests
    // for one snapshot apart: picked, left and picked again, the first one's
    // late failure hid the second one's picture (the review of #1284).
    const request = (this._request = (this._request || 0) + 1);
    this._file = file;
    this._mark();
    this._el.when.textContent = "Loading…";
    let url;
    try {
      ({ url } = await this._hass.callWS({
        type: "media_source/resolve_media",
        media_content_id: `${FOLDER}/${file}`,
      }));
    } catch (err) {
      console.warn("person-alert-card: snapshot failed", err);
    }
    if (request !== this._request) return; // another one was picked meanwhile
    if (!url) return this._gone(file);
    // Loaded off the page, so the picture on it, its description and the
    // time the full screen view gives it change together. Until then the last
    // one stays, still described as itself (the review of #1284).
    const next = new Image();
    next.onload = () => {
      if (request !== this._request) return;
      const { img, picture } = this._el;
      img.src = url;
      img.alt = `${this._config.name}, ${this._time(file)}`;
      this._shown = file;
      picture.hidden = false;
      this._say(`Seen ${this._time(file)}`);
      if (this._el.dialog.open) this._fill();
    };
    next.onerror = () => request === this._request && this._gone(file);
    next.src = url;
  }

  _gone(file) {
    this._el.picture.hidden = true;
    this._el.dialog.close();
    this._say(`The snapshot from ${this._time(file)} isn't available. It may have been deleted.`);
  }

  _say(text) {
    this._el.when.textContent = text;
  }

  /** Put the day and time lists on the snapshot being shown. */
  _mark() {
    const files = this._files || [];
    // One since deleted is on no list, so the newest day is offered instead.
    const on = files.includes(this._file) ? this._file : files[0];
    if (on) {
      const day = this._dayOf(on);
      this._el.day.value = day;
      this._el.older.disabled = this._el.day.selectedIndex >= this._el.day.options.length - 1;
      this._el.newer.disabled = this._el.day.selectedIndex <= 0;
      this._el.times.replaceChildren(
        ...files
          .filter((file) => this._dayOf(file) === day)
          .map((file) => {
            const button = document.createElement("button");
            button.textContent = this._time(file, CLOCK);
            button.dataset.file = file;
            button.addEventListener("click", () => {
              this._show(file);
              this._el.times.querySelector("[aria-current]")?.focus();
            });
            return button;
          })
      );
    }
    for (const button of this._el.times.children) {
      if (button.dataset.file === this._file) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    }
  }
}

customElements.define("person-alert-card", PersonAlertCard);
