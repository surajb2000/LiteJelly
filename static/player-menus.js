/* Unified popup menu controller and shared menu item DOM builders. */
(function () {
  'use strict';

  function anchorMenu(hostEl, menu, button) {
    if (!hostEl || !button || button.offsetParent === null) return;
    const host = hostEl.getBoundingClientRect();
    const rect = button.getBoundingClientRect();
    const margin = 16;

    menu.style.right = 'auto';
    menu.style.bottom = Math.round(host.bottom - rect.top + 12) + 'px';

    const width = menu.offsetWidth;
    let left = rect.left + rect.width / 2 - width / 2 - host.left;
    left = Math.max(margin, Math.min(left, host.width - width - margin));
    menu.style.left = Math.round(left) + 'px';
  }

  function popupHeading(text) {
    const heading = document.createElement('div');
    heading.className = 'popup-heading';
    heading.textContent = text;
    return heading;
  }

  function popupItem(options) {
    const item = document.createElement('button');
    item.type = 'button';
    item.className = 'popup-item';
    item.setAttribute('role', options.role || 'menuitem');
    if (options.checked !== undefined) {
      item.setAttribute('aria-checked', String(!!options.checked));
    }

    const text = document.createElement('span');
    text.className = 'popup-item-label';
    text.textContent = options.label || '';
    item.appendChild(text);

    if (options.detail) {
      const hint = document.createElement('span');
      hint.className = 'popup-item-hint';
      hint.textContent = options.detail;
      item.appendChild(hint);
    }
    return item;
  }

  function createMenuController(deps) {
    const entries = {};
    const order = [];
    let activeName = null;
    let activeTrigger = null;

    function register(name, spec) {
      entries[name] = spec;
      if (order.indexOf(name) === -1) order.push(name);
    }

    function isOpen(name) {
      if (name) {
        const spec = entries[name];
        return !!(spec && spec.menu && !spec.menu.classList.contains('hidden'));
      }
      return order.some(key => isOpen(key));
    }

    function close(name, restoreFocus) {
      const spec = entries[name];
      if (!spec || !spec.menu) return;
      const wasOpen = !spec.menu.classList.contains('hidden');
      spec.menu.classList.add('hidden');
      if (spec.button) spec.button.setAttribute('aria-expanded', 'false');
      if (activeName === name) {
        const trigger = activeTrigger || spec.button;
        activeName = null;
        activeTrigger = null;
        if (restoreFocus && trigger && trigger.offsetParent !== null) {
          trigger.focus();
        }
      } else if (wasOpen && restoreFocus && spec.button && spec.button.offsetParent !== null) {
        spec.button.focus();
      }
    }

    function closeAll(restoreFocus) {
      const trigger = activeTrigger || (activeName && entries[activeName] && entries[activeName].button);
      if (deps.onCloseAll) deps.onCloseAll();
      order.forEach(name => close(name, false));
      activeName = null;
      activeTrigger = null;
      if (restoreFocus && trigger && trigger.offsetParent !== null) {
        trigger.focus();
      }
    }

    function activeMenu() {
      if (!activeName) return null;
      const spec = entries[activeName];
      return (spec && spec.menu && !spec.menu.classList.contains('hidden')) ? spec.menu : null;
    }

    function open(name) {
      const spec = entries[name];
      if (!spec || !spec.menu) return;
      if (spec.canOpen && !spec.canOpen()) return;
      const docActive = document.activeElement;
      const trigger = spec.returnFocusTo || spec.button ||
        (docActive && docActive !== document.body ? docActive : null);
      closeAll(false);
      if (spec.render) spec.render();
      spec.menu.classList.remove('hidden');
      anchorMenu(deps.hostEl, spec.menu, spec.anchorTo || spec.button);
      if (spec.button) spec.button.setAttribute('aria-expanded', 'true');
      activeName = name;
      activeTrigger = trigger;
      const selector = spec.firstFocusSelector || '.popup-item';
      const first = spec.menu.querySelector(selector);
      if (first) first.focus();
      if (deps.showOSD) deps.showOSD(spec.stickyOSD !== false);
    }

    function toggle(name) {
      if (isOpen(name)) close(name, true);
      else open(name);
    }

    function containsTarget(target) {
      if (!target) return false;
      if (target.closest && target.closest('.popup-menu')) return true;
      return order.some(name => {
        const button = entries[name].button;
        return button && button.contains(target);
      });
    }

    return {
      register: register,
      open: open,
      close: close,
      closeAll: closeAll,
      toggle: toggle,
      isOpen: isOpen,
      activeMenu: activeMenu,
      containsTarget: containsTarget
    };
  }

  window.LiteJelly = window.LiteJelly || {};
  window.LiteJelly.createMenuController = createMenuController;
  window.LiteJelly.popupHeading = popupHeading;
  window.LiteJelly.popupItem = popupItem;
})();
