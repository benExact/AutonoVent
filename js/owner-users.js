/* User management. Permission names in the API stay as keys. The page shows labels. */

(function () {
  const logout = document.querySelector("[data-auth-logout]");
  const authStatus = document.querySelector("[data-auth-status]");
  const base = window.AUTONOVENT_API_BASE_URL;
  if (!logout || !authStatus || typeof base !== "string") {
    return;
  }
  const endpoint = base.replace(/\/$/, "");
  let catalogue = [];
  let editingId = "";
  let creating = false;
  let defaults = { owner: [], worker: [] };

  function can(key) {
    return window.OmniprodAccess && window.OmniprodAccess.can(key);
  }

  function csrf() {
    const parts = document.cookie.split("; ");
    const match = parts.find(function (part) { return part.startsWith("autonovent_csrf="); });
    return match ? decodeURIComponent(match.slice("autonovent_csrf=".length)) : "";
  }

  function api(path, options) {
    return fetch(endpoint + path, Object.assign({ credentials: "include", headers: { Accept: "application/json" } }, options));
  }

  function when(value) {
    if (!value) {
      return "Not recorded";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return "Not recorded";
    }
    return new Intl.DateTimeFormat("en-ZA", { dateStyle: "medium", timeStyle: "short" }).format(date);
  }

  function statusText(value) {
    if (value === "pending") return "Pending Invitation";
    if (value === "disabled") return "Disabled";
    return "Active";
  }

  function roleText(value) {
    if (value === "primary_owner") return "Primary owner";
    if (value === "owner") return "Owner";
    return "Worker";
  }

  function selectedKeys() {
    return Array.from(document.querySelectorAll("[data-permission-key]:checked")).map(function (box) {
      return box.value;
    });
  }

  function permissionTotal() {
    return catalogue.reduce(function (sum, group) {
      return sum + group.permissions.length;
    }, 0);
  }

  function permissionLabel(key) {
    let label = "";
    catalogue.forEach(function (group) {
      group.permissions.forEach(function (item) {
        if (item.key === key) label = item.label;
      });
    });
    return label;
  }

  function updateCount() {
    const selected = selectedKeys().length;
    const total = permissionTotal();
    const node = document.querySelector("[data-permission-count]");
    const summary = selected + " of " + total + " permissions selected";
    if (node) node.textContent = summary;
    const progress = document.querySelector("[data-permission-progress]");
    if (progress) {
      progress.setAttribute("aria-valuemax", String(total));
      progress.setAttribute("aria-valuenow", String(selected));
      progress.setAttribute("aria-valuetext", summary);
    }
    const meter = document.querySelector("[data-permission-meter]");
    if (meter) {
      meter.style.width = (total === 0 ? 0 : (selected / total) * 100) + "%";
    }
    document.querySelectorAll("[data-permission-card]").forEach(function (card) {
      const boxes = card.querySelectorAll("[data-permission-key]");
      const on = card.querySelectorAll("[data-permission-key]:checked").length;
      const count = card.querySelector("[data-permission-group-count]");
      if (count) count.textContent = on + " of " + boxes.length;
    });
  }

  function describeRole() {
    const note = document.querySelector("[data-user-role-note]");
    if (!note) return;
    if (!creating) {
      note.textContent = "";
      return;
    }
    const role = document.querySelector("[data-user-form]").role.value;
    note.textContent = role === "owner"
      ? "Starts with the standard owner permissions. Adding owners and assigning permissions stay off unless you select them."
      : "Starts with no permissions. Select only what this person needs.";
  }

  function showStatus(user) {
    const field = document.querySelector("[data-user-status-field]");
    const node = document.querySelector("[data-user-status]");
    if (!field || !node) return;
    if (!user) {
      field.hidden = true;
      node.textContent = "";
      return;
    }
    field.hidden = false;
    node.textContent = statusText(user.status);
  }

  function saveLabel() {
    const button = document.querySelector("[data-user-save]");
    if (button) button.textContent = editingId ? "Save changes" : "Save user";
  }

  function renderGroups(selected) {
    const host = document.querySelector("[data-permission-groups]");
    host.replaceChildren();
    const anyPartial = catalogue.some(function (group) {
      const chosen = group.permissions.filter(function (item) {
        return selected.indexOf(item.key) !== -1;
      }).length;
      return chosen > 0 && chosen < group.permissions.length;
    });
    catalogue.forEach(function (group, index) {
      const chosen = group.permissions.filter(function (item) {
        return selected.indexOf(item.key) !== -1;
      }).length;
      const open = (chosen > 0 && chosen < group.permissions.length) || (!anyPartial && index === 0);
      const card = document.createElement("section");
      card.className = "permission-card" + (open ? " is-open" : "");
      card.setAttribute("data-permission-card", "");
      const header = document.createElement("div");
      header.className = "permission-card__header";
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "permission-card__toggle";
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      const title = document.createElement("span");
      title.className = "permission-card__title";
      title.textContent = group.name;
      const count = document.createElement("span");
      count.className = "permission-card__count";
      count.setAttribute("data-permission-group-count", "");
      const chevron = document.createElement("span");
      chevron.className = "permission-card__chevron";
      chevron.setAttribute("aria-hidden", "true");
      toggle.append(title, count, chevron);
      const actions = document.createElement("div");
      actions.className = "permission-card__actions";
      const all = document.createElement("button");
      all.type = "button";
      all.className = "permission-card__action";
      all.textContent = "Select all";
      all.setAttribute("data-permission-action", "");
      const none = document.createElement("button");
      none.type = "button";
      none.className = "permission-card__action";
      none.textContent = "Clear";
      none.setAttribute("data-permission-action", "");
      const body = document.createElement("div");
      body.className = "permission-card__body";
      body.id = "permission-group-" + index;
      toggle.setAttribute("aria-controls", body.id);
      const list = document.createElement("div");
      list.className = "permission-card__list";
      list.inert = !open;
      group.permissions.forEach(function (item) {
        const label = document.createElement("label");
        label.className = "permission-choice";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = item.key;
        box.setAttribute("data-permission-key", "");
        box.checked = selected.indexOf(item.key) !== -1;
        box.addEventListener("change", function () {
          if (box.checked) {
            (item.requires || []).forEach(function (required) {
              const parent = host.querySelector("[data-permission-key][value='" + required + "']");
              if (parent) parent.checked = true;
            });
          }
          updateCount();
        });
        const copy = document.createElement("span");
        copy.className = "permission-choice__copy";
        const name = document.createElement("span");
        name.className = "permission-choice__name";
        name.textContent = item.label;
        copy.append(name);
        if (item.requires && item.requires.length) {
          const hint = document.createElement("small");
          hint.className = "permission-choice__hint";
          hint.textContent = "Requires " + item.requires.map(permissionLabel).filter(Boolean).join(", ");
          copy.append(hint);
        }
        label.append(box, copy);
        list.append(label);
      });
      toggle.addEventListener("click", function () {
        const next = !card.classList.contains("is-open");
        card.classList.toggle("is-open", next);
        toggle.setAttribute("aria-expanded", next ? "true" : "false");
        list.inert = !next;
      });
      all.addEventListener("click", function () {
        list.querySelectorAll("input").forEach(function (box) { box.checked = true; });
        updateCount();
      });
      none.addEventListener("click", function () {
        list.querySelectorAll("input").forEach(function (box) { box.checked = false; });
        updateCount();
      });
      actions.append(all, none);
      header.append(toggle, actions);
      body.append(list);
      card.append(header, body);
      host.append(card);
    });
    updateCount();
  }

  function rememberDefaults() {
    defaults.worker = [];
    defaults.owner = [];
    catalogue.forEach(function (group) {
      group.permissions.forEach(function (item) {
        if (item.key.indexOf("users.create_owner") === 0 || item.key.indexOf("users.assign_permissions") === 0 || item.key.indexOf("email_notifications.") === 0) {
          return;
        }
        if (item.key.indexOf("users.") === 0) {
          defaults.owner.push(item.key);
          return;
        }
        defaults.owner.push(item.key);
      });
    });
  }

  function renderUsers(rows) {
    const host = document.querySelector("[data-users-table]");
    const status = document.querySelector("[data-users-status]");
    host.replaceChildren();
    if (!rows.length) {
      status.textContent = "No users have been added.";
      return;
    }
    status.textContent = "";
    const table = document.createElement("table");
    table.className = "history-table";
    const head = document.createElement("thead");
    const headRow = document.createElement("tr");
    ["Name", "Email", "Role", "Account Status", "Last Login", "Date Created", "Actions"].forEach(function (text) {
      const cell = document.createElement("th");
      cell.scope = "col";
      cell.textContent = text;
      headRow.append(cell);
    });
    head.append(headRow);
    const body = document.createElement("tbody");
    rows.forEach(function (user) {
      const row = document.createElement("tr");
      const name = document.createElement("td");
      name.textContent = (user.first_name + " " + user.last_name).trim() || "Not recorded";
      const email = document.createElement("td");
      email.textContent = user.email;
      const role = document.createElement("td");
      role.textContent = roleText(user.role);
      const account = document.createElement("td");
      account.textContent = statusText(user.status);
      const login = document.createElement("td");
      login.textContent = when(user.last_login_at);
      const created = document.createElement("td");
      created.textContent = when(user.created_at);
      const actions = document.createElement("td");
      const view = document.createElement("button");
      view.type = "button";
      view.className = "button button--secondary";
      view.textContent = "View User";
      view.addEventListener("click", function () { openUser(user, true); });
      actions.append(view);
      if (!user.locked && can("users.edit")) {
        const edit = document.createElement("button");
        edit.type = "button";
        edit.className = "button button--secondary";
        edit.textContent = "Edit User";
        edit.addEventListener("click", function () { openUser(user, false); });
        actions.append(edit);
      }
      if (!user.locked && can("users.assign_permissions")) {
        const permissions = document.createElement("button");
        permissions.type = "button";
        permissions.className = "button button--secondary";
        permissions.textContent = "Manage Permissions";
        permissions.addEventListener("click", function () { openUser(user, false); });
        actions.append(permissions);
      }
      if (!user.locked && can("users.disable")) {
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "button button--secondary";
        toggle.textContent = user.status === "disabled" ? "Reactivate Account" : "Disable Account";
        toggle.addEventListener("click", function () { changeStatus(user); });
        actions.append(toggle);
      }
      if (!user.locked && user.status === "pending" && can("users.reset_access")) {
        const resend = document.createElement("button");
        resend.type = "button";
        resend.className = "button button--secondary";
        resend.textContent = "Resend invitation";
        resend.addEventListener("click", function () { postAction(user.id, "/invitation", "The invitation was sent again."); });
        const revoke = document.createElement("button");
        revoke.type = "button";
        revoke.className = "button button--secondary";
        revoke.textContent = "Revoke invitation";
        revoke.addEventListener("click", function () { postAction(user.id, "/invitation/revoke", "The invitation was revoked."); });
        actions.append(resend, revoke);
      }
      if (!user.locked && user.status === "active" && can("users.reset_access")) {
        const reset = document.createElement("button");
        reset.type = "button";
        reset.className = "button button--secondary";
        reset.textContent = "Reset password";
        reset.addEventListener("click", function () { postAction(user.id, "/password-reset", "A password reset email was sent."); });
        actions.append(reset);
      }
      row.append(name, email, role, account, login, created, actions);
      body.append(row);
    });
    table.append(head, body);
    host.append(table);
  }

  function openUser(user, readonly) {
    creating = false;
    editingId = readonly ? "" : user.id;
    document.querySelector("[data-user-form-heading]").textContent = readonly ? "View user" : "Edit user";
    const form = document.querySelector("[data-user-form]");
    form.first_name.value = user.first_name;
    form.last_name.value = user.last_name;
    form.email.value = user.email;
    form.role.value = user.role === "owner" ? "owner" : "worker";
    form.role.disabled = user.locked || readonly || !can("users.create_owner");
    renderGroups(user.permissions || []);
    const locked = readonly || user.locked;
    document.querySelectorAll("[data-permission-key], [data-permission-action]").forEach(function (control) {
      control.disabled = locked;
    });
    showStatus(user);
    describeRole();
    saveLabel();
    document.querySelector("[data-user-save-status]").textContent = "";
    document.querySelector("[data-user-panel]").hidden = false;
    document.querySelector("[data-user-save]").hidden = locked;
  }

  function changeStatus(user) {
    const disabling = user.status !== "disabled";
    const message = disabling ? "Disable this account? They will be signed out." : "Reactivate this account?";
    if (!window.confirm(message)) {
      return;
    }
    postAction(user.id, disabling ? "/disable" : "/reactivate", disabling ? "The account is disabled." : "The account is active.");
  }

  function postAction(id, suffix, success) {
    api("/api/v1/admin/users/" + encodeURIComponent(id) + suffix, {
      method: "POST",
      headers: { Accept: "application/json", "X-CSRF-Token": csrf() },
    }).then(function (response) {
      if (response.status === 401) {
        window.location.assign("login.html");
        return;
      }
      if (!response.ok && response.status !== 204) {
        return response.json().then(function (body) {
          document.querySelector("[data-users-status]").textContent = typeof body.detail === "string" ? body.detail : "The change could not be saved.";
        });
      }
      document.querySelector("[data-users-status]").textContent = success;
      loadUsers();
    });
  }

  function loadUsers() {
    api("/api/v1/admin/users").then(function (response) {
      if (response.status === 401) {
        window.location.assign("login.html");
        return null;
      }
      if (response.status === 403) {
        document.querySelector("[data-users-status]").textContent = "You do not have permission to view users.";
        return null;
      }
      if (!response.ok) {
        document.querySelector("[data-users-status]").textContent = "Users could not be loaded.";
        return null;
      }
      return response.json();
    }).then(function (rows) {
      if (rows) renderUsers(rows);
    });
  }

  document.querySelector("[data-user-add]").addEventListener("click", function () {
    creating = true;
    editingId = "";
    const form = document.querySelector("[data-user-form]");
    form.reset();
    document.querySelector("[data-user-form-heading]").textContent = "Add user";
    document.querySelector("[data-user-panel]").hidden = false;
    document.querySelector("[data-user-save]").hidden = false;
    document.querySelector("[data-user-save-status]").textContent = "";
    showStatus(null);
    saveLabel();
    describeRole();
    renderGroups(form.role.value === "owner" ? defaults.owner : defaults.worker);
  });
  document.querySelector("[data-user-cancel]").addEventListener("click", function () {
    document.querySelector("[data-user-panel]").hidden = true;
  });
  document.querySelector("[data-user-form]").role.addEventListener("change", function (event) {
    describeRole();
    if (!editingId) {
      renderGroups(event.target.value === "owner" ? defaults.owner : defaults.worker);
    }
  });
  document.querySelector("[data-user-form]").addEventListener("submit", function (event) {
    event.preventDefault();
    const form = event.currentTarget;
    const permissions = selectedKeys();
    if (!window.confirm("Save these access changes?")) {
      return;
    }
    const status = document.querySelector("[data-user-save-status]");
    status.textContent = "Saving.";
    const profile = {
      first_name: form.first_name.value,
      last_name: form.last_name.value,
      email: form.email.value,
      role: form.role.value,
    };
    const path = editingId ? "/api/v1/admin/users/" + encodeURIComponent(editingId) : "/api/v1/admin/users";
    const body = editingId ? profile : Object.assign({}, profile, { permissions: permissions });
    api(path, {
      method: editingId ? "PATCH" : "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify(body),
    }).then(function (response) {
      if (!response.ok) {
        return response.json().then(function (payload) {
          status.textContent = typeof payload.detail === "string" ? payload.detail : "The user could not be saved.";
        });
      }
      return response.json().then(function (saved) {
        if (!editingId || !can("users.assign_permissions")) {
          status.textContent = saved.invitation_email_sent === false ? "The account was created, but the invitation email was not sent. Resend it from the user list." : "Saved.";
          document.querySelector("[data-user-panel]").hidden = true;
          loadUsers();
          return;
        }
        return api("/api/v1/admin/users/" + encodeURIComponent(saved.id) + "/permissions", {
          method: "PUT",
          headers: { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf() },
          body: JSON.stringify({ permissions: permissions }),
        }).then(function (permissionResponse) {
          if (!permissionResponse.ok) {
            status.textContent = "The user was saved, but the permissions were not.";
            return;
          }
          status.textContent = "Saved.";
          document.querySelector("[data-user-panel]").hidden = true;
          loadUsers();
        });
      });
    }).catch(function () {
      status.textContent = "The user could not be saved.";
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
    if (can("users.create_worker") || can("users.create_owner")) {
      document.querySelector("[data-user-add]").hidden = false;
    }
    if (!can("users.create_owner")) {
      document.querySelector("[data-user-form]").role.value = "worker";
      document.querySelector("[data-user-form]").role.querySelector("[value='owner']").hidden = true;
    }
    return api("/api/v1/admin/permission-catalogue").then(function (response) {
      if (!response.ok) return [];
      return response.json();
    });
  }).then(function (payload) {
    catalogue = payload && payload.groups ? payload.groups : [];
    rememberDefaults();
    loadUsers();
  }).catch(function () {
    authStatus.textContent = "The sign-in service could not be reached.";
  });
})();
