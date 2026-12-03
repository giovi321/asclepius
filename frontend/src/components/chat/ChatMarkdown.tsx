import { Link } from "react-router-dom";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  DOC_LINK,
  resolveChatHref,
  type ChatSourceRef,
} from "@/lib/chatLinks";

/** Drop every URL except in-app document routes before rendering. */
function urlTransform(url: string): string {
  return DOC_LINK.test(url) ? url : "";
}

export default function ChatMarkdown({
  content,
  sources,
}: {
  content: string;
  sources: ChatSourceRef[];
}) {
  return (
    <ReactMarkdown
      remarkPlugins={[remarkGfm]}
      // Images would load from any URL the model writes (tracking,
      // exfiltration through the query string); never render them.
      disallowedElements={["img"]}
      unwrapDisallowed
      // Keep the raw href for the ``a`` renderer, which resolves file
      // names to document ids and drops everything else.
      urlTransform={(url, key) => (key === "href" ? url : urlTransform(url))}
      components={{
        p: ({ children }) => (
          <p className="my-1.5 leading-relaxed">{children}</p>
        ),
        ul: ({ children }) => (
          <ul className="my-1.5 list-disc pl-5 space-y-0.5">
            {children}
          </ul>
        ),
        ol: ({ children }) => (
          <ol className="my-1.5 list-decimal pl-5 space-y-0.5">
            {children}
          </ol>
        ),
        li: ({ children }) => (
          <li className="leading-relaxed">{children}</li>
        ),
        h1: ({ children }) => (
          <h1 className="my-2 text-base font-semibold">
            {children}
          </h1>
        ),
        h2: ({ children }) => (
          <h2 className="my-2 text-sm font-semibold">
            {children}
          </h2>
        ),
        h3: ({ children }) => (
          <h3 className="my-2 text-sm font-semibold">
            {children}
          </h3>
        ),
        strong: ({ children }) => (
          <strong className="font-semibold">
            {children}
          </strong>
        ),
        em: ({ children }) => (
          <em className="italic">{children}</em>
        ),
        code: ({ children, className }) =>
          className ? (
            <code
              className={`${className} block rounded bg-background/60 px-2 py-1 text-xs`}
            >
              {children}
            </code>
          ) : (
            <code className="rounded bg-background/60 px-1 py-0.5 text-xs">
              {children}
            </code>
          ),
        pre: ({ children }) => (
          <pre className="my-2 overflow-x-auto rounded bg-background/60 p-2 text-xs">
            {children}
          </pre>
        ),
        a: ({ href, children }) => {
          const resolved = resolveChatHref(href, sources);
          // Only links to a document in this answer's sources become
          // links, routed through the SPA. Anything else the model wrote
          // (external URLs, javascript:, mailto:) is shown as plain text:
          // chat output is model-generated and can be steered by document
          // content, so it must not be able to plant a phishing link.
          if (resolved === null) {
            return <span>{children}</span>;
          }
          return (
            <Link to={resolved} className="text-primary underline">
              {children}
            </Link>
          );
        },
        table: ({ children }) => (
          <div className="my-2 overflow-x-auto">
            <table className="border-collapse text-xs">
              {children}
            </table>
          </div>
        ),
        th: ({ children }) => (
          <th className="border px-2 py-1 text-left font-semibold">
            {children}
          </th>
        ),
        td: ({ children }) => (
          <td className="border px-2 py-1">{children}</td>
        ),
        blockquote: ({ children }) => (
          <blockquote className="my-2 border-l-2 border-muted-foreground/40 pl-3 italic">
            {children}
          </blockquote>
        ),
        hr: () => (
          <hr className="my-2 border-muted-foreground/20" />
        ),
      }}
    >
      {content}
    </ReactMarkdown>
  );
}
