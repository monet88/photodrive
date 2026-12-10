/* PhotoDrive modular frontend extension (loaded as classic script before app.js). */
(function () {
  "use strict";

  let _ctx = null;
  let _state = null;
  let _settings = null;
  const _registeredModals = [];

  // --- 1. Bootstrap & Settings Sync ---
  function onInit(state, settings, ctx) {
    _state = state || {};
    _settings = settings || {};
    _ctx = ctx || null;
    if (_ctx && typeof _ctx.registerModal === "function") {
      _registeredModals.forEach((id) => _ctx.registerModal(id));
    }
  }

  function onSaveSettings(settings) {
    if (settings && typeof settings === "object") {
      _settings = settings;
    }
  }

  function syncSettings(patch) {
    if (!patch || typeof patch !== "object") return _settings;
    if (_ctx && typeof _ctx.syncSettings === "function") {
      _settings = _ctx.syncSettings(patch);
      return _settings;
    }
    if (_settings && typeof _settings === "object") {
      Object.assign(_settings, patch);
    }
    return _settings;
  }

  function registerModal(id) {
    if (!id) return;
    if (!_registeredModals.includes(id)) {
      _registeredModals.push(id);
    }
    if (_ctx && typeof _ctx.registerModal === "function") {
      _ctx.registerModal(id);
    }
  }

  // --- 2. Backend Events & Account Switching ---
  function onBackendEvent(_type, _payload) {
    // Extended by downstream PhotoDrive slices (progressive listing, undo trash, auto-share, editor handoff).
  }

  function onAccountChanged(_newEmail, _prevEmail) {
    // Extended by downstream PhotoDrive slices.
  }

  // --- 3. Public Extension Contracts ---
  window.PhotoDriveHooks = {
    onInit,
    onSaveSettings,
    onBackendEvent,
    onAccountChanged,
  };

  window.PhotoDriveGallery = {
    getContext: () => _ctx,
    getState: () => _state,
    getSettings: () => _settings,
    syncSettings,
    registerModal,
  };
})();
