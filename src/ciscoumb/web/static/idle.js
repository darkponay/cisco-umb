/* Cisco UMB config page: CUCM's inactivity box (“Your Session is about to expire.”), the pages'
   only script (the Content-Security-Policy allows it by its exact address, nothing inline).

   As CUCM 15's: the box opens 5 minutes before the session ends, counted from the time the
   server gave the page, without a countdown, the focus on “Continue”; “Sign Out” logs out.
   One deliberate difference: “Continue” really extends the session (POST .../session/keepalive;
   CUCM's sends nothing, so its session ends anyway), and the box opens again 5 minutes before
   the new end.

   The server stays the authority: the session ends there on time whatever this page does. At
   the end, the page first asks it (GET .../session, which does not count as activity): a session
   used meanwhile, in another tab, is not ended, the box closes and waits for the new end. Else
   the page logs out, or goes to the login page when the session is already gone. If the server
   cannot be asked, it asks again every minute, as CUCM checks. Timers count on the page's own
   clock (performance.now()), and the server is asked again when the page comes back into view. */
(function () {
  "use strict";

  var box = document.getElementById("timeoutWarningDialog");
  if (!box || typeof window.fetch !== "function") {
    return;  // the <noscript> refresh's case: the server still ends the session on time
  }
  var data = box.dataset;
  var WARNING = Number(data.warning) * 1000;  // ms before the end the box opens
  var SLACK = 5000;  // ms: more left than this page expects means the session was used meanwhile
  var RETRY = 60000;  // ms: the server could not be asked at the end: again a minute later
  var continueButton = document.getElementById("timeoutContinue");
  var signOutButton = document.getElementById("timeoutSignOut");
  var logoutForm = document.getElementById("logoutForm");
  var endsAt = 0;  // performance.now() when the session ends, as this page knows it
  var warnTimer = null;
  var endTimer = null;
  var focused = null;  // what had the focus before the box opened
  var busy = false;  // “Continue” is waiting for the server
  var stale = false;  // the page belongs to an earlier session: it does nothing any more

  function msLeft(times) {
    return Math.min(Number(times.idle_left), Number(times.max_left)) * 1000;
  }

  function isOpen() {
    return box.classList.contains("active");
  }

  function open() {
    if (isOpen()) {
      return;
    }
    focused = document.activeElement;
    box.classList.add("active");
    continueButton.focus();
  }

  function close() {
    if (!isOpen()) {
      return;
    }
    box.classList.remove("active");
    if (focused && focused !== document.body && typeof focused.focus === "function" && document.contains(focused)) {
      focused.focus({ preventScroll: true });
    }
    focused = null;
  }

  /* The session ends `times` from now: the box opens WARNING before (at once when less is left
     and `openNow`), and the end is checked when it comes. */
  function schedule(times, openNow) {
    clearTimeout(warnTimer);
    clearTimeout(endTimer);
    var ms = msLeft(times);
    endsAt = performance.now() + ms;
    if (ms > WARNING) {
      close();
      warnTimer = setTimeout(open, ms - WARNING);
    } else if (openNow) {
      open();
    }
    endTimer = setTimeout(atEnd, Math.max(ms, 0));
  }

  /* To the login page: where the server said (a page of this site's login), else "expired". */
  function gone(login) {
    var target = data.expired;
    if (typeof login === "string" && (login === data.login || login.indexOf(data.login + "?") === 0)) {
      target = login;
    }
    window.location.replace(target);
  }

  /* Calls the server; `done` gets its answer ({idle_left, max_left}); a 401 (the session ended)
     goes to the login page; anything else calls `failed`. */
  function call(method, url, headers, done, failed) {
    if (stale) {
      return;
    }
    window.fetch(url, {
      method: method,
      headers: headers,
      credentials: "same-origin",
      cache: "no-store",
      redirect: "manual"
    }).then(function (response) {
      if (response.status === 409) {
        stop();  // a page of an earlier session (logged in again elsewhere): it stops here
        return undefined;
      }
      if (response.status === 401) {
        return response.json().then(function (body) {
          gone(body && body.login);
        }, function () {
          gone(null);
        });
      }
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      return response.json().then(done);
    }).catch(failed);
  }

  function token() {
    var csrf = logoutForm && logoutForm.elements.namedItem("csrf");
    return csrf ? csrf.value : "";
  }

  /* This page's session is no longer the one the cookie carries: no box, no timer, nothing sent. */
  function stop() {
    stale = true;
    clearTimeout(warnTimer);
    clearTimeout(endTimer);
    close();
  }

  function ask(done, failed) {
    call("GET", data.session, { "X-CSRF-Token": token() }, done, failed);
  }

  function signOut() {
    if (logoutForm) {
      HTMLFormElement.prototype.submit.call(logoutForm);  // the header's Logout form, its CSRF token
    } else {
      window.location.replace(data.login);
    }
  }

  function atEnd() {
    ask(function (times) {
      if (msLeft(times) > endsAt - performance.now() + SLACK) {
        schedule(times, true);  // used meanwhile (another tab): not ended
      } else {
        signOut();
      }
    }, function () {
      endTimer = setTimeout(atEnd, RETRY);
    });
  }

  continueButton.addEventListener("click", function () {
    if (busy) {
      return;
    }
    busy = true;
    call("POST", data.keepalive, { "X-CSRF-Token": token() }, function (times) {
      busy = false;
      close();
      schedule(times, false);  // less left than WARNING (the session's age): no box again
    }, function () {
      busy = false;
      // Not extended: the server says how long is left (the box stays open when it cannot).
      ask(function (times) {
        schedule(times, true);
      }, function () {});
    });
  });

  signOutButton.addEventListener("click", signOut);

  function recheck() {
    if (document.visibilityState === "hidden" || busy) {
      return;
    }
    ask(function (times) {
      schedule(times, true);
    }, function () {});
  }

  document.addEventListener("visibilitychange", recheck);
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) {
      recheck();  // back from the browser's page cache: its timers stood still
    }
  });

  schedule({ idle_left: data.idleLeft, max_left: data.maxLeft }, true);
}());
