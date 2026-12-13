import type { Asset } from "./model";
declare const __CONTENT__: {
  items: Asset[];
  cases: {
    id: string;
    title: string;
    source: string;
    status: string;
    problem: string;
    decision: string;
    conditions: string;
    checks: string;
    limits: string;
    metrics: {
      label: string;
      unit: string;
      before: number;
      after: number;
      note: string;
    }[];
  }[];
};
const data = __CONTENT__;
export const items: Asset[] = data.items;
export const cases = data.cases;
export const repo =
  "https://github.com/Reinero/Vistara-personal-visual-intelligence-public";
export const code = repo + "/blob/b82962c65afe2ccb1d8ae49a1a6d94de8fbfcfb7/";
export const url = (i: Asset) => import.meta.env.BASE_URL + i.asset;
