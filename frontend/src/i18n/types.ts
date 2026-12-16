import type { en } from "./locales/en";

type EnglishKey = keyof typeof en;

/** Plural bases: every English key ending in ``_other``, without the suffix. */
type PluralBase = EnglishKey extends infer K
  ? K extends `${infer B}_other`
    ? B
    : never
  : never;

/**
 * Shape of a non-English locale. Partial (missing keys fall back to English),
 * and open to plural categories English does not have, e.g. ``_few``.
 */
export type Translations = Partial<
  Record<EnglishKey | `${PluralBase}_${Intl.LDMLPluralRule}`, string>
>;
