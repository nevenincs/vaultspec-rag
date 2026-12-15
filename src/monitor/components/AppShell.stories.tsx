import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import {
  ArrowsClockwise,
  GearSix,
  MagnifyingGlass,
  Pulse,
} from "@phosphor-icons/react";
import { AppShell } from "./AppShell";
import { HeaderStatusBar } from "./HeaderStatusBar";
import { QUEUE_ICONS } from "./iconography";
import type { HeaderMenuAction, NavSection } from "./navigation";

const SECTIONS: NavSection[] = [
  {
    id: "primary",
    label: "Navigation",
    items: [
      { id: "search", label: "Search", icon: MagnifyingGlass },
      { id: "status", label: "Status", icon: Pulse },
      { id: "queue", label: "Queue", icon: QUEUE_ICONS.nav },
    ],
  },
];

const SAMPLE_ACTIONS: HeaderMenuAction[] = [
  {
    id: "refresh",
    label: "Refresh",
    icon: ArrowsClockwise,
    onSelect: () => {},
  },
  {
    id: "settings",
    label: "Preferences",
    icon: GearSix,
    onSelect: () => {},
  },
];

function InteractiveShell({
  defaultCollapsed = false,
}: {
  defaultCollapsed?: boolean;
}) {
  const [activeId, setActiveId] = useState("search");
  return (
    <AppShell
      title="Vaultspec RAG"
      sections={SECTIONS}
      activeSectionId={activeId}
      onSelectSection={setActiveId}
      defaultCollapsed={defaultCollapsed}
      headerActions={SAMPLE_ACTIONS}
      headerAccessory={
        <HeaderStatusBar
          status={{
            runState: "running",
            serving: true,
            errorCount: 0,
            indexing24h: 256,
            searches24h: 48,
            searches24hHasMore: false,
            updatedAt: 1797157220000,
          }}
        />
      }
    />
  );
}

const meta: Meta<typeof InteractiveShell> = {
  title: "Shell/AppShell",
  component: InteractiveShell,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const DesktopExpanded: Story = {
  args: {
    defaultCollapsed: false,
  },
};

export const DesktopCollapsed: Story = {
  args: {
    defaultCollapsed: true,
  },
};

export const Mobile: Story = {
  args: {
    defaultCollapsed: false,
  },
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
