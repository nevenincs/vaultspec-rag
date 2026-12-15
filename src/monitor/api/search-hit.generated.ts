// Generated from src/vaultspec_rag/search/search_hit.schema.json.
// Do not edit: run `npm run gen:search-types`.

export type SearchResultPayload = SearchResult | DocumentSearchResult;
export type SymbolKind =
  "module" | "namespace" | "class" | "function" | "method" | "nested_function";
export type FileOnDiskCheck =
  "matches_index" | "changed_since_index" | "not_checked";
export type FileOnDiskReason =
  | "content_changed"
  | "file_missing"
  | "range_out_of_bounds"
  | "file_unreadable"
  | "file_too_large"
  | "verification_budget_exceeded"
  | "root_unavailable"
  | "missing_path"
  | "invalid_path"
  | "missing_content"
  | "missing_line_range";

/**
 * A ranked vault document or codebase chunk.
 */
export interface SearchResult {
  /**
   * Paths of other locale variants of this file that were dropped as duplicates of it. Absent when none were.
   */
  collapsed_locale_variants?: string[];
  enclosing_symbol?: EnclosingSymbol;
  file_on_disk: FileOnDiskCheck;
  file_on_disk_reason?: FileOnDiskReason;
  /**
   * Stable result id: a vault document's id (e.g. 'adr/overview'), a codebase chunk's hash, or a document unit's point id.
   */
  id: string;
  location: ResultLocation;
  preprocessed_source?: PreprocessedSource;
  /**
   * Final relevance score; higher ranks first.
   */
  score: number;
  /**
   * Which index the result comes from: 'vault' or 'codebase'.
   */
  source: "vault" | "codebase";
  split_definition?: SplitDefinition;
  text: ResultText;
  /**
   * Display title: a vault document's title, a document's title or source path, a codebase result's file path.
   */
  title: string;
  vault_record?: VaultRecord;
}
/**
 * The code definition a codebase chunk belongs to.
 *
 * Read from the parsed source, never from the chunk's text. The parts read
 * outermost to innermost: ``module``, then ``class_path``, then
 * ``function_path``.
 */
export interface EnclosingSymbol {
  /**
   * Dotted path to the innermost enclosing class, outermost first and including any function the class is defined in (e.g. 'Outer.Inner', 'build.Local'). Absent outside every class.
   */
  class_path?: string;
  /**
   * Dotted path of the enclosing functions below the innermost class, outermost first (e.g. '_partition.cut_penalty'). Absent outside every function.
   */
  function_path?: string;
  kind: SymbolKind;
  /**
   * The enclosing module: the file's module or package plus enclosing namespaces. Dotted where the language imports by name, slash-separated where it imports by path. Absent when unknown.
   */
  module?: string;
  /**
   * The full name of the definition, ready to read: module, class path and function path joined with '.' (e.g. 'vaultspec_rag.indexer._ast_chunker._Packer._partition.cut_penalty'). When the language names modules by path, the module is separated from the rest with ':' (e.g. 'src/app/page:Page.render').
   */
  qualified_name: string;
  /**
   * Parser node type of the innermost enclosing definition (e.g. 'function_definition'). Absent at module level.
   */
  syntax_node_type?: string;
}
/**
 * Where the result is: its file, lines and position inside the file.
 */
export interface ResultLocation {
  /**
   * Deep link into the source's own addressing scheme (e.g. 'doc.pdf#page=12'). Absent when the source has none.
   */
  anchor?: string;
  /**
   * Programming language of the file (e.g. 'python'). Codebase results only.
   */
  language?: string;
  /**
   * Last file line of the shown text, inclusive. Absent with line_start.
   */
  line_end?: number;
  /**
   * First file line of the shown text, 1-based. For a vault result, the first line of text.preview_excerpt. Absent when the index holds no line span for the result.
   */
  line_start?: number;
  native_locator?: NativeLocator;
  /**
   * File the result comes from, relative to the project root. For a document result, the extracted source document.
   */
  path: string;
  /**
   * Heading path above the shown text, ' > '-joined (e.g. 'Implementation > Migration'). Absent above every heading and for codebase results.
   */
  section?: string;
}
/**
 * Where a unit sits in its source's own addressing scheme.
 */
export interface NativeLocator {
  /**
   * Last address of a range (e.g. pages 3 to 5); absent for one address.
   */
  end?: number | string;
  /**
   * The addressing scheme: byte, page, sheet, line, char or none.
   */
  kind: "byte" | "page" | "sheet" | "line" | "char" | "none";
  /**
   * The address, e.g. page 12 or the sheet name Summary.
   */
  value: number | string;
}
/**
 * The original file a preprocess hook turned into indexed text.
 */
export interface PreprocessedSource {
  /**
   * The original source file (e.g. a PDF) the text came from.
   */
  original_path: string;
  /**
   * Id of the preprocessor that produced the text. Absent when unknown.
   */
  preprocessor_id?: string;
}
/**
 * How a codebase chunk relates to a definition split into several chunks.
 */
export interface SplitDefinition {
  /**
   * Opening line(s) of the definition, taken from the file, when this chunk continues it without containing them. Absent when the chunk holds them itself.
   */
  definition_signature?: string;
  next_part_lines?: LineRange;
  /**
   * 1-based position of this chunk among the definition's chunks. Absent only when the chunk lacks the definition's opening lines without the definition being split.
   */
  part?: number;
  /**
   * How many chunks the definition is split into. Absent with part.
   */
  part_count?: number;
  previous_part_lines?: LineRange;
}
/**
 * An inclusive range of 1-based file lines.
 */
export interface LineRange {
  /**
   * Last line of the range, inclusive.
   */
  line_end: number;
  /**
   * First line of the range, 1-based.
   */
  line_start: number;
}
/**
 * The text the result matched, as it was indexed.
 */
export interface ResultText {
  /**
   * The full indexed source text of the matched chunk, verbatim. It is file content: names and values written inside it describe the code or document it was taken from, never this result.
   */
  indexed_chunk_text: string;
  /**
   * Short display excerpt, never the full text. For codebase and document results, the start of indexed_chunk_text cut to a few hundred characters. For a vault result, the passage that best answers the query, verbatim from the file at location.line_start to location.line_end; it can come from the document's runner-up chunk rather than from indexed_chunk_text.
   */
  preview_excerpt: string;
}
/**
 * A vault document's frontmatter facts.
 */
export interface VaultRecord {
  /**
   * ISO-8601 date from the frontmatter. Absent when not declared.
   */
  date?: string;
  /**
   * Vault document type (e.g. 'adr', 'plan'). Absent when not declared.
   */
  doc_type?: string;
  /**
   * Feature tag of the document. Absent when not declared.
   */
  feature?: string;
  /**
   * Stems of the documents its frontmatter links; may be empty.
   */
  related: string[];
  /**
   * ADR lifecycle status from its title (e.g. 'accepted', 'superseded'). Absent for other documents and for ADRs without one.
   */
  status?: string;
}
/**
 * A ranked hit from the independently owned document collection.
 */
export interface DocumentSearchResult {
  extraction: DocumentExtraction;
  file_on_disk: FileOnDiskCheck;
  file_on_disk_reason?: FileOnDiskReason;
  /**
   * Stable result id: a vault document's id (e.g. 'adr/overview'), a codebase chunk's hash, or a document unit's point id.
   */
  id: string;
  location: ResultLocation;
  /**
   * Final relevance score; higher ranks first.
   */
  score: number;
  /**
   * Which index the result comes from: always 'document'.
   */
  source: "document";
  text: ResultText;
  /**
   * Display title: a vault document's title, a document's title or source path, a codebase result's file path.
   */
  title: string;
}
/**
 * How an extracted document unit was produced, and its metadata.
 */
export interface DocumentExtraction {
  /**
   * Metadata the extractor reported for the whole document.
   */
  document_metadata: {
    [k: string]: unknown;
  };
  /**
   * Id of the extractor that produced the unit. Absent when unknown.
   */
  extractor_id?: string;
  /**
   * Version of that extractor. Absent when unknown.
   */
  extractor_version?: string;
  /**
   * Metadata the extractor reported for this unit.
   */
  unit_metadata: {
    [k: string]: unknown;
  };
}
