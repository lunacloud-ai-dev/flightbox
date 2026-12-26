document.documentElement.classList.add("js");
try {
  const saved = localStorage.getItem("lunacloud-theme");
  if (saved === "light" || saved === "dark") {
    document.querySelector('meta[name="color-scheme"]').content = saved;
  }
} catch {
  // Ignore storage access errors in restricted browsing contexts.
}
