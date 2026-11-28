import type { ManualRoute } from "./manualRoute";
import type { useManualWrites } from "./useManualWrites";

export type ManualWrites = ReturnType<typeof useManualWrites>;
export type ManualControllerContext = {
  route: ManualRoute;
  supported: boolean;
  enabled: boolean;
  dataKey: string;
  writes: ManualWrites;
  fail: (error: unknown) => void;
  readAccepted: () => void;
};
