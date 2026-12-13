import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { fetchRepositories, type RepositoryRecord } from "../api/repositories";
import {
  executeSearch,
  type SearchExecutionResult,
  type SearchSourceType,
} from "../api/search";
import { ALL_REPOSITORIES_VALUE } from "../components/RepositoryFilterMenu";
import { MAX_RESULTS_VALUES, SearchPrompt } from "../components/SearchPrompt";
import { SearchResults } from "../components/SearchResults";
import { usePersistedState } from "../use-persisted-state";

const isString = (value: unknown): value is string => typeof value === "string";

const isSearchSourceType = (value: unknown): value is SearchSourceType =>
  value === "combined" ||
  value === "code" ||
  value === "vault" ||
  value === "document";

const VALID_MAX_RESULTS = new Set<number>(MAX_RESULTS_VALUES);

const isMaxResults = (value: unknown): value is number =>
  typeof value === "number" && VALID_MAX_RESULTS.has(value);

export function SearchPage() {
  const [query, setQuery] = usePersistedState<string>(
    "search-query",
    "",
    isString,
  );
  const [repository, setRepository] = usePersistedState<string>(
    "search-repository",
    ALL_REPOSITORIES_VALUE,
    isString,
  );
  const [documentType, setDocumentType] = usePersistedState<SearchSourceType>(
    "search-document-type",
    "combined",
    isSearchSourceType,
  );
  const [maxResults, setMaxResults] = usePersistedState<number>(
    "search-max-results",
    10,
    isMaxResults,
  );
  const [repositories, setRepositories] = useState<RepositoryRecord[]>([]);
  const [repoLoading, setRepoLoading] = useState(true);
  const [repoError, setRepoError] = useState<string | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  const [searching, setSearching] = useState(false);
  const [searchResult, setSearchResult] =
    useState<SearchExecutionResult | null>(null);
  const searchAbortRef = useRef<AbortController | null>(null);

  const reloadRepositories = useCallback(() => {
    setRepoLoading(true);
    setRepoError(null);
    setReloadTick((prev) => prev + 1);
  }, []);

  useEffect(() => {
    const controller = new AbortController();

    fetchRepositories(controller.signal)
      .then((rows) => {
        if (!controller.signal.aborted) {
          setRepositories(rows);
          setRepoLoading(false);
        }
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        const message =
          err instanceof Error
            ? err.message
            : "Unable to load repositories from local service.";
        setRepoError(message);
        setRepoLoading(false);
        toast.error("Unable to load repositories", {
          description: message,
          duration: 7000,
        });
      });

    return () => controller.abort();
  }, [reloadTick]);

  useEffect(() => {
    const onHashChange = () => {
      if (window.location.hash.startsWith("#capability=")) {
        reloadRepositories();
      }
    };
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, [reloadRepositories]);

  useEffect(() => {
    return () => searchAbortRef.current?.abort();
  }, []);

  const handleQueryChange = useCallback(
    (next: string) => {
      setQuery(next);
      if (!next.trim()) {
        searchAbortRef.current?.abort();
        setSearching(false);
        setSearchResult(null);
      }
    },
    [setQuery],
  );

  const handleSearch = useCallback(
    (submittedQuery: string) => {
      if (!submittedQuery) return;
      searchAbortRef.current?.abort();
      const controller = new AbortController();
      searchAbortRef.current = controller;

      setSearching(true);

      executeSearch({
        query: submittedQuery,
        type: documentType,
        selectedRoot: repository,
        repositories,
        topK: maxResults,
        signal: controller.signal,
      })
        .then((outcome) => {
          if (controller.signal.aborted) return;
          setSearchResult(outcome);
          setSearching(false);
          if (outcome.warnings.length > 0) {
            toast.warning("Some repositories could not be searched", {
              description: outcome.warnings.join(" · "),
              duration: 6000,
            });
          }
        })
        .catch((err: unknown) => {
          if (controller.signal.aborted) return;
          const message =
            err instanceof Error ? err.message : "Search request failed.";
          setSearching(false);
          toast.error("Search failed", {
            description: message,
            duration: 7000,
          });
        });
    },
    [documentType, maxResults, repository, repositories],
  );

  const hasResultsArea = searching || searchResult !== null;

  return (
    <div className={`search-page${hasResultsArea ? " has-results" : ""}`}>
      <SearchPrompt
        query={query}
        onQueryChange={handleQueryChange}
        repository={repository}
        repositories={repositories}
        repositoriesLoading={repoLoading}
        repositoriesError={repoError}
        onRetryRepositories={reloadRepositories}
        onRepositoryChange={setRepository}
        documentType={documentType}
        onDocumentTypeChange={(value) =>
          setDocumentType(value as SearchSourceType)
        }
        maxResults={maxResults}
        onMaxResultsChange={setMaxResults}
        onSubmit={handleSearch}
        searching={searching}
      />

      <SearchResults
        loading={searching}
        result={searchResult}
        showProjectBadge={repository === ALL_REPOSITORIES_VALUE}
      />
    </div>
  );
}
