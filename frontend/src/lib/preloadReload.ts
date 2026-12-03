/**
 * After a redeploy, a page loaded from the previous build asks for chunks
 * that no longer exist. Reload once to pick up the new build instead of
 * leaving a broken page; the flag stops a reload loop if the new build is
 * also broken. The server answers 410 for missing assets so this burst
 * does not count toward the public proxy's fail2ban threshold.
 *
 * Shared by the admin entry (``main.tsx``) and the share-only entry
 * (``share-main.tsx``).
 */
export function installPreloadReload(): void {
  const PRELOAD_RELOAD_KEY = "asclepius:preload-reload";
  window.addEventListener("vite:preloadError", (event) => {
    try {
      if (sessionStorage.getItem(PRELOAD_RELOAD_KEY)) return;
      sessionStorage.setItem(PRELOAD_RELOAD_KEY, "1");
    } catch {
      return;
    }
    event.preventDefault();
    window.location.reload();
  });
  window.addEventListener("load", () => {
    // A page that stayed loaded may reload again after a later deploy.
    window.setTimeout(() => {
      try {
        sessionStorage.removeItem(PRELOAD_RELOAD_KEY);
      } catch {
        // ignore
      }
    }, 10_000);
  });
}
