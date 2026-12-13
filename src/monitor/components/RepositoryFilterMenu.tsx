import {
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from "react";
import { ArrowsClockwise, CaretDown, Check, X } from "@phosphor-icons/react";
import {
  filterRepositoryGroups,
  groupRepositories,
  pathBasename,
  type RepositoryRecord,
} from "../api/repositories";
import { Button } from "./Button";
import { STATUS_ICONS, WORKSPACE_ICONS } from "./iconography";
import { Modal } from "./Modal";
import { Text } from "./Text";

export const ALL_REPOSITORIES_VALUE = "all";

export interface RepositoryFilterMenuProps {
  value: string;
  repositories: ReadonlyArray<RepositoryRecord>;
  onChange: (root: string) => void;
  loading?: boolean;
  error?: string | null;
  onRetry?: () => void;
}

export function RepositoryFilterMenu({
  value,
  repositories,
  onChange,
  loading = false,
  error = null,
  onRetry,
}: RepositoryFilterMenuProps) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const searchInputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const idPrefix = useId();

  const groups = useMemo(() => groupRepositories(repositories), [repositories]);
  const filteredGroups = useMemo(
    () => filterRepositoryGroups(groups, search),
    [groups, search],
  );

  const selectedRecord = useMemo(
    () => repositories.find((row) => row.root === value) ?? null,
    [value, repositories],
  );

  const selectedLabel = useMemo(() => {
    if (value === ALL_REPOSITORIES_VALUE) return "All repositories";
    if (!selectedRecord) return pathBasename(value);
    if (selectedRecord.is_worktree && selectedRecord.repository_root) {
      return `${pathBasename(selectedRecord.repository_root)} / ${pathBasename(selectedRecord.root)}`;
    }
    return pathBasename(selectedRecord.root);
  }, [value, selectedRecord]);

  const TriggerIcon =
    value === ALL_REPOSITORIES_VALUE
      ? WORKSPACE_ICONS.allRepositories
      : selectedRecord?.is_worktree
        ? WORKSPACE_ICONS.worktree
        : WORKSPACE_ICONS.project;
  const AllReposIcon = WORKSPACE_ICONS.allRepositories;
  const ProjectIcon = WORKSPACE_ICONS.project;
  const WorktreeIcon = WORKSPACE_ICONS.worktree;
  const SearchIcon = STATUS_ICONS.search;

  useEffect(() => {
    if (open) {
      searchInputRef.current?.focus();
    }
  }, [open]);

  const closeModal = () => {
    setOpen(false);
    setSearch("");
  };

  const selectRoot = (root: string) => {
    onChange(root);
    closeModal();
  };

  const getOptionButtons = (): HTMLButtonElement[] => {
    if (!listRef.current) return [];
    return Array.from(
      listRef.current.querySelectorAll<HTMLButtonElement>('[role="option"]'),
    );
  };

  const handleSearchKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown") {
      const options = getOptionButtons();
      if (options.length > 0) {
        event.preventDefault();
        options[0].focus();
      }
    }
  };

  const handleListKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const options = getOptionButtons();
    if (options.length === 0) return;

    const currentIndex = options.findIndex(
      (item) => item === document.activeElement,
    );

    if (event.key === "ArrowDown") {
      event.preventDefault();
      options[(currentIndex + 1 + options.length) % options.length].focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (currentIndex <= 0) {
        searchInputRef.current?.focus();
      } else {
        options[currentIndex - 1].focus();
      }
    } else if (event.key === "Home") {
      event.preventDefault();
      options[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      options[options.length - 1].focus();
    }
  };

  const visibleCount = useMemo(
    () =>
      filteredGroups.reduce(
        (sum, group) => sum + (group.primary ? 1 : 0) + group.worktrees.length,
        0,
      ),
    [filteredGroups],
  );

  return (
    <div className="repo-menu">
      <Button
        variant="secondary"
        size="md"
        leadingIcon={TriggerIcon}
        trailingIcon={CaretDown}
        className="repo-menu-trigger"
        aria-label={`Repository filter: ${selectedLabel}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
      >
        <span className="repo-menu-trigger-value">{selectedLabel}</span>
      </Button>

      <Modal
        open={open}
        onClose={closeModal}
        title="Repository & worktree"
        description="Scope search to a single project or linked worktree, or search all roots."
        size="md"
      >
        <div className="repo-menu-search">
          <SearchIcon
            size="1rem"
            weight="regular"
            className="repo-menu-search-icon"
            aria-hidden="true"
          />
          <input
            ref={searchInputRef}
            type="text"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            onKeyDown={handleSearchKeyDown}
            placeholder="Filter projects or worktrees…"
            aria-label="Filter projects or worktrees"
            className="repo-menu-search-input"
          />
          {search ? (
            <Button
              variant="ghost"
              size="sm"
              iconOnly
              leadingIcon={X}
              aria-label="Clear filter"
              onClick={() => {
                setSearch("");
                searchInputRef.current?.focus();
              }}
            />
          ) : null}
        </div>

        <span className="sr-only" role="status" aria-live="polite">
          {search.trim()
            ? visibleCount === 0
              ? "No matching projects or worktrees."
              : `${visibleCount} matching ${visibleCount === 1 ? "repository" : "repositories"}.`
            : ""}
        </span>

        <div
          ref={listRef}
          className="repo-menu-list"
          role="listbox"
          aria-label="Projects"
          onKeyDown={handleListKeyDown}
        >
          <Button
            variant="ghost"
            size="md"
            fullWidth
            active={value === ALL_REPOSITORIES_VALUE}
            role="option"
            aria-selected={value === ALL_REPOSITORIES_VALUE}
            className="repo-menu-option"
            onClick={() => selectRoot(ALL_REPOSITORIES_VALUE)}
          >
            <span className="repo-menu-option-main">
              <AllReposIcon size="1rem" weight="regular" aria-hidden="true" />
              <span className="repo-menu-option-label">All repositories</span>
            </span>
            {value === ALL_REPOSITORIES_VALUE ? (
              <Check size="0.875rem" weight="bold" aria-hidden="true" />
            ) : null}
          </Button>

          {loading ? (
            <div className="repo-menu-state">
              <Text variant="body-sm" tone="muted">
                Loading repositories…
              </Text>
            </div>
          ) : error ? (
            <div className="repo-menu-state">
              <Text variant="body-sm" tone="secondary">
                {error}
              </Text>
              {onRetry ? (
                <Button
                  variant="secondary"
                  size="sm"
                  leadingIcon={ArrowsClockwise}
                  onClick={onRetry}
                >
                  Retry
                </Button>
              ) : null}
            </div>
          ) : filteredGroups.length === 0 ? (
            <div className="repo-menu-state">
              <Text variant="body-sm" tone="muted">
                {repositories.length === 0
                  ? "No repositories indexed yet."
                  : "No matching projects or worktrees."}
              </Text>
            </div>
          ) : (
            filteredGroups.map((group, groupIndex) => {
              const primaryRoot = group.primary?.root ?? group.repositoryRoot;
              const isPrimarySelected = value === primaryRoot;
              const groupHeadingId = `${idPrefix}-group-${groupIndex}`;

              return (
                <div
                  key={group.id}
                  role="group"
                  aria-labelledby={groupHeadingId}
                  className="repo-menu-group"
                >
                  <div className="repo-menu-group-header">
                    <Text
                      as="span"
                      id={groupHeadingId}
                      variant="label"
                      tone="muted"
                      truncate
                      className="repo-menu-group-title"
                    >
                      {group.name}
                    </Text>
                    {group.worktrees.length > 0 ? (
                      <Text
                        as="span"
                        variant="caption"
                        tone="muted"
                        className="repo-menu-group-count"
                      >
                        {group.worktrees.length}{" "}
                        {group.worktrees.length === 1
                          ? "worktree"
                          : "worktrees"}
                      </Text>
                    ) : null}
                  </div>

                  {group.primary ? (
                    <Button
                      variant="ghost"
                      size="md"
                      fullWidth
                      active={isPrimarySelected}
                      role="option"
                      aria-selected={isPrimarySelected}
                      className="repo-menu-option"
                      onClick={() => selectRoot(group.primary!.root)}
                    >
                      <span className="repo-menu-option-main">
                        <ProjectIcon
                          size="1rem"
                          weight={isPrimarySelected ? "fill" : "regular"}
                          aria-hidden="true"
                        />
                        <span className="repo-menu-option-text">
                          <span className="repo-menu-option-label">
                            {group.name}
                          </span>
                          <span className="repo-menu-option-path">
                            {group.primary.root}
                          </span>
                        </span>
                      </span>
                      <span className="repo-menu-option-meta">
                        {group.primary.watching ? (
                          <>
                            <span
                              className="repo-menu-status-dot"
                              title="Watching"
                              aria-hidden="true"
                            />
                            <span className="sr-only">Watching</span>
                          </>
                        ) : null}
                        {isPrimarySelected ? (
                          <Check
                            size="0.875rem"
                            weight="bold"
                            aria-hidden="true"
                          />
                        ) : null}
                      </span>
                    </Button>
                  ) : null}

                  {group.worktrees.map((wt) => {
                    const isSelected = value === wt.root;
                    const leaf = pathBasename(wt.root);
                    return (
                      <Button
                        key={wt.root}
                        variant="ghost"
                        size="md"
                        fullWidth
                        active={isSelected}
                        role="option"
                        aria-selected={isSelected}
                        className="repo-menu-option repo-menu-option--worktree"
                        onClick={() => selectRoot(wt.root)}
                      >
                        <span className="repo-menu-option-main">
                          <WorktreeIcon
                            size="0.9375rem"
                            weight={isSelected ? "bold" : "regular"}
                            aria-hidden="true"
                          />
                          <span className="repo-menu-option-text">
                            <span className="repo-menu-option-label">
                              {leaf}
                            </span>
                            <span className="repo-menu-option-path">
                              {wt.root}
                            </span>
                          </span>
                        </span>
                        <span className="repo-menu-option-meta">
                          {wt.watching ? (
                            <>
                              <span
                                className="repo-menu-status-dot"
                                title="Watching"
                                aria-hidden="true"
                              />
                              <span className="sr-only">Watching</span>
                            </>
                          ) : null}
                          {isSelected ? (
                            <Check
                              size="0.875rem"
                              weight="bold"
                              aria-hidden="true"
                            />
                          ) : null}
                        </span>
                      </Button>
                    );
                  })}
                </div>
              );
            })
          )}
        </div>
      </Modal>
    </div>
  );
}
