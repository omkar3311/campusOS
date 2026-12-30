/* ==========================================================================
   CampusOS Shared UI Behavior (Navbar Scroll, Mobile Drawer, Modals, Toasts)
   ========================================================================== */

(function () {
  "use strict";

  function initTransparentTopbar() {
    var topbar = document.getElementById("cosTopbar");
    if (!topbar) return;

    var scrollRoots = Array.from(document.querySelectorAll("[data-cos-scroll-root]"));

    function updateScrollState() {
      var scrolled = window.scrollY > 16 || scrollRoots.some(function (el) {
        return el.scrollTop > 16;
      });
      topbar.classList.toggle("is-scrolled", scrolled);
    }

    updateScrollState();
    window.addEventListener("scroll", updateScrollState, { passive: true });
    scrollRoots.forEach(function (el) {
      el.addEventListener("scroll", updateScrollState, { passive: true });
    });
  }

  function initAgentSidebarToggle() {
    var toggles = Array.from(document.querySelectorAll("[data-agent-sidebar-toggle]"));
    var sidebar = document.querySelector("body.cos-agent-page .sidebar");
    if (!toggles.length || !sidebar) return;

    var backdrop = document.getElementById("cosAgentSidebarBackdrop");
    if (!backdrop) {
      backdrop = document.createElement("div");
      backdrop.id = "cosAgentSidebarBackdrop";
      backdrop.className = "cos-agent-sidebar-backdrop";
      document.body.appendChild(backdrop);
    }

    function setSidebarOpen(isOpen) {
      sidebar.classList.toggle("mobile-open", isOpen);
      backdrop.classList.toggle("is-open", isOpen);
      toggles.forEach(function (btn) {
        btn.setAttribute("aria-expanded", String(isOpen));
      });
    }

    toggles.forEach(function (btn) {
      btn.addEventListener("click", function () {
        setSidebarOpen(!sidebar.classList.contains("mobile-open"));
      });
    });

    backdrop.addEventListener("click", function () {
      setSidebarOpen(false);
    });

    sidebar.querySelectorAll(".nav-item, .nav-link").forEach(function (item) {
      item.addEventListener("click", function () {
        if (window.innerWidth <= 768) setSidebarOpen(false);
      });
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && sidebar.classList.contains("mobile-open")) {
        setSidebarOpen(false);
      }
    });
  }

  function initMobileDrawer() {
    var openBtn = document.getElementById("cosMobileMenuBtn");
    var drawer = document.getElementById("cosMobileDrawer");
    var backdrop = document.getElementById("cosDrawerBackdrop");
    var closeBtn = document.getElementById("cosDrawerCloseBtn");
    if (!openBtn || !drawer || !backdrop) return;

    var lastFocused = null;

    function setOpen(isOpen) {
      drawer.classList.toggle("is-open", isOpen);
      backdrop.classList.toggle("is-open", isOpen);
      drawer.setAttribute("aria-hidden", String(!isOpen));
      openBtn.setAttribute("aria-expanded", String(isOpen));
      document.body.style.overflow = isOpen ? "hidden" : "";

      if (isOpen) {
        lastFocused = document.activeElement;
        if (closeBtn) {
          setTimeout(function () { closeBtn.focus(); }, 30);
        }
      } else if (lastFocused && typeof lastFocused.focus === "function") {
        lastFocused.focus();
      }
    }

    openBtn.addEventListener("click", function () {
      var expanded = openBtn.getAttribute("aria-expanded") === "true";
      setOpen(!expanded);
    });

    if (closeBtn) {
      closeBtn.addEventListener("click", function () { setOpen(false); });
    }
    backdrop.addEventListener("click", function () { setOpen(false); });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && drawer.classList.contains("is-open")) {
        setOpen(false);
      }
    });

    drawer.querySelectorAll("a").forEach(function (link) {
      link.addEventListener("click", function () {
        setOpen(false);
      });
    });

    // Bridge drawer search input to page's desktop topbar search input
    var drawerSearch = document.getElementById("cosDrawerSearch");
    if (drawerSearch) {
      var targetId = drawerSearch.getAttribute("data-target-search");
      var targetInput = targetId ? document.getElementById(targetId) : null;
      if (targetInput) {
        drawerSearch.addEventListener("input", function () {
          targetInput.value = drawerSearch.value;
          targetInput.dispatchEvent(new Event("input", { bubbles: true }));
        });
      }
    }
  }

  function initTopbarDropdowns() {
    var wraps = Array.from(document.querySelectorAll("[data-cos-menu-wrap]"));
    if (!wraps.length) return;

    function closeAll(exceptWrap) {
      wraps.forEach(function (wrap) {
        if (exceptWrap && wrap === exceptWrap) return;
        var menu = wrap.querySelector("[data-cos-menu]");
        var trigger = wrap.querySelector("[data-cos-menu-trigger]");
        if (menu) menu.classList.remove("open");
        if (trigger) trigger.setAttribute("aria-expanded", "false");
      });
    }

    wraps.forEach(function (wrap) {
      var trigger = wrap.querySelector("[data-cos-menu-trigger]");
      var menu = wrap.querySelector("[data-cos-menu]");
      if (!trigger || !menu) return;

      function toggle(event) {
        if (event) event.stopPropagation();
        var willOpen = !menu.classList.contains("open");
        closeAll(wrap);
        menu.classList.toggle("open", willOpen);
        trigger.setAttribute("aria-expanded", String(willOpen));
      }

      trigger.addEventListener("click", toggle);
      trigger.addEventListener("keydown", function (event) {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          toggle(event);
        }
      });

      menu.addEventListener("click", function (event) {
        event.stopPropagation();
      });
    });

    document.addEventListener("click", function (event) {
      if (!event.target.closest("[data-cos-menu-wrap]")) {
        closeAll(null);
      }
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        closeAll(null);
      }
    });

    window.CampusOSDropdowns = { closeAll: closeAll };
  }

  function showToast(message, type) {
    var stack = document.getElementById("cosToastStack");
    if (!stack) {
      stack = document.createElement("div");
      stack.id = "cosToastStack";
      stack.className = "cos-toast-stack";
      stack.setAttribute("aria-live", "polite");
      document.body.appendChild(stack);
    }

    var toast = document.createElement("div");
    toast.className = "cos-toast" + (type ? " cos-toast--" + type : "");
    toast.textContent = message;
    stack.appendChild(toast);

    setTimeout(function () {
      toast.style.opacity = "0";
      toast.style.transform = "translateY(6px)";
      toast.style.transition = "opacity 0.2s ease, transform 0.2s ease";
      setTimeout(function () { toast.remove(); }, 220);
    }, 3200);
  }

  function openModal(id) {
    var el = document.getElementById(id);
    if (!el) return;
    el.classList.add("is-open");
    el.setAttribute("aria-hidden", "false");
  }

  function closeModal(id) {
    var el = typeof id === "string" ? document.getElementById(id) : id;
    if (!el) return;
    el.classList.remove("is-open");
    el.setAttribute("aria-hidden", "true");
  }

  document.addEventListener("DOMContentLoaded", function () {
    initTransparentTopbar();
    initMobileDrawer();
    initTopbarDropdowns();
    initAgentSidebarToggle();
  });

  window.CampusOSUI = {
    toast: showToast,
    openModal: openModal,
    closeModal: closeModal
  };
})();
