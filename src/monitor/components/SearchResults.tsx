import { useState } from "react";
import { CaretRight } from "@phosphor-icons/react";
import { pathBasename } from "../api/repositories";
import type {
  SearchExecutionResult,
  SearchHit,
  SearchResultItem,
} from "../api/search";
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

function isCodeItem(item: SearchResultItem): boolean {
  return item.source === "codebase" || Boolean(item.language);
}

function formatLocation(item: SearchResultItem): string {
  if (
    item.line_start !== null &&
    item.line_end !== null &&
    item.line_end !== item.line_start
  ) {
    return `${item.path}:${item.line_start}-${item.line_end}`;
  }
  if (item.line_start !== null) {
    return `${item.path}:${item.line_start}`;
  }
  if (item.anchor) {
    return item.anchor;
  }
  return item.path;
}

function splitPathDisplay(item: SearchResultItem): {
  primary: string;
  secondary: string | null;
} {
  if (item.title && item.title !== item.path) {
    return { primary: item.title, secondary: item.path };
  }
  const normalized = item.path.replace(/\\/g, "/");
  const lastSlash = normalized.lastIndexOf("/");
  if (lastSlash <= 0) {
    return { primary: normalized, secondary: null };
  }
  return {
    primary: normalized.slice(lastSlash + 1),
    secondary: normalized.slice(0, lastSlash),
  };
}

function formatLineRange(item: SearchResultItem): string | null {
  if (item.line_start === null) return null;
  if (item.line_end !== null && item.line_end !== item.line_start) {
    return `lines ${item.line_start}–${item.line_end}`;
  }
  return `line ${item.line_start}`;
}

function formatPartRange(range: string): string {
  return `lines ${range.replace("-", "–")}`;
}

function formatPartPosition(item: SearchResultItem): string[] {
  if (item.part === null || item.part_count === null) return [];
  const parts = [`part ${item.part} of ${item.part_count}`];
  if (item.previous_part) {
    parts.push(`previous: ${formatPartRange(item.previous_part)}`);
  }
  if (item.next_part) {
    parts.push(`next: ${formatPartRange(item.next_part)}`);
  }
  return parts;
}

interface ScopeSegment {
  kind: "module" | "class" | "function" | "section";
  label: string;
  icon: MonitorIcon;
}

function buildScopeSegments(item: SearchResultItem): ScopeSegment[] {
  const segments: ScopeSegment[] = [];
  if (item.module_path) {
    segments.push({
      kind: "module",
      label: item.module_path,
      icon: SCOPE_ICONS.module,
    });
  }
  if (item.class_name) {
    segments.push({
      kind: "class",
      label: item.class_name,
      icon: SCOPE_ICONS.class,
    });
  }
  if (item.function_name) {
    segments.push({
      kind: "function",
      label: item.function_name,
      icon: SCOPE_ICONS.function,
    });
  }
  if (segments.length === 0 && item.section) {
    segments.push({
      kind: "section",
      label: item.section,
      icon: SCOPE_ICONS.section,
    });
  }
  return segments;
}

function ScopeTrail({
  segments,
  compact = false,
}: {
  segments: ReadonlyArray<ScopeSegment>;
  compact?: boolean;
}) {
  if (segments.length === 0) return null;
  return (
    <div
      className={`scope-trail${compact ? " scope-trail--compact" : ""}`}
      aria-label="Scope attribution"
    >
      {segments.map((segment, index) => {
        const Icon = segment.icon;
        return (
          <span
            key={`${segment.kind}:${segment.label}:${index}`}
            className="scope-trail-segment"
          >
            {index > 0 ? (
              <CaretRight
                size="0.75rem"
                weight="bold"
                className="scope-trail-sep"
                aria-hidden="true"
              />
            ) : null}
            <span
              className={`scope-trail-node scope-trail-node--${segment.kind}`}
              title={`${segment.kind}: ${segment.label}`}
            >
              <Icon
                size="0.8125rem"
                weight="regular"
                className="scope-trail-icon"
                aria-hidden="true"
              />
              <span className="scope-trail-label">{segment.label}</span>
            </span>
          </span>
        );
      })}
    </div>
  );
}

function fullChunkContent(item: SearchResultItem): string {
  return item.content && item.content.length > 0 ? item.content : item.snippet;
}

function ChunkCode({
  item,
  preview = false,
}: {
  item: SearchResultItem;
  preview?: boolean;
}) {
  return (
    <>
      {item.signature ? (
        <div
          className="code-context"
          role="group"
          aria-label="Enclosing definition"
          title="Enclosing definition"
        >
          <CodeSnippet
            code={item.signature}
            language={item.language}
            showLineNumbers={false}
            borderless
          />
        </div>
      ) : null}
      <CodeSnippet
        code={fullChunkContent(item)}
        language={item.language}
        lineStart={item.line_start}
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

function formatLocator(locator: SearchResultItem["locator"]): string | null {
  if (!locator) return null;
  if (typeof locator === "string") return locator;
  return formatMetadataRecord({ ...locator });
}

function buildMetadataEntries(
  item: SearchHit,
): Array<{ label: string; value: string }> {
  const entries: Array<{ label: string; value: string | null | undefined }> = [
    { label: "Path", value: item.path },
    { label: "Score", value: item.score.toFixed(3) },
    { label: "Source", value: item.source },
    { label: "Type", value: item.doc_type },
    { label: "Language", value: item.language },
    {
      label: "Lines",
      value:
        item.line_start !== null
          ? item.line_end !== null && item.line_end !== item.line_start
            ? `${item.line_start}–${item.line_end}`
            : String(item.line_start)
          : null,
    },
    { label: "Module", value: item.module_path },
    { label: "Class", value: item.class_name },
    { label: "Function", value: item.function_name },
    { label: "Node type", value: item.node_type },
    {
      label: "Part",
      value:
        item.part !== null && item.part_count !== null
          ? `${item.part} of ${item.part_count}`
          : null,
    },
    {
      label: "Previous part",
      value: item.previous_part ? formatPartRange(item.previous_part) : null,
    },
    {
      label: "Next part",
      value: item.next_part ? formatPartRange(item.next_part) : null,
    },
    { label: "Feature", value: item.feature },
    { label: "Status", value: item.status },
    { label: "Date", value: item.date },
    {
      label: "Related",
      value:
        Array.isArray(item.related) && item.related.length > 0
          ? item.related.join(", ")
          : null,
    },
    { label: "Section", value: item.section },
    { label: "Anchor", value: item.anchor },
    { label: "Locator", value: formatLocator(item.locator) },
    { label: "Source path", value: item.source_path },
    { label: "Preprocessor", value: item.preprocessor_id },
    {
      label: "Extractor",
      value: item.extractor_id
        ? item.extractor_version
          ? `${item.extractor_id}@${item.extractor_version}`
          : item.extractor_id
        : null,
    },
    {
      label: "Document metadata",
      value: formatMetadataRecord(item.document_metadata),
    },
    {
      label: "Unit metadata",
      value: formatMetadataRecord(item.unit_metadata),
    },
    { label: "Freshness", value: item.freshness },
    { label: "Stale reason", value: item.stale_reason },
    { label: "Repository", value: item.project_root },
    { label: "Chunk ID", value: item.id },
  ];

  return entries.filter(
    (entry): entry is { label: string; value: string } =>
      typeof entry.value === "string" && entry.value.length > 0,
  );
}

export function SearchResults({
  loading,
  result,
  showProjectBadge = false,
}: SearchResultsProps) {
  const [selectedItem, setSelectedItem] = useState<SearchHit | null>(null);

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
                const scopeSegments = buildScopeSegments(item);
                const lineRange = formatLineRange(item);
                const isCode = isCodeItem(item);
                const TypeIcon = resolveResultIcon({
                  docType: item.doc_type,
                  source: item.source,
                  language: item.language,
                });

                const metaParts = [
                  showProjectBadge && item.project_root
                    ? pathBasename(item.project_root)
                    : null,
                  lineRange,
                  ...formatPartPosition(item),
                  item.doc_type || null,
                  item.status || null,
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
                            onClick={() => setSelectedItem(item)}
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
                                text={item.path}
                                label={`Copy path ${item.path}`}
                                copiedLabel="Path copied"
                                icon={STATUS_ICONS.copyPath}
                              />
                              {fullChunkContent(item) ? (
                                <CopyButton
                                  text={fullChunkContent(item)}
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

                        {scopeSegments.length > 0 || metaParts.length > 0 ? (
                          <div className="search-result-submeta">
                            <ScopeTrail segments={scopeSegments} compact />
                            {metaParts.map((part, partIndex) => (
                              <span
                                key={`${part}:${partIndex}`}
                                className="search-result-meta-item"
                              >
                                {scopeSegments.length > 0 || partIndex > 0 ? (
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

                      {isCode && fullChunkContent(item) ? (
                        <ChunkCode item={item} preview />
                      ) : item.snippet ? (
                        <div className="search-result-prose-band">
                          <p className="search-result-prose">{item.snippet}</p>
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
        title={selectedItem ? formatLocation(selectedItem) : ""}
        description={
          selectedItem && selectedItem.title !== selectedItem.path
            ? selectedItem.title
            : selectedItem?.project_root
        }
        size="lg"
      >
        {selectedItem ? (
          <div className="chunk-detail">
            {buildScopeSegments(selectedItem).length > 0 ? (
              <div className="chunk-detail-scope">
                <ScopeTrail segments={buildScopeSegments(selectedItem)} />
              </div>
            ) : null}

            <div className="chunk-detail-section">
              <div className="chunk-detail-section-header">
                <Text as="h3" variant="label" tone="muted">
                  Chunk content
                </Text>
                <div className="chunk-detail-actions">
                  <CopyButton
                    text={selectedItem.path}
                    label="Copy path"
                    copiedLabel="Path copied"
                    icon={STATUS_ICONS.copyPath}
                    variant="secondary"
                    size="sm"
                  />
                  {fullChunkContent(selectedItem) ? (
                    <CopyButton
                      text={fullChunkContent(selectedItem)}
                      label="Copy content"
                      copiedLabel="Content copied"
                      icon={STATUS_ICONS.copyContent}
                      variant="secondary"
                      size="sm"
                    />
                  ) : null}
                </div>
              </div>
              {fullChunkContent(selectedItem) ? (
                isCodeItem(selectedItem) ? (
                  <ChunkCode item={selectedItem} />
                ) : (
                  <div className="chunk-detail-prose">
                    {fullChunkContent(selectedItem)}
                  </div>
                )
              ) : (
                <Text variant="body-sm" tone="muted">
                  No content returned for this chunk.
                </Text>
              )}
            </div>

            <div className="chunk-detail-section">
              <Text as="h3" variant="label" tone="muted">
                Chunk details
              </Text>
              <dl className="chunk-detail-grid">
                {buildMetadataEntries(selectedItem).map((entry) => (
                  <div key={entry.label} className="chunk-detail-field">
                    <dt className="chunk-detail-label">{entry.label}</dt>
                    <dd className="chunk-detail-value">{entry.value}</dd>
                  </div>
                ))}
              </dl>
            </div>
          </div>
        ) : null}
      </Modal>
    </section>
  );
}
