import { createContext, useContext } from "react";

export type Language = "zh-CN" | "en";
export const LanguageContext = createContext<Language>("zh-CN");

export function useLanguage() {
  const language = useContext(LanguageContext);
  return {
    language,
    t: (chinese: string, english: string) =>
      language === "en" ? english : chinese,
  };
}

const tags: Record<string, string> = {
  白发: "White hair",
  夜景: "Night scene",
  人物: "Character",
  奇幻: "Fantasy",
  风景: "Landscape",
};

export function tagLabel(tag: string) {
  return tags[tag] ?? tag;
}

export function readLanguage(): Language {
  return new URLSearchParams(location.search).get("lang") === "en"
    ? "en"
    : "zh-CN";
}

export function languageHref(language: Language) {
  const url = new URL(location.href);
  if (language === "en") url.searchParams.set("lang", "en");
  else url.searchParams.delete("lang");
  return url.pathname + url.search + url.hash;
}
