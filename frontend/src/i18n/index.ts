import i18n from "i18next";
import { initReactI18next } from "react-i18next";
import { setFormatLocale } from "@/lib/locale";
import { en } from "./locales/en";
import { it } from "./locales/it";

export const LANGUAGES = {
  en: { name: "English", translation: en },
  it: { name: "Italiano", translation: it },
};

export type Language = keyof typeof LANGUAGES;

const STORAGE_KEY = "language";
const codes = Object.keys(LANGUAGES) as Language[];

function isLanguage(value: string | null): value is Language {
  return codes.includes(value as Language);
}

function browserLanguage(): Language {
  for (const tag of navigator.languages) {
    const base = tag.split("-")[0];
    if (isLanguage(base)) return base;
  }
  return "en";
}

function storedLanguage(): Language | null {
  const stored = localStorage.getItem(STORAGE_KEY);
  return isLanguage(stored) ? stored : null;
}

function apply(language: string): void {
  document.documentElement.lang = language;
  setFormatLocale(language);
}

i18n.on("languageChanged", apply);
i18n.use(initReactI18next).init({
  resources: Object.fromEntries(
    codes.map((c) => [c, { translation: LANGUAGES[c].translation }]),
  ),
  lng: storedLanguage() ?? browserLanguage(),
  fallbackLng: "en",
  supportedLngs: codes,
  keySeparator: false,
  returnNull: false,
  returnEmptyString: false,
  initAsync: false,
  interpolation: { escapeValue: false },
  react: { useSuspense: false },
});

// Same rule as the theme: follow the browser until the user picks a
// language; only an explicit choice is persisted.
window.addEventListener("languagechange", () => {
  if (!storedLanguage()) void i18n.changeLanguage(browserLanguage());
});

export function setLanguage(language: Language): void {
  localStorage.setItem(STORAGE_KEY, language);
  void i18n.changeLanguage(language);
}

export default i18n;
