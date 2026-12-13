import type { Meta, StoryObj } from "@storybook/react-vite";
import type { ServiceStatusSnapshot } from "../api/status";
import { HeaderStatusBar } from "./HeaderStatusBar";

const READY_STATUS: ServiceStatusSnapshot = {
  runState: "running",
  serving: true,
  errorCount: 0,
  indexing24h: 256,
  searches24h: 48,
  searches24hHasMore: false,
  updatedAt: 1797157220000,
};

const PAUSED_STATUS: ServiceStatusSnapshot = {
  runState: "paused",
  serving: false,
  errorCount: 0,
  indexing24h: 256,
  searches24h: 24,
  searches24hHasMore: false,
  updatedAt: 1797157220000,
};

const ERROR_STATUS: ServiceStatusSnapshot = {
  runState: "running",
  serving: true,
  errorCount: 3,
  indexing24h: 112,
  searches24h: 19,
  searches24hHasMore: false,
  updatedAt: 1797157220000,
};

const STOPPED_STATUS: ServiceStatusSnapshot = {
  runState: "stopped",
  serving: false,
  errorCount: 0,
  indexing24h: null,
  searches24h: null,
  searches24hHasMore: false,
  updatedAt: 1797157220000,
};

const meta: Meta<typeof HeaderStatusBar> = {
  title: "Shell/HeaderStatusBar",
  component: HeaderStatusBar,
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const RunningAndServing: Story = {
  args: { status: READY_STATUS },
};

export const Paused: Story = {
  args: { status: PAUSED_STATUS },
};

export const WithErrors: Story = {
  args: { status: ERROR_STATUS },
};

export const Stopped: Story = {
  args: { status: STOPPED_STATUS },
};

export const Mobile: Story = {
  args: { status: READY_STATUS },
  parameters: {
    layout: "padded",
  },
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
