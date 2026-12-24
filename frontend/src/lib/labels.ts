import i18n from "@/i18n";

/**
 * Display label for a backend enum value: translated when known, otherwise
 * the raw value with spaces. Kept out of utils.ts, which the share bundle
 * imports and which must not pull in i18next.
 */
function enumLabel(group: "docType" | "status", value: string): string {
  return i18n.t(`${group}.${value}` as never, {
    defaultValue: value.replace(/_/g, " "),
  });
}

export function formatDocType(type: string | null | undefined): string {
  return type ? enumLabel("docType", type) : i18n.t("docType.unknown");
}

export function formatStatus(status: string | null | undefined): string {
  return status ? enumLabel("status", status) : "";
}
