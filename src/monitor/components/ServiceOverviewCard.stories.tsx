import type { Meta, StoryObj } from "@storybook/react-vite";
import { ServiceOverviewCard } from "./ServiceOverviewCard";

const meta: Meta<typeof ServiceOverviewCard> = {
  title: "Status/ServiceOverviewCard",
  component: ServiceOverviewCard,
  parameters: {
    layout: "padded",
  },
  args: {
    activeProjectCount: 4,
    totalStorageBytes: 5_153_960_755,
    onServiceAction: () => {},
    onRefresh: () => {},
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Running: Story = {
  args: {
    status: {
      runState: "running",
      serving: true,
      errorCount: 0,
      indexing24h: 18,
      searches24h: 64,
      searches24hHasMore: false,
      updatedAt: 1797157220000,
    },
  },
};

export const Paused: Story = {
  args: {
    status: {
      runState: "paused",
      serving: false,
      errorCount: 0,
      indexing24h: 12,
      searches24h: 31,
      searches24hHasMore: false,
      updatedAt: 1797157220000,
    },
  },
};

export const Offline: Story = {
  args: {
    activeProjectCount: 0,
    totalStorageBytes: null,
    status: {
      runState: "stopped",
      serving: false,
      errorCount: 0,
      indexing24h: null,
      searches24h: null,
      searches24hHasMore: false,
      updatedAt: 1797157220000,
    },
  },
};

export const WithIssues: Story = {
  args: {
    status: {
      runState: "running",
      serving: false,
      errorCount: 2,
      indexing24h: 5,
      searches24h: 14,
      searches24hHasMore: false,
      updatedAt: 1797157220000,
    },
  },
};

export const Mobile: Story = {
  args: Running.args,
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
