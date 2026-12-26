// lunacloud site kit: theme toggle, responsive menu, copy buttons, accordions, scroll spy.
"use strict";

const THEME_KEY = "lunacloud-theme";
const meta = document.querySelector('meta[name="color-scheme"]');
const themeToggle = document.getElementById("theme-toggle");

const systemScheme = () => matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
const activeScheme = () => {
  const c = meta?.content;
  return c === "dark" || c === "light" ? c : systemScheme();
};

if (themeToggle && meta) {
  themeToggle.addEventListener("click", () => {
    const target = activeScheme() === "dark" ? "light" : "dark";
    const sys = systemScheme();
    if (target === sys) {
      try { localStorage.removeItem(THEME_KEY); } catch {}
      meta.content = "light dark";
    } else {
      try { localStorage.setItem(THEME_KEY, target); } catch {}
      meta.content = target;
    }
  });

  window.addEventListener("storage", (e) => {
    if (e.key === THEME_KEY) {
      meta.content = e.newValue === "light" || e.newValue === "dark" ? e.newValue : "light dark";
    }
  });
}

// Responsive navigation (inline when fits, popover when narrow)
const header = document.querySelector(".site-header");
const headerInner = header?.querySelector(".header-inner");
const siteMenu = document.getElementById("site-menu");
const menuBtn = header?.querySelector(".menu-button");
const nativePopover = Object.hasOwn(HTMLElement.prototype, "popover");

if (header && headerInner && siteMenu && menuBtn) {
  let lastFailedWidth = 0;
  let measuring = false;

  const isMenuOpen = () =>
    siteMenu.matches(":popover-open") || siteMenu.classList.contains(":popover-open");

  const closeMenu = () => {
    if (nativePopover && siteMenu.hasAttribute("popover")) {
      try { if (siteMenu.matches(":popover-open")) siteMenu.hidePopover(); } catch {}
    } else {
      siteMenu.classList.remove(":popover-open");
      menuBtn.setAttribute("aria-expanded", "false");
    }
  };

  const updateNavLayout = (force = false) => {
    if (measuring) return;
    const currentlyWide = header.classList.contains("is-wide");
    const currentWidth = header.clientWidth;
    if (!force && !currentlyWide && lastFailedWidth && currentWidth <= lastFailedWidth) {
      return;
    }

    measuring = true;
    const wasOpen = isMenuOpen();
    header.classList.add("is-measuring", "is-wide");
    siteMenu.classList.remove(":popover-open");
    siteMenu.removeAttribute("popover");

    const fits = headerInner.scrollWidth <= headerInner.clientWidth;

    if (fits) {
      lastFailedWidth = 0;
      menuBtn.setAttribute("aria-expanded", "false");
    } else {
      lastFailedWidth = currentWidth;
      header.classList.remove("is-wide");
      siteMenu.setAttribute("popover", "auto");
      if (wasOpen) {
        if (nativePopover) {
          try { siteMenu.showPopover(); } catch {}
        } else {
          siteMenu.classList.add(":popover-open");
          menuBtn.setAttribute("aria-expanded", "true");
        }
      }
    }

    requestAnimationFrame(() => {
      header.classList.remove("is-measuring");
      measuring = false;
    });
  };

  if (!nativePopover) {
    menuBtn.setAttribute("aria-expanded", "false");
    menuBtn.addEventListener("click", () => {
      if (header.classList.contains("is-wide")) return;
      const open = siteMenu.classList.toggle(":popover-open");
      menuBtn.setAttribute("aria-expanded", String(open));
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && siteMenu.classList.contains(":popover-open")) {
        closeMenu();
        menuBtn.focus();
      }
    });
    document.addEventListener("click", (e) => {
      if (!header.classList.contains("is-wide") && siteMenu.classList.contains(":popover-open")) {
        if (!siteMenu.contains(e.target) && !menuBtn.contains(e.target)) {
          closeMenu();
        }
      }
    });
  }

  siteMenu.addEventListener("click", (e) => {
    if (e.target.closest("a") && !header.classList.contains("is-wide")) {
      closeMenu();
    }
  });

  const ro = new ResizeObserver(() => updateNavLayout(false));
  ro.observe(header);
  updateNavLayout(true);
  if (document.fonts?.ready) {
    document.fonts.ready.then(() => updateNavLayout(true));
  }
}

// Copy buttons (Invoker Commands + click fallback)
const copyTimers = new WeakMap();
let lastCopyMessage = "";

function reportCopy(button, ok) {
  const tip = button.nextElementSibling;
  clearTimeout(copyTimers.get(button));
  button.removeAttribute("data-copied");
  button.removeAttribute("data-failed");
  let message = ok ? "Copied" : "Copy failed";
  if (message === lastCopyMessage) message += "\u00A0";
  lastCopyMessage = message;
  if (tip) tip.textContent = "";
  void button.offsetWidth;
  button.setAttribute(ok ? "data-copied" : "data-failed", "");
  requestAnimationFrame(() => {
    if (tip) tip.textContent = message;
  });
  copyTimers.set(button, setTimeout(() => {
    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    if (tip) tip.textContent = "";
  }, 2000));
}

function legacyCopy(text) {
  const previousFocus = document.activeElement;
  const field = Object.assign(document.createElement("textarea"), { value: text });
  field.setAttribute("readonly", "");
  field.style.cssText = "position:fixed;inset-block-start:0;opacity:0";
  document.body.append(field);
  field.select();
  try {
    return document.execCommand("copy");
  } finally {
    field.remove();
    previousFocus?.focus({ preventScroll: true });
  }
}

async function copyTarget(button, target) {
  const text = target.matches("input, textarea") ? target.value : target.innerText.trim();
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    reportCopy(button, true);
  } catch {
    if (legacyCopy(text)) {
      reportCopy(button, true);
    } else {
      reportCopy(button, false);
    }
  }
}

function toggleAccordionAll(button, accordion) {
  const expand = button.getAttribute("aria-expanded") !== "true";
  for (const details of accordion.querySelectorAll(":scope > details")) {
    details.open = expand;
  }
  button.setAttribute("aria-expanded", String(expand));
}

if ("commandForElement" in HTMLButtonElement.prototype) {
  const wiredTargets = new Set();
  for (const button of document.querySelectorAll('button[command^="--"][commandfor]')) {
    const target = button.commandForElement || document.getElementById(button.getAttribute("commandfor") || "");
    if (!target || wiredTargets.has(target)) continue;
    wiredTargets.add(target);
    target.addEventListener("command", (event) => {
      if (event.command === "--copy") {
        copyTarget(event.source, target);
      } else if (event.command === "--toggle-all") {
        toggleAccordionAll(event.source, target);
      }
    });
  }
} else {
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented) return;
    const button = event.target.closest("button[command][commandfor]");
    if (!button) return;
    const target = document.getElementById(button.getAttribute("commandfor") || "");
    if (!target) return;
    const cmd = button.getAttribute("command");
    if (cmd === "--copy") {
      copyTarget(button, target);
    } else if (cmd === "--toggle-all") {
      toggleAccordionAll(button, target);
    }
  });
}

document.addEventListener("toggle", (event) => {
  if (!event.target.matches(".accordion > details")) return;
  const accordion = event.target.parentElement;
  const button = accordion?.querySelector('.toggle-all[command="--toggle-all"]');
  if (!button) return;
  const items = accordion.querySelectorAll(":scope > details");
  const allOpen = Array.prototype.every.call(items, (d) => d.open);
  button.setAttribute("aria-expanded", String(allOpen));
}, true);

// Auto-open collapsed <details> when navigated via hash links
function openTargetDetails(hash) {
  if (!hash || hash.length < 2) return;
  let id;
  try {
    id = decodeURIComponent(hash.slice(1));
  } catch {
    return;
  }
  // Open the target and every collapsed section around it.
  const target = document.getElementById(id);
  let opened = false;
  let details = target?.closest("details");
  while (details) {
    opened ||= !details.open;
    details.open = true;
    details = details.parentElement?.closest("details");
  }
  // The page grows while a section opens, so scroll again once it has its full height.
  if (opened) setTimeout(() => target.scrollIntoView(), 320);
}

// Printing includes collapsed sections; they close again afterwards.
let openedForPrint = [];
window.addEventListener("beforeprint", () => {
  openedForPrint = Array.from(document.querySelectorAll("details:not([open])"));
  for (const details of openedForPrint) details.open = true;
});
window.addEventListener("afterprint", () => {
  for (const details of openedForPrint) details.open = false;
  openedForPrint = [];
});

openTargetDetails(location.hash);
window.addEventListener("hashchange", () => openTargetDetails(location.hash));
document.addEventListener("click", (event) => {
  const link = event.target.closest('a[href^="#"]');
  if (!link) return;
  openTargetDetails(link.getAttribute("href"));
});

// Scrollspy (CSS :target-current + aria-current sync, with IntersectionObserver fallback)
const navLinks = Array.from(document.querySelectorAll('.site-menu a[href^="#"]'));
if (navLinks.length) {
  if (CSS.supports("scroll-target-group: auto")) {
    const syncAriaCurrent = () => {
      const currentLink = document.querySelector(".site-menu a:target-current");
      for (const link of navLinks) {
        link.setAttribute("aria-current", link === currentLink ? "true" : "false");
      }
    };
    requestAnimationFrame(() => requestAnimationFrame(syncAriaCurrent));
    window.addEventListener("load", () => requestAnimationFrame(syncAriaCurrent), { once: true });
    setTimeout(syncAriaCurrent, 120);
    siteMenu?.addEventListener("toggle", syncAriaCurrent);
    document.addEventListener("scrollend", syncAriaCurrent);
    let spyTimer;
    document.addEventListener("scroll", () => {
      clearTimeout(spyTimer);
      spyTimer = setTimeout(syncAriaCurrent, 80);
    }, { passive: true });
  } else {
    const sectionMap = new Map();
    for (const link of navLinks) {
      const id = link.getAttribute("href")?.slice(1);
      const section = id ? document.getElementById(id) : null;
      if (section) sectionMap.set(section, link);
    }
    const visible = new Set();
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.add(entry.target);
        else visible.delete(entry.target);
      }
      if (!visible.size) return;
      const activeSection = Array.from(visible).reduce((a, b) =>
        Math.abs(a.getBoundingClientRect().top - 88) < Math.abs(b.getBoundingClientRect().top - 88) ? a : b
      );
      const activeLink = sectionMap.get(activeSection);
      for (const link of navLinks) {
        const isActive = link === activeLink;
        link.classList.toggle("target-current", isActive);
        link.setAttribute("aria-current", isActive ? "true" : "false");
      }
    }, { rootMargin: "-20% 0px -55% 0px", threshold: 0 });
    for (const section of sectionMap.keys()) observer.observe(section);
  }
}

// Scroll-state fallback + focus preservation for back-to-top
const backToTop = document.querySelector(".back-to-top");
const mainHeading = document.getElementById("main-content");
if (backToTop && mainHeading) {
  backToTop.addEventListener("focusout", (event) => {
    if (!event.relatedTarget && getComputedStyle(backToTop).visibility === "hidden") {
      mainHeading.focus({ preventScroll: true });
    }
  });
}

if (!CSS.supports("container-type: scroll-state")) {
  const sentinel = document.querySelector(".scroll-sentinel");
  if (sentinel) {
    document.documentElement.classList.add("has-scroll-observer");
    const sentinelObserver = new IntersectionObserver((entries) => {
      const entry = entries[0];
      if (!entry) return;
      document.documentElement.classList.toggle("is-scrolled", !entry.isIntersecting);
    });
    sentinelObserver.observe(sentinel);
  }
}
