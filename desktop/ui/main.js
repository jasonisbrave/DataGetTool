const invoke = window.__TAURI__.core.invoke;
const $ = (id) => document.getElementById(id);
const state = { paths: [], path: "", action: "", out: "", running: false, restored: [], selected: new Set(), checks: new Map() };

const SETTING_IDS = ["server", "auth", "user", "password", "remember-password", "pg-host", "pg-port", "pg-user", "pg-password", "remember-pg-password", "pg-bin"];
const ACTION_LABELS = { inspect: "BAK 诊断", tar: "TAR 解包", ba: "BA_ 解压", xml: "XML 检查/拆分", dump: "PostgreSQL 归档还原" };
const TYPE_CODES = { inspect: "BAK", tar: "TAR", ba: "BA_", xml: "XML", dump: "DUMP" };
const TYPE_NAMES = { inspect: "BAK 备份", tar: "TAR 压缩包", ba: "BA_ 压缩包", xml: "XML 文件", dump: "PostgreSQL 归档" };

function fileName(path) {
  return String(path || "").split(/[\\/]/).pop();
}

function errorText(error) {
  if (error && typeof error === "object") return error.message || String(error);
  const text = String(error);
  try {
    const value = JSON.parse(text);
    return value.error?.message || value.message || text;
  } catch {
    return text;
  }
}

function recordKey(record) {
  return `${record.engine}|${record.server}|${record.database}`;
}

function engineLabel(engine) {
  return engine === "sqlserver" ? "SQL Server" : "PostgreSQL";
}

function activateTab(name) {
  document.querySelectorAll(".tab-btn").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === name);
  });
  document.querySelectorAll(".tab-view").forEach((view) => {
    view.classList.toggle("active", view.id === `tab-${name}`);
  });
  $("result-card").style.display = name === "settings" ? "none" : "";
  if (name === "records") refreshRestored();
}

function detect(path) {
  const lower = String(path || "").toLowerCase();
  if (lower.endsWith(".tar.gz") || lower.endsWith(".tgz") || lower.endsWith(".tar")) return "tar";
  if (lower.endsWith(".bak")) return "inspect";
  if (lower.endsWith(".ba_")) return "ba";
  if (lower.endsWith(".xml")) return "xml";
  if (lower.endsWith(".dump")) return "dump";
  return "";
}

function buildBatch(paths) {
  const seen = new Set();
  const unique = [];
  (Array.isArray(paths) ? paths : []).forEach((item) => {
    if (typeof item !== "string") return;
    if (!item.trim()) return;
    const key = item.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    unique.push(item);
  });
  const unsupported = [];
  const groups = new Map();
  unique.forEach((path) => {
    const action = detect(path);
    if (!action) {
      unsupported.push({ path });
      return;
    }
    if (!groups.has(action)) groups.set(action, []);
    groups.get(action).push(path);
  });
  let action = "";
  let files = [];
  groups.forEach((list, key) => {
    if (list.length > files.length) {
      action = key;
      files = list;
    }
  });
  const ignored = [];
  unique.forEach((path) => {
    const itemAction = detect(path);
    if (itemAction && itemAction !== action) ignored.push({ path, action: itemAction });
  });
  return { action, files, ignored, unsupported };
}

function ignoredNotice(result) {
  if (!result.ignored.length) return "";
  const counts = new Map();
  result.ignored.forEach((item) => counts.set(item.action, (counts.get(item.action) || 0) + 1));
  const detail = [...counts.entries()].map(([action, count]) => `${TYPE_CODES[action] || action} ×${count}`).join("、");
  const name = TYPE_NAMES[result.action] || result.action;
  return `一次只处理同一类文件：已加入 ${result.files.length} 个 ${name}，忽略 ${result.ignored.length} 个其他类型文件（${detail}）。`;
}

function render() {
  const count = state.paths.length;
  $("input").value = count === 0 ? "" : (count === 1 ? state.paths[0] : `共 ${count} 个文件（批量）`);
  $("output").value = state.out;
  const label = state.action ? (ACTION_LABELS[state.action] || state.action) : "";
  $("action").textContent = state.action
    ? `操作：${label}${count >= 2 ? `（批量 ${count} 个文件）` : ""}`
    : "未选择文件";
  const tarBa = state.action === "tar" || state.action === "ba";
  $("output").disabled = !tarBa;
  $("pick-output").disabled = !tarBa;
  $("pick-input").disabled = state.running;
  $("pick-folder").disabled = state.running;
  $("clear-input").disabled = state.running || count === 0;
  $("run").disabled = state.running || !state.path || !state.action;
  renderFileList();
  updateRecordToolbar();
}

function renderFileList() {
  const list = $("file-list");
  if (!list) return;
  list.innerHTML = "";
  const show = state.paths.length >= 2;
  list.hidden = !show;
  if (!show) return;
  state.paths.forEach((path) => {
    const item = document.createElement("li");
    item.className = "file-item";
    const name = document.createElement("span");
    name.className = "file-name";
    name.title = path;
    name.textContent = fileName(path);
    const remove = document.createElement("button");
    remove.className = "file-remove";
    remove.textContent = "移除";
    remove.disabled = state.running;
    remove.addEventListener("click", () => {
      if (state.running) return;
      setInputFiles(state.paths.filter((entry) => entry !== path));
    });
    item.append(name, remove);
    list.appendChild(item);
  });
}

function setInputFiles(paths) {
  const result = buildBatch(paths);
  state.paths = result.files.slice();
  state.path = state.paths[0] || "";
  state.action = result.action;
  state.out = "";
  $("result").textContent = "等待执行…";
  $("extra").innerHTML = "";
  $("status").textContent = "就绪";
  render();
  return result;
}

function setInputFile(path) {
  return setInputFiles(path ? [path] : []);
}

function queuePickedFiles(paths) {
  const result = setInputFiles(paths);
  const notice = ignoredNotice(result);
  if (notice) alert(notice);
  if (state.paths.length >= 2) {
    $("result").textContent = `已加入 ${state.paths.length} 个文件，点击「执行」开始批量处理。`;
    $("status").textContent = "待执行";
  }
  return result;
}

async function pickFiles() {
  const paths = await invoke("pick_files");
  if (!paths || !paths.length) return;
  queuePickedFiles(paths);
}

async function pickFolderFiles() {
  const paths = await invoke("pick_folder_files");
  if (!paths) return;
  if (!paths.length) {
    alert("所选文件夹里没有受支持的文件（不包含子文件夹）。");
    return;
  }
  queuePickedFiles(paths);
}

async function pickOutput() {
  const path = await invoke("pick_output");
  if (path) { state.out = path; render(); }
}

async function runCliAction(action, path) {
  const raw = await invoke("run_action", { action, path, out: state.out || null });
  return JSON.parse(raw);
}

function showInspect(result) {
  const logs = result.logs || [];
  $("result").textContent = logs.length ? logs.join("\n") : JSON.stringify(result, null, 2);
  $("extra").innerHTML = "";
  if (result.sql_commands) {
    const commands = result.sql_commands;
    const sql = [commands.connect_hint, commands.headeronly, commands.filelistonly, "", commands.restore_template].filter(Boolean).join("\n");
    const block = document.createElement("pre");
    block.className = "plain";
    block.textContent = `\n${sql}`;
    $("extra").appendChild(block);
  }
}

function showLogs(result) {
  const logs = result.logs || [];
  $("result").textContent = logs.length ? logs.join("\n") : JSON.stringify(result, null, 2);
  $("extra").innerHTML = "";
}

function planSets(plan) {
  return plan.databases && plan.databases.length ? plan.databases : [{
    database: plan.database,
    position: null,
    exists: plan.exists,
    files: plan.files || [],
    statement: plan.statement,
  }];
}

// ── 备份集选择弹窗（一个备份文件里有多个备份集，通常是多年度账套） ──────
let setPickerBound = false;
let setPickerBoxes = [];
let setPickerLayout = []; // 每个组的复选框个数，与 pickBackupSets 的 groups 依次对应
let setPickerResolve = null;

function closeSetPicker(result) {
  $("set-picker").classList.add("hidden");
  setPickerBoxes = [];
  setPickerLayout = [];
  const resolve = setPickerResolve;
  setPickerResolve = null;
  if (resolve) resolve(result);
}

function bindSetPicker() {
  if (setPickerBound) return;
  setPickerBound = true;
  $("set-picker-all").addEventListener("click", () => setPickerBoxes.forEach((box) => { box.checked = true; }));
  $("set-picker-none").addEventListener("click", () => setPickerBoxes.forEach((box) => { box.checked = false; }));
  $("set-picker-cancel").addEventListener("click", () => closeSetPicker(null));
  $("set-picker-ok").addEventListener("click", () => {
    if (!setPickerBoxes.some((box) => box.checked)) {
      alert("请至少勾选一个备份集，或选择「取消」不再还原。");
      return;
    }
    const picked = [];
    let cursor = 0;
    setPickerLayout.forEach((count) => {
      picked.push(setPickerBoxes.slice(cursor, cursor + count).filter((box) => box.checked).map((box) => Number(box.value)));
      cursor += count;
    });
    closeSetPicker(picked);
  });
  if (typeof document.addEventListener === "function") {
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && setPickerResolve) closeSetPicker(null);
    });
  }
}

/** 弹出复选框让用户选择要还原的备份集，默认全选。groups：[{ title, sets: [{ position, database, … }] }]。
 *  返回与 groups 依次对应的 Position 数组；取消返回 null。 */
function pickBackupSets(groups) {
  bindSetPicker();
  const list = $("set-picker-list");
  list.innerHTML = "";
  setPickerBoxes = [];
  setPickerLayout = [];
  $("set-picker-hint").textContent = "备份文件里有多个备份集（通常是多年度账套）：勾选的备份集会各自还原为一个数据库，未勾选的不处理。";
  groups.forEach((group) => {
    if (group.title) {
      const heading = document.createElement("div");
      heading.className = "picker-group";
      heading.textContent = group.title;
      list.appendChild(heading);
    }
    group.sets.forEach((set) => {
      const name = set.database || set.source_database || "未命名数据库";
      const row = document.createElement("label");
      row.className = "record-item";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = String(set.position);
      box.checked = true;
      const body = document.createElement("div");
      body.className = "record-main";
      const title = document.createElement("div");
      title.textContent = `${name}（备份集 ${set.position}）`;
      const sub = document.createElement("div");
      sub.className = "record-sub";
      sub.textContent = [set.backup_type, set.backup_start ? `备份时间 ${set.backup_start}` : "", set.exists ? "目标库已存在，将覆盖" : ""].filter(Boolean).join(" · ");
      body.append(title, sub);
      row.append(box, body);
      list.appendChild(row);
      setPickerBoxes.push(box);
    });
    setPickerLayout.push(group.sets.length);
  });
  $("status").textContent = "请选择要还原的备份集";
  $("set-picker").classList.remove("hidden");
  return new Promise((resolve) => { setPickerResolve = resolve; });
}

/** 让用户勾选同一文件里要还原的备份集。返回 null = 全部还原；数组 = 只还原这些 Position；undefined = 用户取消。 */
async function chooseBackupSets(entries) {
  if (!entries || entries.length < 2) return null;
  const chosen = await pickBackupSets([{ sets: entries }]);
  if (!chosen) return undefined;
  return chosen[0].length === entries.length ? null : chosen[0];
}

function describeSelection(selection, entries) {
  if (!Array.isArray(selection)) return `已勾选全部 ${entries.length} 个备份集`;
  const names = entries.filter((set) => selection.includes(set.position)).map((set) => set.database || set.source_database || `备份集 ${set.position}`);
  return `已勾选 ${names.length}/${entries.length} 个备份集：${names.join("、")}`;
}

function showPlan(plan) {
  const sets = planSets(plan);
  const lines = [`备份集：${sets.length} 个`];
  if (plan.server) lines.push(`实例：${plan.server}`);
  if (plan.host) lines.push(`服务端：${plan.host}:${plan.port ?? ""}`);
  if (plan.server_version) lines.push(`服务器版本：${plan.server_version}`);
  if (plan.backup_type) lines.push(`备份类型：${plan.backup_type}`);
  if (plan.data_dir) lines.push(`数据目录：${plan.data_dir}`);
  if (plan.log_dir) lines.push(`日志目录：${plan.log_dir}`);
  if (plan.replace_mode === "in-place") lines.push("覆盖方式：带 REPLACE 原地覆盖同名库现有的文件");
  else if (plan.replace_mode === "staged") lines.push("覆盖方式：先把备份还原成临时库，成功后再删除同名库并改名");
  sets.forEach((item, index) => {
    const position = item.position != null ? `Position ${item.position}，` : "";
    lines.push(`${index + 1}. ${item.database || "未知"}（${position}${item.exists ? "已存在" : "不存在"}）`);
    (item.files || []).forEach((file) => lines.push(`   ${file.logical} → ${file.target}`));
  });
  (plan.warnings || []).forEach((warning) => lines.push(`提示：${warning}`));
  if (plan.statement) lines.push("", plan.statement);
  $("result").textContent = lines.join("\n");
  $("extra").innerHTML = "";
}

function confirmSqlPlan(plan) {
  const sets = plan.databases && plan.databases.length ? plan.databases : [{
    database: plan.database,
    exists: plan.exists,
  }];
  const existing = sets.filter((item) => item.exists).map((item) => item.database);
  const overwrite = existing.length ? `\n将覆盖已存在的数据库：${existing.join("、")}，原有数据无法恢复。\n` : "";
  const list = sets.map((item, index) => `  ${index + 1}. ${item.database}${item.exists ? "（已存在）" : ""}`).join("\n");
  return confirm(
    `将通过 ${plan.server} 还原 ${sets.length} 个数据库：\n\n${list}\n\n` +
    `数据目录：${plan.data_dir}\n日志目录：${plan.log_dir}\n` +
    `备份时间：${plan.backup_start || "未知"}\n${overwrite}\n确定要还原吗？`
  );
}

function confirmPgPlan(plan, archive, path) {
  const fileName = String(path || "").split(/[\\/]/).pop();
  return confirm(
    `将连接 ${plan.host}:${plan.port}（PostgreSQL ${plan.server_version || "未知"}），用户 ${plan.user}。\n\n` +
    `1. 创建数据库 ${plan.database}\n` +
    `2. pg_restore 导入：${fileName}\n` +
    `   （来源 ${archive.source_db || "未知"}，PostgreSQL ${archive.source_version || "未知"}，${archive.size_mb ?? "未知"} MB）\n\n` +
    "确定要还原吗？"
  );
}

function summarizeOutcome(result) {
  const sqlSets = result.databases && result.databases.length ? result.databases : null;
  if (sqlSets) {
    const names = result.restored_databases || sqlSets.map((item) => item.database);
    const lines = [`已还原数据库（${names.length} 个）：${names.join("、")}`];
    if (result.server_version) lines.push(`服务器版本：${result.server_version}`);
    if (result.server) lines.push(`实例：${result.server}`);
    sqlSets.forEach((item) => {
      const state = typeof item.state === "string" ? item.state : (item.state?.state_desc || "未知");
      lines.push(`  ${item.database}：${state}${item.recorded === false ? "（记录未写入）" : ""}`);
    });
    (result.warnings || []).forEach((warning) => lines.push(`提示：${warning}`));
    if (result.statement) lines.push("", result.statement);
    return lines.join("\n");
  }
  const lines = [
    `目标库：${result.database || "未知"}`,
    `已执行：${result.executed ? "是" : "否"}`,
    `目标库已存在：${result.exists ? "是" : "否"}`,
  ];
  if (result.server_version) lines.push(`服务器版本：${result.server_version}`);
  if (result.server) lines.push(`实例：${result.server}`);
  if (result.verified === false) lines.push(`结果核对：未完成（${result.verify_error || "原因未知"}）`);
  if (result.state) lines.push(`状态：${typeof result.state === "string" ? result.state : (result.state.state_desc || result.state)}`);
  (result.warnings || []).forEach((warning) => lines.push(`提示：${warning}`));
  if (result.statement) lines.push("", result.statement);
  return lines.join("\n");
}

function markCancelled() {
  $("status").textContent = "已取消";
}

async function executeFlow() {
  if (state.running || !state.path) return;
  if (!state.action) {
    alert("不支持的文件格式");
    return;
  }
  state.running = true;
  $("status").textContent = "处理中";
  render();
  try {
    if (state.paths.length >= 2) await executeBatch();
    else if (state.action === "inspect") await flowBak(state.path);
    else if (state.action === "ba") await flowBa();
    else if (state.action === "tar") await flowTar();
    else if (state.action === "xml") await flowXml();
    else if (state.action === "dump") await flowDump();
  } catch (error) {
    const message = errorText(error);
    $("result").textContent = message;
    $("extra").innerHTML = "";
    $("status").textContent = "失败";
    alert(`处理失败：\n${message}`);
    return;
  } finally {
    state.running = false;
    render();
  }
  const status = $("status").textContent;
  if (status !== "失败" && status !== "部分失败" && status !== "已取消") $("status").textContent = "完成";
}

async function executeBatch() {
  const paths = state.paths.slice();
  if (state.action === "inspect") return flowBakBatch(paths);
  if (state.action === "dump") return flowDumpBatch(paths);
  return batchFiles(state.action, paths);
}

async function batchFiles(type, paths) {
  const label = ACTION_LABELS[type] || type;
  const out = (type === "tar" || type === "ba") ? (state.out || null) : null;
  const raw = await invoke("run_batch", { batchType: type, paths, out });
  const value = JSON.parse(raw);
  if (value.ok === false && value.error && !value.results) {
    throw new Error(value.error.message);
  }
  const results = value.results || [];
  const total = value.total ?? paths.length;
  const succeeded = value.succeeded ?? results.filter((item) => item.ok).length;
  const failed = value.failed ?? (total - succeeded);
  const lines = [`批量${label}完成：共 ${total} 个，成功 ${succeeded}，失败 ${failed}`];
  if (type === "xml") {
    (value.folders || []).forEach((folder) => {
      (folder.logs || []).forEach((line) => lines.push(line));
    });
  }
  $("extra").innerHTML = "";
  const failLines = [];
  results.forEach((res, index) => {
    const path = res.path || paths[index] || "";
    const name = fileName(path);
    const result = res.result || {};
    if (res.ok) {
      if (type === "xml") {
        const splitFiles = result.split_files || [];
        if (splitFiles.length) lines.push(`✓ ${name}：已拆分为 ${splitFiles.length} 个子文件 → ${result.split_folder}`);
        else if (result.split_folder) lines.push(`✓ ${name}：${result.split_folder}（未生成子文件，详见日志）`);
        else lines.push(`✓ ${name}：无需拆分`);
      } else if (type === "tar") {
        const dumps = result.dump_files || [];
        lines.push(`✓ ${name} → ${result.output_dir}（找到 ${dumps.length} 个 .dump）`);
        dumps.forEach((dump) => lines.push(`  - ${dump}`));
      } else if (type === "ba") {
        const baks = result.bak_files || [];
        lines.push(`✓ ${name} → ${result.output_dir}（解出 ${baks.length} 个 .bak）`);
        baks.forEach((bak) => lines.push(`  - ${bak}`));
      }
    } else {
      const message = res.error?.message || "未知错误";
      const line = `✗ ${name}：${message}`;
      lines.push(line);
      failLines.push(line);
    }
    const block = document.createElement("pre");
    block.className = "plain";
    const logText = res.ok
      ? (result.logs || []).join("\n")
      : [res.error?.code, res.error?.message].filter(Boolean).join("\n");
    block.textContent = `${name}\n${logText}`;
    $("extra").appendChild(block);
  });
  $("result").textContent = lines.join("\n");
  $("status").textContent = failed > 0 ? "部分失败" : "完成";
  let message = `批量处理完成\n共 ${total} 个：成功 ${succeeded}，失败 ${failed}`;
  if (failed > 0) message += `\n\n失败：\n${failLines.join("\n")}`;
  alert(message);
  if (type === "ba") {
    const { baks, archives } = extractedBaks(results);
    await continueExtractedBaks(baks, archives);
  }
}

// 汇总各 .ba_ 解出的 .bak（多年度备份集会解出多个；同一路径只保留一次）
function extractedBaks(results) {
  const baks = [];
  let archives = 0;
  (results || []).forEach((res) => {
    const files = res && res.ok && res.result ? res.result.bak_files || [] : [];
    if (!files.length) return;
    archives += 1;
    files.forEach((bak) => {
      if (bak && !baks.includes(bak)) baks.push(bak);
    });
  });
  return { baks, archives };
}

// 解出的 .bak 自动接续：解出多个（多年度备份集）时由用户选择是否批量导入数据库
async function continueExtractedBaks(baks, archives) {
  if (!baks.length) return;
  const from = archives > 1 ? `，来自 ${archives} 个 .ba_` : "";
  const proceed = confirm(
    `解压完成\n\n共解出 ${baks.length} 个 .bak${from}。\n\n` +
    "是否接着处理这些 .bak，批量导入数据库？\n\n" +
    "接下来会逐个诊断、读取备份头并生成还原方案，最后由你统一确认后才会执行；若为多年度账套备份，会逐年度还原为对应的数据库（如 UFDATA_003_2015），也可以只勾选其中几个年度。\n" +
    "选择「取消」则到此为止，解压结果已保留在输出目录。"
  );
  if (proceed) await flowBakBatch(baks);
}

async function flowTar() {
  const result = await runCliAction("tar", state.path);
  showLogs(result);
  const dumps = result.dump_files || [];
  const lines = result.logs || [];
  if (dumps.length) {
    lines.push("找到 .dump 文件：");
    dumps.forEach((dump) => lines.push(`  - ${dump}`));
  }
  $("result").textContent = lines.join("\n");
  const entries = Math.max(lines.length - 1, 0);
  alert(`处理完成：共 ${entries} 个日志条目，其中 ${dumps.length} 个 .dump 文件\n输出：${result.output_dir}`);
}

async function flowXml() {
  const result = await runCliAction("xml", state.path);
  showLogs(result);
  const nonUtf8 = (result.non_utf8 || []).length;
  let message = nonUtf8
    ? `发现 ${nonUtf8} 个非 UTF-8 文件，已转换到：\n${result.converted_folder || "未知"}`
    : "全部 XML 文件均为 UTF-8 编码。";
  const splitFiles = result.split_files || [];
  if (splitFiles.length) {
    message += `\n\n已拆分为 ${splitFiles.length} 个子文件：\n${result.split_folder}`;
    if ((result.copied_files || []).length) {
      message += "\n已一并复制：" + result.copied_files.map((item) => String(item).split(/[\\/]/).pop()).join("、");
    }
  } else if (result.split_folder) {
    message += "\n\n拆分未成功，详见日志。";
  }
  alert(`处理完成\n${message}`);
}

async function flowBa() {
  const result = await runCliAction("ba", state.path);
  showLogs(result);
  const baks = result.bak_files || [];
  const lines = [result.logs || [], `BA_ 文件处理完成！解压后的 .bak 在：${result.output_dir}`].flat();
  if (baks.length > 1) {
    lines.push(`解出 ${baks.length} 个 .bak：`);
    baks.forEach((bak) => lines.push(`  - ${bak}`));
  }
  $("result").textContent = lines.join("\n");
  if (baks.length === 1) {
    await flowBak(baks[0]);
    return;
  }
  if (baks.length > 1) {
    await continueExtractedBaks(baks, 1);
    return;
  }
  alert(`已解压并转换 0 个文件\n输出：${result.output_dir}`);
}

async function flowBak(path) {
  const inspected = await runCliAction("inspect", path);
  showInspect(inspected);
  const format = inspected.format || "unknown";
  if (format === "unknown") {
    alert(`不是 SQL Server 备份\n\n${(inspected.hints || [])[0] || "无法识别文件格式"}`);
    $("status").textContent = "失败";
    return;
  }
  const needsQuery = format === "MSSQLBAK" || (format === "MTF" && !inspected.version_code);
  const askHeader = confirm(
    "是否通过 SQL Server 实例读取备份头并生成还原脚本？\n\n" +
    `格式：${format}\nSQL Server 版本：${inspected.version || "未识别"}\n备份类型：${inspected.backup_type || "未知"}\n\n` +
    (needsQuery ? "该备份需要通过实例读取备份头。" : "连接信息使用「SQL Server / PostgreSQL 设置」中的配置。")
  );
  let selection; // 备份集勾选结果：undefined = 还没勾选（多备份集时在还原前补问）；null = 全部还原；数组 = 只还原这些 Position
  if (askHeader) {
    const header = await flowHeader(path);
    if (!header) return;
    const entries = headerSets(header);
    if (entries.length > 1) {
      selection = await chooseBackupSets(entries);
      if (selection === undefined) {
        markCancelled();
        return;
      }
      $("result").textContent = [...headerSummaryLines(header), ...headerScriptLines(header), describeSelection(selection, entries)].join("\n");
    }
  }
  if (!confirm("是否直接还原到数据库服务器？\n\n将先读取备份头生成方案，再由你确认后执行；若为多年度账套备份，会逐年度还原为对应的数据库（如 UFDATA_003_2015）。\n连接信息使用「SQL Server / PostgreSQL 设置」中的配置。")) {
    markCancelled();
    return;
  }
  await flowSqlRestore(path, selection);
}

function headerSets(header) {
  return (header.backup_sets || []).map((set) => ({
    position: set.position,
    database: (set.summary || {}).database,
    backup_type: (set.summary || {}).backup_type,
    backup_start: (set.summary || {}).backup_start,
  }));
}

function headerSummaryLines(result) {
  const summary = result.summary || {};
  const lines = [
    `数据库：${summary.database || "未知"}`,
    `备份类型：${summary.backup_type || "未知"}`,
    `来源服务器：${summary.server || "未知"}`,
    `备份时间：${summary.backup_start || "未知"}`,
    `软件版本：${summary.software || "未知"}`,
    `文件数：${(result.files || []).length}`,
  ];
  const backupCount = result.backup_count || 1;
  if (backupCount > 1) {
    lines.push(`备份集：共 ${backupCount} 个（多年度备份）`);
    (result.backup_sets || []).forEach((item) => {
      const setSummary = item.summary || {};
      lines.push(`  Position ${item.position}：${setSummary.database || "未知"}（${setSummary.backup_start || "时间未知"}）`);
    });
  }
  return lines;
}

function headerScriptLines(result) {
  const lines = [];
  if (result.script) lines.push(`还原脚本已保存：${result.script}`);
  if (result.script_error) lines.push(`还原脚本未能保存：${result.script_error}`);
  return lines;
}

async function fetchHeader(path) {
  try {
    const raw = await invoke("run_header", {
      path,
      server: $("server").value,
      auth: $("auth").value,
      user: $("user").value,
      password: $("password").value,
      dbName: "",
      dataDir: "",
      logDir: "",
      scriptOut: path + ".restore.sql",
    });
    return { ok: true, result: JSON.parse(raw) };
  } catch (error) {
    return { ok: false, error };
  }
}

async function flowHeader(path) {
  $("status").textContent = "读取备份头";
  const response = await fetchHeader(path);
  if (!response.ok) {
    const message = errorText(response.error);
    $("result").textContent = message;
    $("extra").innerHTML = "";
    $("status").textContent = "失败";
    alert(`读取备份头失败：\n${message}`);
    return null;
  }
  const result = response.result;
  $("result").textContent = [...headerSummaryLines(result), ...headerScriptLines(result)].join("\n");
  $("extra").innerHTML = "";
  if (result.script_text) {
    const block = document.createElement("pre");
    block.className = "plain";
    block.textContent = `\n${result.script_text}`;
    $("extra").appendChild(block);
  }
  $("status").textContent = "完成";
  return result;
}

async function sqlRestoreCall(path, replace, yes, positions = null) {
  const raw = await invoke("run_restore", {
    path,
    server: $("server").value,
    auth: $("auth").value,
    user: $("user").value,
    password: $("password").value,
    host: "",
    port: "",
    dbName: "",
    dataDir: "",
    logDir: "",
    pgBin: "",
    replace,
    yes,
    positions,
  });
  return JSON.parse(raw);
}

// positionsOf：selection 为数组（只还原部分备份集）时返回 Position 数组，否则 null（全部还原）
function positionsOf(selection) {
  return Array.isArray(selection) ? selection : null;
}

async function flowSqlRestore(path, selection) {
  let plan = await sqlRestoreCall(path, false, false, positionsOf(selection));
  if (selection === undefined && planSets(plan).length > 1) {
    // 文件里有多个备份集但事先没勾选（例如跳过了读取备份头）：还原前补问一次
    const entries = planSets(plan);
    const chosen = await chooseBackupSets(entries);
    if (chosen === undefined) {
      markCancelled();
      return;
    }
    selection = chosen;
    if (Array.isArray(selection)) plan = await sqlRestoreCall(path, false, false, positionsOf(selection));
  }
  showPlan(plan);
  if (plan.exists) {
    const existing = (plan.databases || []).filter((item) => item.exists).map((item) => item.database);
    const detail = existing.length ? existing.join("、") : (plan.database || "未知");
    const overwrite = confirm(
      `实例上已有数据库：${detail}。\n\n` +
      "继续会用备份覆盖它们，原有数据无法恢复。\n确定覆盖吗？"
    );
    if (!overwrite) {
      markCancelled();
      return;
    }
    plan = await sqlRestoreCall(path, true, false, positionsOf(selection));
    showPlan(plan);
  }
  if (!confirmSqlPlan(plan)) {
    markCancelled();
    return;
  }
  $("status").textContent = "正在还原";
  const outcome = await sqlRestoreCall(path, Boolean(plan.replace), true, positionsOf(selection));
  $("result").textContent = summarizeOutcome(outcome);
  $("extra").innerHTML = "";
  await refreshRestored();
  const names = outcome.restored_databases || (outcome.databases || []).map((item) => item.database).filter(Boolean);
  const list = names.length ? names.join("、") : outcome.database;
  alert(`还原完成\n已还原 ${names.length || 1} 个数据库：${list}\n实例：${outcome.server || plan.server}`);
}

async function pgRestoreCall(path, dbName, replace, yes) {
  const raw = await invoke("run_restore", {
    path,
    server: "",
    auth: "windows",
    user: $("pg-user").value,
    password: $("pg-password").value,
    host: $("pg-host").value,
    port: $("pg-port").value,
    dbName,
    dataDir: "",
    logDir: "",
    pgBin: $("pg-bin").value,
    replace,
    yes,
  });
  return JSON.parse(raw);
}

async function flowDump() {
  $("status").textContent = "读取归档信息";
  const rawInfo = await invoke("run_pg_info", { path: state.path, pgBin: $("pg-bin").value });
  const info = JSON.parse(rawInfo);
  const archive = info.archive || {};
  const lines = [
    `来源数据库：${archive.source_db || "未知"}`,
    `来源 PostgreSQL：${archive.source_version || "未知"}`,
    `归档时间：${archive.created_at || "未知"}`,
    `pg_dump 版本：${archive.dump_version || "未知"}`,
    `TOC 条目：${archive.toc_entries ?? "未知"}`,
    `格式：${archive.format || "未知"}（${archive.compression || "未知"}）`,
    `大小：${archive.size_mb ?? "未知"} MB`,
  ];
  $("result").textContent = lines.join("\n");
  $("extra").innerHTML = "";
  if (!confirm(
    "是否直接还原到 PostgreSQL 数据库？\n\n" +
    `来源：${archive.source_db || "未知"}（PostgreSQL ${archive.source_version || "未知"}）\n` +
    "连接信息使用「SQL Server / PostgreSQL 设置」中的 PostgreSQL 配置。"
  )) {
    const host = $("pg-host").value.trim() || "localhost";
    const port = $("pg-port").value.trim() || "5432";
    const user = $("pg-user").value.trim() || "postgres";
    $("result").textContent = lines.join("\n") + `\n\n未选择直接还原。手动还原可执行（目标库需先建好）：\n\npg_restore -h ${host} -p ${port} -U ${user} -d <目标库> --no-owner --no-privileges "${state.path}"`;
    markCancelled();
    alert("PostgreSQL dump\n\n未选择直接还原。如需直接还原，重新执行并在提示中选择「确定」。");
    return;
  }
  const input = prompt("目标数据库名（留空使用归档中的库名）：", archive.source_db || "");
  if (input === null) {
    markCancelled();
    return;
  }
  const dbName = input.trim();
  let plan = await pgRestoreCall(state.path, dbName, false, false);
  showPlan(plan);
  if (plan.exists) {
    const overwrite = confirm(
      `服务器上已有数据库 ${plan.database}。\n\n` +
      "继续会先把备份还原成一个临时库，核对成功后才删除这个已有的库（会断开连接到它的会话）并改名顶替；还原中途失败时原库保持不变。替换完成后原有数据无法恢复。\n确定覆盖吗？"
    );
    if (!overwrite) {
      markCancelled();
      return;
    }
    plan = await pgRestoreCall(state.path, dbName, true, false);
    showPlan(plan);
  }
  if (!confirmPgPlan(plan, archive, state.path)) {
    markCancelled();
    return;
  }
  $("status").textContent = "正在还原";
  const outcome = await pgRestoreCall(state.path, dbName, Boolean(plan.replace), true);
  $("result").textContent = summarizeOutcome(outcome);
  $("extra").innerHTML = "";
  if (outcome.recorded) await refreshRestored();
  if (outcome.verified === false) {
    // 后端 ok:true 但核对没做成（例如核对时连接断了）：不能报"还原完成"，如实说清楚数据在哪
    const where = outcome.staged ? `\n新数据在临时库 ${outcome.staged} 里，原来的同名库没有改动。` : "";
    alert(`pg_restore 已结束，但结果没有核对完\n数据库 ${outcome.database} 已还原到 ${plan.host}:${plan.port}。${where}\n\n核对没有完成的原因：${outcome.verify_error || "未知"}\n请检查数据库和还原日志后再决定是否可用。`);
  } else {
    alert(`还原完成\n数据库 ${outcome.database} 已还原到 ${plan.host}:${plan.port}。`);
  }
}

async function flowBakBatch(paths) {
  const list = (paths || []).slice();
  const total = list.length;
  const lines = [];
  const flush = () => { $("result").textContent = lines.join("\n"); };
  $("extra").innerHTML = "";
  const items = [];
  for (let index = 0; index < total; index++) {
    const path = list[index];
    const item = { path, name: fileName(path), error: "", plan: null, planError: "", conflicts: [], positions: null };
    $("status").textContent = `诊断 ${index + 1}/${total}`;
    try {
      const inspected = await runCliAction("inspect", path);
      const format = inspected.format || "unknown";
      if (format === "unknown") {
        item.error = `不是 SQL Server 备份：${(inspected.hints || [])[0] || "无法识别文件格式"}`;
      } else {
        item.inspected = inspected;
      }
    } catch (error) {
      item.error = errorText(error);
    }
    if (item.error) lines.push(`✗ ${item.name}：${item.error}`);
    else lines.push(`${item.name}：${item.inspected.format}，${item.inspected.version || "版本未识别"}，${item.inspected.backup_type || "未知类型"}`);
    items.push(item);
    flush();
  }
  const valid = items.filter((item) => !item.error);
  if (!valid.length) {
    $("status").textContent = "失败";
    alert(`批量诊断完成：${total} 个文件都无法识别为 SQL Server 备份，详见结果区。`);
    return;
  }
  if (confirm(
    `是否通过 SQL Server 实例读取这 ${valid.length} 个备份的备份头并生成还原脚本？\n\n` +
    "连接信息使用「SQL Server / PostgreSQL 设置」中的配置。"
  )) {
    for (let index = 0; index < valid.length; index++) {
      const item = valid[index];
      $("status").textContent = `读取备份头 ${index + 1}/${valid.length}`;
      const header = await fetchHeader(item.path);
      if (header.ok) {
        const headerLines = headerSummaryLines(header.result);
        lines.push(`${item.name}：${headerLines[0]}`);
        headerLines.slice(1).forEach((line) => lines.push(`  ${line}`));
      } else {
        lines.push(`✗ ${item.name}：读取备份头失败：${errorText(header.error)}`);
      }
      flush();
    }
  }
  if (!confirm(
    `是否将这 ${valid.length} 个备份还原到数据库服务器？\n\n` +
    "下一步先连接实例为每个备份生成还原方案（只读，不改动任何数据库），再由你统一确认后才会执行；若为多年度账套备份，会逐年度还原为对应的数据库（如 UFDATA_003_2015），也可以只勾选其中几个年度。\n" +
    "连接信息使用「SQL Server / PostgreSQL 设置」中的配置。"
  )) {
    markCancelled();
    return;
  }
  for (let index = 0; index < valid.length; index++) {
    const item = valid[index];
    $("status").textContent = `生成方案 ${index + 1}/${valid.length}`;
    try {
      item.plan = await sqlRestoreCall(item.path, false, false);
    } catch (error) {
      item.plan = null;
      item.planError = errorText(error);
    }
  }
  // 含多个备份集的备份（多年度账套）：弹出复选框，只还原用户勾选的备份集
  const multi = valid.filter((item) => item.plan && !item.planError && planSets(item.plan).length > 1);
  if (multi.length) {
    const chosen = await pickBackupSets(multi.map((item) => ({
      title: `${item.name}（共 ${planSets(item.plan).length} 个备份集）`,
      sets: planSets(item.plan),
    })));
    if (!chosen) {
      markCancelled();
      return;
    }
    for (let index = 0; index < multi.length; index++) {
      const item = multi[index];
      const entries = planSets(item.plan);
      item.positions = chosen[index].length < entries.length ? chosen[index] : null;
      if (item.positions) {
        $("status").textContent = `生成方案 ${index + 1}/${multi.length}`;
        try {
          item.plan = await sqlRestoreCall(item.path, false, false, item.positions);
        } catch (error) {
          item.plan = null;
          item.planError = errorText(error);
        }
      }
      if (!item.planError) lines.push(`${item.name}：${describeSelection(item.positions, entries)}`);
    }
    flush();
  }
  const owners = new Map();
  valid.forEach((item) => {
    if (item.planError || !item.plan) return;
    planSets(item.plan).forEach((set) => {
      const key = String(set.database || "").toLowerCase();
      if (!key) return;
      const owner = owners.get(key);
      if (owner && owner !== item) item.conflicts.push(`${set.database}（与 ${owner.name} 重复）`);
      else if (!owner) owners.set(key, item);
    });
  });
  valid.forEach((item) => {
    if (item.planError) {
      lines.push(`✗ ${item.name}：生成方案失败：${item.planError}`);
    } else if (item.conflicts.length) {
      lines.push(`! ${item.name}：目标库重复，已跳过：${item.conflicts.join("、")}`);
    } else {
      lines.push(`${item.name}（实例 ${item.plan.server}）：`);
      planSets(item.plan).forEach((set) => {
        const position = set.position != null ? `（Position ${set.position}）` : "";
        lines.push(`  → ${set.database}${position}${set.exists ? "（已存在，将覆盖）" : "（不存在）"}`);
      });
    }
  });
  flush();
  const ready = valid.filter((item) => item.plan && !item.planError && !item.conflicts.length);
  if (!ready.length) {
    $("status").textContent = "失败";
    alert("没有可还原的备份，详见结果区。");
    return;
  }
  const existing = [];
  ready.forEach((item) => {
    planSets(item.plan).forEach((set) => {
      if (set.exists) existing.push(`  • ${set.database}（来自 ${item.name}）`);
    });
  });
  if (existing.length) {
    if (!confirm(
      `以下 ${existing.length} 个目标库在实例上已存在：\n\n` +
      `${existing.join("\n")}\n\n` +
      "继续会用备份覆盖它们，原有数据无法恢复。\n确定全部覆盖吗？选择「取消」则不还原任何数据库。"
    )) {
      markCancelled();
      return;
    }
  }
  const servers = [];
  ready.forEach((item) => {
    if (item.plan.server && !servers.includes(item.plan.server)) servers.push(item.plan.server);
  });
  const dbTotal = ready.reduce((sum, item) => sum + planSets(item.plan).length, 0);
  const detail = ready.map((item, index) => {
    const sets = planSets(item.plan)
      .map((set) => `${set.database}${set.exists ? "（已存在，将覆盖）" : "（不存在）"}`)
      .join("、");
    return `${index + 1}. ${item.name} → ${sets}`;
  }).join("\n");
  if (!confirm(
    `将通过 ${servers.join("、")} 还原 ${ready.length} 个备份，共 ${dbTotal} 个数据库：\n\n` +
    `${detail}\n\n确定要还原吗？`
  )) {
    markCancelled();
    return;
  }
  let okCount = 0;
  let failCount = 0;
  for (let index = 0; index < ready.length; index++) {
    const item = ready[index];
    $("status").textContent = `正在还原 ${index + 1}/${ready.length}`;
    const replace = planSets(item.plan).some((set) => set.exists);
    try {
      const outcome = await sqlRestoreCall(item.path, replace, true, item.positions);
      okCount++;
      const sets = outcome.databases || [];
      const names = outcome.restored_databases || sets.map((set) => set.database).filter(Boolean);
      lines.push(`✓ ${item.name}：已还原 ${names.join("、")}`);
      sets.forEach((set) => {
        const stateText = typeof set.state === "string" ? set.state : (set.state?.state_desc || "未知");
        lines.push(`  ${set.database}：${stateText}`);
      });
    } catch (error) {
      failCount++;
      lines.push(`✗ ${item.name}：${errorText(error)}`);
    }
    flush();
  }
  await refreshRestored();
  const skipped = total - ready.length;
  $("status").textContent = failCount > 0 ? "部分失败" : "完成";
  alert(`批量还原完成\n成功 ${okCount} 个备份，失败 ${failCount} 个，跳过 ${skipped} 个（非备份文件、目标库重复或方案失败）。\n详见结果区。`);
}

async function flowDumpBatch(paths) {
  const list = (paths || []).slice();
  const total = list.length;
  const lines = [];
  const flush = () => { $("result").textContent = lines.join("\n"); };
  $("extra").innerHTML = "";
  const items = [];
  for (let index = 0; index < total; index++) {
    const path = list[index];
    const item = { path, name: fileName(path), error: "", archive: {}, plan: null, planError: "", conflicts: [] };
    $("status").textContent = `读取归档信息 ${index + 1}/${total}`;
    try {
      const rawInfo = await invoke("run_pg_info", { path, pgBin: $("pg-bin").value });
      const info = JSON.parse(rawInfo);
      item.archive = info.archive || {};
      lines.push(`${item.name}：${item.archive.source_db || "未知"}（PostgreSQL ${item.archive.source_version || "未知"}，${item.archive.size_mb ?? "未知"} MB）`);
    } catch (error) {
      item.error = errorText(error);
      lines.push(`✗ ${item.name}：${item.error}`);
    }
    items.push(item);
    flush();
  }
  const valid = items.filter((item) => !item.error);
  if (!valid.length) {
    $("status").textContent = "失败";
    alert(`批量诊断完成：${total} 个文件都无法读取为 PostgreSQL 归档，详见结果区。`);
    return;
  }
  if (!confirm(
    `是否将这 ${valid.length} 个归档直接还原到 PostgreSQL？\n\n` +
    "目标库使用各归档中的库名；连接信息使用「SQL Server / PostgreSQL 设置」中的 PostgreSQL 配置。"
  )) {
    const host = $("pg-host").value.trim() || "localhost";
    const port = $("pg-port").value.trim() || "5432";
    const user = $("pg-user").value.trim() || "postgres";
    valid.forEach((item) => {
      lines.push(`未选择直接还原。手动还原可执行（目标库需先建好）：\n\npg_restore -h ${host} -p ${port} -U ${user} -d <目标库> --no-owner --no-privileges "${item.path}"`);
    });
    flush();
    markCancelled();
    alert("未选择直接还原。如需直接还原，重新执行并在提示中选择「确定」。");
    return;
  }
  valid.forEach((item) => {
    const fallback = item.name.replace(/\.[^.]+$/, "");
    item.dbName = String(item.archive.source_db || "").trim() || fallback;
  });
  const owners = new Map();
  valid.forEach((item) => {
    const key = item.dbName.toLowerCase();
    const owner = owners.get(key);
    if (owner) item.conflicts.push(`${item.dbName}（与 ${owner.name} 重复）`);
    else owners.set(key, item);
  });
  const pending = valid.filter((item) => !item.conflicts.length);
  for (let index = 0; index < pending.length; index++) {
    const item = pending[index];
    $("status").textContent = `生成方案 ${index + 1}/${pending.length}`;
    try {
      item.plan = await pgRestoreCall(item.path, item.dbName, false, false);
    } catch (error) {
      item.plan = null;
      item.planError = errorText(error);
    }
  }
  valid.forEach((item) => {
    if (item.conflicts.length) {
      lines.push(`! ${item.name}：目标库重复，已跳过：${item.conflicts.join("、")}`);
    } else if (item.planError) {
      lines.push(`✗ ${item.name}：生成方案失败：${item.planError}`);
    } else {
      const plan = item.plan;
      lines.push(`${item.name} → ${plan.database}${plan.exists ? "（已存在，将覆盖）" : "（不存在）"}（${plan.host}:${plan.port}）`);
    }
  });
  flush();
  const ready = valid.filter((item) => item.plan && !item.planError && !item.conflicts.length);
  if (!ready.length) {
    $("status").textContent = "失败";
    alert("没有可还原的归档，详见结果区。");
    return;
  }
  const existing = ready.filter((item) => item.plan.exists)
    .map((item) => `  • ${item.plan.database}（来自 ${item.name}）`);
  if (existing.length) {
    if (!confirm(
      `以下 ${existing.length} 个目标库在服务器上已存在：\n\n` +
      `${existing.join("\n")}\n\n` +
      "继续会覆盖这些已有的库：先把备份还原成临时库，核对成功后再替换旧库；替换完成后原有数据无法恢复。\n确定全部覆盖吗？选择「取消」则不还原任何数据库。"
    )) {
      markCancelled();
      return;
    }
  }
  const first = ready[0].plan;
  const detail = ready.map((item, index) =>
    `${index + 1}. ${item.name} → ${item.plan.database}${item.plan.exists ? "（已存在，将覆盖）" : "（不存在）"}`
  ).join("\n");
  if (!confirm(
    `将连接 ${first.host}:${first.port}（PostgreSQL ${first.server_version || "未知"}），用户 ${first.user}。\n\n` +
    `将创建或覆盖以下 ${ready.length} 个数据库：\n\n${detail}\n\n确定要还原吗？`
  )) {
    markCancelled();
    return;
  }
  let okCount = 0;
  let failCount = 0;
  let recorded = false;
  for (let index = 0; index < ready.length; index++) {
    const item = ready[index];
    $("status").textContent = `正在还原 ${index + 1}/${ready.length}`;
    try {
      const outcome = await pgRestoreCall(item.path, item.dbName, Boolean(item.plan.exists), true);
      okCount++;
      if (outcome.recorded) recorded = true;
      lines.push(`✓ ${item.name}：数据库 ${outcome.database} 已还原${outcome.verified === false ? "（pg_restore 已结束，但结果没有核对完，详见日志）" : ""}`);
    } catch (error) {
      failCount++;
      lines.push(`✗ ${item.name}：${errorText(error)}`);
    }
    flush();
  }
  if (recorded) await refreshRestored();
  const skipped = total - ready.length;
  $("status").textContent = failCount > 0 ? "部分失败" : "完成";
  alert(`批量还原完成\n成功 ${okCount} 个归档，失败 ${failCount} 个，跳过 ${skipped} 个（无法识别、目标库重复或方案失败）。\n详见结果区。`);
}

function collectSettings() {
  // 密码只在勾选「记住密码」时交给主程序；主程序用当前 Windows 账号加密后才写入设置文件。
  const rememberPassword = $("remember-password").checked;
  const rememberPgPassword = $("remember-pg-password").checked;
  return {
    server: $("server").value.trim(),
    auth: $("auth").value,
    user: $("user").value.trim(),
    remember_password: rememberPassword,
    password: rememberPassword ? $("password").value : "",
    pg_host: $("pg-host").value.trim(),
    pg_port: $("pg-port").value.trim(),
    pg_user: $("pg-user").value.trim(),
    remember_pg_password: rememberPgPassword,
    pg_password: rememberPgPassword ? $("pg-password").value : "",
    pg_bin: $("pg-bin").value.trim(),
  };
}

let saveTimer = null;
function saveSettings() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    try {
      await invoke("save_settings", { settings: JSON.stringify(collectSettings()) });
    } catch (error) {
      alert(`保存设置失败：${errorText(error)}`);
    }
  }, 250);
}

async function loadSettings() {
  try {
    const raw = await invoke("load_settings");
    const value = JSON.parse(raw || "{}");
    if (value.server) $("server").value = value.server;
    if (value.auth === "sql" || value.auth === "windows") $("auth").value = value.auth;
    if (value.user) $("user").value = value.user;
    if (value.pg_host) $("pg-host").value = value.pg_host;
    if (value.pg_port) $("pg-port").value = value.pg_port;
    if (value.pg_user) $("pg-user").value = value.pg_user;
    if (value.pg_bin) $("pg-bin").value = value.pg_bin;
    // 勾选过「记住密码」且主程序解密成功时才有 password / pg_password；解不开（换了电脑或 Windows 账号）则留空，重新输入即可。
    $("remember-password").checked = value.remember_password === true;
    $("remember-pg-password").checked = value.remember_pg_password === true;
    if (typeof value.password === "string") $("password").value = value.password;
    if (typeof value.pg_password === "string") $("pg-password").value = value.pg_password;
  } catch (error) {
    // 读取失败时使用页面默认值
  }
}

function updateRecordToolbar() {
  const all = $("restored-all");
  if (!all) return;
  const total = state.restored.length;
  const selected = state.restored.filter((record) => state.selected.has(recordKey(record))).length;
  all.disabled = total === 0 || state.running;
  all.checked = total > 0 && selected === total;
  $("record-count").textContent = total ? `共 ${total} 条，已选 ${selected} 条` : "";
  const disabled = selected === 0 || state.running;
  $("restored-check").disabled = disabled;
  $("restored-drop").disabled = disabled;
  $("restored-forget").disabled = disabled;
  $("restored-refresh").disabled = state.running;
}

function renderRestored() {
  const container = $("restored-list");
  container.innerHTML = "";
  if (!state.restored.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "暂无还原记录";
    container.appendChild(empty);
    updateRecordToolbar();
    return;
  }
  state.restored.forEach((record) => {
    const key = recordKey(record);
    const item = document.createElement("label");
    item.className = "record-item";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = state.selected.has(key);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) state.selected.add(key);
      else state.selected.delete(key);
      updateRecordToolbar();
    });
    const body = document.createElement("div");
    body.className = "record-main";
    const title = document.createElement("div");
    title.textContent = `${engineLabel(record.engine)} | ${record.server} | ${record.database}`;
    const sub = document.createElement("div");
    sub.className = "record-sub";
    const parts = [];
    if (record.restored_at) parts.push(record.restored_at);
    if (record.source) parts.push(record.source);
    const check = state.checks.get(key);
    if (check) parts.push(check);
    sub.textContent = parts.join(" | ");
    body.append(title, sub);
    item.append(checkbox, body);
    container.appendChild(item);
  });
  updateRecordToolbar();
}

function selectedRecords() {
  return state.restored.filter((record) => state.selected.has(recordKey(record)));
}

async function refreshRestored() {
  try {
    const raw = await invoke("restored_list");
    const result = JSON.parse(raw);
    state.restored = result.records || [];
    const validKeys = new Set(state.restored.map(recordKey));
    [...state.selected].forEach((key) => { if (!validKeys.has(key)) state.selected.delete(key); });
    [...state.checks.keys()].forEach((key) => { if (!validKeys.has(key)) state.checks.delete(key); });
    renderRestored();
  } catch (error) {
    $("status").textContent = "读取记录失败";
  }
}

async function invokeRestored(params) {
  try {
    const raw = await invoke("restored_action", params);
    return JSON.parse(raw);
  } catch (error) {
    const text = String(error);
    try {
      const value = JSON.parse(text);
      return { ok: false, message: value.error?.message || value.message || text };
    } catch {
      return { ok: false, message: text };
    }
  }
}

function identityText(value) {
  return value === true ? "是" : value === false ? "否" : "无法核对";
}

async function restoredBatch(action) {
  if (state.running) return;
  const records = selectedRecords();
  if (!records.length) {
    alert("请先勾选要处理的还原记录。");
    return;
  }
  if (action === "drop") {
    const names = records.map((record) => `  • ${record.database}（${engineLabel(record.engine)} ${record.server}）`).join("\n");
    if (!confirm(
      `将从服务器删除以下 ${records.length} 个数据库。\n数据库及其数据文件会被一并删除，无法恢复：\n\n${names}\n\n` +
      "清理期间请勿让其它程序删除并重建同名数据库。\n确定删除吗？"
    )) return;
  }
  if (action === "forget") {
    const names = records.map((record) => `  • ${record.database}`).join("\n");
    if (!confirm(`只把以下 ${records.length} 条还原记录从列表里去掉，不连接服务器、不删除任何数据库：\n\n${names}\n\n确定移除吗？`)) return;
  }
  state.running = true;
  $("status").textContent = action === "check" ? "检查中" : action === "drop" ? "清理中" : "移除记录";
  render();
  const lines = [];
  let failed = 0;
  try {
    for (const record of records) {
      const isSql = record.engine === "sqlserver";
      const params = {
        action,
        engine: record.engine,
        server: record.server,
        database: record.database,
        auth: isSql ? $("auth").value : "windows",
        user: isSql ? $("user").value : $("pg-user").value,
        password: isSql ? $("password").value : $("pg-password").value,
        pgBin: $("pg-bin").value,
        force: false,
        yes: action === "drop",
      };
      let result = await invokeRestored(params);
      if (action === "drop" && !result.ok && result.code === "DB_IN_USE") {
        const ok = confirm(
          `数据库 ${record.database} 正被 ${result.connections ?? "若干"} 个连接使用，没有删除。\n\n` +
          "断开这些连接并继续删除吗？连接里正在执行的操作会被回滚。"
        );
        if (ok) {
          params.force = true;
          result = await invokeRestored(params);
        } else {
          lines.push(`${record.database}：正在使用，已跳过`);
          continue;
        }
      }
      if (action === "check") {
        if (result.record) {
          const item = result.record;
          const summary = `存在：${item.exists ? "是" : "否"} | 状态：${item.state || "未知"} | 连接数：${item.connections ?? "未知"} | 身份匹配：${identityText(item.identity_ok)}`;
          state.checks.set(recordKey(record), summary);
          lines.push(`${record.database}：${summary}`);
        } else {
          failed++;
          lines.push(`${record.database}：${result.message || "检查失败"}`);
        }
      } else {
        if (!result.ok) failed++;
        lines.push(`${record.database}：${result.message || (result.dropped ? "已删除" : "完成")}`);
      }
    }
  } finally {
    state.running = false;
    $("result").textContent = lines.join("\n") || "完成";
    $("extra").innerHTML = "";
    $("status").textContent = failed ? "部分失败" : "完成";
    render();
    await refreshRestored();
    if (failed) alert(`处理完成，但有 ${failed} 条失败，详见结果区。`);
  }
}

async function handleIncomingFiles(rawPaths) {
  if (state.running) {
    alert("正在处理文件，请稍候再试。");
    return;
  }
  const paths = await invoke("expand_input_paths", { paths: rawPaths });
  if (!paths || !paths.length) {
    alert("没有找到受支持的文件（.bak / .tar / .tar.gz / .tgz / .ba_ / .xml / .dump）。");
    return;
  }
  activateTab("files");
  const result = setInputFiles(paths);
  const notice = ignoredNotice(result);
  if (notice) alert(notice);
  if (!state.action) {
    $("result").textContent = "不支持的文件格式";
    $("status").textContent = "失败";
    alert("不支持的文件格式");
    return;
  }
  if (state.paths.length >= 2) {
    $("result").textContent = `已加入 ${state.paths.length} 个文件，点击「执行」开始批量处理。`;
    $("status").textContent = "待执行";
    return;
  }
  await executeFlow();
}

function listenDragDrop() {
  const eventApi = window.__TAURI__?.event;
  if (!eventApi?.listen) return;
  for (const name of ["tauri://drag-drop", "tauri://file-drop"]) {
    eventApi.listen(name, (event) => {
      const payload = event?.payload;
      const paths = Array.isArray(payload) ? payload : (payload?.paths || []);
      if (paths.length) handleIncomingFiles(paths);
    }).catch(() => {});
  }
}

$("pick-input").addEventListener("click", pickFiles);
$("pick-folder").addEventListener("click", pickFolderFiles);
$("clear-input").addEventListener("click", () => setInputFiles([]));
$("pick-output").addEventListener("click", pickOutput);
document.querySelectorAll(".tab-btn").forEach((button) => {
  button.addEventListener("click", () => activateTab(button.dataset.tab));
});
$("run").addEventListener("click", executeFlow);
$("restored-refresh").addEventListener("click", refreshRestored);
$("restored-check").addEventListener("click", () => restoredBatch("check"));
$("restored-drop").addEventListener("click", () => restoredBatch("drop"));
$("restored-forget").addEventListener("click", () => restoredBatch("forget"));
$("restored-all").addEventListener("change", () => {
  if ($("restored-all").checked) {
    state.restored.forEach((record) => state.selected.add(recordKey(record)));
  } else {
    state.selected.clear();
  }
  renderRestored();
});
SETTING_IDS.forEach((id) => $(id).addEventListener("change", saveSettings));
listenDragDrop();
invoke("app_version").then((version) => {
  $("app-version").textContent = `v${version}`;
}).catch(() => {});
renderRestored();
loadSettings().then(async () => {
  await refreshRestored();
  try {
    const files = await invoke("initial_files");
    if (Array.isArray(files) && files.length) await handleIncomingFiles(files);
  } catch (error) {
    // 没有启动文件参数
  }
});
render();

if (typeof module !== "undefined" && module.exports) {
  module.exports = { state, detect, buildBatch, setInputFiles, handleIncomingFiles, executeFlow, batchFiles, flowBakBatch, flowDumpBatch };
}
