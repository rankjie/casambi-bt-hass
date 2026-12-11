import assert from "node:assert/strict";
import test from "node:test";
import {
  ViewerModel,
  collapseRetransmissions,
  deviceDisplay,
  eventSourceLabel,
  eventTypeLabel,
  inputText,
  transportStatusParts,
  PAGE_SIZE,
} from "../../custom_components/casambi_bt/frontend/viewer-model.js";
import {translations, stringsForLanguage} from "../../custom_components/casambi_bt/frontend/translations.js";

const row = sequence => ({id:`store:${sequence}`,sequence,type:"input",name:"Switch",unit:30,button:1,button_index:1,input_action:"press"});
const page = (phase,events,cursor) => ({phase,events,store_id:"store",scanned_to_sequence:cursor,upper_sequence:cursor,has_more:false});

test("live input keeps the inspected observation and paused reading window", () => {
  const model=new ViewerModel();
  model.applyPage(page("snapshot",[row(1)],1));
  model.selected=model.rows[0];
  model.follow=false;
  const selected=model.selected, rows=model.rows;
  assert.equal(model.applyPage(page("live",[row(2)],2)),false);
  assert.equal(model.rows,rows);
  assert.equal(model.selected,selected);
  assert.equal(model.unread,1);
  assert.equal(model.cursor,2);
});

test("replayed IDs do not duplicate rows while distinct received copies remain", () => {
  const model=new ViewerModel();
  model.applyPage(page("snapshot",[row(1)],1));
  model.applyPage(page("live",[row(1),row(2),row(3)],3));
  assert.deepEqual(model.rows.map(item=>item.sequence),[3,2,1]);
});

test("the resident page is bounded without losing the durable replay cursor", () => {
  const model=new ViewerModel();
  model.applyPage(page("snapshot",[],0));
  for(let start=1;start<=10_000;start+=250) model.applyPage(page("catch_up",Array.from({length:250},(_,index)=>row(start+index)),start+249));
  assert.equal(model.rows.length,PAGE_SIZE);
  assert.equal(model.rows[0].sequence,10_000);
  assert.equal(model.cursor,10_000);
  assert.equal(model.hasMore,true);
});

test("a filtered snapshot preserves selected details and null input values", () => {
  const model=new ViewerModel();
  model.selected={...row(1),input_value16:null};
  const selected=model.selected;
  model.resetQuery();
  model.applyPage(page("snapshot",[],500));
  assert.equal(model.selected,selected);
  assert.equal(model.selected.input_value16,null);
});

test("primary input labels contain button and action while unknown indices stay explicit", () => {
  assert.equal(inputText(row(1),translations.zh),"第 1 键 · 按下");
  assert.equal(inputText({...row(1),button:null,button_index:7,input_action:null},translations.en),"Input index 7 · Input report");
  assert.equal(inputText({...row(1),type:"lux",value:"500 lux"},translations.en),"500 lux");
});

test("HA German language variants select German while other locales keep their language policy", () => {
  for (const locale of ["de", "de-DE", "de-AT", "de-CH"]) {
    const strings = stringsForLanguage(locale);
    assert.equal(strings.title, "Netzwerkereignisse");
    assert.equal(inputText(row(1), strings), "Taste 1 · Gedrückt");
    assert.equal(inputText({...row(1), input_action:"release"}, strings), "Taste 1 · Losgelassen");
    assert.equal(inputText({...row(1), button:null, button_index:7, input_action:null}, strings), "Eingangsindex 7 · Eingangsmeldung");
  }
  assert.equal(stringsForLanguage("zh-Hans"), translations.zh);
  assert.equal(stringsForLanguage("en-GB"), translations.en);
  assert.equal(stringsForLanguage("nl"), translations.en);
  assert.equal(stringsForLanguage(undefined), translations.en);
});

test("German and Chinese cover every viewer label including RF Mesh and opcodes", () => {
  assert.deepEqual(Object.keys(translations.de).sort(), Object.keys(translations.en).sort());
  assert.deepEqual(Object.keys(translations.zh).sort(), Object.keys(translations.en).sort());
  for (const lang of ["de", "zh"]) {
    for (const [key, value] of Object.entries(translations[lang])) {
      assert.equal(typeof value, "string", `${lang}.${key}`);
      if (key !== "buttonEnd") assert.notEqual(value.trim(), "", `${lang}.${key}`);
    }
  }
  assert.match(translations.de.paused, /Erfassung und Speicherung laufen weiter/);
  assert.match(translations.de.gap, /möglicherweise unvollständig/);
  assert.match(translations.de.exportFailed, /keine vollständige Archivdatei/);
});

test("collapseRetransmissions folds burst copies to earliest arrival while keeping distinct events", () => {
  const base = {
    source: "invocation",
    source_stream: "invocation",
    type: "invocation",
    origin: 0x0a01,
    opcode: 1,
    opcode_name: "FunctionSetLevel",
    target: 0x0101,
    lifetime: 2,
    interpreted_payload_hex: "ff",
    value: "SetLevel 100.0 % (255) -> Unit #1",
  };
  // Newest-first order, matching ViewerModel.rows
  const rows = [
    { ...base, id: "s:5", sequence: 5, time: 10000, age: 0, origin: 0x0a02 }, // new click (different origin)
    { id: "s:4", sequence: 4, time: 1300, source: "unit_state", type: "dimmer", unit: 1, value: "100 %" },
    { ...base, id: "s:3", sequence: 3, time: 1200, age: 20 },
    { ...base, id: "s:2", sequence: 2, time: 1100, age: 10 },
    { ...base, id: "s:1", sequence: 1, time: 1000, age: 0 },
  ];
  assert.equal(collapseRetransmissions(rows, false).length, 5);

  const folded = collapseRetransmissions(rows, true);
  assert.equal(folded.length, 3);
  assert.equal(folded[0].id, "s:5");
  assert.equal(folded[0]._copyCount, 1);
  assert.equal(folded[1].id, "s:4");
  assert.equal(folded[2].id, "s:1"); // earliest arrival preserved!
  assert.equal(folded[2]._copyCount, 3);
  assert.deepEqual(folded[2]._collapsedIds, ["s:1", "s:2", "s:3"]);
});

test("full-mesh invocation labels, App/Gateway unit #0, RF RSSI, and Dongle status formatting", () => {
  const inv = {
    type: "invocation",
    source: "invocation",
    source_stream: "invocation",
    unit: 0,
    name: "Unit #0",
    opcode_name: "FunctionSceneSwitch",
    target_type_name: "group",
    target_id: 2,
    target_name: "Living Room",
    rf_rssi_dbm: -58,
  };
  assert.equal(eventTypeLabel(inv, translations.zh), "切换场景");
  assert.equal(eventTypeLabel(inv, translations.en), "Switch scene");
  assert.equal(eventTypeLabel({ type: "invocation", opcode_name: "FunctionCustom99" }, translations.en), "Custom99");

  const dev = deviceDisplay(inv, translations.zh);
  assert.equal(dev.primary, "App / 网关");
  assert.equal(dev.clickableUnit, null);
  assert.equal(dev.targetHint, "群组 #2 (Living Room)");
  assert.equal(eventSourceLabel(inv, translations.zh), "RF · -58 dBm");

  const dongleStatus = transportStatusParts(
    {
      state: "connected",
      transport: "dongle",
      gateway_address: "/dev/ttyACM0",
      connection: { protocol_mode: "mesh_dongle", gateway_unit: 250 },
    },
    translations.zh
  );
  assert.equal(dongleStatus.isDongle, true);
  assert.equal(dongleStatus.transportLabel, "RF Mesh (Dongle): 已连接");
  assert.equal(dongleStatus.endpointLabel, "虚拟节点: #250 (/dev/ttyACM0)");

  const bleStatus = transportStatusParts(
    {
      state: "connected",
      transport: "bluetooth",
      gateway_address: "AA:BB:CC:DD:EE:FF",
      connection: { protocol_mode: "evo", gateway_unit: 5 },
    },
    translations.zh
  );
  assert.equal(bleStatus.isDongle, false);
  assert.equal(bleStatus.transportLabel, "蓝牙 (EVO): 已连接");
  assert.equal(bleStatus.endpointLabel, "接入节点: #5");
});
