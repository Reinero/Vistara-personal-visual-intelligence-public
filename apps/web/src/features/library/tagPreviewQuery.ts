export type TagCondition = {
  field: "tag" | "canonical" | "raw_tag";
  value: string;
  label: string;
  group: "include" | "refine" | "exclude";
};

export const conditionKey = (term: TagCondition) =>
  JSON.stringify([term.group, term.field, term.value]);

export function parseTagInput(input: string, group: TagCondition["group"]) {
  let value = input.trim().normalize("NFC");
  if (value.startsWith("$")) {
    const match = /^\$(-?)tag:([^\s$]+)$/u.exec(value);
    if (!match) throw new Error("每次输入一个标签，例如 $tag:long_hair 或 $-tag:long_hair。");
    value = match[2];
    group = match[1] ? "exclude" : "include";
  }
  if ([...value].length > 128) throw new Error("标签最多 128 个字符。");
  return { value, group };
}

export function tagExpression(terms: TagCondition[], mode: "AND" | "OR") {
  const atom = ({ field, value }: TagCondition) =>
    `${field}:${JSON.stringify(value)}`;
  const ordinary = terms.filter((term) => term.group === "include").map(atom);
  return [
    ...(ordinary.length > 1 ? [`(${ordinary.join(` ${mode} `)})`] : ordinary),
    ...terms.filter((term) => term.group === "refine").map(atom),
    ...terms
      .filter((term) => term.group === "exclude")
      .map((term) => `NOT ${atom(term)}`),
  ].join(" AND ");
}
