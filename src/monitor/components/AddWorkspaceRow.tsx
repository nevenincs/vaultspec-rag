import { useId, useState, type FormEvent } from "react";
import { FolderOpen, FolderPlus } from "@phosphor-icons/react";
import type { DirectoryBrowseResult } from "../api/repositories";
import { Button } from "./Button";
import { STATUS_ICONS } from "./iconography";
import { Text } from "./Text";
import { TextInput } from "./TextInput";
import { WorkspaceFolderPickerModal } from "./WorkspaceFolderPickerModal";

export interface AddWorkspaceRowProps {
  existingRoots: ReadonlyArray<string>;
  submitting?: boolean;
  error?: string | null;
  onClearError?: () => void;
  onAdd: (path: string) => Promise<boolean> | boolean;
  onBrowse?: (path?: string) => Promise<DirectoryBrowseResult>;
}

export function AddWorkspaceRow({
  existingRoots,
  submitting = false,
  error = null,
  onClearError,
  onAdd,
  onBrowse,
}: AddWorkspaceRowProps) {
  const [pathInput, setPathInput] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const inputId = useId();
  const helpId = useId();
  const ErrorIcon = STATUS_ICONS.error;

  const submitPath = async (target: string) => {
    const trimmed = target.trim();
    if (!trimmed) return;
    const added = await onAdd(trimmed);
    if (added) {
      setPathInput("");
      setPickerOpen(false);
    }
  };

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    void submitPath(pathInput);
  };

  return (
    <section className="status-card" aria-label="Add project or worktree">
      <div className="add-workspace-header">
        <Text as="h2" variant="heading-sm" weight="semibold">
          Add project or worktree
        </Text>
        <Text id={helpId} variant="caption" tone="muted">
          Choose a Vaultspec-initialized folder (contains a .vault folder).
        </Text>
      </div>

      <form className="add-workspace-row" onSubmit={handleSubmit}>
        <TextInput
          id={inputId}
          size="md"
          monospace
          value={pathInput}
          onChange={(event) => {
            setPathInput(event.target.value);
            if (error) onClearError?.();
          }}
          onClear={() => {
            setPathInput("");
            onClearError?.();
          }}
          clearLabel="Clear path"
          placeholder="Paste folder path or browse…"
          aria-label="Project or worktree folder path"
          aria-describedby={helpId}
          containerClassName="add-workspace-input-field"
        />

        <div className="add-workspace-buttons">
          <Button
            variant="secondary"
            size="md"
            leadingIcon={FolderOpen}
            disabled={submitting}
            onClick={() => setPickerOpen(true)}
          >
            Browse…
          </Button>
          <Button
            type="submit"
            variant="primary"
            size="md"
            leadingIcon={FolderPlus}
            disabled={submitting || !pathInput.trim()}
          >
            {submitting ? "Adding…" : "Add"}
          </Button>
        </div>
      </form>

      {error ? (
        <div className="add-workspace-error" role="alert">
          <ErrorIcon size="1rem" weight="fill" aria-hidden="true" />
          <span>{error}</span>
        </div>
      ) : null}

      <WorkspaceFolderPickerModal
        open={pickerOpen}
        initialPath={pathInput}
        existingRoots={existingRoots}
        submitting={submitting}
        onClose={() => setPickerOpen(false)}
        onBrowse={onBrowse}
        onSelect={(selectedPath) => {
          setPathInput(selectedPath);
          void submitPath(selectedPath);
        }}
      />
    </section>
  );
}
