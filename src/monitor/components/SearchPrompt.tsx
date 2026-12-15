import {
  useId,
  useMemo,
  useRef,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { ArrowRight } from "@phosphor-icons/react";
import type { RepositoryRecord } from "../api/repositories";
import { Button } from "./Button";
import { resolveSourceIcon, SOURCE_ICONS, STATUS_ICONS } from "./iconography";
import { RepositoryFilterMenu } from "./RepositoryFilterMenu";
import { Select, type SelectOption } from "./Select";
import { SyntaxHelpPopover } from "./SyntaxHelpPopover";
import { Text } from "./Text";
import { tokenizeSearchQuery } from "./search-syntax";

export const DOCUMENT_TYPE_OPTIONS: ReadonlyArray<SelectOption> = [
  {
    value: "combined",
    label: "All types",
    description: "Code, vault, documents",
    icon: SOURCE_ICONS.combined,
  },
  {
    value: "code",
    label: "Code",
    description: "Source codebase",
    icon: SOURCE_ICONS.code,
  },
  {
    value: "vault",
    label: "Vault",
    description: "ADRs, plans, research, audits",
    icon: SOURCE_ICONS.vault,
  },
  {
    value: "document",
    label: "Documents",
    description: "Indexed documents",
    icon: SOURCE_ICONS.document,
  },
];

export const MAX_RESULTS_VALUES = [5, 10, 20, 50, 100] as const;

export const MAX_RESULTS_OPTIONS: ReadonlyArray<SelectOption> =
  MAX_RESULTS_VALUES.map((count) => ({
    value: String(count),
    label: `${count} results`,
    description: `Return up to ${count} ranked matches`,
  }));

export interface SearchPromptProps {
  query: string;
  onQueryChange: (next: string) => void;
  repository: string;
  repositories: ReadonlyArray<RepositoryRecord>;
  repositoriesLoading?: boolean;
  repositoriesError?: string | null;
  onRetryRepositories?: () => void;
  onRepositoryChange: (value: string) => void;
  documentType: string;
  onDocumentTypeChange: (value: string) => void;
  maxResults: number;
  onMaxResultsChange: (value: number) => void;
  onSubmit?: (query: string) => void;
  searching?: boolean;
  placeholder?: string;
}

export function SearchPrompt({
  query,
  onQueryChange,
  repository,
  repositories,
  repositoriesLoading = false,
  repositoriesError = null,
  onRetryRepositories,
  onRepositoryChange,
  documentType,
  onDocumentTypeChange,
  maxResults,
  onMaxResultsChange,
  onSubmit,
  searching = false,
  placeholder = "Search by meaning… e.g. gpu lock scope exclude:tests only:prod",
}: SearchPromptProps) {
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const backdropRef = useRef<HTMLDivElement>(null);
  const hintId = useId();

  const segments = useMemo(() => tokenizeSearchQuery(query), [query]);

  const syncScroll = () => {
    if (!textareaRef.current || !backdropRef.current) return;
    backdropRef.current.scrollTop = textareaRef.current.scrollTop;
    backdropRef.current.scrollLeft = textareaRef.current.scrollLeft;
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    onSubmit?.(query.trim());
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (
      event.key === "Enter" &&
      !event.shiftKey &&
      !event.nativeEvent.isComposing
    ) {
      event.preventDefault();
      onSubmit?.(query.trim());
    }
  };

  const handleInsertToken = (token: string) => {
    const trimmed = query.trimEnd();
    const next = trimmed ? `${trimmed} ${token} ` : `${token} `;
    onQueryChange(next);
    textareaRef.current?.focus();
  };

  return (
    <form
      role="search"
      aria-label="Search repositories and vault"
      aria-busy={searching}
      className="search-prompt"
      onSubmit={handleSubmit}
    >
      <div className="search-prompt-box">
        <div className="search-prompt-editor">
          <div
            ref={backdropRef}
            className="search-prompt-backdrop"
            aria-hidden="true"
          >
            {segments.map((segment, index) =>
              segment.kind === "text" ? (
                <span key={index}>{segment.raw}</span>
              ) : (
                <mark
                  key={index}
                  className={`search-token search-token--${segment.kind}`}
                >
                  {segment.raw}
                </mark>
              ),
            )}
            {query.endsWith("\n") ? "\n " : null}
          </div>

          <textarea
            ref={textareaRef}
            value={query}
            onChange={(event) => onQueryChange(event.target.value)}
            onScroll={syncScroll}
            onKeyDown={handleKeyDown}
            rows={3}
            spellCheck={false}
            enterKeyHint="search"
            aria-label="Search query"
            aria-describedby={hintId}
            placeholder={placeholder}
            className="search-prompt-input"
          />
        </div>

        <div className="search-prompt-actions">
          <Text as="span" id={hintId} variant="caption" tone="muted">
            Enter to search · Shift+Enter for newline
          </Text>
          <Button
            type="submit"
            variant="primary"
            size="md"
            leadingIcon={STATUS_ICONS.search}
            trailingIcon={ArrowRight}
            disabled={searching || !query.trim()}
          >
            {searching ? "Searching…" : "Search"}
          </Button>
        </div>
      </div>

      <div className="search-prompt-controls">
        <div className="search-prompt-filters">
          <RepositoryFilterMenu
            value={repository}
            repositories={repositories}
            loading={repositoriesLoading}
            error={repositoriesError}
            onRetry={onRetryRepositories}
            onChange={onRepositoryChange}
          />
          <Select
            label="Document type"
            value={documentType}
            options={DOCUMENT_TYPE_OPTIONS}
            onChange={onDocumentTypeChange}
            leadingIcon={resolveSourceIcon(documentType)}
          />
          <Select
            label="Max results"
            value={String(maxResults)}
            options={MAX_RESULTS_OPTIONS}
            onChange={(value) => onMaxResultsChange(Number(value))}
            leadingIcon={STATUS_ICONS.maxResults}
            className="search-max-results"
          />
        </div>
        <SyntaxHelpPopover onInsertToken={handleInsertToken} />
      </div>
    </form>
  );
}
