import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { STATUS_ICONS } from "./iconography";
import { TextInput } from "./TextInput";

function TextInputPreview() {
  const [search, setSearch] = useState("vaultspec");
  const [path, setPath] = useState("X:\\code\\workspaces\\main\\frontend");

  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: "var(--space-4)",
        width: "var(--popover-width-md)",
        padding: "var(--space-6)",
      }}
    >
      <TextInput
        value={search}
        leadingIcon={STATUS_ICONS.search}
        placeholder="Search…"
        aria-label="Search example"
        onChange={(event) => setSearch(event.target.value)}
        onClear={() => setSearch("")}
      />
      <TextInput
        value={path}
        monospace
        placeholder="Paste folder path…"
        aria-label="Path example"
        onChange={(event) => setPath(event.target.value)}
        onClear={() => setPath("")}
      />
    </div>
  );
}

const meta: Meta<typeof TextInputPreview> = {
  title: "Primitives/TextInput",
  component: TextInputPreview,
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
