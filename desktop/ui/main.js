const invoke = window.__TAURI__.core.invoke;
const $ = (id) => document.getElementById(id);
const state = { path: "", action: "", out: "", running: false, restored: [], selected: new Set(), checks: new Map() };

const SETTING_IDS = ["server", "auth", "user", "pg-host", "pg-port", "pg-user", "pg-bin"];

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

function render() {
  const labels = { inspect: "BAK 诊断", tar: "TAR 解包", ba: "BA_ 解压", xml: "XML 检查/拆分", dump: "PostgreSQL 归档还原" };
  $("input").value = state.path;
  $("output").value = state.out;
  $("action").textContent = state.action ? `操作：${labels[state.action] || state.action}` : "未选择文件";
  $("output").disabled = !(state.action === "tar" || state.action === "ba");
  $("pick-output").disabled = !(state.action === "tar" || state.action === "ba");
  $("run").disabled = state.running || !state.path || !state.action;
  updateRecordToolbar();
}

function setInputFile(path) {
  state.path = path;
  state.action = detect(path);
  state.out = "";
  $("result").textContent = "等待执行…";
  $("extra").innerHTML = "";
  $("status").textContent = "就绪";
  render();
}

async function pickFile() {
  const path = await invoke("pick_file");
  if (!path) return;
  setInputFile(path);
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

function showPlan(plan) {
  const sets = plan.databases && plan.databases.length ? plan.databases : [{
    database: plan.database,
    position: null,
    exists: plan.exists,
    files: plan.files || [],
    statement: plan.statement,
  }];
  const lines = [`备份集：${sets.length} 个`];
  if (plan.server) lines.push(`实例：${plan.server}`);
  if (plan.host) lines.push(`服务端：${plan.host}:${plan.port ?? ""}`);
  if (plan.server_version) lines.push(`服务器版本：${plan.server_version}`);
  if (plan.backup_type) lines.push(`备份类型：${plan.backup_type}`);
  if (plan.data_dir) lines.push(`数据目录：${plan.data_dir}`);
  if (plan.log_dir) lines.push(`日志目录：${plan.log_dir}`);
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
  if (result.state) lines.push(`状态：${typeof result.state === "string" ? result.state : (result.state.state_desc || result.state)}`);
  (result.warnings || []).forEach((warning) => lines.push(`提示：${warning}`));
  if (result.statement) lines.push("", result.statement);
  return lines.join("\n");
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
    if (state.action === "inspect") await flowBak(state.path);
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
  if ($("status").textContent !== "失败") $("status").textContent = "完成";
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
  $("result").textContent = [result.logs || [], `BA_ 文件处理完成！解压后的 .bak 在：${result.output_dir}`].flat().join("\n");
  if (baks.length === 1) {
    await flowBak(baks[0]);
    return;
  }
  if (baks.length > 1) {
    alert(`已解压并转换 ${baks.length} 个文件\n输出：${result.output_dir}\n\n解出了 ${baks.length} 个 .bak，无法判断要还原哪一个：请把要还原的那个 .bak 作为输入文件重新处理。`);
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
    return;
  }
  const needsQuery = format === "MSSQLBAK" || (format === "MTF" && !inspected.version_code);
  const askHeader = confirm(
    "是否通过 SQL Server 实例读取备份头并生成还原脚本？\n\n" +
    `格式：${format}\nSQL Server 版本：${inspected.version || "未识别"}\n备份类型：${inspected.backup_type || "未知"}\n\n` +
    (needsQuery ? "该备份需要通过实例读取备份头。" : "连接信息使用「SQL Server / PostgreSQL 设置」中的配置。")
  );
  if (askHeader) {
    const header = await flowHeader(path);
    if (!header) return;
  }
  if (!confirm("是否直接还原到数据库服务器？\n\n将先读取备份头生成方案，再由你确认后执行；若为多年度账套备份，会逐年度还原为对应的数据库（如 UFDATA_003_2015）。\n连接信息使用「SQL Server / PostgreSQL 设置」中的配置。")) return;
  await flowSqlRestore(path);
}

async function flowHeader(path) {
  $("status").textContent = "读取备份头";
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
    });
    const result = JSON.parse(raw);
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
    $("result").textContent = lines.join("\n");
    $("extra").innerHTML = "";
    if (result.script_text) {
      const block = document.createElement("pre");
      block.className = "plain";
      block.textContent = `\n${result.script_text}`;
      $("extra").appendChild(block);
    }
    $("status").textContent = "完成";
    return result;
  } catch (error) {
    const message = errorText(error);
    $("result").textContent = message;
    $("extra").innerHTML = "";
    $("status").textContent = "失败";
    alert(`读取备份头失败：\n${message}`);
    return null;
  }
}

async function sqlRestoreCall(path, replace, yes) {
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
  });
  return JSON.parse(raw);
}

async function flowSqlRestore(path) {
  let plan = await sqlRestoreCall(path, false, false);
  showPlan(plan);
  if (plan.exists) {
    const existing = (plan.databases || []).filter((item) => item.exists).map((item) => item.database);
    const detail = existing.length ? existing.join("、") : (plan.database || "未知");
    const overwrite = confirm(
      `实例上已有数据库：${detail}。\n\n` +
      "继续会用备份覆盖它们，原有数据无法恢复。\n确定覆盖吗？"
    );
    if (!overwrite) return;
    plan = await sqlRestoreCall(path, true, false);
    showPlan(plan);
  }
  if (!confirmSqlPlan(plan)) return;
  $("status").textContent = "正在还原";
  const outcome = await sqlRestoreCall(path, Boolean(plan.replace), true);
  $("result").textContent = summarizeOutcome(outcome);
  $("extra").innerHTML = "";
  await refreshRestored();
  const names = outcome.restored_databases || (outcome.databases || []).map((item) => item.database).filter(Boolean);
  const list = names.length ? names.join("、") : outcome.database;
  alert(`还原完成\n已还原 ${names.length || 1} 个数据库：${list}\n实例：${outcome.server || plan.server}`);
}

async function pgRestoreCall(dbName, replace, yes) {
  const raw = await invoke("run_restore", {
    path: state.path,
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
    alert("PostgreSQL dump\n\n未选择直接还原。如需直接还原，重新执行并在提示中选择「确定」。");
    return;
  }
  const input = prompt("目标数据库名（留空使用归档中的库名）：", archive.source_db || "");
  if (input === null) return;
  const dbName = input.trim();
  let plan = await pgRestoreCall(dbName, false, false);
  showPlan(plan);
  if (plan.exists) {
    const overwrite = confirm(
      `服务器上已有数据库 ${plan.database}。\n\n` +
      "继续会用备份覆盖它：先把备份完整还原成一个临时库，确认成功后才删除现在这个库，原有数据无法恢复。\n确定覆盖吗？"
    );
    if (!overwrite) return;
    plan = await pgRestoreCall(dbName, true, false);
    showPlan(plan);
  }
  if (!confirmPgPlan(plan, archive, state.path)) return;
  $("status").textContent = "正在还原";
  const outcome = await pgRestoreCall(dbName, Boolean(plan.replace), true);
  $("result").textContent = summarizeOutcome(outcome);
  $("extra").innerHTML = "";
  if (outcome.recorded) await refreshRestored();
  alert(`还原完成\n数据库 ${outcome.database} 已还原到 ${plan.host}:${plan.port}。`);
}

function collectSettings() {
  return {
    server: $("server").value.trim(),
    auth: $("auth").value,
    user: $("user").value.trim(),
    pg_host: $("pg-host").value.trim(),
    pg_port: $("pg-port").value.trim(),
    pg_user: $("pg-user").value.trim(),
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

async function handleIncomingFile(path) {
  if (!path || typeof path !== "string") return;
  if (state.running) {
    alert("正在处理文件，请稍候再试。");
    return;
  }
  activateTab("files");
  setInputFile(path);
  if (!state.action) {
    $("result").textContent = "不支持的文件格式";
    $("status").textContent = "失败";
    alert("不支持的文件格式");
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
      if (paths.length) handleIncomingFile(paths[0]);
    }).catch(() => {});
  }
}

$("pick-input").addEventListener("click", pickFile);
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
    const path = await invoke("initial_file");
    if (path) await handleIncomingFile(path);
  } catch (error) {
    // 没有启动文件参数
  }
});
render();
