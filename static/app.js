"use strict";
// Bookman front end. All text is inserted as text (never as HTML).
(() => {
  const TOKEN = document.querySelector('meta[name="bookman-token"]').content;
  const $ = (s) => document.querySelector(s);
  const CHUNK = 200; // rows drawn at a time; more are added as you scroll

  // Builds an element. Children are appended as text nodes, never parsed as HTML: this is what keeps titles and notes from running as code.
  function h(tag, props, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === undefined || v === null) continue;
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (k === "list" || k.startsWith("data-") || k.startsWith("aria-")) e.setAttribute(k, v);
      else e[k] = v;
    }
    for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) e.append(c);
    return e;
  }

  const load = (k, d) => { try { const v = JSON.parse(localStorage.getItem("bookman." + k)); return v === null ? d : v; } catch (_) { return d; } };
  const save = (k, v) => { try { localStorage.setItem("bookman." + k, JSON.stringify(v)); } catch (_) {} };

  const DEFAULT_COLLAPSED = ["safari", "chrome", "firefox"]; // sidebar folders shut until opened

  const S = {
    bookmarks: [], rules: [], remind: false, lastExport: null,
    fetchIcons: null, // null: not asked yet; "on" or "off": the user's choice (see askIcons)
    bulkTag: "",      // tag being typed in the bulk bar
    q: "", sort: load("sort", { key: "added", dir: -1 }), group: load("group", "none"),
    include: new Set(), exclude: new Set(), view: load("view", "inbox"),
    // Tag folders folded shut in the sidebar. The browsers' folders start shut: they can hold
    // thousands of bookmarks. Once you open or close any folder, your choice is remembered.
    collapsed: new Set(load("collapsed", DEFAULT_COLLAPSED)),
    selected: new Set(), editing: null, panel: null, stopped: false, visible: [],
  };

  // ------------------------------------------------------------ server
  async function api(path, body) {
    const opts = { method: body === undefined ? "GET" : "POST", headers: { "X-Bookman-Token": TOKEN } };
    if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
    let r;
    try { r = await fetch(path, opts); } catch (_) { setStopped(); throw new Error("Bookman is not running."); }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { const err = new Error(data.error || "Request failed."); err.data = data; throw err; }
    return data;
  }

  let pollTimer = null;
  async function refresh(fromPoll) {
    // While icons are being fetched, poll — but never redraw over something being edited.
    const busy = S.editing !== null || (document.activeElement && document.activeElement.closest("#bulk"));
    const d = await api("/api/state");
    clearTimeout(pollTimer);
    if (d.icons_fetching) pollTimer = setTimeout(() => refresh(true).catch(() => {}), 4000);
    if (fromPoll && busy) return;
    S.bookmarks = d.bookmarks; S.rules = d.rules; S.remind = d.remind; S.lastExport = d.last_export;
    S.fetchIcons = d.fetch_icons;
    const ids = new Set(S.bookmarks.map((b) => b.id));
    for (const id of [...S.selected]) if (!ids.has(id)) S.selected.delete(id);
    render();
    askIcons();
  }

  // ------------------------------------------------------------ site icons: ask first
  // Fetching icons contacts every bookmarked site, which reveals to those sites (and the
  // network) which sites you have bookmarked. So nothing is fetched until the user says yes.
  // Asked once, when there are bookmarks; the answer can be changed in Settings.
  let iconDialog = null;
  function askIcons() {
    if (S.fetchIcons !== null || !S.bookmarks.length || iconDialog) return;
    const answer = (on) => attempt(async () => { iconDialog.close(); await setIcons(on); });
    iconDialog = h("dialog", { class: "ask", "aria-labelledby": "ask-title" },
      h("h2", { id: "ask-title" }, "Fetch icons for your bookmarks?"),
      h("p", {}, "To find each site's icon, Bookman has to contact every site you've bookmarked, directly. " +
        "Those sites, and anyone who can see your network traffic, can then tell which sites you have bookmarked. " +
        "Nothing else is sent, and no third-party service is used."),
      h("p", {}, "Without icons, each bookmark shows a coloured letter. You can change this at any time in Settings."),
      h("div", { class: "buttons" },
        h("button", { type: "button", class: "primary", onclick: answer(true) }, "Fetch icons"),
        h("button", { type: "button", onclick: answer(false) }, "No thanks")));
    // Esc closes without answering, so Bookman asks again next time.
    iconDialog.addEventListener("close", () => { iconDialog.remove(); iconDialog = null; });
    document.body.append(iconDialog);
    iconDialog.showModal();
  }

  async function setIcons(on) {
    const r = await api("/api/settings/icons", { enabled: on });
    S.fetchIcons = r.fetch_icons;
    status(on ? "Site icons are on. They appear as they arrive." : "Site icons are off. Bookman won't contact any site.");
    if (on) await refresh(); // starts polling while icons arrive
    if (S.panel === "settings") rebuildPanel();
  }

  // Update just the bookmarks a change touched (the server sends them back).
  function merge(changed, removedIds) {
    const byId = new Map((changed || []).map((b) => [b.id, b]));
    const removed = new Set(removedIds || []);
    S.bookmarks = S.bookmarks.filter((b) => !removed.has(b.id)).map((b) => {
      const n = byId.get(b.id); byId.delete(b.id); return n || b;
    });
    S.bookmarks.push(...byId.values()); // newly added
    for (const id of removed) S.selected.delete(id);
    render();
  }

  let statusTimer;
  function status(msg, error, action) {
    const el = $("#status");
    el.replaceChildren(msg);
    if (action) el.append(" ", h("button", { type: "button", class: "undo", onclick: () => { el.className = ""; action.fn(); } }, action.label));
    el.className = error ? "show error" : "show";
    clearTimeout(statusTimer);
    statusTimer = setTimeout(() => { el.className = ""; }, error || action ? 8000 : 3500);
  }
  // Wraps an action so any error shows in the status bar instead of failing silently.
  const attempt = (fn) => async (...a) => { try { await fn(...a); } catch (e) { status(e.message, true); } };

  function setStopped() { if (!S.stopped) { S.stopped = true; renderBanners(); } }

  // ------------------------------------------------------------ helpers
  const tagsOf = (b) => b.folder_tags.concat(b.user_tags);
  const label = (b) => b.title || b.url;
  const splitTags = (s) => s.split(",").map((t) => t.trim()).filter(Boolean);
  const fmtDate = (ts) => new Date(ts * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  const cmpStr = (a, b) => a.localeCompare(b, undefined, { sensitivity: "base", numeric: true });
  // True if tags include t or anything inside it (t is a lower-case tag or folder path).
  const hasTag = (tags, t) => tags.some((x) => { const l = x.toLowerCase(); return l === t || l.startsWith(t + "/"); });

  function cmpPath(a, b) {
    const pa = a.split("/"), pb = b.split("/");
    for (let i = 0; i < Math.min(pa.length, pb.length); i++) { const c = cmpStr(pa[i], pb[i]); if (c) return c; }
    return pa.length - pb.length;
  }

  // Stand-in for a missing site icon: the site's first letter on a colour derived from its name, so it's stable.
  function letterIcon(b) {
    const key = b.site || b.title || "?";
    let n = 0;
    for (const c of key) n = (n * 31 + c.charCodeAt(0)) >>> 0;
    const e = h("span", { class: "fav letter", "aria-hidden": "true" }, (b.site || b.title || "?").charAt(0).toUpperCase());
    e.style.backgroundColor = `hsl(${n % 360}, 42%, 46%)`;
    return e;
  }

  function favicon(b) {
    if (!b.icon) return letterIcon(b);
    return h("img", {
      class: "fav", src: "/icon?h=" + encodeURIComponent(b.icon), alt: "", loading: "lazy", width: 20, height: 20,
      onerror: (e) => e.target.replaceWith(letterIcon(b)),
    });
  }

  function link(b) {
    if (/^https?:\/\//i.test(b.url)) return h("a", { href: b.url, target: "_blank", rel: "noopener noreferrer" }, label(b));
    return h("span", { class: "nolink", title: "Not a web link, so it can't be opened from here" }, label(b));
  }

  // ------------------------------------------------------------ tag suggestions
  // Safari's built-in suggestion list is small and can't be styled, so Bookman draws its own:
  // tall, with counts, prefix matches first. Opens when you click, type or press ↓;
  // ↑/↓ move, Return or Tab picks, Esc closes.
  const SG = { box: null, owner: null, opts: null, items: [], active: -1 };

  function tagCounts() {
    const m = new Map();
    for (const b of S.bookmarks) if (b.archived_at === null) for (const t of b.user_tags) m.set(t, (m.get(t) || 0) + 1);
    return m;
  }

  function closeSuggest() { if (SG.box) SG.box.hidden = true; SG.active = -1; SG.owner = null; }

  function showSuggest(input, opts) {
    if (!SG.box) {
      SG.box = h("div", { class: "suggest", role: "listbox" });
      document.body.append(SG.box);
      window.addEventListener("scroll", closeSuggest, true);
      window.addEventListener("resize", closeSuggest);
    }
    const parts = input.value.split(",");
    const q = (opts.multi ? parts[parts.length - 1] : input.value).trim().toLowerCase();
    const used = new Set(opts.multi ? parts.slice(0, -1).map((p) => p.trim().toLowerCase()) : []);
    const counts = tagCounts();
    const items = [...counts.keys()]
      .filter((t) => !used.has(t.toLowerCase()) && (!q || t.toLowerCase().includes(q)))
      .sort((a, b) => (b.toLowerCase().startsWith(q) - a.toLowerCase().startsWith(q)) || cmpStr(a, b));
    if (!items.length || (items.length === 1 && items[0].toLowerCase() === q)) { closeSuggest(); return; }
    Object.assign(SG, { owner: input, opts, items, active: -1 });
    SG.box.replaceChildren(...items.map((t) => h("div", {
      class: "opt", role: "option",
      onmousedown: (e) => { e.preventDefault(); pickSuggest(t); },
    }, h("span", {}, t), h("span", { class: "n" }, String(counts.get(t))))));
    const r = input.getBoundingClientRect();
    SG.box.style.left = r.left + "px";
    SG.box.style.top = (r.bottom + 4) + "px";
    SG.box.style.minWidth = Math.max(r.width, 280) + "px";
    SG.box.style.maxHeight = Math.max(200, window.innerHeight - r.bottom - 20) + "px";
    SG.box.hidden = false;
  }

  function highlightSuggest(i) {
    SG.active = i;
    [...SG.box.children].forEach((el, n) => el.classList.toggle("on", n === i));
    if (SG.box.children[i]) SG.box.children[i].scrollIntoView({ block: "nearest" });
  }

  function pickSuggest(t) {
    const { owner: input, opts } = SG;
    if (!input) return;
    if (opts.multi) {
      const parts = input.value.split(",").slice(0, -1).map((p) => p.trim()).filter(Boolean);
      input.value = parts.concat(t).join(", ") + ", ";
    } else {
      input.value = t;
    }
    closeSuggest();
    input.dispatchEvent(new Event("input"));
    closeSuggest();
    if (opts.onPick) opts.onPick(t);
  }

  // Attach suggestions to a tag input. Call before adding the input's own Return handler.
  function suggest(input, opts = {}) {
    input.setAttribute("autocomplete", "off");
    input.addEventListener("input", () => showSuggest(input, opts));
    input.addEventListener("click", () => showSuggest(input, opts)); // not on focus: the bulk bar focuses itself
    input.addEventListener("blur", () => setTimeout(() => { if (SG.owner === input) closeSuggest(); }, 120));
    input.addEventListener("keydown", (e) => {
      const open = SG.owner === input && SG.box && !SG.box.hidden;
      if (!open) { if (e.key === "ArrowDown") { e.preventDefault(); showSuggest(input, opts); } return; }
      if (e.key === "ArrowDown") { e.preventDefault(); highlightSuggest(Math.min(SG.active + 1, SG.items.length - 1)); }
      else if (e.key === "ArrowUp") { e.preventDefault(); highlightSuggest(Math.max(SG.active - 1, 0)); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeSuggest(); }
      else if ((e.key === "Enter" || e.key === "Tab") && SG.active >= 0) {
        e.preventDefault(); e.stopImmediatePropagation(); pickSuggest(SG.items[SG.active]);
      }
    });
    return input;
  }

  // ------------------------------------------------------------ filtering and sorting
  function inView(b) {
    if ((S.view === "archive") !== (b.archived_at !== null)) return false; // the Archive is its own view
    if (S.view === "inbox" && b.user_tags.length) return false;             // Inbox: no tags of your own yet
    if (S.view === "untagged" && tagsOf(b).length) return false;
    if (S.view === "gone" && b.in_safari !== 0) return false;
    if (S.view === "app" && b.in_safari !== null) return false;
    return true;
  }

  // Is the bookmark shown? The view, then tag filters, then every search word.
  function matches(b, terms) {
    if (!inView(b)) return false;
    const tags = tagsOf(b);
    for (const t of S.include) if (!hasTag(tags, t)) return false;
    for (const t of S.exclude) if (hasTag(tags, t)) return false;
    if (!terms.length) return true;
    const hay = (b.title + " " + b.url + " " + b.notes + " " + tags.join(" ")).toLowerCase();
    return terms.every((t) => hay.includes(t));
  }

  function sorter() {
    const { key, dir } = S.sort;
    const order = (b) => (b.safari_order === null ? Infinity : b.safari_order);
    const tie = (a, b) => (order(a) - order(b)) || cmpStr(label(a), label(b)) || 0;
    const primary = {
      title: (a, b) => cmpStr(label(a), label(b)),
      site: (a, b) => cmpStr(a.site, b.site),
      added: (a, b) => a.created_at - b.created_at,
      updated: (a, b) => a.updated_at - b.updated_at,
      order: (a, b) => (order(a) === order(b) ? 0 : order(a) === Infinity ? -dir : order(b) === Infinity ? dir : order(a) - order(b)),
    }[key] || (() => 0);
    // Safari's export has no dates, so for "Date added" fall back to Safari's order in the same
    // direction: Safari appends new bookmarks at the end, so newest-first = reverse Safari order.
    if (key === "added") return (a, b) => dir * primary(a, b) || dir * (order(a) - order(b)) || cmpStr(label(a), label(b));
    return (a, b) => dir * primary(a, b) || tie(a, b);
  }

  function visible() {
    const terms = S.q.toLowerCase().split(/\s+/).filter(Boolean);
    return S.bookmarks.filter((b) => matches(b, terms)).sort(sorter());
  }

  function grouped(items) {
    if (S.group === "none") return [[null, items]];
    const m = new Map();
    const put = (k, b) => { if (!m.has(k)) m.set(k, []); m.get(k).push(b); };
    for (const b of items) {
      if (S.group === "site") put(b.site || "(no site)", b);
      else { const t = tagsOf(b); if (!t.length) put("(untagged)", b); for (const x of t) put(x, b); }
    }
    return [...m.entries()].sort((a, b) => cmpPath(a[0], b[0]));
  }

  // ------------------------------------------------------------ rendering
  function render() { renderBanners(); renderSidebar(); renderPanel(); renderBulk(); renderList(); }

  function renderBanners() {
    const el = $("#banners"); el.replaceChildren();
    if (S.stopped) {
      el.append(h("div", { class: "banner error" },
        "Bookman has stopped (it shuts down after 10 minutes unused). Start it again with ",
        h("b", {}, "bookman"), " in Terminal or ", h("b", {}, "Bookman"), " in Spotlight, then reload this page."));
      return;
    }
    if (!S.bookmarks.length) {
      el.append(h("div", { class: "banner" }, "No bookmarks yet. ",
        h("button", { type: "button", onclick: () => openPanel("import") }, "Import your Safari export"),
        " or ", h("button", { type: "button", onclick: () => openPanel("add") }, "add one")));
    } else if (S.remind) {
      const when = S.lastExport ? `Your last export was ${Math.floor((Date.now() / 1000 - S.lastExport) / 86400)} days ago.` : "You haven't exported a backup yet.";
      el.append(h("div", { class: "banner warn" }, when + " This folder isn't backed up, so keep a copy elsewhere. ",
        h("button", { type: "button", onclick: () => openPanel("export") }, "Export now")));
    }
  }

  // Views, then every tag with its count. A folder's count includes everything inside it.
  function renderSidebar() {
    const sb = $("#sidebar"); sb.replaceChildren();
    const counts = new Map();
    let untagged = 0, gone = 0, app = 0;
    const userTags = new Map();
    const live = S.bookmarks.filter((b) => b.archived_at === null);
    const archived = S.bookmarks.length - live.length;
    for (const b of live) {
      const names = new Set();
      for (const t of tagsOf(b)) { const p = t.split("/"); for (let i = 1; i <= p.length; i++) names.add(p.slice(0, i).join("/")); }
      if (!names.size) untagged++;
      for (const n of names) { const k = n.toLowerCase(); const e = counts.get(k) || { name: n, n: 0 }; e.n++; counts.set(k, e); }
      for (const t of b.user_tags) userTags.set(t.toLowerCase(), t);
      if (b.in_safari === 0) gone++;
      if (b.in_safari === null) app++;
    }
    $("#taglist").replaceChildren(...[...userTags.values()].sort(cmpStr).map((t) => h("option", { value: t })));

    const view = (key, text, n, tip) => h("button", {
      type: "button", class: "item" + (S.view === key ? " on" : ""), title: tip,
      onclick: () => { S.view = key; save("view", key); S.selected.clear(); render(); },
    }, h("span", {}, text), h("span", { class: "n" }, String(n)));
    const inbox = live.filter((b) => !b.user_tags.length).length;
    sb.append(h("h2", {}, "Show"),
      view("inbox", "Inbox", inbox, "Bookmarks without a tag of yours. Add a tag or archive them to clear them from here."),
      view("all", "All bookmarks", live.length));
    if (untagged) sb.append(view("untagged", "Untagged", untagged));
    if (app) sb.append(view("app", "Not from Safari", app));
    if (gone) sb.append(view("gone", "Not in Safari any more", gone));
    if (archived) sb.append(view("archive", "Archive", archived));

    sb.append(h("h2", {}, "Tags"));
    if (!counts.size) sb.append(h("p", { class: "hint" }, "No tags yet."));
    const keys = [...counts.keys()];
    const hasKids = new Set(keys.filter((k) => keys.some((o) => o.startsWith(k + "/"))));
    const folded = (k) => { const p = k.split("/"); for (let i = 1; i < p.length; i++) if (S.collapsed.has(p.slice(0, i).join("/"))) return true; return false; };
    for (const [k, e] of [...counts.entries()].sort((a, b) => cmpPath(a[1].name, b[1].name))) {
      if (folded(k)) continue; // inside a collapsed folder
      const depth = e.name.split("/").length - 1;
      const cls = "item tag" + (S.include.has(k) ? " on" : "") + (S.exclude.has(k) ? " off" : "");
      const open = !S.collapsed.has(k);
      const twisty = hasKids.has(k)
        ? h("span", {
            class: "twisty", title: open ? "Collapse" : "Expand",
            onclick: (ev) => {
              ev.stopPropagation();
              if (open) S.collapsed.add(k); else S.collapsed.delete(k);
              save("collapsed", [...S.collapsed]); renderSidebar();
            },
          }, open ? "▾" : "▸")
        : h("span", { class: "twisty" });
      const btn = h("button", {
        type: "button", class: cls, title: e.name + "\nClick to show. ⌘-click to narrow further. Option-click to hide.",
        onclick: (ev) => toggleTag(k, ev.altKey, ev.metaKey),
      }, h("span", {}, twisty, e.name.split("/").pop()), h("span", { class: "n" }, String(e.n)));
      btn.style.paddingLeft = (8 + depth * 14) + "px";
      sb.append(btn);
    }
    if (S.include.size || S.exclude.size) {
      sb.append(h("button", { type: "button", class: "clear", onclick: () => { S.include.clear(); S.exclude.clear(); render(); } }, "Clear tag filters"));
    }
    sb.append(h("p", { class: "hint" }, "Click a tag to show it. ⌘-click more tags to narrow further. Option-click to hide a tag. Click ▸ to open a folder."));
  }

  // A plain click shows just that tag (click it again to clear). ⌘-click adds it to the
  // filter, narrowing to bookmarks with every chosen tag. Option-click hides it.
  function toggleTag(k, exclude, add) {
    const a = exclude ? S.exclude : S.include, b = exclude ? S.include : S.exclude;
    b.delete(k);
    if (!exclude && !add) {
      const only = S.include.size === 1 && S.include.has(k) && !S.exclude.size;
      S.include.clear(); S.exclude.clear();
      if (!only) S.include.add(k);
    } else if (a.has(k)) a.delete(k); else a.add(k);
    // The Inbox hides your own tags and Untagged hides every tag, so filtering by one there
    // would always show nothing: switch to All bookmarks instead.
    if (!exclude && a.has(k)) {
      const own = S.bookmarks.some((x) => hasTag(x.user_tags, k));
      if (S.view === "untagged" || (S.view === "inbox" && own)) { S.view = "all"; save("view", "all"); }
    }
    S.selected.clear();
    render();
  }

  function chip(t, kind) {
    return h("button", {
      type: "button", class: "chip " + kind,
      title: (kind === "folder" ? (t.split("/")[0] + " folder") : "Your tag") + " — click to filter",
      onclick: () => toggleTag(t.toLowerCase(), false),
    }, t);
  }

  // Draws the list in chunks of CHUNK rows; more are added as you scroll (drawMore).
  function renderList() {
    const items = visible();
    S.visible = items;
    const entries = [];
    for (const [name, list] of grouped(items)) {
      if (name !== null) entries.push({ group: name, n: list.length });
      entries.push(...list);
    }
    // Redraw at least as many rows as were showing, so the scroll position holds after an edit.
    const keep = Math.max(CHUNK, drawn);
    $("#rows").replaceChildren();
    drawn = 0;
    pending = entries;
    drawMore(keep);
    const pool = S.bookmarks.filter(inView).length;
    const noun = S.view === "archive" ? "archived bookmarks" : "bookmarks";
    const empty = { archive: "The Archive is empty.", inbox: "Your Inbox is empty: everything has a tag of yours or is archived." };
    $("#count").textContent = pool ? (items.length !== pool ? `${items.length} of ${pool} ${noun}` : `${items.length} ${noun}`)
      : (S.bookmarks.length ? empty[S.view] || "" : "");
    for (const th of document.querySelectorAll("th[data-sort]")) {
      th.className = th.dataset.sort === S.sort.key ? (S.sort.dir < 0 ? "sorted desc" : "sorted asc") : "";
    }
    $("#sort").value = S.sort.key;
    $("#dir").textContent = S.sort.dir < 0 ? "↓" : "↑";
    $("#group").value = S.group;
    syncAll();
  }

  let pending = [], drawn = 0;
  const moreObserver = new IntersectionObserver((seen) => {
    if (seen.some((e) => e.isIntersecting)) drawMore(CHUNK);
  }, { rootMargin: "1000px" });

  function drawMore(count) {
    const tbody = $("#rows");
    const old = $("#more");
    if (old) { moreObserver.unobserve(old); old.remove(); }
    const frag = document.createDocumentFragment();
    for (const e of pending.splice(0, count)) {
      frag.append(e.group !== undefined
        ? h("tr", { class: "group" }, h("td", { colSpan: 6 }, `${e.group}  ·  ${e.n}`))
        : (S.editing === e.id ? editRow(e) : row(e)));
      drawn++;
    }
    tbody.append(frag);
    if (pending.length) {
      const more = h("tr", { id: "more" }, h("td", { colSpan: 6, class: "more" }, `${pending.length} more…`));
      tbody.append(more);
      moreObserver.observe(more);
    }
  }

  function syncAll() {
    const all = $("#all");
    const n = S.visible.filter((b) => S.selected.has(b.id)).length;
    all.checked = n > 0 && n === S.visible.length;
    all.indeterminate = n > 0 && n < S.visible.length;
  }

  function row(b) {
    const cb = h("input", {
      type: "checkbox", checked: S.selected.has(b.id), "aria-label": "Select",
      onchange: (e) => { if (e.target.checked) S.selected.add(b.id); else S.selected.delete(b.id); renderBulk(); syncAll(); },
    });
    // Icon and text side by side, so a long title wraps under itself, not under the icon.
    const text = h("div", { class: "text" }, link(b));
    if (b.in_safari === 0) text.append(h("span", { class: "badge", title: "Not in your latest Safari export" }, "not in Safari"));
    if (b.notes) text.append(h("div", { class: "notes" }, b.notes));
    const title = h("td", { class: "title" }, h("div", { class: "titlebox" }, favicon(b), text));
    return h("tr", {},
      h("td", { class: "sel" }, cb),
      title,
      h("td", { class: "site" }, b.site),
      h("td", { class: "tags" }, b.folder_tags.map((t) => chip(t, "folder")), b.user_tags.map((t) => chip(t, "user"))),
      h("td", { class: "date", title: new Date(b.created_at * 1000).toLocaleString() }, fmtDate(b.created_at)),
      h("td", { class: "actions" }, S.view === "archive"
        ? [h("button", { type: "button", class: "quiet", onclick: () => setArchived([b.id], false) }, "Restore"),
           h("button", { type: "button", class: "quiet danger", onclick: () => removeBookmarks([b.id]) }, "Delete")]
        : [h("button", { type: "button", class: "quiet", onclick: () => { S.editing = b.id; renderList(); } }, "Edit"),
           h("button", { type: "button", class: "quiet", onclick: () => setArchived([b.id], true) }, "Archive")]));
  }

  function field(text, input) { return h("label", { class: "field" }, h("span", {}, text), input); }

  function editRow(b) {
    const f = {
      title: h("input", { type: "text", value: b.title, placeholder: "Title" }),
      url: h("input", { type: "text", value: b.url, spellcheck: false }),
      tags: suggest(h("input", { type: "text", value: b.user_tags.join(", "), placeholder: "Comma-separated" }), { multi: true }),
      notes: h("textarea", { value: b.notes, rows: 2, placeholder: "Notes" }),
    };
    const cancel = () => { S.editing = null; renderList(); };
    const submit = attempt(async () => {
      const r = await api(`/api/bookmarks/${b.id}`, { title: f.title.value, url: f.url.value, tags: splitTags(f.tags.value), notes: f.notes.value });
      S.editing = null;
      merge(r.bookmarks);
      status("Saved.");
    });
    const form = h("form", {
      class: "edit",
      onsubmit: (e) => { e.preventDefault(); submit(); },
      onkeydown: (e) => { if (e.key === "Escape") cancel(); },
    },
      field("Title", f.title), field("Link", f.url), field("Your tags", f.tags),
      b.folder_tags.length ? h("p", { class: "hint" }, "Browser folders: " + b.folder_tags.join(", ") + ". Change these in the browser, then re-import.") : null,
      field("Notes", f.notes),
      h("div", { class: "buttons" }, h("button", { type: "submit", class: "primary" }, "Save"), h("button", { type: "button", onclick: cancel }, "Cancel")));
    setTimeout(() => f.title.focus(), 0);
    return h("tr", { class: "editing" }, h("td", { colSpan: 6 }, form));
  }

  const setArchived = attempt(async (ids, archived) => {
    const r = await api("/api/bookmarks/archive", { ids, archived });
    for (const id of ids) S.selected.delete(id);
    merge(r.bookmarks);
    const n = ids.length === 1 ? "1 bookmark" : `${ids.length} bookmarks`;
    status(archived ? `Moved ${n} to the Archive.` : `Restored ${n}.`, false, { label: "Undo", fn: () => setArchived(ids, !archived) });
  });

  const removeBookmarks = attempt(async (ids) => {
    const what = ids.length === 1 ? `"${label(S.bookmarks.find((b) => b.id === ids[0]) || {})}"` : `${ids.length} bookmarks`;
    if (!confirm(`Permanently delete ${what}? This can't be undone.\n\nIf it's still in Safari or Chrome, the next import will bring it back as a visible bookmark. Keeping it in the Archive keeps it hidden.`)) return;
    const r = await api("/api/bookmarks/delete", { ids });
    merge([], r.deleted);
    status(ids.length === 1 ? "Deleted." : `Deleted ${ids.length} bookmarks.`);
  });

  function renderBulk() {
    const bar = $("#bulk");
    const wasOpen = !bar.hidden;
    const hadFocus = bar.contains(document.activeElement) && document.activeElement.tagName === "INPUT";
    bar.replaceChildren();
    const ids = [...S.selected];
    bar.hidden = !ids.length;
    if (!ids.length) return;
    // A tag being typed survives selection changes; it's cleared once applied.
    const input = h("input", { type: "text", placeholder: "tag", "aria-label": "Tag", value: S.bulkTag || "" });
    const bulk = (key) => attempt(async () => {
      const tags = splitTags(input.value);
      if (!tags.length) { input.focus(); return; }
      const r = await api("/api/tags/bulk", { ids, [key]: tags });
      if (key === "add" && S.view === "inbox") S.selected.clear(); // they've left the Inbox
      S.bulkTag = ""; // start fresh for the next tag
      merge(r.bookmarks);
      status(key === "add" ? "Tag added." : "Tag removed.");
    });
    const clear = h("button", { type: "button", class: "quiet", onclick: () => { S.selected.clear(); renderBulk(); renderList(); } }, "Clear selection");
    if (S.view === "archive") {
      bar.append(h("b", {}, `${ids.length} selected`),
        h("button", { type: "button", onclick: () => setArchived(ids, false) }, "Restore"),
        h("button", { type: "button", class: "danger", onclick: () => removeBookmarks(ids) }, "Delete permanently"), clear);
      return;
    }
    // Once a tag is entered, Add tag is the default: highlighted, and what Return does.
    const add = h("button", { type: "button", onclick: bulk("add") }, "Add tag");
    const sync = () => { S.bulkTag = input.value; add.classList.toggle("primary", input.value.trim() !== ""); };
    suggest(input, { onPick: () => bulk("add")() }); // picking a suggestion applies it straight away
    input.addEventListener("input", sync);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && input.value.trim()) { e.preventDefault(); bulk("add")(); }
    });
    sync();
    bar.append(h("b", {}, `${ids.length} selected`), input, add,
      h("button", { type: "button", onclick: bulk("remove") }, "Remove tag"),
      h("button", { type: "button", onclick: () => setArchived(ids, true) }, "Archive"), clear);
    if (!wasOpen || hadFocus) input.focus(); // ready to type as soon as something is selected
  }

  // ------------------------------------------------------------ panels
  function openPanel(name) { S.panel = S.panel === name ? null : name; renderPanel(); }

  function renderPanel() {
    const el = $("#panel");
    for (const b of document.querySelectorAll("[data-panel]")) b.classList.toggle("on", b.dataset.panel === S.panel);
    if (!S.panel) { el.hidden = true; el.replaceChildren(); return; }
    if (el.dataset.showing === S.panel && !el.hidden) return; // keep what the user is typing
    el.dataset.showing = S.panel;
    el.hidden = false;
    const close = h("button", { type: "button", class: "quiet close", onclick: () => { S.panel = null; el.dataset.showing = ""; renderPanel(); } }, "Close");
    const build = { add: addPanel, import: importPanel, export: exportPanel, tags: tagsPanel, rules: rulesPanel, settings: settingsPanel }[S.panel];
    el.replaceChildren(close, ...build());
  }
  function rebuildPanel() { $("#panel").dataset.showing = ""; renderPanel(); }

  function addPanel() {
    const f = {
      url: h("input", { type: "text", placeholder: "https://…", spellcheck: false, required: true }),
      title: h("input", { type: "text", placeholder: "Title" }),
      tags: suggest(h("input", { type: "text", placeholder: "Comma-separated" }), { multi: true }),
      notes: h("textarea", { rows: 2, placeholder: "Notes (optional)" }),
    };
    const submit = attempt(async () => {
      let r;
      try {
        r = await api("/api/bookmarks", { url: f.url.value, title: f.title.value, tags: splitTags(f.tags.value), notes: f.notes.value });
      } catch (e) {
        if (e.data && e.data.archived_id && confirm("That link is in your Archive. Restore it?")) {
          for (const i of Object.values(f)) i.value = "";
          await setArchived([e.data.archived_id], false);
          return;
        }
        throw e;
      }
      for (const i of Object.values(f)) i.value = "";
      f.url.focus();
      merge(r.bookmarks);
      status("Bookmark added.");
    });
    setTimeout(() => f.url.focus(), 0);
    return [h("h2", {}, "Add a bookmark"),
      h("form", { class: "edit", onsubmit: (e) => { e.preventDefault(); submit(); } },
        field("Link", f.url), field("Title", f.title), field("Tags", f.tags), field("Notes", f.notes),
        h("div", { class: "buttons" }, h("button", { type: "submit", class: "primary" }, "Add")))];
  }

  // Base64 for an uploaded file, in slices: one big String.fromCharCode call overflows the stack.
  function b64(buf) {
    const bytes = new Uint8Array(buf);
    let s = "";
    for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(s);
  }

  // Choose a file, see the preview, then Apply sends the same file again to make the changes.
  function importPanel() {
    const out = h("div", { class: "preview" });
    const file = h("input", { type: "file", accept: ".plist,.zip,.html,.htm" });
    const source = h("select", { "aria-label": "Import from" },
      h("option", { value: "safari" }, "Safari"),
      h("option", { value: "chrome" }, "Chrome or Firefox export"));
    const help = h("p", {});
    const setHelp = () => {
      help.textContent = source.value === "chrome"
        ? "In Chrome, open chrome://bookmarks, click ⋮ (top right) › Export bookmarks, then choose that file here. Chrome bookmarks are added with their real dates, and Chrome folders become tags under Chrome/…. Your Safari bookmarks are not changed, except that ones also in Chrome get Chrome's earlier date."
        : "Best: a copy of Safari's Bookmarks.plist, which includes dates and your Reading List. In Finder press ⇧⌘G, go to ~/Library/Safari, and Option-drag Bookmarks.plist into your data folder (bookman where shows it), not the code folder. Safari's own export (File › Export, the .zip) also works, but has no dates or Reading List. You'll see what will change before anything is applied. A backup is saved first, and Safari itself is never changed.";
    };
    setHelp();
    source.addEventListener("change", () => { setHelp(); file.value = ""; out.replaceChildren(); });
    file.addEventListener("change", attempt(async () => {
      const f = file.files[0];
      if (!f) return;
      const data = b64(await f.arrayBuffer());
      out.replaceChildren("Reading…");
      let p;
      const src = source.value;
      try { p = await api("/api/import/preview", { data, source: src }); } catch (e) { out.replaceChildren(); file.value = ""; throw e; }
      const apply = attempt(async () => {
        let r;
        try {
          r = await api("/api/import/apply", { data, source: src });
        } catch (e) {
          // Disk too full for the import's backup, but deleting older backups would make room:
          // only with the user's say-so, delete them (keeping the newest) and try again.
          const d = e.data || {};
          if (!d.can_make_room) throw e;
          const n = d.older_backups === 1 ? "1 older backup" : `${d.older_backups} older backups`;
          if (!confirm(`Your disk is nearly full, so there isn't room for this import and the backup saved before it.\n\n` +
            `Delete ${n} (${fmtSize(d.older_bytes)}) to make room? Your newest backup is kept, and the import saves a new one.`)) return;
          r = await api("/api/import/apply", { data, source: src, make_room: true });
        }
        S.panel = null; rebuildPanel();
        await refresh();
        status(src === "chrome"
          ? `Chrome import done: ${r.counts.new} new, ${r.counts.dated} given their real date.`
          : `Import done: ${r.counts.new} new, ${r.counts.updated} updated, ${r.counts.gone} no longer in Safari.`);
      });
      out.replaceChildren(summary(p),
        h("div", { class: "buttons" },
          h("button", { type: "button", class: "primary", onclick: apply }, "Apply import"),
          h("button", { type: "button", onclick: () => { file.value = ""; out.replaceChildren(); } }, "Cancel")));
    }));
    return [h("h2", {}, "Import"), h("label", { class: "ctl" }, "From", source), help, file, out];
  }

  function summary(p) {
    const c = p.counts;
    const rows = p.source === "chrome" ? [
      ["new", "New"], ["known", "Already in Bookman (Chrome folders added as tags)"],
      ["dated", "Get their real date from Chrome"], ["skipped", "Skipped because the link isn't valid"],
    ] : [
      ["new", "New"], ["updated", "Updated from Safari"], ["kept_edits", "Changed in Safari, keeping your edited title"],
      ["back", "Back in Safari"], ["gone", "No longer in Safari (kept and flagged, not deleted)"],
      ["archived", "Already archived (stay in the Archive)"],
      ["dated", "Get an earlier, real date"], ["skipped", "Skipped because the link isn't valid"],
    ];
    return h("div", {},
      h("p", {}, `${c.total} bookmarks in this export (duplicate links count once).` + (p.source === "chrome" ? "" : ` ${c.unchanged} unchanged.`)),
      rows.filter(([k]) => c[k]).map(([k, text]) => !p.examples[k] ? h("p", {}, `${text}: ${c[k]}`) : h("details", {},
        h("summary", {}, `${text}: ${c[k]}`),
        h("ul", {}, p.examples[k].map((t) => h("li", {}, t)), c[k] > p.examples[k].length ? h("li", {}, `…and ${c[k] - p.examples[k].length} more`) : null))),
      !rows.some(([k]) => c[k]) ? h("p", {}, "Nothing to change.") : null);
  }

  // Exports are fetched with the token (a plain link can't send it), then saved through a temporary link.
  const download = (fmt) => attempt(async () => {
    let r;
    try { r = await fetch(`/api/export?format=${fmt}`, { headers: { "X-Bookman-Token": TOKEN } }); } catch (_) { setStopped(); throw new Error("Bookman is not running."); }
    if (!r.ok) throw new Error("Export failed.");
    const url = URL.createObjectURL(await r.blob());
    const d = new Date();
    const stamp = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
    const a = h("a", { href: url, download: `bookman-${stamp}.${fmt}` });
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    await refresh();
    status("Exported to your Downloads folder.");
  });

  function exportPanel() {
    return [h("h2", {}, "Export"),
      h("p", {}, "Files are saved to your Downloads folder. Move the backup somewhere other than this Mac's disk, ideally encrypted."),
      h("div", { class: "buttons" },
        h("button", { type: "button", class: "primary", onclick: download("json") }, "Full backup (.json)"),
        h("button", { type: "button", onclick: download("html") }, "For Safari (.html)")),
      h("p", { class: "hint" }, "The .json backup keeps everything: tags, notes and dates. To restore it: bookman restore FILE.json. The .html file can be imported into Safari but leaves out your tags and notes.")];
  }

  function tagsPanel() {
    const counts = new Map();
    for (const b of S.bookmarks) for (const t of b.user_tags) counts.set(t, (counts.get(t) || 0) + 1);
    const names = [...counts.keys()].sort(cmpStr);
    const rename = (t) => attempt(async () => {
      const n = prompt(`Rename "${t}" to:\n(Use an existing tag's name to merge them.)`, t);
      if (!n || n.trim() === t) return;
      await api("/api/tags/rename", { old: t, new: n.trim() });
      S.include.clear(); S.exclude.clear();
      await refresh(); rebuildPanel();
      status("Tag renamed.");
    });
    const del = (t) => attempt(async () => {
      const rules = S.rules.filter((r) => r.tag.toLowerCase() === t.toLowerCase()).length;
      const also = rules ? `\n\nThis also deletes ${rules === 1 ? "the auto-tag rule" : `the ${rules} auto-tag rules`} that add it, so it doesn't come back.` : "";
      if (!confirm(`Remove the tag "${t}" from ${counts.get(t)} bookmark(s)? The bookmarks themselves stay.${also}`)) return;
      await api("/api/tags/delete", { name: t });
      S.include.delete(t.toLowerCase());
      await refresh(); rebuildPanel();
      status("Tag removed.");
    });
    return [h("h2", {}, "Your tags"),
      names.length ? h("table", { class: "mini" }, h("tbody", {}, names.map((t) => h("tr", {},
        h("td", {}, t), h("td", { class: "n" }, String(counts.get(t))),
        h("td", {}, h("button", { type: "button", class: "quiet", onclick: rename(t) }, "Rename"),
          h("button", { type: "button", class: "quiet danger", onclick: del(t) }, "Delete"))))))
        : h("p", {}, "You haven't created any tags yet. Add them when editing a bookmark, or select several bookmarks and use Add tag."),
      h("p", { class: "hint" }, "Tags from Safari and Chrome folders aren't listed here. They come from those browsers.")];
  }

  function rulesPanel() {
    const domain = h("input", { type: "text", placeholder: "github.com", spellcheck: false });
    const tag = suggest(h("input", { type: "text", placeholder: "tag" }));
    const add = attempt(async () => {
      await api("/api/rules", { domain: domain.value, tag: tag.value });
      await refresh(); rebuildPanel();
      status("Rule added. New bookmarks from that site get the tag; use Apply to tag existing ones.");
    });
    const remove = (id) => attempt(async () => { await api("/api/rules/delete", { id }); await refresh(); rebuildPanel(); });
    const applyAll = attempt(async () => {
      const r = await api("/api/rules/apply", {});
      await refresh();
      status(r.added ? `Added ${r.added} tag(s).` : "Every bookmark already has its rule tags.");
    });
    return [h("h2", {}, "Auto-tag rules"),
      h("p", {}, "Bookmarks from a site automatically get a tag, for example github.com → dev. Subdomains count too. Rules run on new bookmarks and imports."),
      S.rules.length ? h("table", { class: "mini" }, h("tbody", {}, S.rules.map((r) => h("tr", {},
        h("td", {}, r.domain), h("td", {}, "→"), h("td", {}, r.tag),
        h("td", {}, h("button", { type: "button", class: "quiet danger", onclick: remove(r.id) }, "Remove"))))))
        : h("p", { class: "hint" }, "No rules yet."),
      h("form", { class: "inline", onsubmit: (e) => { e.preventDefault(); add(); } },
        domain, h("span", {}, "→"), tag, h("button", { type: "submit" }, "Add rule")),
      S.rules.length ? h("div", { class: "buttons" }, h("button", { type: "button", onclick: applyAll }, "Apply rules to all bookmarks")) : null];
  }

  // Settings: site icons, and deleting what Bookman keeps on this Mac.
  function settingsPanel() {
    const box = h("input", { type: "checkbox", checked: S.fetchIcons === "on",
      onchange: attempt(async () => { await setIcons(box.checked); }) });
    const data = h("div", {}, h("p", { class: "hint" }, "Reading…"));
    const showData = (d) => data.replaceChildren(dataSection(d));
    api("/api/data").then(showData).catch((e) => data.replaceChildren(h("p", { class: "hint" }, e.message)));
    return [h("h2", {}, "Settings"),
      h("h3", {}, "Site icons"),
      h("label", { class: "check" }, box, " Fetch site icons"),
      h("p", { class: "hint" }, "When on, Bookman contacts each bookmarked site directly to find its icon, so those sites " +
        "and your network can see which sites you have bookmarked. When off, Bookman makes no connections outside your Mac."),
      h("h3", {}, "Your data"), data];
  }

  const fmtSize = (n) => n < 1024 ? `${n} bytes` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB`
    : n < 1073741824 ? `${(n / 1048576).toFixed(1)} MB` : `${(n / 1073741824).toFixed(1)} GB`;

  function dataSection(d) {
    // Each action asks first, then shows what's left.
    const run = (what, question, done) => attempt(async () => {
      if (!question()) return;
      const r = await api("/api/data/delete", { what });
      if (what === "all") {
        for (const k of Object.keys(localStorage)) if (k.startsWith("bookman.")) localStorage.removeItem(k);
        S.include.clear(); S.exclude.clear(); S.selected.clear(); S.view = "inbox"; S.collapsed = new Set(DEFAULT_COLLAPSED);
        await refresh();
      } else if (what === "icons") {
        await refresh();
      }
      if (S.panel === "settings") rebuildPanel(); // show what's left
      // On a full disk the database file can't shrink yet; what was deleted is still overwritten.
      status(done(r) + (r.shrunk === false ? " The database file will get smaller once there's free disk space." : ""));
    });
    const row = (label, detail, button) => h("tr", {}, h("td", {}, label), h("td", { class: "n" }, detail), h("td", {}, button));
    const btn = (text, fn, disabled) => h("button", { type: "button", class: "quiet danger", onclick: fn, disabled }, text);
    return h("div", { class: "data" },
      h("p", {}, "Everything is kept in ", h("code", {}, d.data_dir), ", on this Mac only. ",
        `Free space on this disk: ${fmtSize(d.free_bytes)}.`),
      d.low_space ? h("p", { class: "banner warn" }, "Your disk is nearly full. Bookman may not be able to save changes, " +
        "imports or backups until you free up some space. Deleting backups below frees a little.") : null,
      h("table", { class: "mini" }, h("tbody", {},
        row("Backups", d.backups ? `${d.backups} (${fmtSize(d.backup_bytes)})` : "none",
          btn("Delete backups", run("backups",
            () => confirm(`Delete ${d.backups} automatic backup(s)?\n\nBookman saves one before each import. They can still hold bookmarks you've deleted since. New ones are saved at the next import.`),
            () => "Backups deleted."), !d.backups)),
        row("Log", d.log_bytes ? fmtSize(d.log_bytes) : "empty",
          btn("Clear log", run("log", () => true, () => "Log cleared."), !d.log_bytes)),
        row("Site icons", d.icons ? `${d.icons} stored` : "none",
          btn("Delete icons", run("icons",
            () => confirm(`Delete ${d.icons} stored site icon(s)? They show which sites you have bookmarked.` +
              (S.fetchIcons === "on" ? "\n\nSite icons are on, so Bookman will fetch them again. Turn them off above to keep them gone." : "")),
            () => "Site icons deleted."), !d.icons)))),
      h("p", { class: "hint" }, "The log has start and stop times and errors. It never contains links or titles."),
      backupsSection(d),
      h("h3", {}, "Delete all data"),
      h("p", {}, "Deletes every bookmark, tag, note and rule, plus site icons, backups, the log and your settings. " +
        "It can't be undone. Your browsers' own bookmarks aren't touched, and nor are files you exported (check your Downloads folder)."),
      h("div", { class: "buttons" }, h("button", { type: "button", class: "danger", onclick: run("all",
        () => (prompt(`This permanently deletes all ${S.bookmarks.length} bookmarks and everything else Bookman keeps. ` +
          `Export a full backup first if you might want them back.\n\nType delete to confirm.`) || "").trim().toLowerCase() === "delete",
        () => "All Bookman data deleted.") }, "Delete all data…")));
  }

  // Settings › Backups: go back to one. It replaces everything, so it's confirmed by typing "restore",
  // and the server saves the current data as a backup first, so it can be undone.
  function backupsSection(d) {
    if (!d.backup_list.length) return null;
    const when = (t) => new Date(t * 1000).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    const count = (n) => n === 1 ? "1 bookmark" : `${n.toLocaleString()} bookmarks`;
    const restore = (b) => attempt(async () => {
      const answer = prompt(
        `Restore the backup from ${when(b.saved_at)}?\n\n` +
        `This REPLACES ALL of Bookman's current data: your ${count(d.bookmarks)}, with their tags, notes, rules and settings, ` +
        `become the backup's ${count(b.bookmarks)}. Anything you added or changed since then is lost.\n\n` +
        `To let you undo it, your current data is saved as a new backup first. Restore that one to go back.\n\n` +
        `Type restore to confirm.`);
      if ((answer || "").trim().toLowerCase() !== "restore") { status("Nothing was restored."); return; }
      const r = await api("/api/backups/restore", { name: b.name, confirm: "restore" });
      S.selected.clear();
      await refresh();
      if (S.panel === "settings") rebuildPanel();
      status(`Restored the backup from ${when(b.saved_at)}: ${count(r.bookmarks)}.` +
        (r.undo_backup ? " Your previous data is now the newest backup, if you want it back." : ""));
    });
    return h("div", {},
      h("h3", {}, "Backups"),
      h("p", {}, "Bookman saves a backup before each import and keeps the newest 3. " +
        "Restoring one replaces all your current data with it; you're asked to confirm first."),
      h("table", { class: "mini" }, h("tbody", {}, ...d.backup_list.map((b) =>
        h("tr", {}, h("td", {}, when(b.saved_at)),
          h("td", { class: "n" }, b.bookmarks === null ? "unreadable" : `${count(b.bookmarks)}, ${fmtSize(b.bytes)}`),
          h("td", {}, h("button", { type: "button", class: "quiet danger", onclick: restore(b), disabled: b.bookmarks === null },
            "Restore…")))))));
  }

  // ------------------------------------------------------------ wiring
  function setSort(key, dir) { S.sort = { key, dir }; save("sort", S.sort); renderList(); }

  function init() {
    const search = $("#search");
    search.addEventListener("input", () => { S.q = search.value; renderList(); });
    search.addEventListener("keydown", (e) => { if (e.key === "Escape") { search.value = ""; S.q = ""; renderList(); } });
    $("#sort").addEventListener("change", (e) => setSort(e.target.value, e.target.value === "title" || e.target.value === "site" || e.target.value === "order" ? 1 : -1));
    $("#dir").addEventListener("click", () => setSort(S.sort.key, -S.sort.dir));
    $("#group").addEventListener("change", (e) => { S.group = e.target.value; save("group", S.group); renderList(); });
    for (const th of document.querySelectorAll("th[data-sort]")) {
      th.addEventListener("click", () => {
        const k = th.dataset.sort;
        setSort(k, S.sort.key === k ? -S.sort.dir : (k === "added" ? -1 : 1));
      });
    }
    $("#all").addEventListener("change", (e) => {
      for (const b of S.visible) { if (e.target.checked) S.selected.add(b.id); else S.selected.delete(b.id); }
      renderBulk(); renderList();
    });
    for (const b of document.querySelectorAll("[data-panel]")) b.addEventListener("click", () => openPanel(b.dataset.panel));
    document.addEventListener("keydown", (e) => {
      const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
      if (e.key === "/" && !typing) { e.preventDefault(); search.focus(); search.select(); }
    });
    // Keep the server alive only while this tab is open and visible.
    const ping = () => { if (!document.hidden && !S.stopped) api("/api/ping", {}).catch(() => {}); };
    setInterval(ping, 60000);
    document.addEventListener("visibilitychange", ping);
    refresh().catch((e) => status(e.message, true));
  }

  init();
})();
