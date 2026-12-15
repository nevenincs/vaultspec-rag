import { useMemo } from "react";

type CodeTokenKind =
  "plain" | "keyword" | "string" | "comment" | "number" | "heading";

interface CodeToken {
  kind: CodeTokenKind;
  text: string;
}

const CODE_TOKEN_PATTERN =
  /(\/\/[^\n]*|#[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\b(?:async|await|break|case|catch|class|const|continue|def|default|del|elif|else|enum|except|export|extends|false|finally|fn|for|from|function|if|impl|import|in|interface|is|let|match|mod|mut|new|none|None|not|null|or|pass|pub|raise|return|self|static|struct|super|switch|throw|trait|true|True|False|try|type|typeof|undefined|use|var|void|while|with|yield)\b|\b\d+(?:\.\d+)?\b)/g;

function tokenizeLine(line: string, isMarkdown: boolean): CodeToken[] {
  if (!line) return [{ kind: "plain", text: "" }];

  if (isMarkdown && /^\s*#{1,6}\s/.test(line)) {
    return [{ kind: "heading", text: line }];
  }

  const tokens: CodeToken[] = [];
  let cursor = 0;

  for (const match of line.matchAll(CODE_TOKEN_PATTERN)) {
    const start = match.index ?? 0;
    const raw = match[0];

    if (start > cursor) {
      tokens.push({ kind: "plain", text: line.slice(cursor, start) });
    }

    let kind: CodeTokenKind;
    if (raw.startsWith("//") || (raw.startsWith("#") && !isMarkdown)) {
      kind = "comment";
    } else if (
      raw.startsWith('"') ||
      raw.startsWith("'") ||
      raw.startsWith("`")
    ) {
      kind = "string";
    } else if (/^\d/.test(raw)) {
      kind = "number";
    } else if (raw.startsWith("#") && isMarkdown) {
      kind = "plain";
    } else {
      kind = "keyword";
    }

    tokens.push({ kind, text: raw });
    cursor = start + raw.length;
  }

  if (cursor < line.length) {
    tokens.push({ kind: "plain", text: line.slice(cursor) });
  }

  return tokens;
}

export interface CodeSnippetProps {
  code: string;
  language?: string | null;
  lineStart?: number | null;
  /** Bound the height and scroll, for a listing shown among others. */
  scrollable?: boolean;
  showLineNumbers?: boolean;
  borderless?: boolean;
}

export function CodeSnippet({
  code,
  language,
  lineStart,
  scrollable = false,
  showLineNumbers = true,
  borderless = false,
}: CodeSnippetProps) {
  const isMarkdown =
    language === "markdown" ||
    language === "md" ||
    language === null ||
    language === undefined;

  const lines = useMemo(
    () =>
      code
        .replace(/\r\n/g, "\n")
        .replace(/\n$/, "")
        .split("\n")
        .map((line) => tokenizeLine(line, isMarkdown)),
    [code, isMarkdown],
  );

  const startNumber = lineStart ?? 1;
  const shouldShowNumbers =
    showLineNumbers && lineStart !== null && lineStart !== undefined;

  return (
    <div
      className={`code-snippet${borderless ? " code-snippet--borderless" : ""}${scrollable ? " code-snippet--scrollable" : ""}`}
    >
      <pre
        className="code-snippet-pre"
        tabIndex={scrollable ? 0 : undefined}
        aria-label={scrollable ? "Chunk code" : undefined}
      >
        <code>
          {lines.map((tokens, lineIndex) => (
            <span key={lineIndex} className="code-snippet-line">
              {shouldShowNumbers ? (
                <span className="code-snippet-gutter" aria-hidden="true">
                  {startNumber + lineIndex}
                </span>
              ) : null}
              <span className="code-snippet-content">
                {tokens.map((token, tokenIndex) =>
                  token.kind === "plain" ? (
                    <span key={tokenIndex}>{token.text}</span>
                  ) : (
                    <span
                      key={tokenIndex}
                      className={`code-tok code-tok--${token.kind}`}
                    >
                      {token.text}
                    </span>
                  ),
                )}
              </span>
            </span>
          ))}
        </code>
      </pre>
    </div>
  );
}
