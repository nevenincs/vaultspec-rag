import { createElement, useId, useState } from "react";
import { CaretDown, CaretRight } from "@phosphor-icons/react";
import { pathBasename } from "../api/repositories";
import type { SearchExecutionResult, SearchHit } from "../api/search";
import type {
  FileOnDiskCheck,
  SplitDefinition,
  SymbolKind,
} from "../api/search-hit.generated";
import { Button } from "./Button";
import { CodeSnippet } from "./CodeSnippet";
import { CopyButton } from "./CopyButton";
import {
  resolveResultIcon,
  SCOPE_ICONS,
  STATUS_ICONS,
  type MonitorIcon,
} from "./iconography";
import { Modal } from "./Modal";
import { Text } from "./Text";

interface SearchResultsProps {
  loading: boolean;
  result: SearchExecutionResult | null;
  showProjectBadge?: boolean;
}

function isCodeItem(item: SearchHit): boolean {
  return item.source === "codebase";
}

/** The hit as a vault or codebase one, which carries groups a document lacks. */
function indexedHit(item: SearchHit) {
  return item.source === "document" ? undefined : item;
}

function documentExtraction(item: SearchHit) {
  return item.source === "document" ? item.extraction : undefined;
}

function formatLocation(item: SearchHit): string {
  const { path, line_start, line_end, anchor } = item.location;
  if (line_start !== undefined) {
    return line_end !== undefined && line_end !== line_start
      ? `${path}:${line_start}-${line_end}`
      : `${path}:${line_start}`;
  }
  return anchor ?? path;
}

function splitPathDisplay(item: SearchHit): {
  primary: string;
  secondary: string | null;
} {
  const { path } = item.location;
  if (item.title && item.title !== path) {
    return { primary: item.title, secondary: path };
  }
  const normalized = path.replace(/\\/g, "/");
  const lastSlash = normalized.lastIndexOf("/");
  if (lastSlash <= 0) {
    return { primary: normalized, secondary: null };
  }
  return {
    primary: normalized.slice(lastSlash + 1),
    secondary: normalized.slice(0, lastSlash),
  };
}

function formatLines(start: number, end: number = start): string {
  return end !== start ? `lines ${start}–${end}` : `line ${start}`;
}

function formatLineRange(item: SearchHit): string | null {
  const { line_start, line_end } = item.location;
  return line_start === undefined ? null : formatLines(line_start, line_end);
}

function formatPartPosition(split: SplitDefinition | undefined): string[] {
  if (!split) return [];
  const { part, part_count, previous_part_lines, next_part_lines } = split;
  const parts: string[] = [];
  if (part !== undefined && part_count !== undefined) {
    parts.push(`part ${part} of ${part_count}`);
  }
  if (previous_part_lines) {
    parts.push(
      `previous: ${formatLines(previous_part_lines.line_start, previous_part_lines.line_end)}`,
    );
  }
  if (next_part_lines) {
    parts.push(
      `next: ${formatLines(next_part_lines.line_start, next_part_lines.line_end)}`,
    );
  }
  return parts;
}

const FILE_ON_DISK_LABELS: Record<FileOnDiskCheck, string> = {
  matches_index: "matches index",
  changed_since_index: "changed since indexed",
  not_checked: "not checked",
};

function humanize(name: string): string {
  return name.replaceAll("_", " ");
}

/** Silent only for a verified match; an unchecked file must not read as one. */
function formatDiskWarning(item: SearchHit): string | null {
  const { file_on_disk: state, file_on_disk_reason: reason } = item;
  if (state === "matches_index") return null;
  const label = `file ${FILE_ON_DISK_LABELS[state]}`;
  return state === "changed_since_index" && reason
    ? `${label}: ${humanize(reason)}`
    : label;
}

const SYMBOL_SCOPES: Record<SymbolKind, "module" | "class" | "function"> = {
  module: "module",
  namespace: "module",
  class: "class",
  function: "function",
  method: "function",
  nested_function: "function",
};

interface Scope {
  variant: keyof typeof SCOPE_ICONS;
  kind: string;
  label: string;
}

function resolveScope(item: SearchHit): Scope | null {
  const symbol = indexedHit(item)?.enclosing_symbol;
  if (symbol) {
    return {
      variant: SYMBOL_SCOPES[symbol.kind],
      kind: humanize(symbol.kind),
      label: symbol.qualified_name,
    };
  }
  const { section } = item.location;
  return section
    ? { variant: "section", kind: "section", label: section }
    : null;
}

function ScopeTrail({
  scope,
  compact = false,
}: {
  scope: Scope | null;
  compact?: boolean;
}) {
  if (!scope) return null;
  const Icon: MonitorIcon = SCOPE_ICONS[scope.variant];
  return (
    <div
      className={`scope-trail${compact ? " scope-trail--compact" : ""}`}
      aria-label="Scope attribution"
    >
      <span
        className={`scope-trail-node scope-trail-node--${scope.variant}`}
        title={`${scope.kind}: ${scope.label}`}
      >
        <Icon
          size="0.8125rem"
          weight="regular"
          className="scope-trail-icon"
          aria-hidden="true"
        />
        <span className="scope-trail-kind">{scope.kind}</span>
        <span className="scope-trail-label">{scope.label}</span>
      </span>
    </div>
  );
}

function ChunkCode({
  item,
  preview = false,
}: {
  item: SearchHit;
  preview?: boolean;
}) {
  const signature = indexedHit(item)?.split_definition?.definition_signature;
  return (
    <>
      {signature ? (
        <div
          className="code-context"
          role="group"
          aria-label="Enclosing definition"
          title="Enclosing definition"
        >
          <CodeSnippet
            code={signature}
            language={item.location.language}
            showLineNumbers={false}
            borderless
          />
        </div>
      ) : null}
      <CodeSnippet
        code={item.text.indexed_chunk_text}
        language={item.location.language}
        lineStart={item.location.line_start}
        borderless={preview}
        scrollable={preview}
      />
    </>
  );
}

function formatMetadataRecord(record?: Record<string, unknown>): string | null {
  if (!record || typeof record !== "object") return null;
  const pairs = Object.entries(record).filter(
    ([, val]) => val !== null && val !== undefined && val !== "",
  );
  if (pairs.length === 0) return null;
  return pairs
    .map(
      ([key, val]) =>
        `${key}=${Array.isArray(val) ? val.join(",") : String(val)}`,
    )
    .join(" · ");
}

function buildMetadataEntries(
  item: SearchHit,
): Array<{ label: string; value: string }> {
  const { path, anchor, native_locator } = item.location;
  const indexed = indexedHit(item);
  const split = indexed?.split_definition;
  const preprocessed = indexed?.preprocessed_source;
  const record = indexed?.vault_record;
  const extraction = documentExtraction(item);
  const entries: Array<{ label: string; value: string | null | undefined }> = [
    { label: "Node type", value: indexed?.enclosing_symbol?.syntax_node_type },
    {
      label: "Previous part",
      value: split?.previous_part_lines
        ? formatLines(
            split.previous_part_lines.line_start,
            split.previous_part_lines.line_end,
          )
        : null,
    },
    {
      label: "Next part",
      value: split?.next_part_lines
        ? formatLines(
            split.next_part_lines.line_start,
            split.next_part_lines.line_end,
          )
        : null,
    },
    { label: "Feature", value: record?.feature },
    { label: "Date", value: record?.date },
    { label: "Related", value: record?.related.join(", ") },
    { label: "Anchor", value: anchor },
    {
      label: "Locator",
      value: formatMetadataRecord(native_locator && { ...native_locator }),
    },
    {
      label: "Source path",
      value:
        preprocessed && preprocessed.original_path !== path
          ? preprocessed.original_path
          : null,
    },
    {
      label: "Locale variants",
      value: indexed?.collapsed_locale_variants?.join(", "),
    },
    { label: "Repository", value: item.project_root },
    { label: "File on disk", value: FILE_ON_DISK_LABELS[item.file_on_disk] },
    {
      label: "File on disk reason",
      value: item.file_on_disk_reason && humanize(item.file_on_disk_reason),
    },
    { label: "Preprocessor", value: preprocessed?.preprocessor_id },
    {
      label: "Extractor",
      value: extraction?.extractor_id
        ? extraction.extractor_version
          ? `${extraction.extractor_id}@${extraction.extractor_version}`
          : extraction.extractor_id
        : null,
    },
    {
      label: "Document metadata",
      value: formatMetadataRecord(extraction?.document_metadata),
    },
    {
      label: "Unit metadata",
      value: formatMetadataRecord(extraction?.unit_metadata),
    },
    { label: "Chunk ID", value: item.id },
  ];

  return entries.filter(
    (entry): entry is { label: string; value: string } =>
      typeof entry.value === "string" && entry.value.length > 0,
  );
}

function isMobileViewport(): boolean {
  if (typeof window === "undefined" || !window.matchMedia) return false;
  return window.matchMedia("(max-width: 47.9375em)").matches;
}

function ModalHeaderMeta({ item }: { item: SearchHit }) {
  const record = indexedHit(item)?.vault_record;
  const split = indexedHit(item)?.split_definition;
  const { language } = item.location;
  const icon = resolveResultIcon({
    docType: record?.doc_type,
    source: item.source,
    language,
  });
  const typeLabel = record?.doc_type ?? item.source;
  const lineRange = formatLineRange(item);
  const partLabel =
    split?.part !== undefined && split.part_count !== undefined
      ? `part ${split.part}/${split.part_count}`
      : null;
  const diskWarning = formatDiskWarning(item);

  return (
    <div className="chunk-modal-meta" aria-label="Result summary">
      {typeLabel ? (
        <span className="chunk-modal-chip chunk-modal-chip--type">
          {createElement(icon, {
            size: "0.875rem",
            weight: "regular",
            "aria-hidden": true,
          })}
          <span>{typeLabel}</span>
        </span>
      ) : null}
      {language ? (
        <span className="chunk-modal-chip chunk-modal-chip--lang">
          {language}
        </span>
      ) : null}
      {lineRange ? <span className="chunk-modal-fact">{lineRange}</span> : null}
      {partLabel ? <span className="chunk-modal-fact">{partLabel}</span> : null}
      {record?.status ? (
        <span className="chunk-modal-fact">{record.status}</span>
      ) : null}
      {diskWarning ? (
        <span className="chunk-modal-fact">{diskWarning}</span>
      ) : null}
      <span
        className="chunk-modal-score"
        aria-label={`Relevance score ${item.score.toFixed(2)}`}
      >
        {item.score.toFixed(2)}
      </span>
    </div>
  );
}

export function SearchResults({
  loading,
  result,
  showProjectBadge = false,
}: SearchResultsProps) {
  const [selectedItem, setSelectedItem] = useState<SearchHit | null>(null);
  const [detailsOpen, setDetailsOpen] = useState(true);
  const detailsPanelId = useId();

  const openItem = (item: SearchHit) => {
    setSelectedItem(item);
    setDetailsOpen(!isMobileViewport());
  };

  if (!loading && !result) {
    return null;
  }

  return (
    <section
      className="search-results"
      aria-label="Search results"
      aria-busy={loading}
    >
      {loading ? (
        <div className="search-results-status" role="status" aria-live="polite">
          <Text variant="body-sm" tone="secondary">
            Searching running service…
          </Text>
        </div>
      ) : null}

      {!loading && result ? (
        <>
          <div
            className="search-results-meta"
            role="status"
            aria-live="polite"
            aria-atomic="true"
          >
            <Text as="span" variant="body-sm" tone="secondary">
              {result.summary}
            </Text>
            {result.durationSeconds !== null ? (
              <Text as="span" variant="caption" tone="muted">
                {result.durationSeconds.toFixed(2)}s
              </Text>
            ) : null}
          </div>

          {result.results.length === 0 ? (
            <div className="search-results-empty" role="status">
              <Text variant="body-sm" tone="muted">
                No matching results found.
              </Text>
            </div>
          ) : (
            <ol className="search-results-list">
              {result.results.map((item, index) => {
                const location = formatLocation(item);
                const { primary, secondary } = splitPathDisplay(item);
                const scope = resolveScope(item);
                const record = indexedHit(item)?.vault_record;
                const content = item.text.indexed_chunk_text;
                const excerpt = item.text.preview_excerpt;
                const TypeIcon = resolveResultIcon({
                  docType: record?.doc_type,
                  source: item.source,
                  language: item.location.language,
                });

                const metaParts = [
                  showProjectBadge && item.project_root
                    ? pathBasename(item.project_root)
                    : null,
                  formatLineRange(item),
                  ...formatPartPosition(indexedHit(item)?.split_definition),
                  record?.doc_type,
                  record?.status,
                  documentExtraction(item)?.extractor_id,
                  formatDiskWarning(item),
                ].filter((value): value is string => Boolean(value));

                return (
                  <li
                    key={`${item.project_root ?? ""}:${item.id}:${index}`}
                    className="search-result-card"
                  >
                    <article className="search-result-article">
                      <div className="search-result-top">
                        <div className="search-result-header">
                          <button
                            type="button"
                            className="search-result-open-btn"
                            aria-label={`Inspect ${location}, score ${item.score.toFixed(2)}`}
                            onClick={() => openItem(item)}
                          >
                            <TypeIcon
                              size="1.0625rem"
                              weight="regular"
                              className="search-result-icon"
                              aria-hidden="true"
                            />
                            <span
                              className="search-result-heading"
                              title={location}
                            >
                              <span className="search-result-name">
                                {primary}
                              </span>
                              {secondary ? (
                                <span className="search-result-dir">
                                  {secondary}
                                </span>
                              ) : null}
                            </span>
                          </button>

                          <div className="search-result-controls">
                            <span className="search-result-quick-actions">
                              <CopyButton
                                text={item.location.path}
                                label={`Copy path ${item.location.path}`}
                                copiedLabel="Path copied"
                                icon={STATUS_ICONS.copyPath}
                              />
                              {content ? (
                                <CopyButton
                                  text={content}
                                  label={`Copy content of ${primary}`}
                                  copiedLabel="Content copied"
                                  icon={STATUS_ICONS.copyContent}
                                />
                              ) : null}
                            </span>
                            <span
                              className="search-result-score"
                              aria-label={`Relevance score ${item.score.toFixed(2)}`}
                            >
                              {item.score.toFixed(2)}
                            </span>
                          </div>
                        </div>

                        {scope || metaParts.length > 0 ? (
                          <div className="search-result-submeta">
                            <ScopeTrail scope={scope} compact />
                            {metaParts.map((part, partIndex) => (
                              <span
                                key={`${part}:${partIndex}`}
                                className="search-result-meta-item"
                              >
                                {scope || partIndex > 0 ? (
                                  <span
                                    className="search-result-meta-sep"
                                    aria-hidden="true"
                                  >
                                    ·
                                  </span>
                                ) : null}
                                <span>{part}</span>
                              </span>
                            ))}
                          </div>
                        ) : null}
                      </div>

                      {isCodeItem(item) && content ? (
                        <ChunkCode item={item} preview />
                      ) : excerpt ? (
                        <div className="search-result-prose-band">
                          <p className="search-result-prose">{excerpt}</p>
                        </div>
                      ) : null}
                    </article>
                  </li>
                );
              })}
            </ol>
          )}
        </>
      ) : null}

      <Modal
        open={selectedItem !== null}
        onClose={() => setSelectedItem(null)}
        title={selectedItem ? splitPathDisplay(selectedItem).primary : ""}
        description={selectedItem ? formatLocation(selectedItem) : undefined}
        headerMeta={
          selectedItem ? <ModalHeaderMeta item={selectedItem} /> : undefined
        }
        size="lg"
      >
        {selectedItem ? (
          <div className="chunk-detail">
            {resolveScope(selectedItem) ? (
              <div className="chunk-detail-scope">
                <ScopeTrail scope={resolveScope(selectedItem)} />
              </div>
            ) : null}

            <div className="chunk-detail-section">
              <div className="chunk-detail-section-header">
                <Text as="h3" variant="label" tone="muted">
                  Chunk content
                </Text>
                <div className="chunk-detail-actions">
                  <CopyButton
                    text={selectedItem.location.path}
                    label="Copy path"
                    copiedLabel="Path copied"
                    icon={STATUS_ICONS.copyPath}
                    variant="secondary"
                    size="sm"
                  />
                  {selectedItem.text.indexed_chunk_text ? (
                    <CopyButton
                      text={selectedItem.text.indexed_chunk_text}
                      label="Copy content"
                      copiedLabel="Content copied"
                      icon={STATUS_ICONS.copyContent}
                      variant="secondary"
                      size="sm"
                    />
                  ) : null}
                </div>
              </div>
              {selectedItem.text.indexed_chunk_text ? (
                isCodeItem(selectedItem) ? (
                  <ChunkCode item={selectedItem} />
                ) : (
                  <div className="chunk-detail-prose">
                    {selectedItem.text.indexed_chunk_text}
                  </div>
                )
              ) : (
                <Text variant="body-sm" tone="muted">
                  No content returned for this chunk.
                </Text>
              )}
            </div>

            {(() => {
              const metadata = buildMetadataEntries(selectedItem);
              if (metadata.length === 0) return null;
              return (
                <div className="chunk-detail-section">
                  <Button
                    variant="ghost"
                    size="sm"
                    fullWidth
                    leadingIcon={detailsOpen ? CaretDown : CaretRight}
                    className="chunk-detail-toggle"
                    aria-expanded={detailsOpen}
                    aria-controls={detailsPanelId}
                    onClick={() => setDetailsOpen((prev) => !prev)}
                  >
                    <span className="chunk-detail-toggle-label">Details</span>
                    <span className="chunk-detail-toggle-count">
                      {metadata.length}
                    </span>
                  </Button>
                  {detailsOpen ? (
                    <dl id={detailsPanelId} className="chunk-detail-list">
                      {metadata.map((entry) => (
                        <div key={entry.label} className="chunk-detail-row">
                          <dt className="chunk-detail-label">{entry.label}</dt>
                          <dd className="chunk-detail-value">{entry.value}</dd>
                        </div>
                      ))}
                    </dl>
                  ) : null}
                </div>
              );
            })()}
          </div>
        ) : null}
      </Modal>
    </section>
  );
}
