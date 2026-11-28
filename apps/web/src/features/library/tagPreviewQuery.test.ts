import { expect, test } from "vitest";
import { parseTagInput, tagExpression, type TagCondition } from "./tagPreviewQuery";

test("命令显式指定包含或排除，普通输入沿用按钮动作", () => {
  expect(parseTagInput("$tag:long_hair", "include")).toEqual({ value: "long_hair", group: "include" });
  expect(parseTagInput(" $-tag:long_hair ", "include")).toEqual({ value: "long_hair", group: "exclude" });
  expect(parseTagInput("赤瞳", "exclude")).toEqual({ value: "赤瞳", group: "exclude" });
  for (const invalid of ["$tag:", "$other:abc", "$tag:a $-tag:b"]) {
    expect(() => parseTagInput(invalid, "include")).toThrow();
  }
});

test("详情追加收窄原有任一匹配，排除不改变正向分组", () => {
  const terms: TagCondition[] = [
    { field: "tag", value: "赤瞳", label: "赤瞳", group: "include" },
    { field: "canonical", value: "cat_ears", label: "猫耳", group: "include" },
    { field: "canonical", value: "long_hair", label: "长发", group: "refine" },
    { field: "raw_tag", value: 'a"b', label: 'a"b', group: "exclude" },
  ];
  expect(tagExpression(terms, "OR")).toBe(
    '(tag:"赤瞳" OR canonical:"cat_ears") AND canonical:"long_hair" AND NOT raw_tag:"a\\"b"',
  );
  expect(tagExpression(terms.slice(0, -1), "AND")).toBe(
    '(tag:"赤瞳" AND canonical:"cat_ears") AND canonical:"long_hair"',
  );
});
