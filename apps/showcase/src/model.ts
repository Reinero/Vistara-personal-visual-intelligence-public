import { tagLabel } from "./language";

export type Asset = {
  id: string;
  title: string;
  zh: string;
  tags: string[];
  group: string;
  asset: string;
  source: string;
};
export type Groups = Record<string, string>;
export function search(items: Asset[], tags: string[], query: string) {
  return items.filter(
    (i) =>
      tags.every((t) => i.tags.includes(t)) &&
      [i.title, i.zh, ...i.tags, ...i.tags.map(tagLabel)]
        .join(" ")
        .toLowerCase()
        .includes(query.trim().toLowerCase()),
  );
}
export const names = ["A", "B", "C"];
export function initial(items: Asset[]) {
  return {
    groups: Object.fromEntries(
      items.filter((i) => i.tags.includes("人物")).map((i) => [i.id, i.group]),
    ) as Groups,
    candidate: "silver-echo",
    target: "A",
  };
}
export type Frame = ReturnType<typeof initial>;
export function assign(frame: Frame) {
  const { candidate, target, groups } = frame;
  if (!names.includes(target) || groups[candidate] !== "") return frame;
  const next = { ...groups, [candidate]: target };
  return {
    ...frame,
    groups: next,
    candidate: Object.keys(next).find((k) => !next[k]) || "",
  };
}
