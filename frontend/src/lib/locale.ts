/**
 * Locale used for ``Intl`` date and number formatting. Kept free of i18next
 * so it can be imported from code that also ships in the share bundle, where
 * it stays ``undefined`` (the browser default).
 */
let formatLocale: string | undefined;

/** Prefer the browser's regional variant (en-GB, it-CH) of the UI language. */
export function setFormatLocale(language: string): void {
  formatLocale =
    navigator.languages.find((l) => l.split("-")[0] === language) ??
    // English is also the fallback for untranslated languages: keep their own formats.
    (language === "en" ? undefined : language);
}

export function getFormatLocale(): string | undefined {
  return formatLocale;
}

export function formatNumber(
  value: number,
  options?: Intl.NumberFormatOptions,
): string {
  return new Intl.NumberFormat(formatLocale, options).format(value);
}

export function formatDate(
  value: Date | number,
  options?: Intl.DateTimeFormatOptions,
): string {
  return new Intl.DateTimeFormat(formatLocale, options).format(value);
}
