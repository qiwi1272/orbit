let panelNumber = 0;

export function createTabbedPanel({node, icon, tabs, initialTab, ariaLabel = "Sections", onTabChange}) {
  if (!Array.isArray(tabs) || !tabs.length) throw TypeError("Provide at least one tab.");

  const element = node("section", "tabbed-panel");
  const strip = node("div", "tabbed-panel-tabs");
  strip.setAttribute("role", "tablist");
  strip.setAttribute("aria-label", ariaLabel);
  const body = node("div", "tabbed-panel-body");
  body.id = `orbit-tabpanel-${++panelNumber}`;
  body.setAttribute("role", "tabpanel");
  body.tabIndex = 0;
  element.append(strip, body);

  const entries = new Map();
  let active, ready, generation = 0;

  function navigate(event, index) {
    if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const count = tabs.length;
    switch (event.key) {
      case "ArrowLeft": index = (index + count - 1) % count; break;
      case "ArrowRight": index = (index + 1) % count; break;
      case "Home": index = 0; break;
      case "End": index = count - 1; break;
      default: return;
    }
    event.preventDefault();
    const next = entries.get(tabs[index].id);
    const activation = select(next.tab.id);
    next.button.focus();
    return activation;
  }

  for (const [index, tab] of tabs.entries()) {
    if (tab?.id == null || entries.has(tab.id) || typeof tab.load !== "function") {
      throw TypeError("Each tab needs a unique id and a load function.");
    }
    const button = node("button", "tabbed-panel-tab");
    button.type = "button";
    button.id = body.id + "-tab-" + index;
    button.setAttribute("role", "tab");
    button.setAttribute("aria-controls", body.id);
    if (tab.icon) button.append(icon(tab.icon));
    button.append(node("span", "", tab.label));
    button.onclick = () => select(tab.id);
    button.onkeydown = event => navigate(event, index);
    strip.append(button);
    entries.set(tab.id, {tab, button, instance: null, loading: null, refreshing: null});
  }

  async function load(entry) {
    const instance = await entry.tab.load();
    if (!instance?.element) throw Error("This section is unavailable.");
    entry.instance = instance;
  }

  async function activate(entry, version) {
    try {
      if (!entry.instance) {
        const loading = node("p", "tabbed-panel-loading", "Loading…");
        loading.setAttribute("role", "status");
        body.replaceChildren(loading);
        // Switching away and back shares one load. Only the latest selection may mount it.
        entry.loading ??= load(entry).finally(() => { entry.loading = null; });
        await entry.loading;
        if (version !== generation) return null;
      }
      const {instance} = entry;
      if (body.firstChild !== instance.element) body.replaceChildren(instance.element);
      // Some panels ignore refresh while busy. Only the newest activation should follow it.
      if (entry.refreshing) {
        await entry.refreshing.catch(() => {});
        if (version !== generation) return null;
      }
      entry.refreshing = Promise.resolve(instance.refresh?.()).finally(() => { entry.refreshing = null; });
      await entry.refreshing;
      return version === generation ? instance : null;
    } catch (error) {
      if (version !== generation) return null;
      const row = node("div", "tabbed-panel-error");
      const detail = typeof error === "string" ? error : error?.message;
      const message = node("span", "", detail || "Could not open this section.");
      message.setAttribute("role", "alert");
      const retry = node("button", "", "Retry");
      retry.type = "button";
      retry.onclick = () => {
        if (version !== generation) return;
        entry.button.focus();
        return refreshActive();
      };
      row.append(message, retry);
      body.replaceChildren(row);
      return null;
    }
  }

  function select(tabId, {forceRefresh = false} = {}) {
    const next = entries.get(tabId);
    if (!next) return Promise.resolve(null);
    const changed = next !== active;
    if (!changed && (!forceRefresh || next.loading)) return ready;
    if (changed) {
      active = next;
      for (const entry of entries.values()) {
        entry.button.setAttribute("aria-selected", String(entry === active));
        entry.button.tabIndex = entry === active ? 0 : -1;
      }
      body.setAttribute("aria-labelledby", active.button.id);
      // The host attaches the panel to its dialog just after construction.
      queueMicrotask(() => {
        if (next === active && strip.scrollWidth > strip.clientWidth) {
          next.button.scrollIntoView({block: "nearest", inline: "nearest"});
        }
      });
    }
    ready = activate(next, ++generation);
    if (changed) onTabChange?.(tabId);
    return ready;
  }

  function refreshActive() {
    return select(active.tab.id, {forceRefresh: true});
  }

  select(entries.has(initialTab) ? initialTab : tabs[0].id);
  return {element, select, activeTab: () => active.tab.id, activeInstance: () => active.instance, refreshActive};
}

export function createOpsHub({node, icon, tabs, initialTab, onTabChange}) {
  const hub = createTabbedPanel({node, icon, tabs, initialTab, ariaLabel: "Workspace operations", onTabChange});
  hub.element.className += " ops-hub";
  return hub;
}
