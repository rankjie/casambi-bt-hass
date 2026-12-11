import {
  deviceDisplay,
  eventSourceLabel,
  eventTypeLabel,
  inputText,
} from "./viewer-model.js";

export class EventList {
  constructor(container, {onSelect, onUnit, onRead, formatTime, strings}) {
    Object.assign(this, {container, onSelect, onUnit, onRead, formatTime, strings});
    this.rows = [];
    this.nodes = new Map();
    this.content = document.createElement("div");
    this.content.className = "list-content";
    this.content.setAttribute("role", "rowgroup");
    container.append(this.content);
    this._scroll = () => { if (container.scrollTop > 1) onRead(); this.schedule(); };
    container.addEventListener("scroll", this._scroll, {passive:true});
    this._resize = new ResizeObserver(() => this.schedule());
    this._resize.observe(container);
    this._click = event => {
      const row = event.target.closest("[data-event-id]");
      if (row) {
        const item=this.rows.find(item=>item.id===row.dataset.eventId);
        if (event.target.closest("[data-unit-link]")) onUnit(item);
        else onSelect(item);
      }
    };
    this._key = event => {
      if (event.key === "Enter" || event.key === " ") {
        if (event.target.closest("button,a")) return;
        event.preventDefault(); this._click(event);
      }
    };
    this._focus = () => onRead();
    container.addEventListener("click", this._click);
    container.addEventListener("keydown", this._key);
    container.addEventListener("focusin", this._focus);
  }

  setRows(rows, selectedId) {
    this.rows = rows;
    this.selectedId = selectedId;
    this.container.setAttribute("aria-rowcount", String(rows.length));
    this.render();
  }

  schedule() {
    if (this._frame) return;
    this._frame = requestAnimationFrame(() => { this._frame = null; this.render(); });
  }

  render() {
    const narrow = this.container.clientWidth < 650;
    const height = narrow ? 74 : 58;
    const start = Math.max(0, Math.floor(this.container.scrollTop / height) - 5);
    const end = Math.min(this.rows.length, start + Math.ceil(this.container.clientHeight / height) + 12);
    const visible = new Set();
    let next = this.content.firstElementChild;
    this.content.style.height = `${this.rows.length * height}px`;
    for (let index = start; index < end; index++) {
      const item = this.rows[index];
      visible.add(item.id);
      let node = this.nodes.get(item.id);
      if (!node || Number(node.dataset.copyCount || 1) !== (item._copyCount || 1)) {
        const fresh = this.makeRow(item);
        if (node) node.replaceWith(fresh);
        node = fresh;
        this.nodes.set(item.id, node);
      }
      if (node === next) next = next.nextElementSibling;
      else this.content.insertBefore(node, next);
      const isSelected = item.id === this.selectedId || Boolean(item._collapsedIds?.includes(this.selectedId));
      node.style.height = `${height}px`;
      node.style.transform = `translateY(${index * height}px)`;
      node.classList.toggle("compact", narrow);
      node.setAttribute("aria-selected", String(isSelected));
      node.setAttribute("aria-rowindex", String(index + 1));
    }
    for (const [id, node] of this.nodes) {
      if (!visible.has(id)) { node.remove(); this.nodes.delete(id); }
    }
  }

  makeRow(event) {
    const node = document.createElement("div");
    node.className = "event-row";
    node.dataset.eventId = event.id;
    node.dataset.copyCount = String(event._copyCount || 1);
    node.setAttribute("role", "row");
    node.tabIndex = 0;
    const cell = (className, value, secondary) => {
      const element = document.createElement("div");
      element.className = className;
      element.setAttribute("role", "cell");
      const primary = document.createElement("span"); primary.textContent = value;
      element.append(primary);
      if (secondary) { const small = document.createElement("small"); small.textContent = secondary; element.append(small); }
      node.append(element);
      return element;
    };
    cell("event-time", this.formatTime(event.time));

    const devInfo = deviceDisplay(event, this.strings);
    const device = cell("event-device", devInfo.primary);
    if (devInfo.clickableUnit != null || devInfo.targetHint) {
      const secondary = document.createElement("small");
      if (devInfo.clickableUnit != null) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "unit-link";
        button.dataset.unitLink = "";
        button.textContent = `Unit #${devInfo.clickableUnit}`;
        button.setAttribute("aria-label", `${this.strings.haDevice}: Unit #${devInfo.clickableUnit}`);
        secondary.append(button);
      }
      if (devInfo.targetHint) {
        const arrow = document.createElement("span");
        arrow.textContent = devInfo.clickableUnit != null ? ` → ${devInfo.targetHint}` : `→ ${devInfo.targetHint}`;
        secondary.append(arrow);
      }
      device.append(secondary);
    }

    cell("event-type", eventTypeLabel(event, this.strings));
    const valCell = cell("event-value", inputText(event, this.strings));
    if ((event._copyCount || 1) > 1) {
      const badge = document.createElement("span");
      badge.className = "copy-badge";
      badge.textContent = `×${event._copyCount}`;
      badge.title = `${this.strings.retransmissions}: ${event._copyCount}`;
      valCell.append(badge);
    }
    const source = eventSourceLabel(event, this.strings);
    const channelHint = event.rf_channel_mhz != null ? `${event.rf_channel_mhz} MHz` : "";
    cell("event-source", source, channelHint);
    return node;
  }

  dispose() {
    this._resize.disconnect();
    if (this._frame) cancelAnimationFrame(this._frame);
    this.container.removeEventListener("scroll", this._scroll);
    this.container.removeEventListener("click", this._click);
    this.container.removeEventListener("keydown", this._key);
    this.container.removeEventListener("focusin", this._focus);
  }
}
