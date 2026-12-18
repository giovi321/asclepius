import { useSyncExternalStore } from "react";

const KEY = "labNamesAsPrinted";
const EVENT = "labnamespref";

function read(): boolean {
  return localStorage.getItem(KEY) === "1";
}

function subscribe(cb: () => void): () => void {
  window.addEventListener(EVENT, cb);
  window.addEventListener("storage", cb);
  return () => {
    window.removeEventListener(EVENT, cb);
    window.removeEventListener("storage", cb);
  };
}

/** Per-browser display option, off by default: show lab test names as printed
 *  on the report instead of the canonical name. Display only, nothing stored. */
export function useLabNamesAsPrinted(): [boolean, (on: boolean) => void] {
  const on = useSyncExternalStore(subscribe, read);
  const set = (next: boolean) => {
    localStorage.setItem(KEY, next ? "1" : "0");
    window.dispatchEvent(new Event(EVENT));
  };
  return [on, set];
}

interface LabNames {
  test_name_canonical?: string | null;
  test_name_original?: string | null;
}

/** `label` is the name to show; `other` is the second name, if it differs. */
export function labName(
  r: LabNames,
  asPrinted: boolean,
): { label: string; other?: string } {
  const canonical = r.test_name_canonical || "";
  const printed = r.test_name_original || "";
  const [label, other] = asPrinted
    ? [printed || canonical, canonical]
    : [canonical || printed, printed];
  return { label, other: other && other !== label ? other : undefined };
}
