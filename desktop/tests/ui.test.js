"use strict";

const test = require("node:test");
const assert = require("node:assert");
const path = require("node:path");

const MAIN_PATH = path.resolve(__dirname, "..", "ui", "main.js");

function createElement(tag) {
  const el = {
    tagName: String(tag).toUpperCase(),
    id: "",
    children: [],
    listeners: {},
    _value: "",
    _textContent: "",
    _innerHTML: "",
    disabled: false,
    checked: false,
    hidden: false,
    title: "",
    className: "",
    dataset: {},
    style: {},
  };
  const classSet = () => new Set(el.className.split(/\s+/).filter(Boolean));
  const writeSet = (set) => { el.className = [...set].join(" "); };
  el.classList = {
    add(...names) {
      const set = classSet();
      names.forEach((name) => set.add(name));
      writeSet(set);
    },
    remove(...names) {
      const set = classSet();
      names.forEach((name) => set.delete(name));
      writeSet(set);
    },
    toggle(name, force) {
      const set = classSet();
      const on = force === undefined ? !set.has(name) : Boolean(force);
      if (on) set.add(name);
      else set.delete(name);
      writeSet(set);
      return on;
    },
    contains(name) {
      return classSet().has(name);
    },
  };
  el.addEventListener = (type, fn) => {
    if (!el.listeners[type]) el.listeners[type] = [];
    el.listeners[type].push(fn);
  };
  el.appendChild = (child) => {
    el.children.push(child);
    return child;
  };
  el.append = (...nodes) => {
    nodes.forEach((node) => el.children.push(node));
  };
  el.click = () => {
    (el.listeners.click || []).slice().forEach((fn) => fn({ target: el }));
  };
  Object.defineProperty(el, "textContent", {
    get() { return el._textContent; },
    set(value) { el._textContent = String(value); },
  });
  Object.defineProperty(el, "innerHTML", {
    get() { return el._innerHTML; },
    set(value) {
      el._innerHTML = String(value);
      if (el._innerHTML === "") el.children = [];
    },
  });
  Object.defineProperty(el, "value", {
    get() { return el._value; },
    set(value) { el._value = String(value); },
  });
  return el;
}

const BOOTSTRAP = {
  app_version: () => "0.2.6",
  load_settings: () => "{}",
  restored_list: () => '{"records":[]}',
  initial_files: () => [],
};

async function flushTicks(count = 8) {
  for (let index = 0; index < count; index++) {
    await new Promise((resolve) => setImmediate(resolve));
  }
}

function loadMain(options = {}) {
  const elements = new Map();
  const calls = [];
  const alerts = [];
  const confirms = [];
  const prompts = [];
  const confirmQueue = (options.confirmAnswers || []).slice();
  const promptQueue = (options.promptAnswers || []).slice();
  const handlers = options.handlers || {};

  const fakeDocument = {
    getElementById(id) {
      if (!elements.has(id)) {
        const el = createElement("div");
        el.id = id;
        elements.set(id, el);
      }
      return elements.get(id);
    },
    createElement(tag) { return createElement(tag); },
    querySelectorAll() { return []; },
  };

  async function invoke(cmd, args = {}) {
    calls.push({ cmd, args });
    if (Object.prototype.hasOwnProperty.call(handlers, cmd)) {
      const handler = handlers[cmd];
      return typeof handler === "function" ? await handler(args) : handler;
    }
    if (Object.prototype.hasOwnProperty.call(BOOTSTRAP, cmd)) return BOOTSTRAP[cmd](args);
    throw new Error(`unhandled invoke: ${cmd}`);
  }

  globalThis.document = fakeDocument;
  globalThis.window = {
    __TAURI__: {
      core: { invoke },
      event: { listen: async () => () => {} },
    },
  };
  globalThis.alert = (message) => { alerts.push(String(message)); };
  globalThis.confirm = (message) => {
    confirms.push(String(message));
    return confirmQueue.length ? confirmQueue.shift() : false;
  };
  globalThis.prompt = (message) => {
    prompts.push(String(message));
    return promptQueue.length ? promptQueue.shift() : null;
  };

  const resolved = require.resolve(MAIN_PATH);
  delete require.cache[resolved];
  const app = require(resolved);

  return {
    app,
    calls,
    alerts,
    confirms,
    prompts,
    el: (id) => fakeDocument.getElementById(id),
    cmdCalls: (name) => calls.filter((call) => call.cmd === name),
  };
}

test("buildBatch: 保留多数类型、去重并报告忽略与不支持的文件", async () => {
  const h = loadMain();
  await flushTicks();
  const result = h.app.buildBatch([
    "C:\\data\\a.bak",
    "C:\\data\\b.xml",
    "C:\\data\\A.BAK",
    "C:\\data\\a.bak",
    "",
    42,
    "C:\\data\\note.txt",
    "C:\\data\\d.tar",
    "C:\\data\\e.BAK",
  ]);
  assert.deepStrictEqual(result, {
    action: "inspect",
    files: ["C:\\data\\a.bak", "C:\\data\\e.BAK"],
    ignored: [
      { path: "C:\\data\\b.xml", action: "xml" },
      { path: "C:\\data\\d.tar", action: "tar" },
    ],
    unsupported: [{ path: "C:\\data\\note.txt" }],
  });

  const tie = h.app.buildBatch(["C:\\data\\x.xml", "C:\\data\\y.bak"]);
  assert.strictEqual(tie.action, "xml");
  assert.deepStrictEqual(tie.files, ["C:\\data\\x.xml"]);
  assert.deepStrictEqual(tie.ignored, [{ path: "C:\\data\\y.bak", action: "inspect" }]);

  const multiTie = h.app.buildBatch(["C:\\data\\x.xml", "C:\\data\\y.tar", "C:\\data\\z.XML", "C:\\data\\w.tar"]);
  assert.strictEqual(multiTie.action, "xml");
  assert.deepStrictEqual(multiTie.files, ["C:\\data\\x.xml", "C:\\data\\z.XML"]);
  assert.deepStrictEqual(multiTie.ignored, [
    { path: "C:\\data\\y.tar", action: "tar" },
    { path: "C:\\data\\w.tar", action: "tar" },
  ]);
});

test("setInputFiles: 2 个以上文件渲染清单且不自动执行，移除行后恢复单文件", async () => {
  const h = loadMain();
  await flushTicks();
  const a = "C:\\data\\one.xml";
  const b = "C:\\data\\two.xml";
  const result = h.app.setInputFiles([a, b]);
  assert.deepStrictEqual(result.files, [a, b]);
  const list = h.el("file-list");
  assert.strictEqual(list.hidden, false);
  assert.strictEqual(list.children.length, 2);
  assert.strictEqual(list.children[0].className, "file-item");
  const nameSpan = list.children[0].children[0];
  const removeBtn = list.children[0].children[1];
  assert.strictEqual(nameSpan.className, "file-name");
  assert.strictEqual(nameSpan.title, a);
  assert.strictEqual(nameSpan.textContent, "one.xml");
  assert.strictEqual(removeBtn.className, "file-remove");
  assert.ok(h.el("action").textContent.includes("批量 2 个文件"));
  assert.strictEqual(h.el("run").disabled, false);
  assert.strictEqual(h.el("input").value, "共 2 个文件（批量）");
  assert.strictEqual(h.cmdCalls("run_batch").length, 0);

  removeBtn.click();
  assert.strictEqual(list.hidden, true);
  assert.strictEqual(list.children.length, 0);
  assert.strictEqual(h.el("input").value, b);
  assert.strictEqual(h.app.state.path, b);
  assert.deepStrictEqual(h.app.state.paths, [b]);
  assert.strictEqual(h.cmdCalls("run_batch").length, 0);
});

test("handleIncomingFiles: 单个 XML 经 expand_input_paths 后自动执行", async () => {
  const one = "C:\\data\\one.xml";
  const h = loadMain({
    handlers: {
      expand_input_paths: (args) => args.paths,
      run_action: (args) => JSON.stringify({
        ok: true,
        action: args.action,
        folder: "C:\\data",
        converted_folder: null,
        split_folder: null,
        split_files: [],
        copied_files: [],
        non_utf8: [],
        logs: ["检查完成"],
      }),
    },
  });
  await flushTicks();
  await h.app.handleIncomingFiles([one]);
  await flushTicks();
  const expand = h.cmdCalls("expand_input_paths");
  assert.strictEqual(expand.length, 1);
  assert.deepStrictEqual(expand[0].args, { paths: [one] });
  const actions = h.cmdCalls("run_action");
  assert.strictEqual(actions.length, 1);
  assert.strictEqual(actions[0].args.action, "xml");
  assert.strictEqual(actions[0].args.path, one);
  assert.strictEqual(h.cmdCalls("run_batch").length, 0);
});

test("handleIncomingFiles: 多个 XML 不自动执行，点击执行后调用 run_batch 并汇总结果", async () => {
  const a = "C:\\data\\good.xml";
  const b = "C:\\data\\bad.xml";
  const batch = {
    ok: true,
    action: "batch",
    type: "xml",
    total: 2,
    succeeded: 1,
    failed: 1,
    out: null,
    results: [
      {
        path: a,
        ok: true,
        result: {
          ok: true,
          action: "xml",
          folder: "C:\\data",
          converted_folder: null,
          split_folder: null,
          split_files: [],
          copied_files: [],
          non_utf8: [],
          logs: ["a 无需拆分"],
        },
      },
      { path: b, ok: false, error: { code: "XML_BAD", message: "解析失败" } },
    ],
    logs: [],
    folders: [{ folder: "C:\\data", xml_count: 2, non_utf8: [], converted_folder: null, logs: ["文件夹日志"] }],
  };
  const h = loadMain({
    handlers: {
      expand_input_paths: (args) => args.paths,
      run_batch: () => JSON.stringify(batch),
    },
  });
  await flushTicks();
  await h.app.handleIncomingFiles([a, b]);
  await flushTicks();
  assert.strictEqual(h.cmdCalls("run_batch").length, 0);
  assert.strictEqual(h.app.state.running, false);
  assert.strictEqual(h.el("status").textContent, "待执行");
  assert.strictEqual(h.el("result").textContent, "已加入 2 个文件，点击「执行」开始批量处理。");

  await h.app.executeFlow();
  const batchCalls = h.cmdCalls("run_batch");
  assert.strictEqual(batchCalls.length, 1);
  assert.deepStrictEqual(batchCalls[0].args, { batchType: "xml", paths: [a, b], out: null });
  const text = h.el("result").textContent;
  assert.ok(text.includes("成功 1，失败 1"));
  assert.ok(text.includes("文件夹日志"));
  assert.ok(text.includes("✓ good.xml：无需拆分"));
  assert.ok(text.includes("✗ bad.xml：解析失败"));
  assert.ok(h.alerts.some((message) => message.includes("bad.xml")));
  assert.strictEqual(h.el("status").textContent, "部分失败");
  assert.strictEqual(h.el("extra").children.length, 2);
  assert.strictEqual(h.el("extra").children[0].className, "plain");
  assert.ok(h.el("extra").children[0].textContent.includes("good.xml"));
  assert.ok(h.el("extra").children[1].textContent.includes("XML_BAD"));
});

test("batchFiles: tar 传入输出目录，xml 始终传 null", async () => {
  const tarA = "C:\\data\\a.tar";
  const tarB = "C:\\data\\b.tgz";
  const xmlA = "C:\\data\\a.xml";
  const xmlB = "C:\\data\\b.xml";
  const tarReply = {
    ok: true,
    action: "batch",
    type: "tar",
    total: 2,
    succeeded: 2,
    failed: 0,
    out: null,
    results: [
      { path: tarA, ok: true, result: { ok: true, action: "tar", output_dir: "C:\\out", dump_files: ["C:\\out\\a.dump"], logs: [] } },
      { path: tarB, ok: true, result: { ok: true, action: "tar", output_dir: "C:\\out", dump_files: [], logs: [] } },
    ],
    logs: [],
  };
  const xmlReply = {
    ok: true,
    action: "batch",
    type: "xml",
    total: 2,
    succeeded: 2,
    failed: 0,
    out: null,
    results: [
      { path: xmlA, ok: true, result: { ok: true, action: "xml", split_files: ["x1.xml", "x2.xml"], split_folder: "C:\\out\\split", logs: [] } },
      { path: xmlB, ok: true, result: { ok: true, action: "xml", split_folder: "C:\\out\\empty", split_files: [], logs: [] } },
    ],
    logs: [],
    folders: [],
  };
  const h = loadMain({
    handlers: {
      run_batch: (args) => JSON.stringify(args.batchType === "tar" ? tarReply : xmlReply),
    },
  });
  await flushTicks();
  h.app.setInputFiles([tarA, tarB]);
  h.app.state.out = "C:\\outdir";
  await h.app.executeFlow();
  let calls = h.cmdCalls("run_batch");
  assert.strictEqual(calls.length, 1);
  assert.deepStrictEqual(calls[0].args, { batchType: "tar", paths: [tarA, tarB], out: "C:\\outdir" });
  assert.ok(h.el("result").textContent.includes("找到 1 个 .dump"));
  assert.ok(h.el("result").textContent.includes("C:\\out\\a.dump"));

  h.app.setInputFiles([xmlA, xmlB]);
  h.app.state.out = "C:\\outdir";
  await h.app.executeFlow();
  calls = h.cmdCalls("run_batch");
  assert.strictEqual(calls.length, 2);
  assert.deepStrictEqual(calls[1].args, { batchType: "xml", paths: [xmlA, xmlB], out: null });
  const text = h.el("result").textContent;
  assert.ok(text.includes("已拆分为 2 个子文件 → C:\\out\\split"));
  assert.ok(text.includes("C:\\out\\empty（未生成子文件，详见日志）"));
});

test("ba 批量: 解出的 .bak（含多年度备份集解出的多个）在确认后一并接续批量诊断；拒绝则不发起还原相关调用", async () => {
  const a = "C:\\data\\a.ba_";
  const b = "C:\\data\\b.ba_";
  const c = "C:\\data\\c.ba_";
  const year2015 = "C:\\out\\a\\UFDATA_003_2015.bak";
  const year2016 = "C:\\out\\a\\UFDATA_003_2016.bak";
  const batch = {
    ok: true,
    action: "batch",
    type: "ba",
    total: 3,
    succeeded: 3,
    failed: 0,
    out: "C:\\out",
    results: [
      { path: a, ok: true, result: { ok: true, action: "ba", output_dir: "C:\\out\\a", bak_files: [year2015, year2016], logs: ["a log"] } },
      { path: b, ok: true, result: { ok: true, action: "ba", output_dir: "C:\\out\\b", bak_files: ["C:\\out\\b\\b.bak"], logs: ["b log"] } },
      // 与 a 同名的压缩包解出到同一路径：同一个 .bak 不重复处理
      { path: c, ok: true, result: { ok: true, action: "ba", output_dir: "C:\\out\\a", bak_files: [year2015], logs: ["c log"] } },
    ],
    logs: [],
  };
  const inspectReply = () => JSON.stringify({
    ok: true,
    action: "inspect",
    format: "MSSQLBAK",
    version: "2019",
    backup_type: "FULL",
    logs: [],
  });

  const accepted = loadMain({
    handlers: { run_batch: () => JSON.stringify(batch), run_action: inspectReply },
    confirmAnswers: [true, false],
  });
  await flushTicks();
  accepted.app.setInputFiles([a, b, c]);
  await accepted.app.executeFlow();
  const inspects = accepted.cmdCalls("run_action").filter((call) => call.args.action === "inspect");
  assert.deepStrictEqual(inspects.map((call) => call.args.path), [year2015, year2016, "C:\\out\\b\\b.bak"]);
  assert.ok(accepted.confirms[0].includes("共解出 3 个 .bak"));
  assert.ok(accepted.confirms[0].includes("来自 3 个 .ba_"));
  assert.ok(accepted.confirms[1].includes("读取这 3 个备份的备份头"));
  assert.strictEqual(accepted.cmdCalls("run_header").length, 0);
  assert.strictEqual(accepted.cmdCalls("run_restore").length, 0);
  assert.strictEqual(accepted.el("status").textContent, "已取消");
  // 接续后结果区切换为 .bak 批量诊断内容
  const text = accepted.el("result").textContent;
  assert.ok(text.includes("UFDATA_003_2015.bak：MSSQLBAK，2019，FULL"));
  assert.ok(text.includes("b.bak：MSSQLBAK，2019，FULL"));
  assert.ok(!text.includes("无法判断"));
  assert.ok(accepted.alerts.every((message) => !message.includes("无法判断")));

  const declined = loadMain({
    handlers: { run_batch: () => JSON.stringify(batch), run_action: inspectReply },
  });
  await flushTicks();
  declined.app.setInputFiles([a, b, c]);
  await declined.app.executeFlow();
  assert.strictEqual(declined.cmdCalls("run_action").length, 0);
  assert.strictEqual(declined.cmdCalls("run_header").length, 0);
  assert.strictEqual(declined.cmdCalls("run_restore").length, 0);
  assert.strictEqual(declined.el("status").textContent, "完成");
  const kept = declined.el("result").textContent;
  assert.ok(kept.includes("✓ a.ba_ → C:\\out\\a（解出 2 个 .bak）"));
  assert.ok(kept.includes(`  - ${year2016}`));
  assert.ok(!kept.includes("无法判断"));
});

test("单个 .ba_ 解出多个 .bak（多年度备份集）: 确认后接续批量流程并按顺序还原；拒绝则只保留解压结果", async () => {
  const source = "C:\\data\\account.ba_";
  const baks = ["C:\\out\\UFDATA_003_2015.bak", "C:\\out\\UFDATA_003_2016.bak", "C:\\out\\UFDATA_003_2017.bak"];
  const baReply = () => JSON.stringify({
    ok: true,
    action: "ba",
    output_dir: "C:\\out",
    bak_files: baks,
    logs: ["检测到 7z，已解压"],
  });
  const inspectReply = () => JSON.stringify({ ok: true, action: "inspect", format: "MSSQLBAK", version: "2019", backup_type: "FULL", logs: [] });
  const plans = Object.fromEntries(baks.map((bak) => [bak, {
    ok: true, server: "SRV", database: `DB_${baks.indexOf(bak)}`, exists: false,
    databases: [{ database: `DB_${baks.indexOf(bak)}`, position: 1, exists: false }], warnings: [],
  }]));
  const outcomes = Object.fromEntries(baks.map((bak) => [bak, {
    ok: true, executed: true, server: "SRV", restored_databases: [`DB_${baks.indexOf(bak)}`],
    databases: [{ database: `DB_${baks.indexOf(bak)}`, state: "ONLINE", recorded: true }],
  }]));
  const makeHandlers = () => ({
    run_action: (args) => (args.action === "ba" ? baReply() : inspectReply()),
    run_header: () => JSON.stringify({ summary: {}, files: [], backup_count: 1 }),
    run_restore: (args) => JSON.stringify(args.yes ? outcomes[args.path] : plans[args.path]),
  });

  const h = loadMain({ handlers: makeHandlers(), confirmAnswers: [true, true, true, true] });
  await flushTicks();
  h.app.setInputFiles([source]);
  await h.app.executeFlow();
  assert.deepStrictEqual(h.confirms.length, 4);
  assert.ok(h.confirms[0].includes("共解出 3 个 .bak"));
  assert.ok(!h.confirms[0].includes("来自"));
  assert.ok(h.confirms[0].includes("批量导入数据库"));
  assert.ok(h.confirms[3].includes("将通过 SRV 还原 3 个备份，共 3 个数据库"));
  const inspects = h.cmdCalls("run_action").filter((call) => call.args.action === "inspect");
  assert.deepStrictEqual(inspects.map((call) => call.args.path), baks);
  const execCalls = h.cmdCalls("run_restore").filter((call) => call.args.yes === true);
  assert.deepStrictEqual(execCalls.map((call) => [call.args.path, call.args.replace]), baks.map((bak) => [bak, false]));
  assert.strictEqual(h.el("status").textContent, "完成");
  assert.ok(h.el("result").textContent.includes("✓ UFDATA_003_2015.bak：已还原 DB_0"));
  assert.ok(h.alerts.some((message) => message.includes("成功 3 个备份")));

  const declined = loadMain({ handlers: makeHandlers() });
  await flushTicks();
  declined.app.setInputFiles([source]);
  await declined.app.executeFlow();
  assert.deepStrictEqual(declined.cmdCalls("run_action").map((call) => call.args.action), ["ba"]);
  assert.strictEqual(declined.cmdCalls("run_header").length, 0);
  assert.strictEqual(declined.cmdCalls("run_restore").length, 0);
  assert.strictEqual(declined.el("status").textContent, "完成");
  const text = declined.el("result").textContent;
  assert.ok(text.includes("解出 3 个 .bak："));
  assert.ok(text.includes(`  - ${baks[2]}`));
  assert.ok(!text.includes("无法判断"));
  assert.ok(declined.alerts.every((message) => !message.includes("无法判断")));
});

test("BAK 批量: 拒绝读取备份头不调用 run_header；拒绝还原不调用 run_restore", async () => {
  const a = "C:\\data\\a.bak";
  const b = "C:\\data\\b.bak";
  const makeHandlers = () => ({
    run_action: () => JSON.stringify({ ok: true, action: "inspect", format: "MSSQLBAK", version: "2019", backup_type: "FULL", logs: [] }),
    run_header: () => JSON.stringify({
      summary: { database: "DB", backup_type: "FULL", server: "SRV", backup_start: "2020-01-01", software: "SQL 2019" },
      files: [],
      backup_count: 1,
    }),
  });

  const h1 = loadMain({ handlers: makeHandlers(), confirmAnswers: [false, false] });
  await flushTicks();
  h1.app.setInputFiles([a, b]);
  await h1.app.executeFlow();
  assert.strictEqual(h1.confirms.length, 2);
  assert.ok(h1.confirms[0].includes("读取这 2 个备份的备份头"));
  assert.strictEqual(h1.cmdCalls("run_header").length, 0);
  assert.strictEqual(h1.cmdCalls("run_restore").length, 0);
  assert.strictEqual(h1.el("status").textContent, "已取消");

  const h2 = loadMain({ handlers: makeHandlers(), confirmAnswers: [true, false] });
  await flushTicks();
  h2.app.setInputFiles([a, b]);
  await h2.app.executeFlow();
  assert.strictEqual(h2.cmdCalls("run_header").length, 2);
  assert.strictEqual(h2.cmdCalls("run_restore").length, 0);
  assert.strictEqual(h2.el("status").textContent, "已取消");
  assert.ok(h2.el("result").textContent.includes("a.bak：数据库：DB"));
});

test("BAK 批量: 完整确认时按顺序还原，仅对已存在的方案传 replace:true", async () => {
  const a = "C:\\data\\a.bak";
  const b = "C:\\data\\b.bak";
  const plans = {
    [a]: { ok: true, server: "SRV-A", database: "DB1", exists: false, databases: [{ database: "DB1", position: 1, exists: false }], warnings: [] },
    [b]: { ok: true, server: "SRV-B", database: "DB2", exists: true, databases: [{ database: "DB2", position: 1, exists: true }], warnings: [] },
  };
  const outcomes = {
    [a]: { ok: true, executed: true, server: "SRV-A", restored_databases: ["DB1"], databases: [{ database: "DB1", state: "ONLINE", recorded: true }] },
    [b]: { ok: true, executed: true, server: "SRV-B", restored_databases: ["DB2"], databases: [{ database: "DB2", state: "RESTORING", recorded: false }] },
  };
  const makeHandlers = () => ({
    run_action: () => JSON.stringify({ ok: true, action: "inspect", format: "MSSQLBAK", version: "2019", backup_type: "FULL", logs: [] }),
    run_header: () => JSON.stringify({
      summary: { database: "DB", backup_type: "FULL", server: "SRV", backup_start: "2020-01-01", software: "SQL 2019" },
      files: [],
      backup_count: 1,
    }),
    run_restore: (args) => JSON.stringify(args.yes ? outcomes[args.path] : plans[args.path]),
  });

  const h = loadMain({ handlers: makeHandlers(), confirmAnswers: [true, true, true, true] });
  await flushTicks();
  const restoredBefore = h.cmdCalls("restored_list").length;
  h.app.setInputFiles([a, b]);
  await h.app.executeFlow();
  assert.strictEqual(h.confirms.length, 4);
  assert.ok(h.confirms[2].includes("以下 1 个目标库在实例上已存在"));
  assert.ok(h.confirms[2].includes("• DB2（来自 b.bak）"));
  assert.ok(h.confirms[3].includes("将通过 SRV-A、SRV-B 还原 2 个备份，共 2 个数据库"));
  const restores = h.cmdCalls("run_restore");
  const planCalls = restores.filter((call) => call.args.yes === false);
  const execCalls = restores.filter((call) => call.args.yes === true);
  assert.deepStrictEqual(planCalls.map((call) => [call.args.path, call.args.replace]), [[a, false], [b, false]]);
  assert.deepStrictEqual(execCalls.map((call) => [call.args.path, call.args.replace, call.args.yes]), [[a, false, true], [b, true, true]]);
  assert.strictEqual(h.el("status").textContent, "完成");
  assert.ok(h.alerts.some((message) => message.includes("成功 2 个备份")));
  const resultText = h.el("result").textContent;
  assert.ok(resultText.includes("✓ a.bak：已还原 DB1"));
  assert.ok(resultText.includes("DB1：ONLINE"));
  assert.ok(resultText.includes("✓ b.bak：已还原 DB2"));
  assert.strictEqual(h.cmdCalls("restored_list").length, restoredBefore + 1);

  const hDecline = loadMain({ handlers: makeHandlers(), confirmAnswers: [true, true, true, false] });
  await flushTicks();
  hDecline.app.setInputFiles([a, b]);
  await hDecline.app.executeFlow();
  assert.strictEqual(hDecline.cmdCalls("run_restore").filter((call) => call.args.yes === true).length, 0);
  assert.strictEqual(hDecline.el("status").textContent, "已取消");

  const noExistPlans = {
    [a]: { ok: true, server: "SRV-A", database: "DB1", exists: false, databases: [{ database: "DB1", position: 1, exists: false }], warnings: [] },
    [b]: { ok: true, server: "SRV-A", database: "DB2", exists: false, databases: [{ database: "DB2", position: 1, exists: false }], warnings: [] },
  };
  const hNoExist = loadMain({
    handlers: {
      run_action: () => JSON.stringify({ ok: true, action: "inspect", format: "MSSQLBAK", version: "2019", backup_type: "FULL", logs: [] }),
      run_header: () => JSON.stringify({ summary: {}, files: [], backup_count: 1 }),
      run_restore: (args) => JSON.stringify(args.yes ? outcomes[args.path] : noExistPlans[args.path]),
    },
    confirmAnswers: [true, true, true],
  });
  await flushTicks();
  hNoExist.app.setInputFiles([a, b]);
  await hNoExist.app.executeFlow();
  assert.strictEqual(hNoExist.confirms.length, 3);
  assert.ok(hNoExist.confirms.every((message) => !message.includes("确定全部覆盖吗")));
  const execNoExist = hNoExist.cmdCalls("run_restore").filter((call) => call.args.yes === true);
  assert.deepStrictEqual(execNoExist.map((call) => [call.args.path, call.args.replace]), [[a, false], [b, false]]);
});

test("BAK 批量: 两个文件规划同一目标库时第二个被跳过且不执行", async () => {
  const a = "C:\\data\\a.bak";
  const b = "C:\\data\\b.bak";
  const plan = { ok: true, server: "SRV-A", database: "DB1", exists: false, databases: [{ database: "DB1", position: 1, exists: false }], warnings: [] };
  const h = loadMain({
    handlers: {
      run_action: () => JSON.stringify({ ok: true, action: "inspect", format: "MSSQLBAK", version: "2019", backup_type: "FULL", logs: [] }),
      run_header: () => JSON.stringify({ summary: {}, files: [], backup_count: 1 }),
      run_restore: (args) => JSON.stringify(args.yes
        ? { ok: true, executed: true, server: "SRV-A", restored_databases: ["DB1"], databases: [{ database: "DB1", state: "ONLINE", recorded: true }] }
        : plan),
    },
    confirmAnswers: [true, true, true],
  });
  await flushTicks();
  h.app.setInputFiles([a, b]);
  await h.app.executeFlow();
  const execCalls = h.cmdCalls("run_restore").filter((call) => call.args.yes === true);
  assert.deepStrictEqual(execCalls.map((call) => call.args.path), [a]);
  const text = h.el("result").textContent;
  assert.ok(text.includes("目标库重复"));
  assert.ok(text.includes("! b.bak：目标库重复，已跳过：DB1（与 a.bak 重复）"));
  assert.ok(h.alerts.some((message) => message.includes("成功 1 个备份，失败 0 个，跳过 1 个")));
  assert.strictEqual(h.el("status").textContent, "完成");
});

test("BAK 批量: 单个方案失败或执行失败不影响其他文件，状态为部分失败", async () => {
  const a = "C:\\data\\a.bak";
  const b = "C:\\data\\b.bak";
  const c = "C:\\data\\c.bak";
  const planA = { ok: true, server: "SRV-A", database: "DB_A", exists: false, databases: [{ database: "DB_A", position: 1, exists: false }], warnings: [] };
  const planC = { ok: true, server: "SRV-A", database: "DB_C", exists: false, databases: [{ database: "DB_C", position: 1, exists: false }], warnings: [] };
  const h = loadMain({
    handlers: {
      run_action: () => JSON.stringify({ ok: true, action: "inspect", format: "MSSQLBAK", version: "2019", backup_type: "FULL", logs: [] }),
      run_header: () => JSON.stringify({ summary: {}, files: [], backup_count: 1 }),
      run_restore: (args) => {
        if (!args.yes) {
          if (args.path === b) throw new Error("plan boom");
          return JSON.stringify(args.path === a ? planA : planC);
        }
        if (args.path === a) throw new Error("exec boom");
        return JSON.stringify({ ok: true, executed: true, server: "SRV-A", restored_databases: ["DB_C"], databases: [{ database: "DB_C", state: "ONLINE", recorded: true }] });
      },
    },
    confirmAnswers: [true, true, true],
  });
  await flushTicks();
  h.app.setInputFiles([a, b, c]);
  await h.app.executeFlow();
  const execCalls = h.cmdCalls("run_restore").filter((call) => call.args.yes === true);
  assert.deepStrictEqual(execCalls.map((call) => call.args.path), [a, c]);
  const text = h.el("result").textContent;
  assert.ok(text.includes("✗ b.bak：生成方案失败：plan boom"));
  assert.ok(text.includes("✗ a.bak：exec boom"));
  assert.ok(text.includes("✓ c.bak：已还原 DB_C"));
  assert.strictEqual(h.el("status").textContent, "部分失败");
  assert.ok(h.alerts.some((message) => message.includes("成功 1 个备份，失败 1 个，跳过 1 个")));
});

// ── 多备份集（多年度账套）：一个文件里多个备份集时的复选框选择 ──────────────
const MULTI_SETS = [2015, 2016, 2017].map((year, index) => ({
  position: index + 1,
  database: `UFDATA_003_${year}`,
  backup_type: "Database - Full",
  backup_start: `${year}-12-31 00:00:00`,
}));

function multiSetHeader() {
  return {
    summary: { ...MULTI_SETS[0], server: "SRV", software: "SQL Server 2008 R2" },
    files: [],
    backup_count: MULTI_SETS.length,
    backup_sets: MULTI_SETS.map((set) => ({ position: set.position, summary: { ...set }, files: [] })),
  };
}

// positions 为 null/undefined 表示全部备份集
function multiSetPlan(positions) {
  const chosen = MULTI_SETS.filter((set) => !positions || positions.includes(set.position));
  return {
    ok: true,
    server: "SRV",
    database: chosen[0].database,
    backup_count: chosen.length,
    backup_count_in_file: MULTI_SETS.length,
    databases: chosen.map((set) => ({ ...set, exists: false })),
    exists: false,
    warnings: [],
  };
}

function multiSetOutcome(positions) {
  const plan = multiSetPlan(positions);
  return {
    ok: true,
    executed: true,
    server: "SRV",
    restored_databases: plan.databases.map((set) => set.database),
    databases: plan.databases.map((set) => ({ ...set, state: "ONLINE", recorded: true })),
  };
}

// 默认路径上的文件都是含 MULTI_SETS 的多备份集备份；extraPlans 可按路径替换为单备份集方案
function sqlHandlers(extraPlans = {}) {
  return {
    run_action: () => JSON.stringify({ ok: true, action: "inspect", format: "MTF", version: "SQL Server 2008 R2", backup_type: "完整备份 (Full)", logs: [] }),
    run_header: () => JSON.stringify(multiSetHeader()),
    run_restore: (args) => {
      if (Object.prototype.hasOwnProperty.call(extraPlans, args.path)) {
        return JSON.stringify(args.yes ? extraPlans[args.path].outcome : extraPlans[args.path].plan);
      }
      return JSON.stringify(args.yes ? multiSetOutcome(args.positions) : multiSetPlan(args.positions));
    },
  };
}

function pickerRows(h) {
  return h.el("set-picker-list").children.filter((child) => child.className === "record-item");
}

test("多备份集 BAK: 读取备份头后弹出年度复选框，方案与还原都只带勾选的 Position", async () => {
  const bak = "C:\\data\\UFDATA (1).bak";
  const h = loadMain({ handlers: sqlHandlers(), confirmAnswers: [true, true, true] });
  await flushTicks();
  h.app.setInputFiles([bak]);
  const running = h.app.executeFlow();
  await flushTicks();
  const picker = h.el("set-picker");
  assert.strictEqual(picker.classList.contains("hidden"), false);
  assert.strictEqual(h.el("status").textContent, "请选择要还原的备份集");
  assert.ok(h.el("set-picker-hint").textContent.includes("多年度账套"));
  const rows = pickerRows(h);
  assert.deepStrictEqual(rows.map((row) => row.tagName), ["LABEL", "LABEL", "LABEL"]);
  assert.deepStrictEqual(rows.map((row) => row.children[0].value), ["1", "2", "3"]);
  assert.deepStrictEqual(rows.map((row) => row.children[0].checked), [true, true, true]);
  assert.deepStrictEqual(
    rows.map((row) => row.children[1].children[0].textContent),
    ["UFDATA_003_2015（备份集 1）", "UFDATA_003_2016（备份集 2）", "UFDATA_003_2017（备份集 3）"]
  );
  assert.strictEqual(rows[0].children[1].children[1].textContent, "Database - Full · 备份时间 2015-12-31 00:00:00");

  // 一个都不勾时不能确定
  h.el("set-picker-none").click();
  assert.deepStrictEqual(rows.map((row) => row.children[0].checked), [false, false, false]);
  h.el("set-picker-ok").click();
  assert.deepStrictEqual(h.alerts, ["请至少勾选一个备份集，或选择「取消」不再还原。"]);
  assert.strictEqual(picker.classList.contains("hidden"), false);

  // 只还原 2016、2017
  h.el("set-picker-all").click();
  rows[0].children[0].checked = false;
  h.el("set-picker-ok").click();
  await running;

  assert.deepStrictEqual(
    h.cmdCalls("run_restore").map((call) => [call.args.yes, call.args.replace, call.args.positions]),
    [[false, false, [2, 3]], [true, false, [2, 3]]]
  );
  assert.strictEqual(h.confirms.length, 3);
  assert.ok(h.confirms[1].startsWith("是否直接还原到数据库服务器？"));
  assert.ok(h.confirms[2].includes("将通过 SRV 还原 2 个数据库"));
  assert.ok(h.confirms[2].includes("UFDATA_003_2016") && h.confirms[2].includes("UFDATA_003_2017"));
  assert.ok(!h.confirms[2].includes("UFDATA_003_2015"));
  assert.ok(h.el("result").textContent.startsWith("已还原数据库（2 个）：UFDATA_003_2016、UFDATA_003_2017"));
  assert.strictEqual(picker.classList.contains("hidden"), true);
  assert.strictEqual(h.el("status").textContent, "完成");
});

test("多备份集 BAK: 复选框里取消则不发起任何还原；全部保持勾选则按全部备份集还原（positions 为 null）", async () => {
  const bak = "C:\\data\\UFDATA (1).bak";

  const hCancel = loadMain({ handlers: sqlHandlers(), confirmAnswers: [true] });
  await flushTicks();
  hCancel.app.setInputFiles([bak]);
  const running = hCancel.app.executeFlow();
  await flushTicks();
  assert.strictEqual(pickerRows(hCancel).length, 3);
  hCancel.el("set-picker-cancel").click();
  await running;
  assert.strictEqual(hCancel.cmdCalls("run_restore").length, 0);
  assert.strictEqual(hCancel.confirms.length, 1);
  assert.strictEqual(hCancel.el("status").textContent, "已取消");
  assert.strictEqual(hCancel.el("set-picker").classList.contains("hidden"), true);

  const hAll = loadMain({ handlers: sqlHandlers(), confirmAnswers: [true, true, true] });
  await flushTicks();
  hAll.app.setInputFiles([bak]);
  const runningAll = hAll.app.executeFlow();
  await flushTicks();
  hAll.el("set-picker-none").click();
  hAll.el("set-picker-all").click();
  assert.deepStrictEqual(pickerRows(hAll).map((row) => row.children[0].checked), [true, true, true]);
  hAll.el("set-picker-ok").click();
  await runningAll;
  assert.deepStrictEqual(
    hAll.cmdCalls("run_restore").map((call) => [call.args.yes, call.args.positions]),
    [[false, null], [true, null]]
  );
  assert.ok(hAll.confirms[2].includes("将通过 SRV 还原 3 个数据库"));
  assert.ok(hAll.el("result").textContent.startsWith("已还原数据库（3 个）：UFDATA_003_2015、UFDATA_003_2016、UFDATA_003_2017"));
});

test("多备份集 BAK: 跳过读取备份头时，方案显示多个备份集后仍弹出复选框，只还原勾选的", async () => {
  const bak = "C:\\data\\UFDATA (1).bak";
  const h = loadMain({ handlers: sqlHandlers(), confirmAnswers: [false, true, true] });
  await flushTicks();
  h.app.setInputFiles([bak]);
  const running = h.app.executeFlow();
  await flushTicks();
  assert.strictEqual(h.cmdCalls("run_header").length, 0);
  assert.strictEqual(pickerRows(h).length, 3);
  assert.strictEqual(h.el("status").textContent, "请选择要还原的备份集");
  pickerRows(h)[1].children[0].checked = false;
  pickerRows(h)[2].children[0].checked = false;
  h.el("set-picker-ok").click();
  await running;
  assert.deepStrictEqual(
    h.cmdCalls("run_restore").map((call) => [call.args.yes, call.args.positions]),
    [[false, null], [false, [1]], [true, [1]]]
  );
  assert.ok(h.confirms[2].includes("将通过 SRV 还原 1 个数据库"));
  assert.ok(h.el("result").textContent.startsWith("已还原数据库（1 个）：UFDATA_003_2015"));
});

test("BAK 批量: 含多个备份集的文件在弹窗里分组显示，只还原勾选的备份集，其余文件不受影响", async () => {
  const a = "C:\\data\\UFDATA (1).bak";
  const b = "C:\\data\\b.bak";
  const planB = { ok: true, server: "SRV", database: "DB_B", backup_count: 1, databases: [{ database: "DB_B", position: 1, exists: false }], exists: false, warnings: [] };
  const outcomeB = { ok: true, executed: true, server: "SRV", restored_databases: ["DB_B"], databases: [{ database: "DB_B", state: "ONLINE", recorded: true }] };
  const handlers = sqlHandlers({ [b]: { plan: planB, outcome: outcomeB } });

  const h = loadMain({ handlers, confirmAnswers: [true, true, true] });
  await flushTicks();
  h.app.setInputFiles([a, b]);
  const running = h.app.executeFlow();
  await flushTicks();
  const list = h.el("set-picker-list").children;
  assert.strictEqual(list[0].className, "picker-group");
  assert.strictEqual(list[0].textContent, "UFDATA (1).bak（共 3 个备份集）");
  assert.strictEqual(pickerRows(h).length, 3);
  list[1].children[0].checked = false;
  h.el("set-picker-ok").click();
  await running;

  const restores = h.cmdCalls("run_restore");
  assert.deepStrictEqual(
    restores.filter((call) => call.args.yes === false).map((call) => [call.args.path, call.args.positions]),
    [[a, null], [b, null], [a, [2, 3]]]
  );
  assert.deepStrictEqual(
    restores.filter((call) => call.args.yes === true).map((call) => [call.args.path, call.args.positions, call.args.replace]),
    [[a, [2, 3], false], [b, null, false]]
  );
  assert.ok(h.confirms[2].includes("将通过 SRV 还原 2 个备份，共 3 个数据库"));
  const text = h.el("result").textContent;
  assert.ok(text.includes("UFDATA (1).bak：已勾选 2/3 个备份集：UFDATA_003_2016、UFDATA_003_2017"));
  assert.ok(text.includes("✓ UFDATA (1).bak：已还原 UFDATA_003_2016、UFDATA_003_2017"));
  assert.ok(text.includes("✓ b.bak：已还原 DB_B"));
  assert.strictEqual(h.el("status").textContent, "完成");
  assert.strictEqual(h.el("set-picker").classList.contains("hidden"), true);

  const hCancel = loadMain({ handlers, confirmAnswers: [true, true] });
  await flushTicks();
  hCancel.app.setInputFiles([a, b]);
  const runningCancel = hCancel.app.executeFlow();
  await flushTicks();
  assert.strictEqual(pickerRows(hCancel).length, 3);
  hCancel.el("set-picker-cancel").click();
  await runningCancel;
  assert.strictEqual(hCancel.cmdCalls("run_restore").filter((call) => call.args.yes).length, 0);
  assert.strictEqual(hCancel.el("status").textContent, "已取消");
});

test("DUMP 批量: 不使用 prompt，目标库默认取归档库名，拒绝还原不调用 run_restore", async () => {
  const a = "C:\\data\\alpha.dump";
  const b = "C:\\data\\beta.dump";
  const archives = {
    [a]: { source_db: "db_alpha", source_version: "15.2", size_mb: 12.5 },
    [b]: { source_db: "db_beta", source_version: "14.1", size_mb: 8 },
  };
  const makeHandlers = () => ({
    run_pg_info: (args) => JSON.stringify({ archive: archives[args.path] }),
    run_restore: (args) => JSON.stringify(args.yes
      ? { ok: true, executed: true, recorded: true, database: args.dbName }
      : { ok: true, database: args.dbName, host: "localhost", port: 5432, user: "postgres", server_version: "15.2", exists: false, replace: false, warnings: [] }),
  });

  const declined = loadMain({ handlers: makeHandlers(), confirmAnswers: [false] });
  await flushTicks();
  declined.app.setInputFiles([a, b]);
  await declined.app.executeFlow();
  assert.strictEqual(declined.prompts.length, 0);
  assert.strictEqual(declined.cmdCalls("run_restore").length, 0);
  assert.strictEqual(declined.cmdCalls("run_pg_info").length, 2);
  assert.ok(declined.el("result").textContent.includes(`"${a}"`));
  assert.ok(declined.alerts.some((message) => message.includes("未选择直接还原")));

  const accepted = loadMain({ handlers: makeHandlers(), confirmAnswers: [true, true] });
  await flushTicks();
  const restoredBefore = accepted.cmdCalls("restored_list").length;
  accepted.app.setInputFiles([a, b]);
  await accepted.app.executeFlow();
  assert.strictEqual(accepted.prompts.length, 0);
  const restores = accepted.cmdCalls("run_restore");
  const planCalls = restores.filter((call) => call.args.yes === false);
  const execCalls = restores.filter((call) => call.args.yes === true);
  assert.deepStrictEqual(planCalls.map((call) => [call.args.path, call.args.dbName]), [[a, "db_alpha"], [b, "db_beta"]]);
  assert.deepStrictEqual(execCalls.map((call) => [call.args.path, call.args.dbName, call.args.yes]), [[a, "db_alpha", true], [b, "db_beta", true]]);
  assert.strictEqual(accepted.el("status").textContent, "完成");
  assert.ok(accepted.alerts.some((message) => message.includes("成功 2 个归档")));
  assert.strictEqual(accepted.cmdCalls("restored_list").length, restoredBefore + 1);
});

test("executeFlow 结束时不覆盖 部分失败 与 已取消", async () => {
  const a = "C:\\data\\a.ba_";
  const b = "C:\\data\\b.ba_";
  const h1 = loadMain({
    handlers: {
      run_batch: () => JSON.stringify({
        ok: true,
        action: "batch",
        type: "ba",
        total: 2,
        succeeded: 1,
        failed: 1,
        out: null,
        results: [
          { path: a, ok: true, result: { ok: true, action: "ba", output_dir: "C:\\out", bak_files: [], logs: [] } },
          { path: b, ok: false, error: { code: "BA_BAD", message: "损坏" } },
        ],
        logs: [],
      }),
    },
  });
  await flushTicks();
  h1.app.setInputFiles([a, b]);
  await h1.app.executeFlow();
  assert.strictEqual(h1.el("status").textContent, "部分失败");

  const d1 = "C:\\data\\one.dump";
  const d2 = "C:\\data\\two.dump";
  const h2 = loadMain({
    handlers: {
      run_pg_info: (args) => JSON.stringify({ archive: { source_db: args.path === d1 ? "db_one" : "db_two", source_version: "15", size_mb: 1 } }),
      run_restore: (args) => JSON.stringify({
        ok: true,
        database: args.dbName,
        host: "localhost",
        port: 5432,
        user: "postgres",
        server_version: "15",
        exists: args.path === d2,
        replace: false,
        warnings: [],
      }),
    },
    confirmAnswers: [true, false],
  });
  await flushTicks();
  h2.app.setInputFiles([d1, d2]);
  await h2.app.executeFlow();
  assert.strictEqual(h2.el("status").textContent, "已取消");
  assert.strictEqual(h2.cmdCalls("run_restore").filter((call) => call.args.yes === true).length, 0);
});

function fireChange(h, id) {
  (h.el(id).listeners.change || []).slice().forEach((fn) => fn({ target: h.el(id) }));
}

// saveSettings 有 250 ms 防抖：等到保存次数达标后返回最近一次保存的设置内容。
function waitSaved(h, minimum) {
  return new Promise((resolve, reject) => {
    const started = Date.now();
    const timer = setInterval(() => {
      const saves = h.cmdCalls("save_settings");
      if (saves.length >= minimum) {
        clearInterval(timer);
        resolve(saves.at(-1).args.settings);
      } else if (Date.now() - started > 3000) {
        clearInterval(timer);
        reject(new Error("save_settings 未被调用"));
      }
    }, 20);
  });
}

test("记住密码: 勾选后保存设置时带上密码与开关；取消勾选后密码留空、开关为 false", async () => {
  const h = loadMain();
  await flushTicks();
  h.el("auth").value = "sql";
  h.el("user").value = "sa";
  h.el("remember-password").checked = true;
  h.el("password").value = "Sql#secret-1";
  h.el("pg-password").value = "Pg#secret-2"; // 没有勾选 PostgreSQL 的记住密码
  fireChange(h, "password");
  const saved = JSON.parse(await waitSaved(h, 1));
  assert.strictEqual(saved.auth, "sql");
  assert.strictEqual(saved.user, "sa");
  assert.strictEqual(saved.remember_password, true);
  assert.strictEqual(saved.password, "Sql#secret-1");
  assert.strictEqual(saved.remember_pg_password, false);
  assert.strictEqual(saved.pg_password, "");

  h.el("remember-password").checked = false;
  fireChange(h, "remember-password");
  const cleared = JSON.parse(await waitSaved(h, 2));
  assert.strictEqual(cleared.remember_password, false);
  assert.strictEqual(cleared.password, "");
});

test("记住密码: 启动时按已保存的设置回填开关和密码；主程序解不开密文（不返回密码）时密码框保持为空", async () => {
  const h = loadMain({
    handlers: {
      load_settings: () => JSON.stringify({ auth: "sql", user: "sa", remember_password: true, password: "Sql#secret-1", remember_pg_password: true }),
    },
  });
  await flushTicks();
  assert.strictEqual(h.el("auth").value, "sql");
  assert.strictEqual(h.el("user").value, "sa");
  assert.strictEqual(h.el("remember-password").checked, true);
  assert.strictEqual(h.el("password").value, "Sql#secret-1");
  assert.strictEqual(h.el("remember-pg-password").checked, true);
  assert.strictEqual(h.el("pg-password").value, "");
});
