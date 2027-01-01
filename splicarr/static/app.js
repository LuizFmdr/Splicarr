"use strict";
const $ = (s) => document.querySelector(s);
const paths = {
  menu: "M3 6h18M3 12h18M3 18h18",
  activity: "M2 12h5l3-9 4 18 3-9h5",
  settings: "M3 6h4m4 0h10M3 12h10m4 0h4M3 18h4m4 0h10M7 4h4v4H7zM13 10h4v4h-4zM7 16h4v4H7z",
  system: "M3 4h18v7H3zM3 14h18v6H3zM6 7h1M6 17h1",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0M15 15l6 6",
  refresh: "M20 5v5h-5M4 19v-5h5M20 10a8 8 0 0 0-15-2M4 14a8 8 0 0 0 15 2",
  check: "M4 12l5 5L20 6",
  save: "M4 3h12l4 4v14H4zM8 3v6h8V3M8 21v-7h8v7",
  close: "M6 6l12 12M6 18 18 6",
  eye: "M2 12Q12-3 22 12 12 27 2 12ZM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0",
  live: "M6 3l14 9-14 9Z",
  queue: "M3 5h18v14H3zM3 13h5l2 3h4l2-3h5",
  review: "M12 3 2 20h20ZM12 9v4M12 17v.1",
  sonarr: "M3 5h18v13H3zM8 21h8",
  radarr: "M3 3h18v18H3zM7 3v18M17 3v18M3 9h4M17 9h4M3 15h4M17 15h4",
  plus: "M12 4v16M4 12h16",
  edit: "M4 16 16 4l4 4L8 20l-5 1zM14 6l4 4",
  filter: "M3 4h18l-7 8v6l-4 2v-8z",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2",
  next: "M9 6l6 6-6 6",
  undo: "M8 5 3 10l5 5M3 10h11a5 5 0 0 1 0 10h-3",
  download: "M12 4v11M7 10l5 5 5-5M4 20h16",
  pause: "M8 5v14M16 5v14",
  connect: "M7 4v5m10-5v5M4 9h16v2a8 8 0 0 1-16 0ZM12 19v3",
};
const icon = (n) =>
  '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="' + paths[n] + '"/></svg>';
const esc = (v) =>
  String(v ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
const cap = (s) => s[0].toUpperCase() + s.slice(1);
const when = (t) =>
  t
    ? new Date(t * 1000).toLocaleString(undefined, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "Never";
const apps = ["sonarr", "radarr"];
const sections = {
  activity: ["queue", "review", "history", "subtitles"],
  settings: ["connect", "general"],
  system: ["status"],
};
const modal = $("dialog"),
  tools = $("#tools"),
  content = $("#content"),
  search = $("#search input");
let data,
  page,
  group,
  dirty = false,
  advanced = false,
  filter = "",
  order = "",
  reverse = true,
  toastTimer,
  loading = null;
const dry = () => data.values.DRY_RUN.toLowerCase() === "true";
const locked = (k) => data.locked.includes(k);
const route = () => location.hash.slice(1) || "activity/queue";
function message(text, error = false) {
  const el = $("#message");
  el.textContent = text;
  el.hidden = false;
  el.className = error ? "error" : "";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.hidden = true), 5000);
}
async function api(path, body) {
  const res = await fetch(
    "/api/" + path,
    body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Splicarr": "1" },
          body: JSON.stringify(body),
        }
      : {},
  );
  if (res.status === 401) {
    location.href = "/login";
    throw Error("Sign in required");
  }
  const result = await res.json();
  if (!res.ok) throw Error(result.error || "Request failed");
  return result;
}
function toggleNav(open) {
  $("#nav").classList.toggle("open", open);
  $("#menu").setAttribute("aria-expanded", String(open));
}
$("#menu").innerHTML = icon("menu");
$("#menu").onclick = () => toggleNav(!$("#nav").classList.contains("open"));
$("#search span").innerHTML = icon("search");
$("#nav").onclick = () => toggleNav(false);
$("main").addEventListener("click", () => toggleNav(false));
function matching(view) {
  if (view === "subtitles") return data.subtitles.files.filter(needsLook);
  return data.jobs.filter((j) =>
    view === "history"
      ? j.status === "complete"
      : view === "review"
        ? ["review", "planned"].includes(j.status)
        : j.status !== "complete",
  );
}
function render() {
  [group, page] = route().split("/");
  if (!Object.hasOwn(sections, group) || !sections[group].includes(page)) {
    group = "activity";
    page = "queue";
  }
  document.title = cap(page) + " · Splicarr";
  $("#nav").innerHTML = Object.entries(sections)
    .map(
      ([g, pages]) =>
        '<div class="group"><a href="#' +
        g +
        "/" +
        pages[0] +
        '">' +
        icon(g) +
        cap(g) +
        "</a>" +
        pages
          .map((p) => {
            const count = g === "activity" && p !== "history" ? matching(p).length : 0;
            return (
              '<a class="child ' +
              (page === p ? 'selected" aria-current="page' : "") +
              '" href="#' +
              g +
              "/" +
              p +
              '">' +
              cap(p) +
              (count ? '<span class="count">' + count + "</span>" : "") +
              "</a>"
            );
          })
          .join("") +
        "</div>",
    )
    .join("");
  $("#mode").innerHTML = icon(dry() ? "eye" : "live") + (dry() ? "Dry Run" : "Live");
  $("#system").innerHTML = icon("system");
  $("#system").className = data.healthy ? "good" : "warn";
  search.disabled = group !== "activity";
  search.placeholder = search.disabled ? "" : "Search activity";
  tools.innerHTML = "";
  if (page === "subtitles") subtitles();
  else if (group === "activity") activity();
  else if (group === "settings") settings();
  else status();
}
function popup(title, body, actions = "") {
  modal.innerHTML =
    '<h2 id="dialog-title">' +
    esc(title) +
    '<button data-close aria-label="Close">' +
    icon("close") +
    '</button></h2><div class="dialogbody">' +
    body +
    "</div><footer>" +
    actions +
    "</footer>";
  modal.querySelectorAll("[data-close]").forEach((el) => (el.onclick = () => modal.close()));
  modal.showModal();
}
const actions = {
  approve: ["check", "Approve", "Approved", "approval"],
  retry: ["refresh", "Retry", "Retry queued", "retry"],
  choose: ["check", "Choose", "Chosen", "choice"],
};
function actionButton(j, name, ico, label, spoken = label) {
  return (
    '<button class="btn' +
    (name === "approve" || name === "choose" ? " primary" : "") +
    '" data-act="' +
    name +
    '" aria-label="' +
    esc(spoken + " " + j.label) +
    '">' +
    icon(ico) +
    label +
    "</button>"
  );
}
function action(j) {
  if (j.request)
    return actionButton(j, "undo", "undo", "Undo", "Undo " + actions[j.request][3] + " for");
  const name =
    j.status === "planned"
      ? "approve"
      : !j.preview && j.status === "review"
        ? "retry"
        : "";
  return name ? actionButton(j, name, ...actions[name].slice(0, 2)) : "";
}
function pending(j) {
  return (
    '<div class="detail pending"><strong>' +
    icon("clock") +
    actions[j.request][2] +
    " · Not started</strong><p>" +
    (dry() ? "This runs once Dry Run is off." : "This runs when the worker reaches it.") +
    " Undo withdraws the decision while it is still waiting. It cannot stop an import that has already started.</p></div>"
  );
}
const clock = (s) =>
  [s / 3600, (s / 60) % 60, s % 60].map((n) => String(Math.floor(n)).padStart(2, "0")).join(":");
function movieOptions(j, query, value) {
  const { movies } = j.choices;
  const group = (label, fits) => {
    const list = movies.filter(
      (m) => m.fits === fits && m.name.toLowerCase().includes(query.trim().toLowerCase()),
    );
    return list.length
      ? '<optgroup label="' +
          label +
          '">' +
          list
            .map(
              (m) =>
                '<option value="' +
                m.target +
                '"' +
                (m.target === value ? " selected" : "") +
                ">" +
                esc(m.name + " · " + (m.runtime ? m.runtime + " min" : "no runtime")) +
                "</option>",
            )
            .join("") +
          "</optgroup>"
      : "";
  };
  return (
    '<option value="">Not selected</option>' +
    group("Runtime fits this disc", true) +
    group("Other movies without a file", false)
  );
}
function moviePicker(j) {
  return (
    '<div class="detail"><strong>Choose the movie</strong><p>' +
    (j.choices.movies.length
      ? "These are the movies in Radarr that have no file. Check the title and year, because several films can have the same length. "
      : "Every movie in Radarr has a file. ") +
    "If the movie is missing here, add it in Radarr" +
    (j.preview ? "." : " and use Retry.") +
    "</p></div>" +
    (j.choices.movies.length
      ? '<label class="field"><span>Search</span><input type="search" id="movie-search" placeholder="Part of the title"></label>' +
        '<label class="field"><span>Movie</span><select id="movie">' +
        movieOptions(j, "", j.choices.movie) +
        "</select></label>"
      : "")
  );
}
function picker(j) {
  return (
    (j.choices.movies ? moviePicker(j) : "") +
    (j.choices.names.length ? playlistPicker(j) : "") +
    '<p id="pick-result" class="warn" role="status"></p>'
  );
}
// The playlists on offer belong to the movie that is already chosen.
function watchMovie(j) {
  const select = $("#movie"),
    find = $("#movie-search");
  if (!select) return;
  select.onchange = () => {
    for (const el of modal.querySelectorAll("[data-pick]"))
      el.disabled = Number(select.value) !== j.choices.movie;
  };
  find.oninput = () => {
    select.innerHTML = movieOptions(j, find.value, Number(select.value));
    select.onchange();
  };
}
function playlistHelp(j) {
  if (j.app === "sonarr")
    return "<strong>Which playlist is which episode?</strong><p>Splicarr could not match them by itself. Select a playlist for each episode and press Choose. Episodes left empty are not imported.";
  const { names, playlists, runtime } = j.choices;
  return (
    "<strong>Which " +
    (playlists[0].playlist.includes("/VIDEO_TS/") ? "title" : "playlist") +
    " is the film?</strong><p>Splicarr could not tell by itself. " +
    (runtime
      ? "Radarr lists " + esc(names[0]) + " at " + runtime + " min. The closest length comes first."
      : "Compare the lengths with the runtime of " + esc(names[0]) + ".") +
    " Select the film and press Choose. " +
    (dry() ? "Once Dry Run is off, Splicarr" : "Splicarr then") +
    " makes an MKV from it and " +
    (j.replaces ? "replaces the raw import." : "imports it.")
  );
}
function playlistPicker(j) {
  const { names, playlists, picks } = j.choices;
  const split = (p) => p.playlist.split(/\/BDMV\/PLAYLIST\/|\/VIDEO_TS\//);
  // Only a film on several Blu-rays can be joined. It gets one field per disc.
  const discs = new Set(playlists.map((p) => split(p)[0]));
  const joins = j.app === "radarr" && playlists[0].playlist.includes("/BDMV/PLAYLIST/");
  const fields = names.flatMap((name) =>
    Array.from({ length: joins ? discs.size : 1 }, (_, n) => [name, n]),
  );
  return (
    '<div class="detail">' +
    playlistHelp(j) +
    (fields.length > names.length
      ? " If the film is split across discs, choose its parts in the order they play. One playlist alone is imported as the whole film."
      : "") +
    "</p></div>" +
    fields
      .map(
        ([name, n]) =>
          '<label class="field"><span>' +
          esc(name) +
          (n ? " · part " + (n + 1) : "") +
          '</span><select data-pick="' +
          esc(name) +
          '"><option value="">Not selected</option>' +
          playlists
            .map((p) => {
              const [disc, file] = split(p);
              return (
                '<option value="' +
                esc(p.playlist) +
                '"' +
                ([].concat(picks[name] || [])[n] === p.playlist ? " selected" : "") +
                ">" +
                esc(clock(p.seconds) + " · " + file) +
                (discs.size > 1 ? esc(" · " + disc.split("/").pop()) : "") +
                " · " +
                p.clips +
                (p.clips === 1 ? " clip" : " clips") +
                "</option>"
              );
            })
            .join("") +
          "</select></label>",
      )
      .join("")
  );
}
async function act(j, button) {
  const name = button.dataset.act;
  const choosing = name === "choose";
  const picks = {};
  const selected = Number($("#movie")?.value) || null;
  const movie = choosing && selected !== j.choices.movie ? selected : null;
  if (choosing && j.choices.movies && !selected) {
    $("#pick-result").textContent = "Choose a movie.";
    return;
  }
  if (choosing && !movie) {
    for (const el of modal.querySelectorAll("[data-pick]"))
      if (el.value) (picks[el.dataset.pick] ||= []).push(el.value);
    const used = Object.values(picks).flat();
    if (!used.length || new Set(used).size < used.length) {
      $("#pick-result").textContent = used.length
        ? "Choose each playlist only once."
        : j.choices.names.length
          ? "Choose at least one playlist."
          : "This movie is already chosen.";
      return;
    }
    for (const title in picks) if (picks[title].length === 1) picks[title] = picks[title][0];
  }
  const replacing = name === "retry" && Boolean(j.replaces);
  if (
    replacing &&
    !confirm(
      "Replace this raw import with an MKV?\n\n" +
        j.replaces +
        "\n\nSplicarr checks the release again. If one playlist matches, or you already chose one, it goes ahead without asking again. Radarr moves the raw file to its recycle bin, or deletes it if there is none. The download is not touched.",
    )
  )
    return;
  button.disabled = true;
  try {
    const r = await api("jobs", {
      id: j.id,
      action: name,
      ...(name === "undo"
        ? { requestId: j.requestId }
        : {
            revision: j.revision,
            items: j.items,
            ...(choosing && { ...(movie ? { movie } : { picks }), requestId: j.requestId }),
            ...(replacing && { replace: true }),
          }),
    });
    await reload();
    message(r.message);
  } catch (e) {
    // A refused decision is usually stale. Show what the worker did with it.
    await reload();
    button.disabled = false;
    message(e.message, true);
  }
}
async function reload() {
  if (modal.open) modal.close();
  // A refresh already under way may predate this decision.
  await loading;
  await load();
}
function detail(j) {
  const picking = j.choices && (!j.request || j.request === "choose");
  popup(
    j.label,
    '<div class="detail">' +
      cap(j.app) +
      " · " +
      (j.preview ? "Dry run" : "Live") +
      " · " +
      badge(j)[2] +
      (j.reason ? '<p class="warn">' + esc(j.reason) + "</p>" : "") +
      (note(j) ? "<p>" + note(j) + "</p>" : "") +
      meter(j) +
      "</div>" +
      (j.replaces
        ? '<div class="detail"><strong>' +
          (j.status === "complete" ? "Replaced raw import" : "Raw import") +
          "</strong><p>" +
          esc(j.replaces) +
          "</p>" +
          // Images are imported either way.
          (data.polls[j.app]?.holding === false && !/\.iso$/i.test(j.replaces)
            ? '<p>Radarr can import the next disc raw too. <a href="#settings/connect">Hold Discs</a> stops that.</p>'
            : "") +
          "</div>"
        : "") +
      (j.request ? pending(j) : "") +
      j.items
        .map(
          (i) =>
            '<div class="detail"><strong>' +
            esc(i.name) +
            "</strong>" +
            (i.parts || [i.playlist])
              .map((p, n) => "<p>" + (i.parts ? "Part " + (n + 1) + " · " : "") + esc(p) + "</p>")
              .join("") +
            (i.output ? "<p>Staged path · " + esc(i.output) + "</p>" : "") +
            "<small>" +
            esc(i.done || (i.submitting ? "Check import" : "Pending")) +
            (i.command ? " · Command " + esc(i.command) : "") +
            "</small>" +
            (i.warnings || []).map((w) => '<p class="warn">' + esc(w) + "</p>").join("") +
            "</div>",
        )
        .join("") +
      (picking ? picker(j) : "") +
      (j.request
        ? ""
        : j.status === "review"
          ? j.preview
            ? "<p>Dry runs check this release again at every poll.</p>"
            : j.replaces
              ? "<p>Retry asks you to confirm and checks the release again. If one playlist matches, or you already chose one, it replaces the raw import without a separate approval.</p>"
              : picking && !j.items.length
                ? "<p>Retry only checks the release again. Use it after you change the files or something in " +
                  cap(j.app) +
                  ".</p>"
                : "<p>Check the importing app’s history first. Retry matches the release again, reuses a finished MKV and never replaces a library file.</p>"
          : j.status === "planned"
            ? j.preview
              ? "<p>Approve this exact plan to run it once Dry Run is off.</p>"
              : "<p>Approve to remux this playlist from the disc and check the MKV. Radarr then swaps it for the raw import above and moves that file to its recycle bin, or deletes it if there is none. The download is not touched. External subtitles are kept.</p>"
            : ""),
    '<span class="push"></span><button class="btn" data-close>Close</button>' +
      action(j) +
      (picking && (j.choices.names.length || j.choices.movies.length)
        ? actionButton(j, "choose", "check", j.request ? "Update Choice" : "Choose")
        : ""),
  );
  modal.querySelectorAll("[data-act]").forEach((el) => (el.onclick = () => act(j, el)));
  if (picking) watchMovie(j);
}
// Listed in the order the queue shows them: what the worker handles next comes first.
const badges = {
  importing: ["save", "red", "Importing"],
  remuxing: ["activity", "red", "Remuxing"],
  analyzing: ["search", "red", "Analyzing"],
  waiting: ["clock", "", "Waiting"],
  downloading: ["download", "", "Downloading"],
  queued: ["clock", "", "Queued"],
  stalled: ["clock", "warn", "Stalled"],
  paused: ["pause", "", "Paused"],
  warning: ["review", "warn", "Warning"],
  failed: ["review", "warn", "Failed"],
  planned: ["eye", "", "Planned"],
  review: ["review", "warn", "Review"],
  complete: ["check", "good", "Completed"],
};
// A live plan is a raw import that goes no further until it is approved.
const badge = (j) =>
  j.status === "planned" && !j.preview ? ["review", "warn", "Needs approval"] : badges[j.status];
const rank = (j) => Object.keys(badges).indexOf(j.status);
const next = (a, b) =>
  rank(a) - rank(b) || (a.eta || Infinity) - (b.eta || Infinity) || a.updated - b.updated;
const bytes = (n) =>
  n < 1e6
    ? Math.round(n / 1e3) + " kB"
    : n < 1e9
      ? Math.round(n / 1e6) + " MB"
      : (n / 1e9).toFixed(1) + " GB";
const span = (s) =>
  s < 3600
    ? Math.ceil(s / 60) + " min"
    : s < 86400
      ? Math.floor(s / 3600) + " h " + Math.floor((s / 60) % 60) + " min"
      : Math.floor(s / 86400) + " d " + Math.floor((s / 3600) % 24) + " h";
function note(j) {
  if (j.status === "waiting" && !j.reason) return "Download complete, not checked for a disc yet";
  if (j.status === "planned" && j.replaces)
    return "Radarr imported the raw disc. Approve to replace it with an MKV";
  if (!j.disc) return "";
  return (
    (j.size ? bytes(j.size) + " · " : "") +
    (j.disc === "likely" ? "Labelled as a disc" : "Possible disc") +
    ", checked after the download"
  );
}
function meter(j) {
  if (j.progress == null || j.status === "waiting") return "";
  const facts = [Math.floor(j.progress * 100) + "%"];
  // The apps report no speed. This is the one their time estimate implies.
  if (j.eta) facts.push(bytes((j.size * (1 - j.progress)) / j.eta) + "/s", span(j.eta) + " left");
  return (
    '<div class="meter"><progress max="1" value="' +
    j.progress +
    '" aria-label="Progress of ' +
    esc(j.label) +
    '"></progress><small>' +
    facts.join(" · ") +
    "</small></div>"
  );
}
function rows() {
  let q = search.value.trim().toLowerCase();
  let list = matching(page).filter(
    (j) =>
      (!filter || j.app === filter) &&
      [j.label, j.reason, ...j.items.map((i) => i.name)].join(" ").toLowerCase().includes(q),
  );
  const sorted = order || (page === "queue" ? "" : "updated");
  list.sort(
    sorted
      ? (a, b) =>
          (reverse ? -1 : 1) *
          (sorted === "updated"
            ? a.updated - b.updated
            : String(a[sorted]).localeCompare(b[sorted]))
      : next,
  );
  const heading =
    "<h1>" +
    cap(page) +
    " <small>" +
    list.length +
    (list.length === 1 ? " release" : " releases") +
    "</small></h1>" +
    (page === "queue" ? apps.filter((app) => data.polls[app]?.error) : [])
      .map(
        (app) =>
          '<p class="warn">Could not check ' +
          cap(app) +
          " (" +
          esc(data.polls[app].error) +
          "). Its downloads may be missing here.</p>",
      )
      .join("");
  const setup = !Object.keys(data.polls).length;
  if (!list.length) {
    const text = setup
      ? "Connect Sonarr or Radarr to start checking completed downloads."
      : q || filter
        ? "Try a different search or app filter."
        : page === "review"
          ? "Plans to approve, ambiguous matches and import issues will appear here."
          : page === "history"
            ? "Completed live jobs will appear here."
            : "Blu-ray and DVD downloads in your connected apps appear here while they download.";
    content.innerHTML =
      heading +
      '<div class="empty">' +
      icon("queue") +
      "<h3>" +
      (setup ? "Set up Splicarr" : q || filter ? "No matching releases" : "Nothing here yet") +
      "</h3><p>" +
      text +
      "</p>" +
      (setup
        ? '<a class="btn primary" href="#settings/connect">' + icon("plus") + " Add Connection</a>"
        : "") +
      "</div>";
    return;
  }
  const head = (field, name, cls = "") =>
    '<th class="' +
    cls +
    '"><button data-order="' +
    field +
    '">' +
    name +
    (sorted === field ? (reverse ? " ↓" : " ↑") : "") +
    "</button></th>";
  content.innerHTML =
    heading +
    '<div class="tablewrap"><table><thead><tr>' +
    head("label", "Release") +
    head("app", "App") +
    '<th class="optional">Titles</th>' +
    head("status", "Status") +
    head("updated", "Updated", "time") +
    "<th></th></tr></thead><tbody>" +
    list
      .map((j, n) => {
        const [ico, color, label] = j.request
          ? ["clock", "", actions[j.request][2]]
          : badge(j);
        const hint =
          j.reason || note(j) || (j.items.find((i) => !i.done) || j.items[0])?.name || "";
        return (
          '<tr><td class="title"><button data-job="' +
          n +
          '">' +
          esc(j.label) +
          "</button><small>" +
          esc(hint) +
          '</small></td><td><span class="app" title="' +
          cap(j.app) +
          '">' +
          icon(j.app) +
          "<span>" +
          cap(j.app) +
          '</span></span></td><td class="optional">' +
          (j.items.length || "—") +
          '</td><td><span class="badge ' +
          color +
          '">' +
          icon(ico) +
          esc(label) +
          "</span>" +
          (j.request
            ? "<small>Not started</small>"
            : j.preview && j.status !== "planned"
              ? "<small>Preview</small>"
              : "") +
          meter(j) +
          '</td><td class="time muted">' +
          when(j.updated) +
          '</td><td class="' +
          (page === "review" ? "actions" : "") +
          '">' +
          (page !== "review"
            ? ""
            : j.choices && !j.request
              ? '<button class="btn" data-job="' + n + '">' + icon("check") + "Choose</button>"
              : '<span data-row="' + n + '">' + action(j) + "</span>") +
          '<button data-job="' +
          n +
          '" aria-label="View release details">' +
          icon("next") +
          "</button></td></tr>"
        );
      })
      .join("") +
    "</tbody></table></div>";
  content
    .querySelectorAll("[data-job]")
    .forEach((el) => (el.onclick = () => detail(list[Number(el.dataset.job)])));
  content
    .querySelectorAll("[data-row] [data-act]")
    .forEach((el) => (el.onclick = () => act(list[Number(el.parentElement.dataset.row)], el)));
  content.querySelectorAll("[data-order]").forEach(
    (el) =>
      (el.onclick = () => {
        reverse = sorted === el.dataset.order ? !reverse : false;
        order = el.dataset.order;
        rows();
      }),
  );
}
function refreshTools() {
  tools.innerHTML = '<button id="refresh">' + icon("refresh") + "Refresh</button>";
  $("#refresh").onclick = () => load(true);
}
function activity() {
  refreshTools();
  tools.insertAdjacentHTML(
    "beforeend",
    '<label class="push">' +
      icon("filter") +
      '<select aria-label="Filter by app"><option value="">All Apps</option><option value="sonarr">Sonarr</option><option value="radarr">Radarr</option></select></label>',
  );
  const select = $("#tools select");
  select.value = filter;
  select.onchange = () => {
    filter = select.value;
    rows();
  };
  rows();
}
search.oninput = () => (page === "subtitles" ? subtitleRows() : rows());
// Listed in the order the page shows them: what needs a person comes first.
const verdicts = {
  failed: ["review", "warn", "Splicarr could not read the video or the subtitle."],
  held: ["review", "warn", "A repair did not check out, or Bazarr could not help. Nothing was changed."],
  suspect: ["review", "warn", "The subtitle has no clear match with any video in the folder."],
  wrong: ["review", "warn", "The subtitle belongs to another episode."],
  unmatched: ["review", "warn", "The subtitle belongs to another episode, and there is no replacement."],
  off: ["review", "warn", "The lines are out of sync. SUBTITLES=fix moves them."],
  unsure: ["review", "warn", "The subtitle seems right, but the speech is too unclear to move it."],
  waiting: ["clock", "warn", "Bazarr has no other subtitle to offer now. Splicarr asks again later."],
  fixed: ["check", "good", "Splicarr repaired this file."],
  requested: ["download", "", "Splicarr asked Bazarr for another subtitle."],
  restored: ["undo", "", "The original is back in place. Splicarr leaves this file alone."],
};
const needsLook = (f) => verdicts[f.status][1] === "warn";
const views = {
  "": ["All Results", () => true],
  look: ["Needs a Look", needsLook],
  fixed: ["Fixed", (f) => f.status === "fixed"],
};
let view = "";
const undoFile = (f) =>
  f.undo
    ? '<button class="btn" data-undo aria-label="' +
      esc("Undo repair of " + fileName(f)) +
      '">' +
      icon("undo") +
      "Undo</button>"
    : "";
const fileName = (f) => f.path.split("/").pop();
async function undoRepair(f, button) {
  if (!confirm("Put the original subtitle back? Splicarr then leaves this file alone.")) return;
  button.disabled = true;
  try {
    const r = await api("subtitles", { path: f.path, revision: f.revision });
    await reload();
    message(r.message);
  } catch (e) {
    await reload();
    button.disabled = false;
    message(e.message, true);
  }
}
function subtitleDetail(f) {
  popup(
    fileName(f),
    '<div class="detail">' +
      cap(f.status) +
      " · Checked " +
      when(f.checked) +
      "<p>" +
      verdicts[f.status][2] +
      "</p>" +
      (f.detail ? "<p>" + esc(f.detail) + "</p>" : "") +
      '</div><div class="detail"><strong>File</strong><p>' +
      esc(f.path) +
      "</p></div>",
    '<span class="push"></span><button class="btn" data-close>Close</button>' + undoFile(f),
  );
  modal.querySelectorAll("[data-undo]").forEach((el) => (el.onclick = () => undoRepair(f, el)));
}
function subtitles() {
  refreshTools();
  tools.insertAdjacentHTML(
    "beforeend",
    '<label class="push">' +
      icon("filter") +
      '<select aria-label="Filter by result">' +
      Object.entries(views)
        .map(([key, [name]]) => '<option value="' + key + '">' + name + "</option>")
        .join("") +
      "</select></label>",
  );
  const select = $("#tools select");
  select.value = view;
  select.onchange = () => {
    view = select.value;
    subtitleRows();
  };
  subtitleRows();
}
function subtitleRows() {
  const { on, ok, files, error } = data.subtitles;
  const q = search.value.trim().toLowerCase();
  const place = (f) => Object.keys(verdicts).indexOf(f.status);
  const list = files
    .filter(
      (f) =>
        views[view][1](f) && [f.path, f.status, f.detail].join(" ").toLowerCase().includes(q),
    )
    .sort((a, b) => place(a) - place(b) || b.checked - a.checked);
  const heading =
    "<h1>Subtitles <small>" +
    matching("subtitles").length +
    " to look at · " +
    files.filter(views.fixed[1]).length +
    " fixed · " +
    ok +
    " OK</small></h1>" +
    (error ? '<p class="warn">Could not read the subtitle results (' + esc(error) + ").</p>" : "") +
    (!on && files.length
      ? '<p class="warn">Subtitle checks are off. These results are from earlier checks.</p>'
      : "");
  if (!list.length) {
    const [title, text] = files.length
      ? ["No matching subtitles", "Try a different search or filter."]
      : error
        ? ["No results to show", "Check the library and state directories."]
        : !on
          ? [
              "Subtitle checks are off",
              "Set SUBTITLES=check and mount your library to compare external subtitles with the sound of their videos.",
            ]
          : ok
            ? ["Nothing needs a look", "Every subtitle checked so far is in sync."]
            : ["Nothing checked yet", "Results appear here while Splicarr goes through your library."];
    content.innerHTML =
      heading +
      '<div class="empty">' +
      icon("queue") +
      "<h3>" +
      title +
      "</h3><p>" +
      text +
      "</p></div>";
    return;
  }
  content.innerHTML =
    heading +
    '<div class="tablewrap"><table class="files"><thead><tr><th>File</th><th>Status</th><th class="time">Checked</th><th></th></tr></thead><tbody>' +
    list
      .map((f, n) => {
        const [ico, color, hint] = verdicts[f.status];
        return (
          '<tr data-file="' +
          n +
          '"><td class="title"><button data-job>' +
          esc(fileName(f)) +
          "</button><small>" +
          esc(f.detail || hint) +
          '</small></td><td><span class="badge ' +
          color +
          '">' +
          icon(ico) +
          cap(f.status) +
          '</span></td><td class="time muted">' +
          when(f.checked) +
          '</td><td class="actions">' +
          undoFile(f) +
          '<button data-job aria-label="View subtitle details">' +
          icon("next") +
          "</button></td></tr>"
        );
      })
      .join("") +
    "</tbody></table></div>";
  content.querySelectorAll("[data-file]").forEach((row) => {
    const f = list[Number(row.dataset.file)];
    row.querySelectorAll("[data-job]").forEach((el) => (el.onclick = () => subtitleDetail(f)));
    row.querySelectorAll("[data-undo]").forEach((el) => (el.onclick = () => undoRepair(f, el)));
  });
}
function field(key, name, hint, type = "text", extra = "") {
  const v = data.values[key] || "",
    disabled = locked(key);
  const attr =
    type === "checkbox" ? (v.toLowerCase() === "true" ? "checked" : "") : 'value="' + esc(v) + '"';
  return (
    '<label class="field"><span>' +
    name +
    '</span><input name="' +
    key +
    '" type="' +
    type +
    '" ' +
    attr +
    " " +
    extra +
    (disabled ? " disabled" : "") +
    "><small>" +
    (disabled ? "Set by environment. " : "") +
    hint +
    "</small></label>"
  );
}
function changes(el) {
  const obj = {};
  for (const input of el.querySelectorAll("input[name]:enabled")) {
    const value = input.type === "checkbox" ? String(input.checked) : input.value.trim();
    if (value !== (data.values[input.name] ?? "")) obj[input.name] = value;
  }
  return obj;
}
async function commit(patch, button) {
  const live = patch.DRY_RUN === "false" && dry();
  if (
    live &&
    !confirm(
      "Enable live remux and copy imports? The first live poll excludes already completed downloads you have not approved. Work already in progress continues.",
    )
  )
    return;
  button.disabled = true;
  try {
    const r = await api("settings", { revision: data.revision, changes: patch, confirmLive: live });
    dirty = false;
    if (modal.open) modal.close();
    await load();
    message(r.message);
  } catch (e) {
    if (modal.open) $("#test-result").textContent = e.message;
    else message(e.message, true);
  } finally {
    button.disabled = false;
  }
}
function connect(app) {
  const a = app.toUpperCase(),
    url = a + "_URL",
    managed = locked(url),
    configured = data.values[url];
  const body =
    field(
      url,
      "URL",
      "Include the URL base if configured.",
      "url",
      'placeholder="http://' + app + ":" + (app === "sonarr" ? 8989 : 7878) + '" required',
    ) +
    (managed
      ? "<p>API key supplied by the mounted key file.</p>"
      : field(
          a + "_KEY",
          "API Key",
          configured
            ? "Leave blank to keep the saved key."
            : "Find this in Settings → General → Security.",
          "password",
          'autocomplete="new-password" ' + (configured ? 'placeholder="••••••••••••"' : "required"),
        )) +
    field(a + "_DOWNLOADS", "Downloads", "Queue path that maps to the worker’s download mount.") +
    field(a + "_STAGE", "Staging", "Path to shared staging inside " + cap(app) + ".") +
    '<div id="advanced-app" ' +
    (advanced ? "" : "hidden") +
    ">" +
    field(a + "_CLIENTS", "Clients", "Comma-separated client names. Blank allows all.") +
    '</div><p id="test-result" role="status"></p>';
  popup(
    (configured ? "Edit " : "Add ") + cap(app),
    body,
    (configured && !managed ? '<button id="remove" class="btn danger">Remove</button>' : "") +
      '<span class="push"></span><button class="btn" data-close>Cancel</button><button class="btn" id="test">Test</button><button class="btn primary" id="save">Save</button>',
  );
  const valid = () => [...modal.querySelectorAll("input")].every((i) => i.reportValidity());
  $("#test").onclick = async (e) => {
    if (!valid()) return;
    const button = e.currentTarget,
      out = $("#test-result");
    button.disabled = true;
    out.textContent = "Testing…";
    try {
      out.textContent = (
        await api("test", { app, revision: data.revision, changes: changes(modal) })
      ).message;
    } catch (err) {
      out.textContent = err.message;
    } finally {
      button.disabled = false;
    }
  };
  $("#save").onclick = (e) => {
    if (valid()) {
      const patch = changes(modal);
      if (Object.keys(patch).length) commit(patch, e.currentTarget);
      else modal.close();
    }
  };
  if ($("#remove"))
    $("#remove").onclick = (e) => {
      if (
        confirm(
          "Remove this connection and its saved key? Job records are retained." +
            (data.polls[app]?.holding
              ? " " +
                cap(app) +
                " keeps leaving disc folders in its queue. To change that, cancel and use Stop Holding first."
              : ""),
        )
      )
        commit({ [url]: "" }, e.currentTarget);
    };
}
function holds() {
  const listed = apps.filter((app) => data.polls[app]?.holding != null);
  if (!listed.length) return "";
  return (
    "<fieldset><legend>Disc folders</legend><p>Sonarr and Radarr can import a raw stream from a disc before Splicarr gets to it. When an app holds disc folders, they wait in its queue for Splicarr. Other downloads import as usual. ISO images are not held." +
    (dry() ? " While Dry Run is on, nothing imports held discs." : "") +
    "</p><dl>" +
    listed
      .map((app) => {
        const on = data.polls[app].holding;
        return (
          "<dt>" +
          cap(app) +
          '</dt><dd><span class="' +
          (on ? "good" : "muted") +
          '">' +
          (on ? "Held for Splicarr" : "Not held") +
          '</span> <button class="btn" data-hold="' +
          app +
          '" aria-label="' +
          (on ? "Stop holding" : "Hold") +
          " disc folders in " +
          cap(app) +
          '">' +
          (on ? "Stop Holding" : "Hold Discs") +
          "</button></dd>"
        );
      })
      .join("") +
    "</dl></fieldset>"
  );
}
async function hold(button) {
  const app = button.dataset.hold;
  button.disabled = true;
  try {
    const r = await api("hold", { app, hold: !data.polls[app].holding });
    await reload();
    message(r.message);
  } catch (e) {
    button.disabled = false;
    message(e.message, true);
  }
}
function settings() {
  tools.innerHTML =
    '<button id="advanced" aria-pressed="' +
    advanced +
    '">' +
    icon("settings") +
    (advanced ? "Hide" : "Show") +
    " Advanced</button>";
  $("#advanced").onclick = () => {
    advanced = !advanced;
    $("#advanced").setAttribute("aria-pressed", advanced);
    $("#advanced").innerHTML = icon("settings") + (advanced ? "Hide" : "Show") + " Advanced";
    if ($("#more")) $("#more").hidden = !advanced;
  };
  if (page === "connect") {
    content.innerHTML =
      '<h1>Connect</h1><p>Connect your apps to monitor their queues and import verified MKVs.</p><div class="cards">' +
      apps
        .map((app) => {
          const url = data.values[app.toUpperCase() + "_URL"],
            p = data.polls[app];
          return (
            '<button class="card" data-app="' +
            app +
            '"><strong>' +
            icon(app) +
            cap(app) +
            icon(url ? "edit" : "plus") +
            "</strong><small>" +
            esc(url || "Add a connection") +
            '</small><span class="badge ' +
            (p?.error ? "warn" : p?.last ? "good" : "muted") +
            '">' +
            (p?.error
              ? "Check connection"
              : p?.last
                ? "Last poll · " + when(p.last)
                : url
                  ? "Waiting for first poll"
                  : "Not configured") +
            "</span></button>"
          );
        })
        .join("") +
      "</div>" +
      holds();
    content.querySelectorAll(".card").forEach((el) => (el.onclick = () => connect(el.dataset.app)));
    content.querySelectorAll("[data-hold]").forEach((el) => (el.onclick = () => hold(el)));
    return;
  }
  tools.insertAdjacentHTML(
    "beforeend",
    '<button id="save" disabled>' + icon("save") + "Save Changes</button>",
  );
  content.innerHTML =
    "<h1>General</h1><form><fieldset><legend>Import</legend>" +
    field(
      "DRY_RUN",
      "Dry Run",
      "Preview matches without creating MKVs or importing. Changes apply after the current poll finishes.",
      "checkbox",
    ) +
    field(
      "REPLACE_RAW",
      "Replace Raw Imports",
      "When Radarr has imported a raw disc by itself, replace that file with the MKV without asking. Only a clear match goes ahead. Radarr moves the raw file to its recycle bin, or deletes it if there is none. Entries that already wait for approval keep waiting.",
      "checkbox",
    ) +
    field(
      "RESERVE_GIB",
      "Reserve (GiB)",
      "Keep this much space free beyond the remux estimate.",
      "number",
      'required min="0"',
    ) +
    '</fieldset><fieldset id="more" ' +
    (advanced ? "" : "hidden") +
    "><legend>Queue</legend>" +
    field(
      "POLL_SECONDS",
      "Poll Interval",
      "Seconds between queue checks.",
      "number",
      'required min="10"',
    ) +
    field(
      "GRACE_SECONDS",
      "Grace Period",
      "Seconds to wait for native import handling.",
      "number",
      'required min="0"',
    ) +
    "</fieldset></form>";
  const form = $("form");
  form.oninput = () => {
    dirty = Object.keys(changes(form)).length > 0;
    $("#save").disabled = !dirty;
  };
  form.onsubmit = (e) => {
    e.preventDefault();
    $("#save").click();
  };
  $("#save").onclick = (e) => {
    if (!form.checkValidity()) {
      $("#more").hidden = false;
      form.reportValidity();
      return;
    }
    commit(changes(form), e.currentTarget);
  };
}
function status() {
  refreshTools();
  content.innerHTML =
    '<h1>Status</h1><fieldset><legend>Health</legend><dl><dt>Worker</dt><dd class="' +
    (data.healthy ? "good" : "warn") +
    '">' +
    (data.healthy ? "Running" : "No recent heartbeat") +
    "</dd><dt>Import Mode</dt><dd>" +
    (dry() ? "Dry Run" : "Live") +
    "</dd><dt>Free Staging Space</dt><dd>" +
    (data.free / 1073741824).toFixed(1) +
    " GiB</dd></dl><legend>Connections</legend><dl>" +
    apps
      .map((app) => {
        const p = data.polls[app];
        return (
          "<dt>" +
          cap(app) +
          "</dt><dd>" +
          (!p
            ? "Not configured"
            : (p.error ? '<span class="warn">' + esc(p.error) + "</span> · " : "") +
              "Last successful poll · " +
              when(p.last) +
              (p.skipped
                ? '<br /><span class="muted">' +
                  p.skipped +
                  " completed outside the mapped downloads path</span>"
                : "")) +
          "</dd>"
        );
      })
      .join("") +
    "</dl></fieldset>";
}
function load(notify = false) {
  return (loading ??= refresh(notify).finally(() => (loading = null)));
}
async function refresh(notify) {
  try {
    const fresh = await api("state");
    if (!dirty && !modal.open) {
      data = fresh;
      render();
      if (notify) message("Activity updated");
    }
  } catch (e) {
    message("Could not refresh Splicarr. " + e.message, true);
  }
}
window.addEventListener("hashchange", () => {
  if (dirty && !confirm("Discard unsaved changes?")) {
    history.replaceState(null, "", "#" + group + "/" + page);
    return;
  }
  dirty = false;
  modal.close();
  search.value = "";
  order = "";
  reverse = true;
  toggleNav(false);
  if (data) render();
  load();
});
window.addEventListener("beforeunload", (e) => {
  if (dirty) {
    e.preventDefault();
    e.returnValue = true;
  }
});
setInterval(() => {
  if (!document.hidden && group !== "settings" && !modal.open) load();
}, 30000);
load();
