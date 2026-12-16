import { useTranslation } from "react-i18next";
import { LANGUAGES, setLanguage, type Language } from "@/i18n";
import { cn } from "@/lib/utils";

/** Per-browser interface language picker, shown next to the theme toggle. */
export default function LanguageSelect({ className }: { className?: string }) {
  const { t, i18n } = useTranslation();
  return (
    <select
      aria-label={t("language.label")}
      title={t("language.label")}
      value={i18n.resolvedLanguage}
      onChange={(e) => setLanguage(e.target.value as Language)}
      className={cn(
        "rounded-md border bg-background px-2 py-1 text-base text-muted-foreground sm:text-xs coarse:min-h-11",
        className,
      )}
    >
      {Object.entries(LANGUAGES).map(([code, { name }]) => (
        <option key={code} value={code}>
          {name}
        </option>
      ))}
    </select>
  );
}
