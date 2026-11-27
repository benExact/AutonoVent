/* Hide owner navigation the signed-in account cannot use. The API enforces the same rules. */

(function () {
  const base = window.AUTONOVENT_API_BASE_URL;
  const access = {
    permissions: [],
    profile: null,
    can: function (key) {
      return this.permissions.indexOf(key) !== -1;
    },
    ready: Promise.resolve(null),
  };

  function apply(permissions) {
    document.querySelectorAll("[data-requires]").forEach(function (node) {
      const keys = (node.getAttribute("data-requires") || "").split(/\s+/).filter(Boolean);
      const all = node.getAttribute("data-requires-mode") === "all";
      const allowed = all
        ? keys.every(function (key) { return permissions.indexOf(key) !== -1; })
        : keys.some(function (key) { return permissions.indexOf(key) !== -1; });
      if (!allowed) {
        node.hidden = true;
      }
    });
  }

  if (typeof base === "string") {
    access.ready = fetch(base.replace(/\/$/, "") + "/api/v1/auth/me", {
      credentials: "include",
      headers: { Accept: "application/json" },
    }).then(function (response) {
      if (!response.ok) {
        return null;
      }
      return response.json();
    }).then(function (profile) {
      access.profile = profile;
      access.permissions = profile && Array.isArray(profile.permissions) ? profile.permissions : [];
      apply(access.permissions);
      return profile;
    }).catch(function () {
      return null;
    });
  }

  window.OmniprodAccess = access;
})();
