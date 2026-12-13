import { useRef, useState, type KeyboardEvent } from "react";
import { Button } from "./Button";
import { OPERATOR_ICONS, STATUS_ICONS, type MonitorIcon } from "./iconography";
import { Modal } from "./Modal";
import { Text } from "./Text";
import { NOISE_DOMAINS } from "./search-syntax";

interface SyntaxHelpPopoverProps {
  onInsertToken?: (token: string) => void;
}

interface SyntaxRow {
  operator: string;
  insert: string;
  summary: string;
  values: string;
  icon: MonitorIcon;
}

const DOMAIN_ROWS: ReadonlyArray<SyntaxRow> = [
  {
    operator: "only:",
    insert: "only:prod",
    summary: "Keep only these domains",
    values: "e.g. only:prod",
    icon: OPERATOR_ICONS.only,
  },
  {
    operator: "exclude:",
    insert: "exclude:tests,docs",
    summary: "Hide listed domains",
    values: "e.g. exclude:tests,docs",
    icon: OPERATOR_ICONS.exclude,
  },
  {
    operator: "include:",
    insert: "include:locale",
    summary: "Re-admit hidden or demoted domains",
    values: "e.g. include:locale",
    icon: OPERATOR_ICONS.include,
  },
];

const VAULT_ROWS: ReadonlyArray<SyntaxRow> = [
  {
    operator: "type:",
    insert: "type:adr",
    summary: "Vault record type",
    values: "adr | plan | research | reference | audit | exec",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "status:",
    insert: "status:active",
    summary: "ADR lifecycle status",
    values:
      "all | active | accepted | proposed | rejected | deprecated | superseded",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "intent:",
    insert: "intent:debugging",
    summary: "Vault ranking profile",
    values: "orientation (default) | debugging",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "feature:",
    insert: "feature:monitor",
    summary: "Feature slug",
    values: "e.g. feature:monitor",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "date:",
    insert: "date:2026-12",
    summary: "Date prefix",
    values: "YYYY or YYYY-MM",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "tag:",
    insert: "tag:#research",
    summary: "Vault tag (# optional)",
    values: "e.g. tag:#research",
    icon: OPERATOR_ICONS.meta,
  },
  {
    operator: "meta.<k>=",
    insert: "meta.owner=ops",
    summary: "Document metadata filter",
    values: "meta.<key>=v1,v2",
    icon: OPERATOR_ICONS.meta,
  },
];

const CODE_ROWS: ReadonlyArray<SyntaxRow> = [
  {
    operator: "lang:",
    insert: "lang:python",
    summary: "Source language",
    values: "python | typescript | rust | …",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "path:",
    insert: "path:src/",
    summary: "Subtree prefix or glob",
    values: "e.g. path:src/ or path:**/tests/**",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "func:",
    insert: "func:encode",
    summary: "Function or method name",
    values: "e.g. func:encode",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "class:",
    insert: "class:Searcher",
    summary: "Class or struct name",
    values: "e.g. class:Searcher",
    icon: OPERATOR_ICONS.filter,
  },
  {
    operator: "nodetype:",
    insert: "nodetype:function_definition",
    summary: "AST node type",
    values: "e.g. function_definition",
    icon: OPERATOR_ICONS.filter,
  },
];

export function SyntaxHelpPopover({ onInsertToken }: SyntaxHelpPopoverProps) {
  const [open, setOpen] = useState(false);
  const contentRef = useRef<HTMLDivElement>(null);

  const handleInsert = (token: string) => {
    onInsertToken?.(token);
    setOpen(false);
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const container = contentRef.current;
    if (!container) return;
    const items = Array.from(
      container.querySelectorAll<HTMLButtonElement>(".syntax-help-item"),
    );
    if (items.length === 0) return;

    const currentIndex = items.findIndex(
      (item) => item === document.activeElement,
    );
    if (currentIndex === -1) return;

    if (event.key === "ArrowDown") {
      event.preventDefault();
      items[(currentIndex + 1) % items.length].focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      items[(currentIndex - 1 + items.length) % items.length].focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      items[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      items[items.length - 1].focus();
    }
  };

  const renderSection = (
    title: string,
    rows: ReadonlyArray<SyntaxRow>,
    note?: string,
  ) => (
    <section className="syntax-help-group">
      <Text as="h3" variant="label" tone="muted">
        {title}
      </Text>
      {note ? (
        <div className="syntax-help-note">
          <Text as="span" variant="caption" tone="secondary">
            {note}
          </Text>
        </div>
      ) : null}
      <div className="syntax-help-table">
        {rows.map((row) => {
          const RowIcon = row.icon;
          return (
            <Button
              key={row.operator}
              variant="ghost"
              size="sm"
              fullWidth
              className="syntax-help-item"
              onClick={() => handleInsert(row.insert)}
            >
              <span className="syntax-help-op">
                <RowIcon
                  size="0.9375rem"
                  weight="regular"
                  className="syntax-help-op-icon"
                  aria-hidden="true"
                />
                <code className="syntax-help-code">{row.operator}</code>
              </span>
              <span className="syntax-help-detail">
                <span className="syntax-help-summary">{row.summary}</span>
                <span className="syntax-help-values">{row.values}</span>
              </span>
            </Button>
          );
        })}
      </div>
    </section>
  );

  return (
    <div className="syntax-help">
      <Button
        variant="ghost"
        size="md"
        leadingIcon={STATUS_ICONS.syntaxHelp}
        className="syntax-help-trigger"
        aria-label="Search syntax help"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
      >
        Syntax
      </Button>

      <Modal
        open={open}
        onClose={() => setOpen(false)}
        title="Search syntax"
        description="Write key:value anywhere in your query. Comma-separate or repeat tokens to combine. Click or press Enter on any row to insert."
        size="lg"
      >
        <div
          ref={contentRef}
          className="syntax-help-sections"
          onKeyDown={handleKeyDown}
        >
          {renderSection(
            "Include & exclude domains",
            DOMAIN_ROWS,
            `Accepted domains: ${NOISE_DOMAINS.join(" · ")}`,
          )}
          {renderSection("Vault & documents", VAULT_ROWS)}
          {renderSection("Code", CODE_ROWS)}
        </div>
      </Modal>
    </div>
  );
}
