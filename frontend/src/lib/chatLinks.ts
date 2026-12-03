export interface ChatSourceRef {
  id: number;
  filename?: string | null;
}

export const DOC_LINK = /^\/documents\/\d+$/;

/** Map a model-written link target to an in-app document route.
 *
 * Returns ``/documents/<id>`` when ``href`` already is one, or names (by
 * file name) a document in this answer's sources. Returns ``null`` for
 * everything else, which the renderer shows as plain text.
 */
export function resolveChatHref(
  href: string | undefined,
  sources: ChatSourceRef[],
): string | null {
  if (!href) return null;
  if (DOC_LINK.test(href)) return href;
  const stripped = href.replace(/^\/+/, "").replace(/^documents\//, "");
  const match = sources.find(
    (s) => s.filename && (s.filename === href || s.filename === stripped),
  );
  return match ? `/documents/${match.id}` : null;
}
