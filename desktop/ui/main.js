const invoke = window.__TAURI__.core.invoke;
const $ = (id) => document.getElementById(id);
const state = { path: "", action: "", out: "", running: false, restored: [] };

function activateTab(name) {
  document.querySelectorAll(".tab-btn").forEach((button) => {
    button.classList.toggle("active", button.dataset.tab === name);
  });
  document.querySelectorAll(".tab-view").forEach((view) => {
    view.classList.toggle("active", view.id === `tab-${name}`);
  });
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
  $("run").disabled = state.running || !state.path || !state.action || state.action === "dump";
  $("header-panel").style.display = state.action === "inspect" ? "block" : "none";
  $("run-header").disabled = state.running || !state.path || state.action !== "inspect";
  $("restore-panel").style.display = state.action === "inspect" || state.action === "dump" ? "block" : "none";
  $("restore-plan").disabled = state.running || !state.path;
  $("restore-execute").disabled = state.running || !state.path;
}

async function pickFile() {
  const path = await invoke("pick_file");
  if (!path) return;
  state.path = path;
  state.action = detect(path);
  state.out = "";
  $("result").textContent = "等待执行…";
  $("extra").innerHTML = "";
  render();
}

async function pickOutput() {
  const path = await invoke("pick_output");
  if (path) { state.out = path; render(); }
}

async function run() {
  if (state.running) return;
  state.running = true;
  $("status").textContent = "执行中";
  render();
  try {
    const raw = await invoke("run_action", { action: state.action, path: state.path, out: state.out || null });
    const result = JSON.parse(raw);
    const logs = result.logs || [];
    let text = logs.join("\n");
    if (!text) text = JSON.stringify(result, null, 2);
    $("result").textContent = text;
    $("extra").innerHTML = "";
    if (result.action === "inspect" && result.sql_commands) {
      const commands = result.sql_commands;
      const sql = [commands.connect_hint, commands.headeronly, commands.filelistonly, "", commands.restore_template].filter(Boolean).join("\n");
      const block = document.createElement("pre");
      block.className = "plain";
      block.textContent = `\n${sql}`;
      $("extra").appendChild(block);
    }
    $("status").textContent = result.ok ? "完成" : "失败";
  } catch (error) {
    $("result").textContent = String(error);
    $("status").textContent = "失败";
  } finally {
    state.running = false;
    render();
  }
}

async function runHeader() {
  if (state.running || state.action !== "inspect") return;
  state.running = true;
  $("status").textContent = "读取备份头";
  render();
  try {
    const raw = await invoke("run_header", {
      path: state.path,
      server: $("server").value,
      auth: $("auth").value,
      user: $("user").value,
      password: $("password").value,
      dbName: $("db-name").value,
      dataDir: $("data-dir").value,
      logDir: $("log-dir").value,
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
    $("result").textContent = lines.join("\n");
    $("extra").innerHTML = "";
    if (result.script_text) {
      const block = document.createElement("pre");
      block.className = "plain";
      block.textContent = `\n${result.script_text}`;
      $("extra").appendChild(block);
    }
    $("status").textContent = "完成";
  } catch (error) {
    $("result").textContent = String(error);
    $("status").textContent = "失败";
  } finally {
    state.running = false;
    render();
  }
}

async function runRestore(yes) {
  if (state.running || !state.path) return;
  if (yes && !confirm("确认执行数据库还原？\n目标库不存在会新建；勾选覆盖会删除/覆盖同名库。此操作不可撤销。")) return;
  state.running = true;
  $("status").textContent = yes ? "执行还原" : "生成方案";
  render();
  try {
    const raw = await invoke("run_restore", {
      path: state.path,
      server: $("server").value,
      auth: $("auth").value,
      user: $("user").value,
      password: $("password").value,
      host: $("pg-host").value,
      port: $("pg-port").value,
      dbName: $("restore-db").value,
      dataDir: $("data-dir").value,
      logDir: $("log-dir").value,
      pgBin: $("pg-bin").value,
      replace: $("restore-replace").checked,
      yes,
    });
    const result = JSON.parse(raw);
    const lines = [
      `目标库：${result.database || "未知"}`,
      `已执行：${result.executed ? "是" : "否"}`,
      `目标库已存在：${result.exists ? "是" : "否"}`,
      `服务端：${result.server_version || result.server_product || result.server || "未知"}`,
    ];
    if (result.state) lines.push(`状态：${typeof result.state === "string" ? result.state : (result.state.state_desc || result.state)}`);
    if (result.warnings && result.warnings.length) lines.push(`提示：\n${result.warnings.join("\n")}`);
    if (result.statement) lines.push(`\n${result.statement}`);
    $("result").textContent = lines.join("\n");
    $("extra").innerHTML = "";
    if (result.archive && result.archive.action) {
      const archive = document.createElement("pre");
      archive.className = "plain";
      archive.textContent = `\n归档：${JSON.stringify(result.archive, null, 2)}`;
      $("extra").appendChild(archive);
    }
    if (result.recorded) await refreshRestored();
    $("status").textContent = "完成";
  } catch (error) {
    $("result").textContent = String(error);
    $("status").textContent = "失败";
  } finally {
    state.running = false;
    render();
  }
}

function selectedRecord() {
  const select = $("restored-select");
  const index = select.value;
  return index === "" ? null : state.restored[Number(index)];
}

async function refreshRestored() {
  try {
    const raw = await invoke("restored_list");
    const result = JSON.parse(raw);
    state.restored = result.records || [];
    const select = $("restored-select");
    select.innerHTML = "";
    state.restored.forEach((record, index) => {
      const option = document.createElement("option");
      option.value = String(index);
      const engine = record.engine === "sqlserver" ? "SQL Server" : "PostgreSQL";
      option.textContent = `${engine} | ${record.server} | ${record.database} | ${record.restored_at || ""}`;
      select.appendChild(option);
    });
    if (!state.restored.length) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = "暂无还原记录";
      select.appendChild(option);
    }
  } catch (error) {
    $("status").textContent = "读取记录失败";
  }
}

function selectRecordChanged() {
  const record = selectedRecord();
  if (!record) return;
  $("record-auth").value = record.auth === "sql" ? "sql" : "windows";
  $("record-user").value = record.user || "";
}

async function restoredAction(action) {
  const record = selectedRecord();
  if (!record) return;
  if (action === "drop" && !confirm(`确认清理数据库 ${record.database}？\n将执行 DROP DATABASE，数据文件一并删除，不可恢复。`)) return;
  if (action === "forget" && !confirm(`仅移除 ${record.database} 的还原记录？\n不会删除数据库。`)) return;
  state.running = true;
  $("status").textContent = action === "check" ? "检查中" : action === "drop" ? "清理中" : "更新记录";
  render();
  try {
    const raw = await invoke("restored_action", {
      action,
      engine: record.engine,
      server: record.server,
      database: record.database,
      auth: $("record-auth").value,
      user: $("record-user").value,
      password: $("record-password").value,
      pgBin: $("pg-bin").value,
      force: $("record-force").checked,
      yes: action === "drop",
    });
    const result = JSON.parse(raw);
    if (result.record) {
      const item = result.record;
      $("result").textContent = [
        `数据库：${item.database}`,
        `服务器：${item.server}`,
        `存在：${item.exists ? "是" : "否"}`,
        `状态：${item.state || "未知"}`,
        `连接数：${item.connections ?? "未知"}`,
        `身份匹配：${item.identity_ok === true ? "是" : item.identity_ok === false ? "否" : "无法核对"}`,
      ].join("\n");
    } else {
      $("result").textContent = result.message || JSON.stringify(result, null, 2);
    }
    $("status").textContent = result.ok ? "完成" : "失败";
    await refreshRestored();
  } catch (error) {
    $("result").textContent = String(error);
    $("status").textContent = "失败";
  } finally {
    state.running = false;
    render();
  }
}

async function showInstances() {
  $("status").textContent = "读取实例";
  try {
    const raw = await invoke("run_instances");
    const result = JSON.parse(raw);
    const lines = (result.instances || []).map((item) => `${item.server}  ${item.product || "版本未知"}  [${item.state || "状态未知"}]`);
    $("result").textContent = lines.length ? lines.join("\n") : "未发现 SQL Server 实例";
    $("extra").innerHTML = "";
    $("status").textContent = "完成";
  } catch (error) {
    $("result").textContent = String(error);
    $("status").textContent = "失败";
  }
}

$("pick-input").addEventListener("click", pickFile);
$("pick-output").addEventListener("click", pickOutput);
document.querySelectorAll(".tab-btn").forEach((button) => {
  button.addEventListener("click", () => activateTab(button.dataset.tab));
});
$("run").addEventListener("click", run);
$("run-header").addEventListener("click", runHeader);
$("restore-plan").addEventListener("click", () => runRestore(false));
$("restore-execute").addEventListener("click", () => runRestore(true));
$("restored-refresh").addEventListener("click", refreshRestored);
$("restored-check").addEventListener("click", () => restoredAction("check"));
$("restored-drop").addEventListener("click", () => restoredAction("drop"));
$("restored-forget").addEventListener("click", () => restoredAction("forget"));
$("restored-select").addEventListener("change", selectRecordChanged);
$("instances").addEventListener("click", showInstances);
render();
refreshRestored();
