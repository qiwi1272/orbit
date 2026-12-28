const MAX_CONCURRENCY = 32;
const MAX_BATCH_TASKS = 64;
const MAX_CLOUD_TASKS = 32;
const CLOUD_BUCKETS = ["free", "enterprise", "radar"];

function badge(node, text, tone = "muted") {
  return node("span", "ops-badge ops-" + tone, text);
}

function count(value, noun) {
  return `${value} ${noun}${value === 1 ? "" : "s"}`;
}

function status(node) {
  const info = node("div", "ops-status");
  info.setAttribute("role", "status");
  return info;
}

export function createHealthBar({request, node, icon, button}) {
  const element = node("section", "health-bar");
  const info = status(node);
  info.tabIndex = 0;
  const reload = button("Refresh", () => refresh(currentGroup), "", "refresh");
  element.setAttribute("aria-label", "Group health");
  element.append(info, reload);
  let currentGroup, generation = 0;

  function clear() {
    generation++;
    currentGroup = null;
    element.hidden = reload.disabled = true;
    info.replaceChildren();
  }

  async function refresh(groupId) {
    if (!groupId) return clear();
    const version = ++generation;
    if (groupId !== currentGroup) info.replaceChildren(node("span", "", "Loading health…"));
    currentGroup = groupId;
    element.hidden = false;
    reload.disabled = true;
    try {
      const data = await request(`/api/groups/${groupId}/health`);
      if (version !== generation) return;
      const {counts, handoffs_since_dispatch: handoffs, pending_workers: pending} = data;
      const ids = pending.map(id => "#" + id).join(", ");
      info.replaceChildren(
        badge(node, counts.running + " running", counts.running ? "ok" : "muted"),
        badge(node, counts.exited + " exited"),
        badge(node, count(counts.error, "error"), counts.error ? "fail" : "muted"),
        badge(node, count(handoffs, "handoff") + " since dispatch"),
        badge(node, pending.length + " pending" + (ids ? " · " + ids : ""), ids ? "warn" : "muted")
      );
    } catch {
      if (version === generation) info.replaceChildren(badge(node, "Health unavailable", "fail"));
    } finally {
      if (version === generation) reload.disabled = false;
    }
  }
  clear();
  return {element, refresh, clear};
}

function field(node, label, control, cls = "") {
  const wrapper = node("label", cls, label);
  wrapper.append(control);
  return wrapper;
}

function select(node, name, choices, labels = {}) {
  const control = node("select");
  control.name = name;
  for (const value of choices) {
    const option = node("option", "", labels[value] || value || "Default");
    option.value = value;
    control.append(option);
  }
  control.value = choices[0];
  return control;
}

function taskRow(node, button, onRemove) {
  const element = node("fieldset", "batch-task");
  const legend = node("legend");
  const harness = select(node, "harness", ["codex", "agy"]);
  const effort = select(node, "effort", ["", "medium", "high", "xhigh", "max", "ultra"]);
  const harnessField = field(node, "Harness", harness);
  const effortField = field(node, "Effort", effort);
  const title = node("input");
  Object.assign(title, {name: "title", maxLength: 160, placeholder: "Optional", autocomplete: "off"});
  const prompt = node("textarea");
  Object.assign(prompt, {name: "prompt", rows: 3, maxLength: 65536, required: true});
  const remove = button("Remove", onRemove, "stop");
  harness.onchange = () => {
    // Only Codex accepts ultra. Leave the option visible for both harnesses.
    const ultra = effort.lastElementChild;
    ultra.disabled = harness.value === "agy";
    if (ultra.disabled && effort.value === "ultra") effort.value = "";
  };
  element.append(legend, harnessField, field(node, "Title", title, "batch-title"),
    effortField, remove, field(node, "Prompt", prompt, "batch-prompt"));

  function setCloud(cloud) {
    harnessField.hidden = effortField.hidden = cloud;
    harness.disabled = effort.disabled = cloud;
  }
  function read(cloud) {
    const task = {title: title.value.trim(), prompt: prompt.value};
    if (cloud) return task;
    task.harness = harness.value;
    if (effort.value) task.effort = effort.value;
    return task;
  }
  return {element, legend, remove, setCloud, read};
}

function resultCard(node, index, result, cloud = false) {
  const card = node("article", "batch-result");
  const line = node("div", "ops-row");
  line.append(node("strong", "", "Task " + (index + 1)));
  card.append(line);
  if (!result) {
    line.append(badge(node, "Pending", "warn"));
    return card;
  }
  const {session_id: id, state, exit_code: code, summary} = result;
  if (cloud) {
    const tone = state === "done" ? "ok" : state === "error" ? "fail" : "muted";
    line.append(badge(node, state === "dry_run" ? "Dry run" : state, tone));
    if (result.id != null) line.append(node("code", "", result.id));
  } else {
    line.append(badge(node, state, state === "done" ? "ok" : "fail"),
      node("code", "", id == null ? "No session" : "Session #" + id),
      node("code", "", "Exit code " + (code ?? "—")));
  }
  // The daemon strips terminal escapes and redacts summaries before returning them.
  if (summary) card.append(node("pre", "", summary));
  return card;
}

function cloudSummary(node, {dry_run, bucket, usage, caps, board_summary, snapshot_published}) {
  const summary = node("div", "batch-result batch-cloud-summary");
  const line = node("div", "ops-row");
  const usd = new Intl.NumberFormat("en-US", {style: "currency", currency: "USD", maximumFractionDigits: 6});
  const money = value => Number.isFinite(value) ? usd.format(value) : "—";
  line.append(badge(node, dry_run ? "Dry run" : "Live", dry_run ? "muted" : "warn"),
    badge(node, "Bucket " + bucket),
    badge(node, `Spend ${money(usage?.spent_usd)} / ${money(caps?.total_budget_usd)}`),
    badge(node, `Scan ${usage?.scanned_gb ?? "—"} / ${caps?.max_gb ?? "—"} GB`));
  if (dry_run && usage?.estimated_usd != null) line.append(badge(node, "Estimate " + money(usage.estimated_usd)));
  if (snapshot_published) line.append(badge(node, "Telemetry published", "ok"));
  summary.append(line);
  if (board_summary) summary.append(node("pre", "", board_summary));
  return summary;
}

async function loadBatchCapacity(request, concurrency, hint, {isBusy} = {}) {
  let headroom, summary;
  function updateHint() {
    if (headroom == null) return;
    const edited = concurrency.value.trim() !== "";
    const over = edited && Number(concurrency.value) > headroom;
    hint.className = over ? "batch-capacity ops-warn" : "batch-capacity";
    hint.textContent = over ? summary + " · Limit exceeds headroom" : summary;
  }
  concurrency.oninput = () => {
    if (!isBusy?.()) updateHint();
  };

  let data;
  try {
    data = await request("/api/shared-servers");
  } catch {
    return;
  }
  const {headroom_workers, mode, mem_available_mb} = data?.capacity ?? {};
  if (!Number.isInteger(headroom_workers) || headroom_workers < 0) return;
  headroom = headroom_workers;
  const details = [];
  if (typeof mode === "string" && mode) details.push(mode);
  if (Number.isFinite(mem_available_mb) && mem_available_mb >= 0) {
    details.push(`${(mem_available_mb / 1024).toFixed(1)} GiB avail`);
  }
  summary = `Host headroom: ${count(headroom, "worker")}`;
  if (details.length) summary += ` (${details.join(" · ")})`;
  // Keep Auto empty so the daemon chooses the limit at submission time.
  const suggested = Math.max(1, Math.min(16, headroom));
  concurrency.placeholder = "Auto (" + suggested + ")";
  updateHint();
}

function cloudBatchControls(node, request, update) {
  const element = node("div", "batch-cloud");
  const hint = node("span", "batch-cloud-status");
  hint.setAttribute("role", "status");
  const bucket = select(node, "bucket", CLOUD_BUCKETS);
  function number(name, value, min, max, step) {
    return Object.assign(node("input"), {type: "number", name, value, min, max, step, required: true});
  }
  const budget = number("total_budget_usd", "0.05", 0.001, 1, 0.01);
  const scan = number("max_gb", "25", 0.1, 100, 0.5);
  const workers = number("workers", "3", 1, 8, 1);
  const dry = Object.assign(node("input"), {type: "checkbox", name: "dry_run", checked: true});
  dry.onchange = update;
  const publish = Object.assign(node("input"), {type: "checkbox", name: "publish_snapshot", checked: false});
  const checks = node("div", "ops-row");
  checks.append(field(node, "Dry run", dry, "batch-post"), field(node, "Publish hub telemetry", publish, "batch-post"));
  element.append(field(node, "Bucket", bucket), field(node, "Budget (USD)", budget),
    field(node, "Max scan (GB)", scan), field(node, "Workers", workers), checks);

  let liveReady = false, canPublish = false, generation = 0;
  const isLive = () => liveReady && !dry.checked;
  const caps = " · Caps $1.00 USD / 100 GB";
  async function refresh() {
    const version = ++generation;
    liveReady = canPublish = false;
    dry.checked = true;
    publish.checked = false;
    hint.textContent = "Checking host…" + caps;
    update();
    let data;
    try {
      data = await request("/api/cloud-batch/status");
    } catch {
      // Older daemons may not expose cloud status. Keep dry runs available.
    }
    if (version !== generation) return;
    liveReady = data?.enabled === true && data.runner_configured === true;
    canPublish = data?.snapshot_dir_configured === true;
    const mode = liveReady ? "Live runner ready" : "Dry-run only";
    hint.textContent = mode + (data ? "" : " · Host status unavailable") + caps;
    update();
  }

  function show(active, locked) {
    element.hidden = hint.hidden = !active;
    for (const input of [bucket, budget, scan, workers]) input.disabled = !active || locked;
    dry.disabled = !active || locked || !liveReady;
    publish.disabled = !active || locked || !canPublish;
  }

  function read(info) {
    if (!CLOUD_BUCKETS.includes(bucket.value)) {
      info.textContent = "Choose a cloud bucket.";
      return;
    }
    for (const [input, label] of [[budget, "budget (USD)"], [scan, "max scan (GB)"], [workers, "worker count"]]) {
      const value = Number(input.value);
      if (!Number.isFinite(value) || value < input.min || value > input.max ||
          (input === workers && !Number.isInteger(value))) {
        info.textContent = `Choose a ${label} from ${input.min} to ${input.max}.`;
        return;
      }
    }
    return {
      provider: "cloud", schema: 1, bucket: bucket.value, dry_run: !isLive(),
      total_budget_usd: Number(budget.value), max_gb: Number(scan.value), workers: Number(workers.value),
      publish_snapshot: canPublish && publish.checked
    };
  }
  return {element, hint, refresh, show, read, isLive};
}

export function createBatchModal({request, node, icon, button, group, writable, onComplete}) {
  const element = node("form", "batch-modal");
  const provider = select(node, "provider", ["local", "cloud"], {local: "Local CLI", cloud: "Cloud batch"});
  const isCloud = () => provider.value === "cloud";
  const maxTasks = () => isCloud() ? MAX_CLOUD_TASKS : MAX_BATCH_TASKS;
  const cloud = cloudBatchControls(node, request, update);
  const header = node("div", "ops-row");
  header.append(field(node, "Provider", provider, "batch-provider"), cloud.hint);
  const list = node("div", "batch-tasks");
  const actions = node("div", "ops-row");
  const add = button("Add task", () => {
    if (writable() && !busy && rows.length < maxTasks()) addRow();
  }, "", "plus");
  const taskCount = node("small");
  const concurrency = node("input");
  Object.assign(concurrency, {type: "number", name: "max_concurrency", min: 1, max: MAX_CONCURRENCY,
    value: "", placeholder: "Auto", required: false});
  concurrency.style.minWidth = "8rem"; // Fit "Auto (16)" alongside the number controls.
  const limitField = field(node, "Max concurrency", concurrency, "batch-limit");
  const capacity = node("small", "batch-capacity");
  capacity.setAttribute("role", "status");
  const post = node("input");
  Object.assign(post, {type: "checkbox", name: "post_board", checked: true});
  const submit = node("button", "primary", "Run batch");
  submit.type = "submit";
  const info = status(node);
  const results = node("div", "batch-results");
  const rows = [];
  let busy = false;
  actions.append(add, taskCount, limitField, field(node, "Post to board", post, "batch-post"), submit);
  element.append(header, cloud.element, list, actions, capacity, info, results);

  provider.onchange = () => {
    info.textContent = "";
    results.replaceChildren();
    if (isCloud()) return cloud.refresh();
    update();
  };

  function update() {
    const locked = busy || !writable();
    const active = isCloud(), max = maxTasks();
    element.dataset.provider = provider.value;
    // Browsers anchor steps at min, so both cloud defaults need explicit range validation.
    element.noValidate = active;
    cloud.show(active, locked);
    limitField.hidden = capacity.hidden = active;
    concurrency.disabled = active || locked;
    provider.disabled = post.disabled = locked;
    add.disabled = locked || rows.length >= max;
    // Keep all local drafts when switching a large batch to cloud.
    submit.disabled = locked || rows.length > max;
    submit.textContent = active && cloud.isLive() ? "Run live batch" : "Run batch";
    taskCount.className = rows.length > max ? "ops-warn" : "";
    taskCount.textContent = `${rows.length} / ${max}` + (rows.length > max ? " · Remove excess tasks" : "");
    rows.forEach(({element, legend, remove, setCloud}, index) => {
      setCloud(active);
      element.disabled = locked;
      legend.textContent = "Task " + (index + 1);
      remove.setAttribute("aria-label", "Remove task " + (index + 1));
      remove.disabled = locked || rows.length === 1;
    });
  }

  function addRow() {
    const row = taskRow(node, button, () => {
      if (!writable() || busy || rows.length <= 1) return;
      rows.splice(rows.indexOf(row), 1);
      list.replaceChildren(...rows.map(item => item.element));
      update();
    });
    rows.push(row);
    list.append(row.element);
    update();
  }

  element.onsubmit = async event => {
    event.preventDefault();
    if (busy || !writable()) return;
    if (rows.length > maxTasks()) {
      info.textContent = `Limit this batch to ${maxTasks()} tasks.`;
      return;
    }
    const useCloud = isCloud();
    const raw = concurrency.value.trim();
    const tasks = rows.map(row => row.read(useCloud));
    const payload = {tasks, post_board: post.checked};
    if (useCloud) {
      const options = cloud.read(info);
      if (!options) return;
      Object.assign(payload, options);
    } else if (raw !== "") {
      const limit = Number(raw);
      if (!Number.isInteger(limit) || limit < 1 || limit > MAX_CONCURRENCY) {
        info.textContent = `Choose a concurrency limit from 1 to ${MAX_CONCURRENCY}.`;
        return;
      }
      payload.max_concurrency = limit;
    }
    const empty = tasks.findIndex(task => !task.prompt.trim());
    if (empty !== -1) {
      info.textContent = `Enter a prompt for task ${empty + 1}.`;
      return;
    }
    busy = true;
    update();
    info.textContent = "Running batch…";
    results.replaceChildren(...tasks.map((_, index) => resultCard(node, index)));
    let data;
    try {
      data = await request(`/api/groups/${group.id}/batch`, payload);
      const cards = data.results.map((result, index) => resultCard(node, index, result, useCloud));
      if (useCloud) {
        results.replaceChildren(cloudSummary(node, data), ...cards);
        const label = data.state === "error" ? "Cloud batch failed" :
          data.dry_run ? "Dry run complete" : "Cloud batch complete";
        info.textContent = label + " · " + count(tasks.length, "task");
      } else {
        results.replaceChildren(...cards);
        const done = data.results.filter(result => result.state === "done").length;
        info.textContent = `Batch complete · ${done} of ${tasks.length} succeeded`;
      }
    } catch (err) {
      results.replaceChildren();
      if (err && typeof err.message === "string" && err.message.trim()) {
        const detail = err.message.replace(/\s+/g, " ").trim().slice(0, 140);
        info.textContent = "Batch failed: " + detail + " · Check group activity before retrying.";
      } else {
        info.textContent = "Batch results unavailable. Check group activity before retrying.";
      }
      return;
    } finally {
      busy = false;
      update();
    }
    onComplete?.(data);
  };
  addRow();
  loadBatchCapacity(request, concurrency, capacity, {isBusy: () => busy});
  return {element};
}

export function createDoctorModal({request, node, icon, button}) {
  const element = node("section", "doctor-modal");
  const toolbar = node("div", "ops-row");
  const info = status(node);
  const reload = button("Refresh", () => refresh(), "", "refresh");
  const network = button("Check Network", () => refresh(true), "", "network");
  const body = node("div", "doctor-checks");
  toolbar.append(info, reload, network);
  element.append(toolbar, body);

  async function refresh(checkNetwork = false) {
    if (reload.disabled) return;
    reload.disabled = network.disabled = true;
    info.replaceChildren(node("span", "", checkNetwork ? "Checking network…" : "Checking host…"));
    body.replaceChildren();
    try {
      const {summary, checks} = await request(checkNetwork ? "/api/doctor?network=1" : "/api/doctor");
      const categories = new Map();
      for (const check of checks) {
        if (!categories.has(check.category)) {
          const section = node("section", "doctor-category");
          section.append(node("h3", "", check.category));
          categories.set(check.category, section);
        }
        const row = node("div", "doctor-check");
        row.append(badge(node, check.status, check.status), node("code", "", check.id),
          node("p", "", check.message));
        if (check.remediation) row.append(node("p", "doctor-remedy", check.remediation));
        categories.get(check.category).append(row);
      }
      info.replaceChildren(...["ok", "warn", "fail"].map(key => badge(node, summary[key] + " " + key, key)));
      body.replaceChildren(...categories.values());
    } catch {
      info.replaceChildren(badge(node, "Checks unavailable", "fail"));
    } finally {
      reload.disabled = network.disabled = false;
    }
  }
  return {element, refresh};
}

export function createWorktreePruneBar({request, node, icon, button, projectId, writable, onPruned}) {
  const element = node("section", "prune-bar");
  const toolbar = node("div", "ops-row");
  const info = status(node);
  const paths = node("div", "prune-paths");
  const preview = () => prune(true);
  const inspect = button("Preview prune", preview, "", "search", true);
  const apply = button("Prune clean orphans", () => prune(false), "stop");
  toolbar.append(inspect, info, apply);
  element.append(toolbar, paths);
  let busy = false, ready = false;

  function update() {
    inspect.disabled = busy || !writable();
    apply.disabled = inspect.disabled || !ready;
    // Orbit's role changes toggle every write control. Only enroll a valid preview.
    if (ready) apply.dataset.write = "";
    else delete apply.dataset.write;
  }

  async function prune(dryRun) {
    if (busy || (!dryRun && !ready)) return;
    if (!writable()) {
      ready = false;
      update();
      return;
    }
    busy = true;
    ready = false;
    update();
    info.replaceChildren(node("span", "", dryRun ? "Checking worktrees…" : "Pruning…"));
    paths.replaceChildren();
    let result;
    try {
      result = await request(`/api/projects/${projectId}/worktrees/prune`, {dry_run: dryRun});
      if (result.project_id !== Number(projectId) || result.dry_run !== dryRun) {
        throw Error("Unexpected prune response");
      }
      const clean = dryRun ? result.candidates : result.removed;
      const dirty = result.skipped_dirty;
      info.replaceChildren(badge(node, dryRun ? count(clean.length, "candidate") : clean.length + " removed", "ok"),
        badge(node, dirty.length + " dirty skipped", dirty.length ? "warn" : "muted"));
      for (const [title, items] of [[dryRun ? "Clean orphans" : "Removed", clean], ["Skipped dirty", dirty]]) {
        if (!items.length) continue;
        const details = node("details");
        details.append(node("summary", "", title), node("pre", "", items.join("\n")));
        paths.append(details);
      }
      ready = dryRun && clean.length > 0 && writable();
    } catch {
      info.replaceChildren(badge(node, dryRun ? "Preview failed" : "Prune failed. Preview again.", "fail"));
      return;
    } finally {
      busy = false;
      update();
    }
    if (!dryRun) onPruned?.(result);
  }
  update();
  return {element, preview};
}
