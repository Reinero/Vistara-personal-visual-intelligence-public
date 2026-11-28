// A copied tab clones sessionStorage. Each document needs a fresh writer identity;
// the previous identity is only a read-only resume anchor for this document.
export const resumeViewSessionId = sessionStorage.getItem(
  "pvi.annotation.view",
);
export const viewSessionId = crypto.randomUUID();
