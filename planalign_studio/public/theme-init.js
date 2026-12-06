// Applies the saved or system theme before Studio renders, so pages do not
// flash the wrong theme. Loaded as a file so the page needs no inline script.
(() => {
  const storageKey = 'planalign.theme.v1';
  const systemQuery = '(prefers-color-scheme: dark)';
  let preference = null;
  try {
    const stored = window.localStorage.getItem(storageKey);
    preference = stored === 'light' || stored === 'dark' ? stored : null;
  } catch {
    preference = null;
  }
  const theme = preference ?? (window.matchMedia(systemQuery).matches ? 'dark' : 'light');
  document.documentElement.dataset.theme = theme;
  document.documentElement.style.colorScheme = theme;
})();
