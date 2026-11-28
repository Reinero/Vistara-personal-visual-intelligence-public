import { describe, expect, it } from "vitest";
import { navigationKey } from "./useBrowseNavigation";
const key = (name: string, changes = {}) => ({
  key: name,
  isComposing: false,
  altKey: false,
  ctrlKey: false,
  metaKey: false,
  shiftKey: false,
  ...changes,
});
describe("navigation keyboard ownership", () => {
  it("preserves text editing and composition", () => {
    expect(navigationKey(key("ArrowRight"), true, false)).toBeNull();
    expect(
      navigationKey(key("ArrowRight", { isComposing: true }), false, true),
    ).toBeNull();
    for (const modifier of ["ctrlKey", "altKey", "metaKey", "shiftKey"])
      expect(
        navigationKey(key("ArrowRight", { [modifier]: true }), false, true),
      ).toBeNull();
  });
  it("limits first/last to the canvas", () => {
    expect(navigationKey(key("Home"), false, false)).toBeNull();
    expect(navigationKey(key("End"), false, true)).toBe("LAST");
    expect(navigationKey(key("ArrowLeft"), false, false)).toBe("PREVIOUS");
  });
});
