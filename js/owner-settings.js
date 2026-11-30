/* Configuration for sender details and order status emails. */

(function () {
  const logout = document.querySelector("[data-auth-logout]");
  const authStatus = document.querySelector("[data-auth-status]");
  const base = window.AUTONOVENT_API_BASE_URL;
  if (!logout || !authStatus || typeof base !== "string") {
    return;
  }
  const endpoint = base.replace(/\/$/, "");

  function can(key) {
    return window.OmniprodAccess && window.OmniprodAccess.can(key);
  }

  function csrf() {
    const match = document.cookie.split("; ").find(function (part) { return part.startsWith("autonovent_csrf="); });
    return match ? decodeURIComponent(match.slice("autonovent_csrf=".length)) : "";
  }

  function api(path, options) {
    return fetch(endpoint + path, Object.assign({ credentials: "include", headers: { Accept: "application/json" } }, options));
  }

  function when(value) {
    if (!value) return "Not recorded";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "Not recorded";
    return new Intl.DateTimeFormat("en-ZA", { dateStyle: "medium", timeStyle: "short" }).format(date);
  }

  function fact(title, value) {
    const row = document.createElement("div");
    const name = document.createElement("dt");
    name.textContent = title;
    const item = document.createElement("dd");
    item.textContent = value || "Not recorded";
    row.append(name, item);
    return row;
  }

  function loadSettings() {
    if (!can("settings.view")) return;
    document.querySelector("[data-email-settings]").hidden = false;
    api("/api/v1/admin/email/settings").then(function (response) {
      if (response.status === 401) {
        window.location.assign("login.html");
        return null;
      }
      if (!response.ok) return null;
      return response.json();
    }).then(function (body) {
      if (!body) return;
      const form = document.querySelector("[data-settings-form]");
      form.from_name.value = body.from_name || "";
      form.from_email.value = body.from_email || "";
      form.reply_to.value = body.reply_to || "";
      form.support_email.value = body.support_email || "";
      document.querySelector("[data-sender-note]").textContent = body.verification_note || "";
      const editable = can("settings.edit");
      form.querySelectorAll("input").forEach(function (input) { input.disabled = !editable; });
      document.querySelector("[data-settings-actions]").hidden = !editable;
    });
    api("/api/v1/admin/email/provider").then(function (response) {
      if (!response.ok) return null;
      return response.json();
    }).then(function (body) {
      if (!body) return;
      const host = document.querySelector("[data-provider-facts]");
      host.replaceChildren(
        fact("Provider", body.provider),
        fact("API key", body.api_key_configured ? body.api_key_hint : "Not configured"),
        fact("Sender domain", body.sender_domain),
        fact("Last accepted email", when(body.last_accepted_at)),
        fact("Last failed email", when(body.last_failed_at))
      );
    });
  }

  function templateCard(template) {
    const card = document.createElement("section");
    card.className = "permission-card email-template";
    const title = document.createElement("h3");
    title.className = "permission-card__title";
    title.textContent = template.label;
    const form = document.createElement("form");
    form.className = "enquiry-form";
    const toggle = document.createElement("label");
    toggle.className = "switch";
    const box = document.createElement("input");
    box.type = "checkbox";
    box.checked = template.enabled;
    box.disabled = !can("email_notifications.edit");
    const track = document.createElement("span");
    track.className = "switch__track";
    const caption = document.createElement("span");
    caption.textContent = "Send this email when the order reaches this status";
    toggle.append(box, track, caption);
    const subjectField = document.createElement("div");
    subjectField.className = "field";
    const subjectLabel = document.createElement("label");
    subjectLabel.textContent = "Subject";
    const subject = document.createElement("input");
    subject.type = "text";
    subject.maxLength = 200;
    subject.required = true;
    subject.value = template.subject;
    subject.disabled = !can("email_notifications.edit");
    subjectLabel.htmlFor = "subject-" + template.key;
    subject.id = subjectLabel.htmlFor;
    subjectField.append(subjectLabel, subject);
    const bodyField = document.createElement("div");
    bodyField.className = "field";
    const bodyLabel = document.createElement("label");
    bodyLabel.textContent = "Email message";
    const message = document.createElement("textarea");
    message.maxLength = 5000;
    message.required = true;
    message.value = template.body;
    message.disabled = !can("email_notifications.edit");
    bodyLabel.htmlFor = "body-" + template.key;
    message.id = bodyLabel.htmlFor;
    bodyField.append(bodyLabel, message);
    const help = document.createElement("ul");
    help.className = "owner-items";
    (template.placeholders || []).forEach(function (item) {
      const line = document.createElement("li");
      line.textContent = "{{" + item.token + "}} — " + item.description;
      help.append(line);
    });
    const actions = document.createElement("div");
    actions.className = "button-row";
    if (can("email_notifications.edit")) {
      const save = document.createElement("button");
      save.className = "button button--primary";
      save.type = "submit";
      save.textContent = "Save template";
      actions.append(save);
    }
    if (can("email_notifications.test")) {
      const preview = document.createElement("button");
      preview.className = "button button--secondary";
      preview.type = "button";
      preview.textContent = "Preview email";
      preview.addEventListener("click", function () { showPreview(template.key); });
      const test = document.createElement("button");
      test.className = "button button--secondary";
      test.type = "button";
      test.textContent = "Send test email";
      test.addEventListener("click", function () { sendTest(template.key); });
      actions.append(preview, test);
    }
    const status = document.createElement("p");
    status.className = "form-status";
    status.setAttribute("role", "status");
    form.append(toggle, subjectField, bodyField, help, actions, status);
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      status.textContent = "Saving.";
      api("/api/v1/admin/email/templates/" + encodeURIComponent(template.key), {
        method: "PUT",
        headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf() },
        body: JSON.stringify({ enabled: box.checked, subject: subject.value, body: message.value }),
      }).then(function (response) {
        if (!response.ok) {
          return response.json().then(function (payload) {
            status.textContent = typeof payload.detail === "string" ? payload.detail : "The template could not be saved.";
          });
        }
        status.textContent = "Saved.";
      }).catch(function () {
        status.textContent = "The template could not be saved.";
      });
    });
    card.append(title, form);
    return card;
  }

  function showPreview(key) {
    api("/api/v1/admin/email/templates/" + encodeURIComponent(key) + "/preview", { method: "POST" }).then(function (response) {
      if (!response.ok) return null;
      return response.json();
    }).then(function (body) {
      if (!body) return;
      const panel = document.querySelector("[data-preview-panel]");
      panel.hidden = false;
      document.querySelector("[data-preview-subject]").textContent = body.subject;
      const frame = document.querySelector("[data-preview-frame]");
      frame.srcdoc = body.html;
      panel.scrollIntoView({ block: "nearest" });
    });
  }

  function sendTest(key) {
    const recipient = window.prompt("Send a test email to");
    if (!recipient) return;
    api("/api/v1/admin/email/templates/" + encodeURIComponent(key) + "/test", {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify({ recipient: recipient.trim() }),
    }).then(function (response) {
      if (!response.ok) {
        return response.json().then(function (payload) {
          window.alert(typeof payload.detail === "string" ? payload.detail : "The test email was not accepted.");
        });
      }
      window.alert("The test email was accepted. No order was changed.");
    });
  }

  function loadTemplates() {
    if (!can("email_notifications.view")) return;
    document.querySelector("[data-email-templates]").hidden = false;
    api("/api/v1/admin/email/templates").then(function (response) {
      if (response.status === 401) {
        window.location.assign("login.html");
        return null;
      }
      if (!response.ok) return null;
      return response.json();
    }).then(function (body) {
      if (!body) return;
      const host = document.querySelector("[data-template-list]");
      host.replaceChildren();
      (body.templates || []).forEach(function (template) {
        host.append(templateCard(template));
      });
    });
  }

  document.querySelector("[data-settings-form]").addEventListener("submit", function (event) {
    event.preventDefault();
    const form = event.currentTarget;
    const status = document.querySelector("[data-settings-status]");
    status.textContent = "Saving.";
    api("/api/v1/admin/email/settings", {
      method: "PUT",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify({
        from_name: form.from_name.value,
        from_email: form.from_email.value,
        reply_to: form.reply_to.value,
        support_email: form.support_email.value,
      }),
    }).then(function (response) {
      if (!response.ok) {
        return response.json().then(function (payload) {
          status.textContent = typeof payload.detail === "string" ? payload.detail : "The email settings could not be saved.";
        });
      }
      return response.json().then(function (body) {
        document.querySelector("[data-sender-note]").textContent = body.verification_note || "";
        status.textContent = "Saved.";
      });
    }).catch(function () {
      status.textContent = "The email settings could not be saved.";
    });
  });

  logout.addEventListener("click", function () {
    api("/api/v1/auth/logout", { method: "POST", headers: { "X-CSRF-Token": csrf() } }).then(function (response) {
      if (response.status === 204) window.location.assign("login.html");
    });
  });

  api("/api/v1/auth/me").then(function (response) {
    if (response.status === 401) {
      window.location.assign("login.html");
      return null;
    }
    if (!response.ok) {
      authStatus.textContent = "The sign-in service could not be reached.";
      return null;
    }
    return response.json();
  }).then(function (profile) {
    if (!profile) return;
    if (window.OmniprodAccess) window.OmniprodAccess.permissions = profile.permissions || [];
    logout.hidden = false;
    authStatus.textContent = profile.email;
    if (!can("settings.view") && !can("email_notifications.view")) {
      authStatus.textContent = "You do not have permission to view configuration.";
      return;
    }
    loadSettings();
    loadTemplates();
  });
})();
