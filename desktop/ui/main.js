const invoke = window.__TAURI__.core.invoke;
const $ = (id) => document.getElementById(id);
const state = { path: "", action: "", out: "", running: false };

function detect(path) {
  const lower = String(path || "").toLowerCase();
  if (lower.endsWith(".tar.gz") || lower.endsWith(".tgz") || lower.endsWith(".tar")) return "tar";
  if (lower.endsWith(".bak")) return "inspect";
  if (lower.endsWith(".ba_")) return "ba";
  if (lower.endsWith(".xml")) return "xml";
  return "";
}

function render() {
  const labels = { inspect: "BAK 诊断", tar: "TAR 解包", ba: "BA_ 解压", xml: "XML 检查/拆分" };
  $("input").value = state.path;
  $("output").value = state.out;
  $("action").textContent = state.action ? `操作：${labels[state.action] || state.action}` : "未选择文件";
  $("output").disabled = !(state.action === "tar" || state.action === "ba");
  $("pick-output").disabled = !(state.action === "tar" || state.action === "ba");
  $("run").disabled = state.running || !state.path || !state.action;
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
$("run").addEventListener("click", run);
$("instances").addEventListener("click", showInstances);
render();
