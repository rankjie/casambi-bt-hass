// View state stays independent of HA property updates and transport reconnects.
export const PAGE_SIZE = 250;

export class ViewerModel {
  constructor() {
    this.entryId = "";
    this.storeId = null;
    this.cursor = null;
    this.rows = [];
    this.selected = null;
    this.follow = true;
    this.paused = false;
    this.unread = 0;
    this.hasMore = false;
    this.upper = 0;
    this.filters = {};
    this.generation = 0;
  }

  resetQuery() {
    this.cursor = null;
    this.follow = true;
    this.unread = 0;
    this.hasMore = false;
  }

  applyPage(page) {
    const previous = this.cursor;
    this.cursor = page.scanned_to_sequence;
    this.storeId = page.store_id;
    if (page.phase === "snapshot") {
      this.rows = [...page.events].sort((a, b) => b.sequence - a.sequence);
      this.hasMore = page.has_more;
      this.upper = page.upper_sequence;
      return true;
    }
    const fresh = page.events.filter(row => previous == null || row.sequence > previous);
    if (!this.follow || this.paused) {
      this.unread += fresh.length;
      return false;
    }
    const merged = new Map([...this.rows, ...fresh].map(row => [row.id, row]));
    const rows = [...merged.values()].sort((a, b) => b.sequence - a.sequence);
    this.hasMore ||= rows.length > PAGE_SIZE;
    this.rows = rows.slice(0, PAGE_SIZE);
    this.upper = page.upper_sequence;
    return fresh.length > 0;
  }
}

function invocationCopyKey(row) {
  if (row?.source !== "invocation") return null;
  if (row.origin == null || row.opcode == null || row.target == null) return null;
  const payloadKey = row.interpreted_payload_hex ?? row.value ?? "";
  return `${row.source_stream || ""}|${row.origin}|${row.opcode}|${row.target}|${payloadKey}`;
}

// Collapse repeated mesh relays of the same (origin, opcode, target, payload)
// within their flood lifetime window while keeping the earliest arrival's timing.
export function collapseRetransmissions(rows, enabled) {
  if (!enabled || !rows.length) return rows;
  const result = [];
  const active = new Map();
  // Walk chronologically (oldest -> newest) so the earliest arrival is canonical,
  // then reverse back to newest-first for table display.
  for (let i = rows.length - 1; i >= 0; i--) {
    const row = rows[i];
    const key = invocationCopyKey(row);
    if (!key) {
      result.push(row);
      continue;
    }
    const windowMs = Math.max(4000, ((Number(row.lifetime) || 2) + 2) * 1000);
    const prev = active.get(key);
    if (prev && Math.abs((row.time || 0) - prev._lastTime) <= windowMs) {
      prev._copyCount += 1;
      prev._lastTime = row.time || prev._lastTime;
      prev._collapsedIds.push(row.id);
    } else {
      const entry = {
        ...row,
        _copyCount: 1,
        _lastTime: row.time || 0,
        _collapsedIds: [row.id],
      };
      active.set(key, entry);
      result.push(entry);
    }
  }
  result.reverse();
  return result;
}

export function eventTypeLabel(event, strings) {
  if (event?.type === "invocation" && event.opcode_name) {
    return strings[event.opcode_name] || event.opcode_name.replace(/^Function/, "");
  }
  return strings[event?.type] || event?.type || "";
}

export function targetSummary(event, strings) {
  const kind = event?.target_type_name;
  if (!kind) return "";
  if (kind === "all_units") return strings.allUnits;
  if (kind === "group" && event.target_id != null) {
    return `${strings.group} #${event.target_id}${event.target_name ? ` (${event.target_name})` : ""}`;
  }
  if (kind === "scene" && event.target_id != null) {
    return `${strings.scene} #${event.target_id}${event.target_name ? ` (${event.target_name})` : ""}`;
  }
  if ((kind === "unit" || kind === "sensor") && event.target_id != null) {
    return event.target_name
      ? `${event.target_name} (#${event.target_id})`
      : `${strings.unit} #${event.target_id}`;
  }
  if (kind === "unit_bitmap" && Array.isArray(event.target_units) && event.target_units.length) {
    return `${strings.unit} [${event.target_units.join(", ")}]`;
  }
  return "";
}

export function deviceDisplay(event, strings) {
  const targetHint = event?.source_stream === "invocation" ? targetSummary(event, strings) : "";
  if (event?.unit === 0) {
    return {
      primary: strings.appOrGateway,
      clickableUnit: null,
      targetHint,
    };
  }
  return {
    primary: event?.name || "",
    clickableUnit: event?.unit ?? null,
    targetHint,
  };
}

export function eventSourceLabel(event, strings) {
  if (event?.source_stream === "button_event") return "ButtonEvent";
  if (event?.source_stream === "notify_input") return "NotifyInput";
  if (event?.source === "unit_state") return strings.stateSource;
  if (event?.rf_rssi_dbm != null) return `RF · ${event.rf_rssi_dbm} dBm`;
  return "Type 7";
}

export function transportStatusParts(status, strings) {
  const mode = status?.connection?.protocol_mode;
  const isDongle = mode === "mesh_dongle" || status?.transport === "dongle";
  const stateText = strings[status?.state] || status?.state || "";
  const modeSuffix = !isDongle && mode ? ` (${String(mode).toUpperCase()})` : "";
  const transportLabel = isDongle
    ? `${strings.rfMesh}: ${stateText}`
    : `${strings.bluetooth}${modeSuffix}: ${stateText}`;
  const unit = status?.state === "connected" ? status?.connection?.gateway_unit : null;
  let endpointLabel = "";
  if (isDongle) {
    if (unit != null && status?.gateway_address) {
      endpointLabel = `${strings.virtualNode}: #${unit} (${status.gateway_address})`;
    } else if (unit != null) {
      endpointLabel = `${strings.virtualNode}: #${unit}`;
    } else if (status?.gateway_address) {
      endpointLabel = `${strings.virtualNode}: ${status.gateway_address}`;
    }
  } else if (unit != null || status?.gateway_address) {
    endpointLabel = `${strings.gateway}: ${unit != null ? `#${unit}` : status.gateway_address}`;
  }
  return { isDongle, transportLabel, endpointLabel };
}

export function inputText(event, strings) {
  if (event.type !== "input") return event.value;
  const index = event.button_index ?? event.button_event_index ?? event.input_index;
  const button = event.button == null ? `${strings.inputIndex} ${index ?? "—"}` : `${strings.button} ${event.button}${strings.buttonEnd || ""}`;
  return `${button} · ${strings[event.input_action] || strings.inputNotice}`;
}
