/* Accept an invitation or password reset. The token stays in the URL fragment. */

(function () {
  const form = document.querySelector("[data-token-form]");
  const status = document.querySelector("[data-token-status]");
  const base = window.AUTONOVENT_API_BASE_URL;
  if (!form || !status || typeof base !== "string") {
    return;
  }
  const endpoint = base.replace(/\/$/, "");
  const token = window.location.hash.replace(/^#/, "");

  function csrf() {
    return fetch(endpoint + "/api/v1/auth/csrf", { credentials: "include", headers: { Accept: "application/json" } }).then(function (response) {
      return response.json();
    }).then(function (body) {
      const parts = document.cookie.split("; ");
      const match = parts.find(function (part) { return part.startsWith("autonovent_csrf="); });
      return body.csrf_token || (match ? decodeURIComponent(match.slice("autonovent_csrf=".length)) : "");
    });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    if (token.length < 20) {
      status.textContent = "This link is missing or no longer valid.";
      return;
    }
    status.textContent = "Saving.";
    csrf().then(function (header) {
      return fetch(endpoint + form.getAttribute("data-token-path"), {
        method: "POST",
        credentials: "include",
        headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": header },
        body: JSON.stringify({ token: token, password: form.password.value }),
      });
    }).then(function (response) {
      if (response.status === 204) {
        status.textContent = "Your password is saved. You can sign in.";
        window.setTimeout(function () { window.location.assign("login.html"); }, 600);
        return;
      }
      return response.json().then(function (body) {
        status.textContent = typeof body.detail === "string" ? body.detail : "The password could not be saved.";
      });
    }).catch(function () {
      status.textContent = "The password could not be saved.";
    });
  });
})();
