import React, { memo, useMemo, useState } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { CheckIcon, CopyIcon, WrapTextIcon } from "lucide-react";
import { cn, copyText, splitMarkdownBlocks } from "../utils";

// ---- 线性词法着色（纯 React 节点，无 dangerouslySetInnerHTML，无回溯正则） ----
interface Token {
  cls?: string;
  text: string;
}

const KW_COMMON = new Set([
  "true", "false", "null", "undefined", "None", "True", "False",
  "const", "let", "var", "function", "return", "if", "else", "elif", "for", "while",
  "import", "from", "export", "default", "class", "def", "async", "await", "try",
  "except", "catch", "finally", "raise", "throw", "new", "in", "of", "and", "or",
  "not", "is", "as", "with", "pass", "break", "continue", "type", "interface",
  "select", "where", "insert", "update", "delete", "create", "table", "echo", "cd",
]);

function tokenizeJson(text: string): Token[] {
  const out: Token[] = [];
  const n = text.length;
  let i = 0;
  let plain = "";
  const flushPlain = () => {
    if (plain) {
      out.push({ text: plain });
      plain = "";
    }
  };
  while (i < n) {
    const c = text[i];
    if (c === '"') {
      let j = i + 1;
      while (j < n) {
        if (text[j] === "\\") {
          j += 2;
          continue;
        }
        if (text[j] === '"') {
          j++;
          break;
        }
        j++;
      }
      let k = j;
      while (k < n && (text[k] === " " || text[k] === "\n" || text[k] === "\t" || text[k] === "\r")) k++;
      flushPlain();
      out.push({ cls: text[k] === ":" ? "tok-key" : "tok-str", text: text.slice(i, j) });
      i = j;
      continue;
    }
    if (i === 0 || /[\s,[\]{:]/.test(text[i - 1])) {
      const rest = text.slice(i, i + 24);
      const m = /^(true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/.exec(rest);
      if (m) {
        flushPlain();
        const isKw = m[1] === "true" || m[1] === "false" || m[1] === "null";
        out.push({ cls: isKw ? "tok-kw" : "tok-num", text: m[1] });
        i += m[1].length;
        continue;
      }
    }
    plain += c;
    i++;
  }
  flushPlain();
  return out;
}

function tokenizeGeneric(text: string, lang: string): Token[] {
  const out: Token[] = [];
  const n = text.length;
  let i = 0;
  let plain = "";
  const isHashComment = ["python", "py", "bash", "sh", "zsh", "shell", "yaml", "yml", "toml", "r"].includes(lang);
  const isSlashComment = ["js", "ts", "tsx", "jsx", "javascript", "typescript", "go", "rust", "rs", "c", "cpp", "java", "css", "jsonc"].includes(lang);
  const flushPlain = () => {
    if (plain) {
      out.push({ text: plain });
      plain = "";
    }
  };
  while (i < n) {
    const c = text[i];
    // 单行注释
    if ((isHashComment && c === "#") || (isSlashComment && c === "/" && text[i + 1] === "/")) {
      let j = text.indexOf("\n", i);
      if (j === -1) j = n;
      flushPlain();
      out.push({ cls: "tok-com", text: text.slice(i, j) });
      i = j;
      continue;
    }
    // 字符串
    if (c === '"' || c === "'" || c === "`") {
      const quote = c;
      let j = i + 1;
      while (j < n) {
        if (text[j] === "\\") {
          j += 2;
          continue;
        }
        if (text[j] === quote) {
          j++;
          break;
        }
        if (text[j] === "\n" && quote !== "`") break;
        j++;
      }
      flushPlain();
      out.push({ cls: "tok-str", text: text.slice(i, j) });
      i = j;
      continue;
    }
    // 数字
    if (/[0-9]/.test(c) && (i === 0 || !/[A-Za-z0-9_]/.test(text[i - 1]))) {
      let j = i;
      while (j < n && /[0-9._xXa-fA-F]/.test(text[j])) j++;
      flushPlain();
      out.push({ cls: "tok-num", text: text.slice(i, j) });
      i = j;
      continue;
    }
    // 标识符/关键字
    if (/[A-Za-z_]/.test(c)) {
      let j = i;
      while (j < n && /[A-Za-z0-9_]/.test(text[j])) j++;
      const word = text.slice(i, j);
      if (KW_COMMON.has(word)) {
        flushPlain();
        out.push({ cls: "tok-kw", text: word });
      } else {
        plain += word;
      }
      i = j;
      continue;
    }
    plain += c;
    i++;
  }
  flushPlain();
  return out;
}

const MAX_HIGHLIGHT_CHARS = 80_000;

export function HighlightedCode({ text, lang }: { text: string; lang?: string }) {
  const norm = (lang || "").toLowerCase();
  const tokens = useMemo(() => {
    if (text.length > MAX_HIGHLIGHT_CHARS) return null;
    if (norm === "json" || norm === "jsonl") return tokenizeJson(text);
    if (norm && norm !== "text" && norm !== "txt" && norm !== "plain") return tokenizeGeneric(text, norm);
    return null;
  }, [text, norm]);

  if (!tokens) return <>{text}</>;
  return (
    <>
      {tokens.map((tok, idx) =>
        tok.cls ? (
          <span key={idx} className={tok.cls}>
            {tok.text}
          </span>
        ) : (
          <React.Fragment key={idx}>{tok.text}</React.Fragment>
        ),
      )}
    </>
  );
}

export function CodeBlock({
  code,
  lang,
  maxPreviewLines,
  label,
}: {
  code: string;
  lang?: string;
  maxPreviewLines?: number;
  label?: string;
}) {
  const [copied, setCopied] = useState(false);
  const [wrap, setWrap] = useState(false);
  const [expanded, setExpanded] = useState(false);

  const lines = useMemo(() => code.split("\n"), [code]);
  const truncated = Boolean(maxPreviewLines && !expanded && lines.length > maxPreviewLines);
  const display = truncated ? lines.slice(0, maxPreviewLines).join("\n") : code;

  const onCopy = async () => {
    const ok = await copyText(code);
    if (ok) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1400);
    }
  };

  return (
    <div className="my-2 overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--muted)]/65">
      <div className="flex items-center justify-between border-b border-[var(--border)] bg-[var(--muted)]/90 px-2.5 py-1 text-[10.5px] text-[var(--muted-foreground)]">
        <span className="mono uppercase tracking-wide">{label || lang || "text"}</span>
        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => setWrap((w) => !w)}
            title={wrap ? "Disable line wrap" : "Wrap lines"}
            className={cn(
              "flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[var(--accent)] hover:text-[var(--foreground)]",
              wrap && "bg-[var(--accent)] text-[var(--foreground)]",
            )}
          >
            <WrapTextIcon className="size-3" />
          </button>
          <button
            type="button"
            onClick={onCopy}
            title="Copy code"
            className="flex items-center gap-1 rounded px-1.5 py-0.5 hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
          >
            {copied ? <CheckIcon className="size-3 text-[var(--success)]" /> : <CopyIcon className="size-3" />}
            <span>{copied ? "Copied" : "Copy"}</span>
          </button>
        </div>
      </div>
      <pre
        className={cn(
          "mono m-0 overflow-x-auto px-3 py-2 text-[11.5px] leading-relaxed",
          wrap && "whitespace-pre-wrap break-words",
        )}
      >
        <code>
          <HighlightedCode text={display} lang={lang} />
        </code>
      </pre>
      {maxPreviewLines && lines.length > maxPreviewLines && (
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="w-full border-t border-[var(--border)] bg-[var(--muted)]/40 px-2.5 py-1 text-left text-[11px] text-[var(--muted-foreground)] hover:bg-[var(--accent)] hover:text-[var(--foreground)]"
        >
          {expanded ? "Show fewer lines" : `Show all ${lines.length} lines (${lines.length - maxPreviewLines} hidden)`}
        </button>
      )}
    </div>
  );
}

const markdownComponents = {
  pre({ children }: { children?: React.ReactNode }) {
    return <>{children}</>;
  },
  code({
    className,
    children,
    ...props
  }: React.HTMLAttributes<HTMLElement> & { children?: React.ReactNode }) {
    const raw = String(children ?? "");
    const match = /language-([A-Za-z0-9_+-]+)/.exec(className || "");
    const isBlock = Boolean(match) || raw.includes("\n");
    if (!isBlock) {
      return (
        <code className={className} {...props}>
          {children}
        </code>
      );
    }
    return <CodeBlock code={raw.replace(/\n$/, "")} lang={match?.[1]} />;
  },
  a({ href, children, ...props }: React.AnchorHTMLAttributes<HTMLAnchorElement>) {
    return (
      <a href={href} target="_blank" rel="noreferrer noopener" {...props}>
        {children}
      </a>
    );
  },
};

const MarkdownBlock = memo(function MarkdownBlock({ source }: { source: string }) {
  return (
    <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
      {source}
    </ReactMarkdown>
  );
});

export const Md = memo(function Md({ text }: { text: string }) {
  const blocks = useMemo(() => splitMarkdownBlocks(text), [text]);
  if (blocks.length === 0) return null;
  return (
    <div className="md">
      {blocks.map((block, i) => (
        <MarkdownBlock key={i} source={block} />
      ))}
    </div>
  );
});
