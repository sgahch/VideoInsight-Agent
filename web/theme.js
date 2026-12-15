// Read before stylesheets load so navigation doesn't flash the other theme.
(() => {
  let theme = 'light';
  try { if (localStorage.getItem('videoinsight_theme') === 'dark') theme = 'dark'; } catch {}
  document.documentElement.dataset.theme = theme;
})();
