import React from "react";
import { createRoot } from "react-dom/client";
import App from "./app/App";
import "./style.css";
const TagBrowsingPreview = React.lazy(() =>
  import("./features/library/TagBrowsingPreview").then((module) => ({
    default: module.TagBrowsingPreview,
  })),
);
createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    {window.location.pathname === "/tag-browse-preview" ? (
      <React.Suspense fallback={<p>正在打开标签浏览预览…</p>}>
        <TagBrowsingPreview />
      </React.Suspense>
    ) : (
      <App />
    )}
  </React.StrictMode>,
);
