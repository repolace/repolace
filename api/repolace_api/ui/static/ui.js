/* Accessibility glue for the htmx-polled regions. Loaded with `defer`; no inline script (CSP).
   htmx itself runs with allowEval off, so conditional polling cannot be written as an
   `[expression]` trigger filter: pause-while-hidden is done here instead. */
(function () {
  "use strict";

  var announcer = null;
  var errorBox = null;
  var seen = new Map(); // task id -> "status|stage" last announced
  var pendingLoadMore = null; // id of the last task row before a "Load more" request

  function state(el) {
    return (el.getAttribute("data-task-status") || "") + "|" + (el.getAttribute("data-task-stage") || "");
  }

  function announce(el) {
    var id = el.getAttribute("data-task-id");
    if (!id) return;
    var now = state(el);
    var before = seen.get(id);
    seen.set(id, now);
    if (before === undefined || before === now || !announcer) return;
    var status = el.getAttribute("data-task-status-label");
    var stage = el.getAttribute("data-task-stage");
    var text = "Task #" + el.getAttribute("data-issue") + " is now " + status;
    if (stage) text += ", stage " + stage;
    // Only the changed text is written, once, into one stable live region.
    announcer.textContent = text;
  }

  var shownRepos = null; // rows the last repository search left, so only a change is announced

  // The repositories page: show the rows whose name contains the search box's text. Done in the
  // browser because the page already holds every repository the viewer can see.
  function filterRepos() {
    var input = document.getElementById("repo-search");
    if (!input) return;
    input.parentElement.hidden = false;
    var needle = input.value.trim().toLowerCase();
    var shown = 0;
    document.querySelectorAll("[data-repo-name]").forEach(function (row) {
      var hit = row.getAttribute("data-repo-name").toLowerCase().indexOf(needle) !== -1;
      row.hidden = !hit;
      if (hit) shown += 1;
    });
    document.getElementById("repo-list").hidden = shown === 0;
    document.getElementById("repo-none").hidden = shown !== 0;
    if (shownRepos !== null && shownRepos !== shown && announcer) {
      announcer.textContent = shown === 0 ? "No repository matches that search." : shown + (shown === 1 ? " repository" : " repositories") + " shown";
    }
    shownRepos = shown;
  }

  // Delegated, so it still works if htmx replaces the box.
  document.addEventListener("input", function (evt) {
    if (evt.target && evt.target.id === "repo-search") filterRepos();
  });
  // Coming back with the Back button can restore the typed text without an input event.
  window.addEventListener("pageshow", filterRepos);

  function showError(message) {
    if (!errorBox) return;
    errorBox.textContent = message;
    errorBox.hidden = false;
  }

  document.addEventListener("DOMContentLoaded", function () {
    announcer = document.getElementById("announcer");
    errorBox = document.getElementById("htmx-error");
    document.querySelectorAll("[data-task-id]").forEach(function (el) {
      seen.set(el.getAttribute("data-task-id"), state(el));
    });
    filterRepos();
    // A server-rendered form error: move focus to it (autofocus on a non-control is unreliable).
    var target = document.querySelector("[data-focus-on-load]");
    if (target) target.focus();
  });

  // New or replaced content: announce a changed status or stage; move focus after "Load more".
  document.addEventListener("htmx:load", function (evt) {
    var el = evt.target;
    if (!(el instanceof Element)) return;
    if (el.querySelector("#repo-search")) filterRepos();
    if (el.hasAttribute("data-task-id")) announce(el);
    if (pendingLoadMore && el.matches('tr[id^="task-"]')) {
      var link = el.querySelector("a.rowlink");
      pendingLoadMore = null;
      if (link) link.focus();
    }
  });

  document.addEventListener("htmx:beforeRequest", function (evt) {
    var elt = evt.detail && evt.detail.elt;
    if (!elt) return;
    var trigger = elt.getAttribute && elt.getAttribute("hx-trigger");
    // Polling pauses while the tab is hidden: the request is cancelled and the next tick tries again.
    if (trigger && trigger.indexOf("every") === 0 && document.visibilityState === "hidden") {
      evt.preventDefault();
      return;
    }
    if (elt.closest && elt.closest(".loadmore")) {
      var rows = document.querySelectorAll('tr[id^="task-"]');
      pendingLoadMore = rows.length ? rows[rows.length - 1].id : null;
    }
  });

  document.addEventListener("htmx:afterRequest", function (evt) {
    if (evt.detail && evt.detail.successful && errorBox) errorBox.hidden = true;
  });
  document.addEventListener("htmx:responseError", function (evt) {
    var status = evt.detail && evt.detail.xhr ? evt.detail.xhr.status : "";
    showError("The page could not refresh (server answered " + status + "). It will keep trying; reload if this stays.");
  });
  document.addEventListener("htmx:sendError", function () {
    showError("The page could not reach the server. It will keep trying; reload if this stays.");
  });
})();
