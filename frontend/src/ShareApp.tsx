import { lazy, Suspense } from "react";
import { Routes, Route, Outlet } from "react-router-dom";
import ErrorBoundary from "@/components/ErrorBoundary";
import ShareModeIdle from "@/pages/share/ShareModeIdle";
import { ShareSessionProvider } from "@/contexts/ShareSessionContext";

const ShareLandingPage = lazy(() => import("@/pages/share/ShareLandingPage"));
const ShareVerifyPage = lazy(() => import("@/pages/share/ShareVerifyPage"));
const ShareWaitingPage = lazy(() => import("@/pages/share/ShareWaitingPage"));
const ShareDashboardPage = lazy(
  () => import("@/pages/share/ShareDashboardPage"),
);
const ShareDocumentPage = lazy(() => import("@/pages/share/ShareDocumentPage"));

/** Wrap a page element in its own ErrorBoundary so one crash doesn't blank the shell. */
const page = (label: string, el: React.ReactNode) => (
  <ErrorBoundary label={label}>{el}</ErrorBoundary>
);

/**
 * The doctor share surface on its own: the routes the public share
 * container serves. It is the root of the share-only bundle
 * (``share-main.tsx``, built by ``vite.share.config.ts``), which imports
 * nothing from the admin app, so the public host never ships the admin
 * pages, routes or API calls. The full app also renders it when it finds
 * itself in share mode (a dev server pointed at a share backend).
 */
export default function ShareApp() {
  return (
    <Routes>
      <Route
        path="/share"
        element={
          <ShareSessionProvider>
            <Suspense fallback={<ShareModeIdle />}>
              <Outlet />
            </Suspense>
          </ShareSessionProvider>
        }
      >
        <Route index element={<ShareLandingPage />} />
        <Route
          path="dashboard"
          element={page("Share dashboard", <ShareDashboardPage />)}
        />
        <Route
          path="documents/:id"
          element={page("Share document", <ShareDocumentPage />)}
        />
        <Route
          path="waiting"
          element={page("Share waiting", <ShareWaitingPage />)}
        />
        <Route path=":token/verify" element={<ShareVerifyPage />} />
        <Route path=":token" element={<ShareLandingPage />} />
      </Route>
      <Route path="*" element={<ShareModeIdle />} />
    </Routes>
  );
}
