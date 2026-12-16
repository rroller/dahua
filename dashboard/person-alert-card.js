/*
 * Person alert card - shows the snapshot a person alert was about.
 *
 * Optional, and used with the "Person alert with a snapshot" blueprint. The
 * README says how to install it.
 *
 * The alert's notification opens this card's page with ?file=<snapshot name>,
 * so an older alert still opens its own picture rather than the newest one.
 * With no file named, the newest snapshot for the camera is shown. Tapping the
 * picture, or the button, opens the live camera, and the day list goes back
 * through every snapshot still saved.
 *
 *   type: custom:person-alert-card
 *   name: Driveway
 *   camera: camera.driveway_main
 *   prefix: person_driveway_
 */

const FOLDER = "media-source://media_source/local";
const CLOCK = { hour: "numeric", minute: "2-digit", second: "2-digit" };
const DATE = { weekday: "long", day: "numeric", month: "long" };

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
        .picture { display: block; width: 100%; padding: 0; border: 0; background: none; cursor: pointer; }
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
        .times { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
        .times button { min-height: 44px; padding: 0 14px; border-radius: 22px; cursor: pointer;
          border: 1px solid var(--divider-color); background: none; color: var(--primary-text-color); }
        .times button[aria-current] { border: 2px solid var(--primary-color); }
        button:focus-visible { outline: 3px solid var(--primary-color); outline-offset: 2px; }
      </style>
      <ha-card>
        <button class="picture" aria-label="Open live view" hidden><img alt=""></button>
        <div class="body">
          <h2></h2>
          <p class="when" role="status"></p>
          <button class="live">Live view</button>
          <div class="earlier" hidden><p><label for="day">Alerts by day</label></p><select id="day"></select><div class="times"></div></div>
        </div>
      </ha-card>`;
    const $ = (selector) => root.querySelector(selector);
    this._el = {
      picture: $(".picture"), img: $("img"), when: $(".when"),
      earlier: $(".earlier"), times: $(".times"), day: $("select"),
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
    this._el.day.addEventListener("change", () => {
      const newest = this._files.find((file) => this._dayOf(file) === this._el.day.value);
      if (newest) this._show(newest);
    });
    $(".live").addEventListener("click", live);
    $(".picture").addEventListener("click", live);
  }

  /** "20261216" from a snapshot's name. */
  _dayOf(file) {
    return file.slice(this._config.prefix.length, this._config.prefix.length + 8);
  }

  /** "16 Dec, 2:39:43 pm" from a snapshot's name, or null if it is not ours. */
  _time(file, options = { day: "numeric", month: "short", ...CLOCK }) {
    const { prefix } = this._config;
    const m = /^(\d{4})(\d\d)(\d\d)_(\d\d)(\d\d)(\d\d)\.jpg$/.exec(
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
    const asked = new URLSearchParams(window.location.search).get("file");
    const wanted = asked && this._time(asked) ? asked : null;
    const listing = this._list();
    if (wanted) {
      // Shown at once: the list is only for the buttons underneath.
      this._show(wanted);
      await listing;
      return;
    }
    const files = await listing;
    if (files === null) this._say("Could not read the saved snapshots.");
    else if (!files.length) this._say("No alerts saved yet.");
    else await this._show(files[0]);
  }

  /** Newest first, or null when Home Assistant would not say. */
  async _list() {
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
    if (this._file !== file) return; // another one was picked meanwhile
    if (!url) return this._gone(file);
    const { img, picture } = this._el;
    img.onload = () => {
      if (this._file !== file) return;
      picture.hidden = false;
      this._say(`Seen ${this._time(file)}`);
    };
    img.onerror = () => this._file === file && this._gone(file);
    img.alt = `${this._config.name}, ${this._time(file)}`;
    img.src = url;
  }

  _gone(file) {
    this._el.picture.hidden = true;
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
