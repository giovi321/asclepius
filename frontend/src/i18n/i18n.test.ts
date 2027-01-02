import { createInstance, type ParseKeys } from "i18next";
import { afterEach, describe, expect, it as test } from "vitest";
import { formatDateTime } from "@/lib/datetime";
import { formatNumber } from "@/lib/locale";
import i18n, { LANGUAGES, setLanguage, type Language } from ".";
import { en } from "./locales/en";

const pluralSuffix = /_(zero|one|two|few|many|other)$/;

function isKnownKey(key: string): boolean {
  if (key in en) return true;
  return (
    pluralSuffix.test(key) && `${key.replace(pluralSuffix, "")}_other` in en
  );
}

/** Keys a complete translation of ``locale`` needs, with its own plural categories. */
function expectedKeys(locale: string): string[] {
  const categories = new Intl.PluralRules(locale).resolvedOptions()
    .pluralCategories;
  const keys = new Set<string>();
  for (const key of Object.keys(en)) {
    if (
      pluralSuffix.test(key) &&
      `${key.replace(pluralSuffix, "")}_other` in en
    )
      categories.forEach((c) =>
        keys.add(`${key.replace(pluralSuffix, "")}_${c}`),
      );
    else keys.add(key);
  }
  return [...keys];
}

describe.each(Object.keys(LANGUAGES) as Language[])("locale %s", (code) => {
  const keys = Object.keys(LANGUAGES[code].translation);

  test("has no stale keys", () => {
    expect(keys.filter((k) => !isKnownKey(k))).toEqual([]);
  });

  test("reports missing keys", () => {
    const missing = expectedKeys(code).filter((k) => !keys.includes(k));
    // Informational: partial translations are allowed and fall back to English.
    if (missing.length)
      console.warn(
        `[i18n] ${code} is missing ${missing.length} keys:\n${missing.join("\n")}`,
      );
  });
});

describe("i18n", () => {
  afterEach(async () => {
    await i18n.changeLanguage("en");
    localStorage.removeItem("language");
  });

  test("switches language, persists it and updates <html lang>", () => {
    setLanguage("it");
    expect(i18n.t("nav.documents")).toBe("Documenti");
    expect(localStorage.getItem("language")).toBe("it");
    expect(document.documentElement.lang).toBe("it");
  });

  test("falls back to English per key, also for empty strings", () => {
    const t = createInstance();
    t.init({
      initAsync: false,
      lng: "it",
      fallbackLng: "en",
      keySeparator: false,
      returnEmptyString: false,
      resources: {
        en: { translation: { a: "A", b: "B", c: "C" } },
        it: { translation: { a: "uno", c: "" } },
      },
    });
    expect(["a", "b", "c"].map((k) => t.t(k as never))).toEqual([
      "uno",
      "B",
      "C",
    ]);
  });

  test("interpolates and pluralizes", () => {
    const t = createInstance();
    t.init({
      initAsync: false,
      lng: "it",
      resources: {
        it: {
          translation: {
            docs_one: "{{count}} documento",
            docs_other: "{{count}} documenti",
          },
        },
      },
    });
    const tr = t.t as (key: string, o: { count: number }) => string;
    expect(tr("docs", { count: 1 })).toBe("1 documento");
    expect(tr("docs", { count: 3 })).toBe("3 documenti");
  });

  test("uses singular forms for dashboard counts in Italian", async () => {
    await i18n.changeLanguage("it");
    expect(
      [
        "pipelineProgress.processedLower",
        "pipelineProgress.errorsLower",
        "pipelineProgress.moreQueued",
        "metricsStrip.pipelineIdleProcessed",
      ].map((k) => i18n.t(k as never, { count: 1 })),
    ).toEqual([
      "elaborato",
      "errore",
      "+ 1 altro in coda",
      "Pipeline: inattiva (1 elaborato)",
    ]);
  });

  test("formats dates and numbers with the selected locale", async () => {
    await i18n.changeLanguage("it");
    expect(formatNumber(1.5)).toBe("1,5");
    const ts = "2026-03-04T12:00:00";
    expect(formatDateTime(ts)).toBe(new Date(`${ts}Z`).toLocaleString("it"));
  });

  test("rejects unknown keys at compile time", () => {
    // @ts-expect-error misspelled key
    const bad: ParseKeys = "nav.documnets";
    expect(bad).toBeTruthy();
  });
});
