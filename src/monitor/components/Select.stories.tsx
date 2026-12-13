import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { FolderSimple } from "@phosphor-icons/react";
import { Select, type SelectOption } from "./Select";

const REPOS: ReadonlyArray<SelectOption> = [
  { value: "all", label: "All repositories", description: "Search all roots" },
  {
    value: "vaultspec-rag",
    label: "vaultspec-rag",
    description: "Main workspace",
  },
  { value: "vaultspec-core", label: "vaultspec-core", description: "Core CLI" },
];

function InteractiveSelect() {
  const [value, setValue] = useState("all");
  return (
    <Select
      label="Repository"
      value={value}
      options={REPOS}
      onChange={setValue}
      leadingIcon={FolderSimple}
    />
  );
}

const meta: Meta<typeof InteractiveSelect> = {
  title: "Primitives/Select",
  component: InteractiveSelect,
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Default: Story = {};
