import { useEffect, useRef } from "react";
import type { ManualWrites } from "./manualControllerTypes";

// Closing an overlay keeps the exact parent workspace mounted. Only its dirty
// draft warning is waived; pending/active writes still use the ordinary guard.
export function canLeaveManualWorkspace(
  current: { dirty: boolean; writes: Pick<ManualWrites, "canLeave">; retainedPreviewRoute?: string | null },
  pathname: string,
  explicitNavigation = false,
) {
  const returnsToRetainedWorkspace = !explicitNavigation &&
    Boolean(current.retainedPreviewRoute) && pathname === current.retainedPreviewRoute;
  return current.writes.canLeave(current.dirty && !returnsToRetainedWorkspace);
}

export function useManualNavigationGuard({
  dirty,
  writes,
  guard,
  navigate,
  retainedPreviewRoute,
}: {
  dirty: boolean;
  retainedPreviewRoute?: string | null;
  writes: ManualWrites;
  guard: (fn: (() => boolean) | null) => void;
  navigate: (path: string) => void;
}) {
  const latest = useRef({ dirty, writes, retainedPreviewRoute });
  latest.current = { dirty, writes, retainedPreviewRoute };
  const canLeave = () => canLeaveManualWorkspace(latest.current, location.pathname);
  useEffect(() => {
    guard(canLeave);
    const before = (event: BeforeUnloadEvent) => {
      if (latest.current.writes.protected() || latest.current.dirty)
        event.preventDefault();
    };
    window.addEventListener("beforeunload", before);
    return () => {
      guard(null);
      window.removeEventListener("beforeunload", before);
    };
  }, [guard]);
  return (path: string) => {
    if (canLeaveManualWorkspace(latest.current, location.pathname, true)) navigate(path);
  };
}
