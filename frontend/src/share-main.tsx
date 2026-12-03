import React from "react";
import ReactDOM from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import ShareApp from "./ShareApp";
import { ThemeProvider } from "./contexts/ThemeContext";
import { ToastProvider } from "./contexts/ToastContext";
import { ConfirmProvider } from "./contexts/ConfirmContext";
import "./index.css";
import { installPreloadReload } from "./lib/preloadReload";

// Entry of the share-only bundle served by the public share container
// (built by ``vite.share.config.ts``). It mounts the doctor routes and the
// app-wide providers that make no backend calls, and imports nothing from
// the admin app, so none of it ends up in this bundle.

installPreloadReload();

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <BrowserRouter>
      <ThemeProvider>
        <ToastProvider>
          <ConfirmProvider>
            <ShareApp />
          </ConfirmProvider>
        </ToastProvider>
      </ThemeProvider>
    </BrowserRouter>
  </React.StrictMode>,
);
