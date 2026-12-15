export type QuerySegmentKind =
  "text" | "exclude" | "include" | "only" | "filter" | "meta";

export interface QuerySegment {
  kind: QuerySegmentKind;
  raw: string;
  key?: string;
  value?: string;
}

const TOKEN_PATTERN =
  /(?:(?<!\S)meta\.([^\s=]+)=(\S*))|(?:\b(type|feature|date|tag|lang|path|func|class|nodetype|intent|status|exclude|only|include):(\S+))/g;

export const NOISE_DOMAINS = [
  "prod",
  "tests",
  "docs",
  "locale",
  "generated",
  "vendored",
  "worktree",
] as const;

export function tokenizeSearchQuery(query: string): QuerySegment[] {
  if (!query) return [];

  const segments: QuerySegment[] = [];
  let cursor = 0;

  for (const match of query.matchAll(TOKEN_PATTERN)) {
    const start = match.index ?? 0;
    const raw = match[0];

    if (start > cursor) {
      segments.push({ kind: "text", raw: query.slice(cursor, start) });
    }

    const metaKey = match[1];
    const metaVal = match[2];
    const filterKey = match[3];
    const filterVal = match[4];

    if (metaKey !== undefined) {
      segments.push({
        kind: "meta",
        raw,
        key: `meta.${metaKey}`,
        value: metaVal ?? "",
      });
    } else if (filterKey !== undefined) {
      const kind: QuerySegmentKind =
        filterKey === "exclude" ||
        filterKey === "include" ||
        filterKey === "only"
          ? filterKey
          : "filter";
      segments.push({
        kind,
        raw,
        key: filterKey,
        value: filterVal ?? "",
      });
    }

    cursor = start + raw.length;
  }

  if (cursor < query.length) {
    segments.push({ kind: "text", raw: query.slice(cursor) });
  }

  return segments;
}
