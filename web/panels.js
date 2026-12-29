// Orbit workspace panels. All requests go through the host's same-origin client.
export function ciStateTone(state) {
  switch (String(state).trim().toLowerCase()) {
    case "success": case "passed": case "ok":
      return "ok";
    case "pending": case "queued": case "waiting": case "running": case "in_progress": case "warning":
      return "warn";
    case "error": case "failure": case "failed": case "timed_out":
      return "bad";
    default:
      return "muted";
  }
}

function badge(node, text, tone = "muted") {
  return node("span", "panel-badge panel-" + tone, text);
}

function commitBadges(node, ahead, behind) {
  const row = node("div", "panel-row");
  row.append(badge(node, ahead + " ahead", ahead ? "ok" : "muted"));
  if (behind != null) row.append(badge(node, behind + " behind", behind ? "warn" : "muted"));
  return row;
}

function frame(node, icon, button, title, symbol, refresh) {
  const element = node("section", "orbit-panel");
  const toolbar = node("div", "panel-row panel-toolbar");
  const info = node("div", "panel-row panel-info");
  const reload = button("Refresh", () => refresh(true), "", "refresh");
  const body = node("div", "panel-body");
  info.setAttribute("aria-live", "polite");
  toolbar.append(icon(symbol), node("h2", "", title), info, reload);
  element.append(toolbar, body);
  return {element, info, reload, body};
}

function list(node, title, items = [], render, {total = items.length, tooltip} = {}) {
  const section = node("section", "panel-list");
  const count = total > items.length ? `${items.length} of ${total}` : items.length;
  const heading = node("h4", "", title + " · " + count);
  if (tooltip) heading.title = tooltip;
  section.append(heading);
  if (items.length) {
    const rows = node("ul");
    for (const item of items) {
      const row = node("li");
      row.append(...render(item));
      rows.append(row);
    }
    section.append(rows);
  }
  return section;
}

function commitList(node, title, commits, options) {
  return list(node, title, commits, commit => [
    node("code", "accent", commit.short_sha), node("span", "", commit.subject)
  ], options);
}

function repoCard(node, repo) {
  const card = node("article", "panel-card");
  const heading = node("div", "panel-row");
  heading.append(node("h3", "", repo.repo),
    badge(node, "CI · " + (repo.ci_state || "unknown"), ciStateTone(repo.ci_state)));
  card.append(heading);
  if (repo.error) card.append(node("p", "error", repo.error));

  const head = repo.head;
  const ref = node("div", "panel-row panel-ref");
  ref.append(node("code", "", repo.default_branch || "HEAD"));
  if (head) {
    const sha = node("code", "accent", head.short_sha);
    sha.title = head.sha;
    ref.append(sha, node("span", "", head.message.split(/\r?\n/, 1)[0]), node("small", "", head.author));
  } else {
    ref.append(node("small", "", "HEAD unavailable"));
  }
  card.append(ref,
    list(node, "Checks", repo.checks, check => [
      badge(node, check.state, ciStateTone(check.state)),
      node("span", "", check.context), node("small", "", check.description)
    ]),
    list(node, "Open pull requests", repo.open_prs, pr => [
      node("code", "accent", "#" + pr.number), node("span", "", (pr.draft ? "Draft · " : "") + pr.title),
      node("small", "", [pr.user, pr.head].filter(Boolean).join(" · "))
    ]),
    list(node, "Recent runs", repo.runs, run => [
      badge(node, run.status, ciStateTone(run.status)), node("span", "", run.title || "Run #" + run.id),
      node("code", "muted", run.commit_sha?.slice(0, 8))
    ]));
  return card;
}

export function createForgejoPanel({request, node, icon, button}) {
  const {element, info, reload, body} = frame(node, icon, button, "Forgejo", "network", refresh);
  body.classList.add("panel-repos");

  async function refresh(force = false) {
    if (reload.disabled) return;
    reload.disabled = true;
    info.replaceChildren(badge(node, "Checking…"));
    body.replaceChildren();
    try {
      const data = await request(force ? "/api/forgejo/summary?refresh=1" : "/api/forgejo/summary");
      info.replaceChildren(node("code", "", data.base_url));
      if (data.provider) info.append(badge(node, data.provider));
      if (!data.configured) {
        info.append(badge(node, "Not configured", "warn"));
        const setup = node("p", "panel-message", "On the Orbit host, create the token file and restrict access.");
        setup.append(node("code", "panel-command", "chmod 600 ~/.orbit-agy/forgejo.token"),
          "Save a read-only Forgejo token in that file, then refresh.");
        body.append(setup);
        return;
      }
      info.append(data.reachable ? badge(node, "Reachable", "ok") : badge(node, "Unreachable", "bad"));
      if (data.fetched_at) {
        info.append(node("small", "", "Fetched " + new Date(data.fetched_at * 1000).toLocaleTimeString()));
      }
      if (data.error) body.append(node("p", "panel-message error", data.error));
      if (!data.repos.length && !data.error) body.append(node("p", "", "No repositories to show."));
      for (const repo of data.repos) body.append(repoCard(node, repo));
    } catch (error) {
      info.replaceChildren(badge(node, "Unavailable", "bad"));
      body.replaceChildren(node("p", "error", error.message));
    } finally {
      reload.disabled = false;
    }
  }
  return {element, refresh};
}

function remoteList(node, remotes) {
  const card = node("section", "panel-card panel-remotes");
  card.append(node("h3", "", "Configured remotes"));
  if (!remotes.length) {
    card.append(node("p", "", "No remotes configured."));
    return card;
  }
  const rows = node("ul");
  for (const remote of remotes) {
    const row = node("li");
    const name = node("div", "panel-row");
    name.append(node("code", "", remote.name),
      remote.is_local_or_lan ? badge(node, "Local/LAN", "ok") : badge(node, "Other"));
    // The daemon strips credentials and URL parameters. Keep both locations inert.
    const urls = node("dl");
    for (const [label, url] of [["Fetch", remote.fetch_url], ["Push", remote.push_url]]) {
      const value = node("dd");
      value.append(node("code", "", url || "Unavailable"));
      urls.append(node("dt", "", label), value);
    }
    row.append(name, urls);
    rows.append(row);
  }
  card.append(rows);
  return card;
}

function gitComparison(node, data, form) {
  const card = node("article", "panel-card");
  // For a selected destination, branch names the target even on a detached checkout.
  const {current_branch: current = data.branch} = data;
  const heading = node("div", "panel-row");
  const head = node("div", "panel-row");
  head.append(node("small", "", "HEAD"), node("code", "accent", data.short_sha || "No commits yet"));
  heading.append(node("h3", "", current || "Detached HEAD"), head);
  card.append(heading);
  if (data.remotes.length) card.append(form);
  const ref = node("div", "panel-row panel-ref");
  ref.append(node("small", "", data.remote ? "Comparing with" : "Upstream"),
    node("code", "", data.upstream || data.remote_ref || "None"));
  card.append(ref);
  if (data.upstream && data.short_sha) {
    ref.append(commitBadges(node, data.ahead, data.behind));
    card.append(commitList(node, "Unpushed commits", data.unpushed_commits, {total: data.ahead}));
  } else if (data.short_sha) {
    card.append(node("p", "panel-warn", data.remote_ref
      ? "This tracking ref is unavailable locally." : "No upstream available for comparison."));
  }
  return card;
}

export function createGitRemotesPanel({request, node, icon, button, project}) {
  const {element, info, reload, body} = frame(node, icon, button, "Git remotes", "network", refresh);
  const form = node("form", "panel-git-form");
  const remote = node("select");
  const branch = node("input");
  branch.required = true;
  branch.spellcheck = false;
  branch.autocomplete = "off";
  const inspect = button("Inspect", null, "primary", "search");
  inspect.type = "submit";
  const reset = button("Reset", () => load(""));
  for (const [label, control] of [["Remote", remote], ["Branch", branch]]) {
    const field = node("label", "", label);
    field.append(control);
    form.append(field);
  }
  form.append(inspect, reset);
  let query = "";
  form.onsubmit = event => {
    event.preventDefault();
    const target = branch.value.trim();
    if (!remote.value || !target) return;
    return load(`?remote=${encodeURIComponent(remote.value)}&branch=${encodeURIComponent(target)}`);
  };

  function populate(data) {
    const names = data.remotes.map(item => item.name);
    remote.replaceChildren(...names.map(name => {
      const option = node("option", "", name);
      option.value = name;
      return option;
    }));
    // Remote names may contain slashes. Prefer the longest matching prefix.
    const tracked = names.filter(name => data.upstream?.startsWith(name + "/"))
      .sort((a, b) => b.length - a.length)[0];
    remote.value = data.remote || tracked || (names.includes("origin") ? "origin" : names[0]);
    branch.value = tracked && !data.remote ? data.upstream.slice(tracked.length + 1) : data.branch || "";
    reset.hidden = !data.remote;
  }

  function refresh() {
    return load(query);
  }

  async function load(params) {
    if (!project) {
      body.replaceChildren(node("p", "", "Select a project to view its Git remotes."));
      return;
    }
    if (reload.disabled) return;
    reload.disabled = true;
    info.replaceChildren(node("strong", "", project.name), badge(node, "Loading…"));
    body.replaceChildren();
    try {
      const data = await request(`/api/projects/${project.id}/git-remotes` + params);
      if (!Array.isArray(data?.remotes)) throw Error("Git remotes unavailable.");
      if (data.remotes.length) populate(data);
      body.append(gitComparison(node, data, form), remoteList(node, data.remotes));
      query = params;
      info.replaceChildren(node("strong", "", project.name), badge(node, "Local refs only"));
    } catch (error) {
      info.replaceChildren(node("strong", "", project.name), badge(node, "Unavailable", "bad"));
      if (params) {
        reset.hidden = false;
        body.append(form);
      }
      body.append(node("p", "error", error.message));
    } finally {
      reload.disabled = false;
    }
  }
  return {element, refresh};
}

function preview(node, text) {
  const pre = node("pre", "", text);
  pre.tabIndex = 0;
  return pre;
}

function inspection(node, tree) {
  const result = node("div", "panel-inspection");
  const base = /^[0-9a-f]{12,64}$/i.test(tree.base_ref) ? tree.base_ref.slice(0, 8) : tree.base_ref;
  result.append(commitList(node, "Commits ahead of " + base, tree.commits, {tooltip: tree.base_ref}));
  if (tree.status_short) result.append(preview(node, tree.status_short));
  result.append(node("h4", "", "Diff stat"), preview(node, tree.diff_stat || "No changes"));

  // Match the daemon's byte limit even if it sends a larger patch.
  const bytes = new Uint8Array(65536);
  const {read, written} = new TextEncoder().encodeInto(tree.patch, bytes);
  const truncated = tree.patch_truncated || read < tree.patch.length;
  const patch = node("details");
  patch.append(node("summary", "", truncated ? "Patch preview (truncated)" : "Patch preview"),
    preview(node, new TextDecoder().decode(bytes.subarray(0, written)) || "No patch"));
  result.append(patch);
  return result;
}

export function createWorktreesPanel({request, node, icon, button, project, writable, onNotice, onOpenFiles}) {
  const {element, info, reload, body} = frame(node, icon, button, "Worktrees", "folder", refresh);

  function worktreeCard(tree) {
    // Dot segments would navigate away from the worktrees route even when encoded.
    if (!tree.name || tree.name === "." || tree.name === "..") return node("p", "error", "Invalid worktree name.");
    const name = encodeURIComponent(tree.name);
    const card = node("article", "panel-card panel-worktree");
    const heading = node("div", "panel-row");
    const title = node("h3", "", tree.branch || "Detached HEAD");
    title.title = tree.path;
    const badges = commitBadges(node, tree.ahead, tree.behind || null);
    const state = node("span");
    badges.append(state);
    if (tree.orphaned) badges.append(badge(node, "Orphaned", "warn"));
    heading.append(title, badges);
    const ref = node("div", "panel-row panel-ref");
    ref.append(node("code", "accent", tree.short_sha), node("code", "", tree.name));
    if (tree.session_id) ref.append(node("small", "", `Session #${tree.session_id} · ${tree.session_state}`));
    if (tree.changed_files) ref.append(node("small", "", tree.changed_files + " changed"));
    if (tree.untracked_files) ref.append(node("small", "", tree.untracked_files + " untracked"));

    const actions = node("div", "panel-row panel-actions");
    const details = node("div", "panel-details");
    const inspect = button("Inspect", inspectTree, "", "search");
    inspect.setAttribute("aria-expanded", "false");
    const remove = button("Remove", removeTree, "stop", null, true);
    actions.append(inspect);
    if (onOpenFiles) actions.append(button("Files", () => onOpenFiles(project, tree.name), "", "folder"));
    actions.append(remove);
    card.append(heading, ref, actions, details);
    let clean = tree.dirty === false && !tree.changed_files && !tree.untracked_files;
    updateState();

    function updateState() {
      state.textContent = clean ? "Clean" : "Dirty";
      state.className = "panel-badge " + (clean ? "panel-ok" : "panel-warn");
      // A later role upgrade must not enable removal of a dirty checkout.
      if (!clean) delete remove.dataset.write;
      remove.disabled = !clean || !writable();
      remove.title = clean ? "Remove checkout and keep branch" : "Resolve local changes before removing";
    }

    async function inspectTree() {
      if (inspect.disabled || reload.disabled) return;
      if (inspect.getAttribute("aria-expanded") === "true") {
        details.replaceChildren();
        inspect.setAttribute("aria-expanded", "false");
        return;
      }
      inspect.disabled = remove.disabled = true;
      details.replaceChildren(node("p", "", "Loading diff…"));
      try {
        const {worktree} = await request(`/api/projects/${project.id}/worktrees/${name}/diff`);
        clean = clean && worktree.dirty === false;
        details.replaceChildren(inspection(node, worktree));
        inspect.setAttribute("aria-expanded", "true");
      } catch (error) {
        details.replaceChildren(node("p", "error", error.message));
      } finally {
        inspect.disabled = false;
        updateState();
      }
    }

    async function removeTree() {
      if (!clean || !writable() || inspect.disabled || reload.disabled) return;
      const warning = tree.session_id ? `\nSession #${tree.session_id} is ${tree.session_state}.` : "";
      if (!window.confirm(`Remove worktree "${tree.name}"? The branch will be kept.${warning}`)) return;
      reload.disabled = inspect.disabled = remove.disabled = true;
      body.inert = true;
      info.replaceChildren(node("span", "", "Removing " + tree.name + "…"));
      try {
        await request(`/api/projects/${project.id}/worktrees/${name}`, null, "DELETE");
      } catch (error) {
        onNotice?.(error.message);
      } finally {
        body.inert = reload.disabled = false;
        await refresh();
      }
    }
    return card;
  }

  async function refresh() {
    if (!project) {
      body.replaceChildren(node("p", "", "Select a project to view its worktrees."));
      return;
    }
    if (reload.disabled) return;
    reload.disabled = true;
    info.replaceChildren(node("strong", "", project.name), node("span", "", "Loading…"));
    body.replaceChildren();
    try {
      const {worktrees} = await request(`/api/projects/${project.id}/worktrees`);
      info.replaceChildren(node("strong", "", project.name), badge(node, worktrees.length));
      body.replaceChildren(...worktrees.map(worktreeCard));
      if (!worktrees.length) body.append(node("p", "", "No Orbit worktrees in this project."));
    } catch (error) {
      info.replaceChildren(node("strong", "", project.name), badge(node, "Unavailable", "bad"));
      body.replaceChildren(node("p", "error", error.message));
    } finally {
      reload.disabled = false;
    }
  }
  return {element, refresh};
}
