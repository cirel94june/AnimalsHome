/* Route local app links through the retained parent shell when embedded.
   The ordinary href remains the fallback for standalone pages. */
(() => {
  document.addEventListener('click', event => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey ||
        event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest?.('a[data-home-route]');
    if (!link || window.parent === window) return;
    const route = link.dataset.homeRoute;
    if (!['/', '/family-studio', '/repair'].includes(route)) return;
    try {
      if (typeof window.parent.openSubPage === 'function') {
        window.parent.openSubPage(route);
        event.preventDefault();
      }
    } catch (_) { /* Use the real href if parent navigation is unavailable. */ }
  });
})();
