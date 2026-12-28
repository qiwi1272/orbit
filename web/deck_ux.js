export function createActivityPulse({activeMs = 5000, recentMs = 30000} = {}) {
  const activity = new Map();

  function noteSeq(sessionId, seq, nowMs = Date.now()) {
    const previous = activity.get(sessionId);
    if (Number.isFinite(seq) && seq > (previous?.seq ?? 0)) {
      activity.set(sessionId, {seq, ts: nowMs});
    }
  }
  function status(sessionId, nowMs = Date.now()) {
    const last = activity.get(sessionId);
    if (!last) return "idle";
    const age = nowMs - last.ts;
    if (age <= activeMs) return "active";
    return age <= recentMs ? "recent" : "idle";
  }
  function applyBadge(el, state) {
    el.dataset.activity = state;
    el.setAttribute("role", "img");
    el.setAttribute("aria-label", `Session activity is ${state}`);
  }
  function clear(sessionId) {
    if (sessionId === undefined) activity.clear();
    else activity.delete(sessionId);
  }
  return {noteSeq, status, applyBadge, clear};
}

export function createShortcutManager({
  target = document, isModalOpen, isEditable, onSelectIndex, onFocusComposer, onOpenSnapshot
} = {}) {
  function handleKeydown(event) {
    if (!event.altKey || event.shiftKey || event.ctrlKey || event.metaKey ||
        isModalOpen?.() || isEditable?.(event.target)) return;
    const {key} = event;
    if (/^[1-9]$/.test(key)) onSelectIndex?.(Number(key) - 1);
    else if (key === "d" || key === "D") onFocusComposer?.();
    else if (key === "s" || key === "S") onOpenSnapshot?.();
    else return;
    event.preventDefault();
  }
  function attach() {
    target.addEventListener("keydown", handleKeydown);
  }
  function detach() {
    target.removeEventListener("keydown", handleKeydown);
  }
  return {attach, detach, handleKeydown};
}

export function createSnapshotDialog({request, node, icon, button, copyText} = {}) {
  const element = node("section", "snapshot-panel");
  const bar = node("div", "snapshot-bar");
  const heading = node("div", "snapshot-heading");
  const title = node("h3"), counts = node("small");
  const refresh = button("Refresh", () => load(currentGroup), "", "refresh");
  const copy = button("Copy Markdown", copyMarkdown, "primary");
  const feedback = node("p", "snapshot-status");
  feedback.setAttribute("role", "status");
  const markdown = node("pre", "snapshot-md");
  markdown.tabIndex = 0;
  markdown.setAttribute("aria-label", "Snapshot Markdown");
  heading.append(icon("group"), title, counts);
  bar.append(heading, refresh, copy);
  element.append(bar, markdown, feedback);
  refresh.disabled = copy.disabled = true;

  // A new load supersedes both pending requests and clipboard feedback.
  let currentGroup, generation = 0;
  async function copyMarkdown() {
    if (copy.disabled) return;
    const version = generation;
    copy.disabled = true;
    feedback.textContent = "Copying Markdown…";
    let copied;
    try {
      const text = markdown.textContent;
      const result = copyText ? await copyText(text) : await navigator.clipboard.writeText(text);
      copied = result !== false;
    } catch {
      copied = false;
    }
    if (version !== generation) return;
    copy.disabled = false;
    feedback.textContent = copied ? "Markdown copied." : "Copy failed. Select and copy the Markdown above.";
  }

  function count(items, label) {
    return `${items.length} ${label}${items.length === 1 ? "" : "s"}`;
  }

  async function load(groupId) {
    const version = ++generation;
    currentGroup = groupId;
    refresh.disabled = copy.disabled = true;
    title.textContent = `Group #${groupId}`;
    counts.textContent = markdown.textContent = "";
    feedback.textContent = "Loading snapshot…";
    try {
      const data = await request(`/api/groups/${groupId}/snapshot`);
      if (version !== generation) return;
      title.textContent = data.group.name;
      counts.textContent = count(data.sessions, "session") + " · " + count(data.handoffs, "handoff");
      markdown.textContent = data.markdown;
      copy.disabled = !data.markdown;
      feedback.textContent = "";
    } catch {
      if (version === generation) feedback.textContent = "Could not load the snapshot. Refresh to retry.";
    } finally {
      if (version === generation) refresh.disabled = false;
    }
  }
  return {element, load};
}
