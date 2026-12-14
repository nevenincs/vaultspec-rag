import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ClipboardEvent,
  type KeyboardEvent,
} from "react";
import { ArrowUp, FolderSimple, Plus } from "@phosphor-icons/react";
import {
  browseDirectories,
  normalizeRootKey,
  pathBasename,
  type DirectoryBrowseResult,
  type DirectoryEntry,
} from "../api/repositories";
import { Button } from "./Button";
import { STATUS_ICONS, WORKSPACE_ICONS } from "./iconography";
import { Modal } from "./Modal";
import { Text } from "./Text";
import { TextInput } from "./TextInput";

export interface WorkspaceFolderPickerModalProps {
  open: boolean;
  initialPath?: string;
  existingRoots: ReadonlyArray<string>;
  submitting?: boolean;
  onClose: () => void;
  onSelect: (path: string) => void;
  onBrowse?: (path?: string) => Promise<DirectoryBrowseResult>;
}

function cleanPastedPath(raw: string): string {
  return raw.trim().replace(/^["']+|["']+$/g, "");
}

function looksLikePath(value: string): boolean {
  const trimmed = cleanPastedPath(value);
  return (
    trimmed.includes("\\") ||
    trimmed.includes("/") ||
    /^[a-zA-Z]:/.test(trimmed) ||
    trimmed.startsWith("~")
  );
}

function splitPathForAutocomplete(raw: string): {
  parentDir: string | null;
  prefix: string;
  isExactDirIntent: boolean;
} {
  const cleaned = cleanPastedPath(raw);
  if (!cleaned) {
    return { parentDir: null, prefix: "", isExactDirIntent: false };
  }
  if (/^[a-zA-Z]:$/.test(cleaned)) {
    return { parentDir: `${cleaned}\\`, prefix: "", isExactDirIntent: true };
  }
  if (/^[a-zA-Z]:[\\/]$/.test(cleaned) || cleaned === "/") {
    return { parentDir: cleaned, prefix: "", isExactDirIntent: true };
  }
  if (cleaned.endsWith("\\") || cleaned.endsWith("/")) {
    return { parentDir: cleaned, prefix: "", isExactDirIntent: true };
  }
  const sepIndex = Math.max(
    cleaned.lastIndexOf("\\"),
    cleaned.lastIndexOf("/"),
  );
  if (sepIndex < 0) {
    return { parentDir: null, prefix: cleaned, isExactDirIntent: false };
  }
  const rawParent = cleaned.slice(0, sepIndex);
  const parentDir = /^[a-zA-Z]:$/.test(rawParent)
    ? `${rawParent}\\`
    : rawParent || "/";
  return {
    parentDir,
    prefix: cleaned.slice(sepIndex + 1),
    isExactDirIntent: false,
  };
}

function buildBreadcrumbs(
  currentPath: string,
): Array<{ label: string; path: string }> {
  if (!currentPath) return [];
  const winDrive = /^[a-zA-Z]:[\\/]/.exec(currentPath);
  if (winDrive) {
    const root = `${currentPath[0]}:\\`;
    const rest = currentPath
      .slice(root.length)
      .split(/[\\/]+/)
      .filter(Boolean);
    const crumbs: Array<{ label: string; path: string }> = [
      { label: root, path: root },
    ];
    let acc = root;
    for (const part of rest) {
      acc = acc.endsWith("\\") ? `${acc}${part}` : `${acc}\\${part}`;
      crumbs.push({ label: part, path: acc });
    }
    return crumbs;
  }

  const parts = currentPath.split("/").filter(Boolean);
  const crumbs: Array<{ label: string; path: string }> = [
    { label: "/", path: "/" },
  ];
  let acc = "";
  for (const part of parts) {
    acc = `${acc}/${part}`;
    crumbs.push({ label: part, path: acc });
  }
  return crumbs;
}

export function WorkspaceFolderPickerModal({
  open,
  initialPath,
  existingRoots,
  submitting = false,
  onClose,
  onSelect,
  onBrowse = browseDirectories,
}: WorkspaceFolderPickerModalProps) {
  const [listing, setListing] = useState<DirectoryBrowseResult | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pathInput, setPathInput] = useState("");
  const [leafFilter, setLeafFilter] = useState("");
  const pathInputRef = useRef<HTMLInputElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const requestSeqRef = useRef(0);

  const existingKeys = useMemo(
    () => new Set(existingRoots.map((root) => normalizeRootKey(root))),
    [existingRoots],
  );

  const navigateTo = useCallback(
    async (
      targetPath?: string,
      options?: { syncInput?: boolean; nextLeafFilter?: string },
    ) => {
      const seq = ++requestSeqRef.current;
      const syncInput = options?.syncInput ?? true;
      setLoading(true);
      setError(null);
      try {
        const result = await onBrowse(targetPath);
        if (seq !== requestSeqRef.current) return;
        setListing(result);
        setLeafFilter(options?.nextLeafFilter ?? "");
        if (syncInput) {
          setPathInput(result.current_path);
        }
      } catch (err: unknown) {
        if (seq !== requestSeqRef.current) return;
        const message =
          err instanceof Error ? err.message : "Could not open folder.";
        setError(message);
      } finally {
        if (seq === requestSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [onBrowse],
  );

  useEffect(() => {
    if (!open) return;
    let active = true;
    const seq = ++requestSeqRef.current;
    const cleanedInitial = cleanPastedPath(initialPath ?? "");

    const openInitial = async () => {
      try {
        const result = await onBrowse(cleanedInitial || undefined);
        if (!active || seq !== requestSeqRef.current) return;
        setListing(result);
        setPathInput(result.current_path);
        setLeafFilter("");
        setError(null);
      } catch (err: unknown) {
        if (!active || seq !== requestSeqRef.current) return;
        const split = splitPathForAutocomplete(cleanedInitial);
        if (split.parentDir) {
          try {
            const parentResult = await onBrowse(split.parentDir);
            if (!active || seq !== requestSeqRef.current) return;
            setListing(parentResult);
            setPathInput(cleanedInitial);
            setLeafFilter(split.prefix);
            setError(null);
            return;
          } catch {
            // Fall back to default directory if parent also fails.
          }
        }
        try {
          const fallbackResult = await onBrowse(undefined);
          if (!active || seq !== requestSeqRef.current) return;
          setListing(fallbackResult);
          setPathInput(cleanedInitial || fallbackResult.current_path);
          setLeafFilter("");
          setError(
            cleanedInitial
              ? err instanceof Error
                ? err.message
                : "Could not open folder."
              : null,
          );
        } catch (fallbackErr: unknown) {
          if (!active || seq !== requestSeqRef.current) return;
          setError(
            fallbackErr instanceof Error
              ? fallbackErr.message
              : "Could not open folder.",
          );
        }
      }
    };

    void openInitial();
    const frame = window.requestAnimationFrame(() => {
      pathInputRef.current?.focus();
    });

    return () => {
      active = false;
      window.cancelAnimationFrame(frame);
    };
  }, [open, initialPath, onBrowse]);

  // Debounce directory loading while typing a path with separators.
  useEffect(() => {
    if (!open) return;
    const cleaned = cleanPastedPath(pathInput);
    if (!cleaned || !looksLikePath(cleaned)) return;

    const { parentDir, prefix, isExactDirIntent } =
      splitPathForAutocomplete(cleaned);
    if (!parentDir) return;

    const currentNorm = listing ? normalizeRootKey(listing.current_path) : "";
    const targetNorm = normalizeRootKey(parentDir);
    if (currentNorm === targetNorm) return;

    const timer = window.setTimeout(() => {
      void navigateTo(parentDir, {
        syncInput: isExactDirIntent,
        nextLeafFilter: isExactDirIntent ? "" : prefix,
      });
    }, 180);

    return () => window.clearTimeout(timer);
  }, [open, pathInput, listing, navigateTo]);

  const handleClose = () => {
    requestSeqRef.current += 1;
    setPathInput("");
    setLeafFilter("");
    setError(null);
    setListing(null);
    onClose();
  };

  const filteredEntries = useMemo<DirectoryEntry[]>(() => {
    if (!listing) return [];
    const needle = leafFilter.trim().toLowerCase();
    if (!needle) return listing.entries;

    const startsWith: DirectoryEntry[] = [];
    const contains: DirectoryEntry[] = [];
    for (const entry of listing.entries) {
      const lower = entry.name.toLowerCase();
      if (lower.startsWith(needle)) {
        startsWith.push(entry);
      } else if (lower.includes(needle)) {
        contains.push(entry);
      }
    }
    return [...startsWith, ...contains];
  }, [listing, leafFilter]);

  const autocompleteMatch =
    leafFilter.trim().length > 0 && filteredEntries.length > 0
      ? filteredEntries[0]
      : null;

  const breadcrumbs = useMemo(
    () => (listing ? buildBreadcrumbs(listing.current_path) : []),
    [listing],
  );

  const handlePathChange = (rawNext: string) => {
    const cleaned = cleanPastedPath(rawNext);
    setPathInput(cleaned);
    setError(null);

    if (!cleaned) {
      setLeafFilter("");
      return;
    }

    if (looksLikePath(cleaned)) {
      const { parentDir, prefix, isExactDirIntent } =
        splitPathForAutocomplete(cleaned);
      if (
        listing &&
        parentDir &&
        normalizeRootKey(listing.current_path) === normalizeRootKey(parentDir)
      ) {
        setLeafFilter(isExactDirIntent ? "" : prefix);
      } else if (!isExactDirIntent) {
        setLeafFilter(prefix);
      }
    } else {
      setLeafFilter(cleaned);
    }
  };

  const handlePathPaste = (event: ClipboardEvent<HTMLInputElement>) => {
    const pasted = cleanPastedPath(event.clipboardData.getData("text"));
    if (!pasted || !looksLikePath(pasted)) return;

    event.preventDefault();
    setPathInput(pasted);
    setError(null);
    void navigateTo(pasted, { syncInput: true, nextLeafFilter: "" }).catch(
      () => {},
    );
  };

  const handlePathKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "Tab" && autocompleteMatch) {
      event.preventDefault();
      void navigateTo(autocompleteMatch.path, {
        syncInput: true,
        nextLeafFilter: "",
      });
      return;
    }

    if (event.key === "ArrowDown") {
      const firstNav = listRef.current?.querySelector<HTMLButtonElement>(
        ".folder-picker-item-nav",
      );
      if (firstNav) {
        event.preventDefault();
        firstNav.focus();
      }
      return;
    }

    if (event.key === "Enter") {
      event.preventDefault();
      const cleaned = cleanPastedPath(pathInput);
      if (!cleaned) return;

      if (autocompleteMatch) {
        void navigateTo(autocompleteMatch.path, {
          syncInput: true,
          nextLeafFilter: "",
        });
        return;
      }

      if (
        listing &&
        normalizeRootKey(cleaned) === normalizeRootKey(listing.current_path)
      ) {
        if (canAddCurrent) {
          onSelect(listing.current_path);
        }
        return;
      }

      if (looksLikePath(cleaned)) {
        void navigateTo(cleaned, { syncInput: true, nextLeafFilter: "" });
      }
    }
  };

  const handleListKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const items = Array.from(
      listRef.current?.querySelectorAll<HTMLButtonElement>(
        ".folder-picker-item-nav",
      ) ?? [],
    );
    if (items.length === 0) return;

    const currentIndex = items.findIndex(
      (item) => item === document.activeElement,
    );
    if (event.key === "ArrowDown") {
      event.preventDefault();
      items[(currentIndex + 1 + items.length) % items.length].focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      if (currentIndex <= 0) {
        pathInputRef.current?.focus();
      } else {
        items[currentIndex - 1].focus();
      }
    } else if (event.key === "Home") {
      event.preventDefault();
      items[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      items[items.length - 1].focus();
    }
  };

  const currentAlreadyAdded =
    listing !== null &&
    existingKeys.has(normalizeRootKey(listing.current_path));
  const canAddCurrent =
    listing !== null &&
    listing.current_has_vault &&
    !currentAlreadyAdded &&
    !submitting;

  const trimmedPath = cleanPastedPath(pathInput);
  const canNavigateEntered =
    looksLikePath(trimmedPath) &&
    (!listing ||
      normalizeRootKey(trimmedPath) !== normalizeRootKey(listing.current_path));

  const ProjectIcon = WORKSPACE_ICONS.project;
  const WorktreeIcon = WORKSPACE_ICONS.worktree;
  const FolderIcon = STATUS_ICONS.search;

  const showLoading = loading && listing === null && error === null;

  return (
    <Modal
      open={open}
      onClose={handleClose}
      title="Choose a Vaultspec folder"
      description="Type or paste a path, or browse folders containing a .vault directory."
      size="md"
    >
      {listing &&
      (listing.drives.length > 1 || listing.shortcuts.length > 0) ? (
        <div className="folder-picker-shortcuts" aria-label="Quick locations">
          {listing.drives.map((drive) => (
            <Button
              key={drive}
              variant="secondary"
              size="sm"
              active={
                listing.current_path.toLowerCase() === drive.toLowerCase()
              }
              onClick={() => void navigateTo(drive)}
            >
              {drive}
            </Button>
          ))}
          {listing.shortcuts.map((shortcut) => (
            <Button
              key={shortcut}
              variant="ghost"
              size="sm"
              active={
                normalizeRootKey(listing.current_path) ===
                normalizeRootKey(shortcut)
              }
              onClick={() => void navigateTo(shortcut)}
            >
              {pathBasename(shortcut) || shortcut}
            </Button>
          ))}
        </div>
      ) : null}

      <div className="folder-picker-path-bar">
        <Button
          variant="secondary"
          size="md"
          iconOnly
          leadingIcon={ArrowUp}
          aria-label="Open parent folder"
          disabled={loading || !listing?.parent_path}
          onClick={() => {
            if (listing?.parent_path) {
              void navigateTo(listing.parent_path);
            }
          }}
        />
        <TextInput
          ref={pathInputRef}
          size="md"
          monospace
          leadingIcon={FolderIcon}
          value={pathInput}
          onChange={(event) => handlePathChange(event.target.value)}
          onPaste={handlePathPaste}
          onKeyDown={handlePathKeyDown}
          onClear={() => {
            setPathInput("");
            setLeafFilter("");
            setError(null);
            pathInputRef.current?.focus();
          }}
          clearLabel="Clear path"
          placeholder="Type, paste, or filter path…"
          aria-label="Folder path or filter"
          containerClassName="folder-picker-path-input"
        />
        {canNavigateEntered ? (
          <Button
            variant="secondary"
            size="md"
            disabled={loading}
            onClick={() =>
              void navigateTo(trimmedPath, {
                syncInput: true,
                nextLeafFilter: "",
              })
            }
          >
            Open
          </Button>
        ) : null}
      </div>

      {breadcrumbs.length > 1 ? (
        <nav className="folder-picker-breadcrumbs" aria-label="Path segments">
          {breadcrumbs.map((crumb, index) => {
            const isLast = index === breadcrumbs.length - 1;
            return (
              <span key={crumb.path} className="folder-picker-crumb">
                {index > 0 ? (
                  <span className="folder-picker-crumb-sep" aria-hidden="true">
                    /
                  </span>
                ) : null}
                <button
                  type="button"
                  className={`folder-picker-crumb-btn${isLast ? " is-current" : ""}`}
                  disabled={isLast}
                  onClick={() => void navigateTo(crumb.path)}
                >
                  {crumb.label}
                </button>
              </span>
            );
          })}
        </nav>
      ) : null}

      {error ? (
        <div className="add-workspace-error" role="alert">
          <Text variant="caption" tone="danger">
            {error}
          </Text>
        </div>
      ) : null}

      <div
        ref={listRef}
        className="folder-picker-list"
        role="list"
        aria-label="Subfolders"
        onKeyDown={handleListKeyDown}
      >
        {showLoading ? (
          <div className="repo-menu-state">
            <Text variant="body-sm" tone="muted">
              Loading folders…
            </Text>
          </div>
        ) : filteredEntries.length === 0 ? (
          <div className="repo-menu-state">
            <Text variant="body-sm" tone="muted">
              {listing?.entries.length === 0
                ? "No subfolders in this directory."
                : "No matching folders."}
            </Text>
          </div>
        ) : (
          filteredEntries.map((entry) => {
            const alreadyAdded = existingKeys.has(normalizeRootKey(entry.path));
            const isAutocompleteTarget = autocompleteMatch?.path === entry.path;
            const Icon = entry.has_vault
              ? entry.is_worktree
                ? WorktreeIcon
                : ProjectIcon
              : FolderSimple;

            return (
              <div
                key={entry.path}
                className={`folder-picker-item${isAutocompleteTarget ? " is-match" : ""}`}
                role="listitem"
              >
                <button
                  type="button"
                  className="folder-picker-item-nav"
                  onClick={() => void navigateTo(entry.path)}
                >
                  <Icon
                    size="1rem"
                    weight={entry.has_vault ? "fill" : "regular"}
                    className={
                      entry.has_vault
                        ? "folder-picker-item-icon--ready"
                        : "folder-picker-item-icon"
                    }
                    aria-hidden="true"
                  />
                  <span className="folder-picker-item-name">{entry.name}</span>
                </button>

                <div className="folder-picker-item-meta">
                  {isAutocompleteTarget ? (
                    <span className="folder-picker-kbd">Tab</span>
                  ) : null}
                  {alreadyAdded ? (
                    <span className="folder-picker-badge folder-picker-badge--added">
                      Added
                    </span>
                  ) : entry.has_vault ? (
                    <>
                      <span className="folder-picker-badge folder-picker-badge--ready">
                        {entry.is_worktree ? "Worktree" : "Project"}
                      </span>
                      <Button
                        variant="primary"
                        size="sm"
                        leadingIcon={Plus}
                        disabled={submitting}
                        onClick={() => onSelect(entry.path)}
                      >
                        Add
                      </Button>
                    </>
                  ) : null}
                </div>
              </div>
            );
          })
        )}
      </div>

      <div className="folder-picker-footer">
        <div className="folder-picker-footer-status">
          <span
            className={`status-dot status-dot--${
              listing?.current_has_vault ? "ok" : "muted"
            }`}
            aria-hidden="true"
          />
          <Text variant="caption" tone="secondary">
            {currentAlreadyAdded
              ? "This folder is already added."
              : listing?.current_has_vault
                ? `Ready to add: ${pathBasename(listing.current_path)}`
                : "Select a folder with a .vault directory."}
          </Text>
        </div>

        <Button
          variant="primary"
          size="md"
          disabled={!canAddCurrent}
          onClick={() => {
            if (listing && canAddCurrent) {
              onSelect(listing.current_path);
            }
          }}
        >
          {submitting ? "Adding…" : "Add current folder"}
        </Button>
      </div>
    </Modal>
  );
}
