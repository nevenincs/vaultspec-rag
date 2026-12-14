import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { MagnifyingGlass, Pulse } from "@phosphor-icons/react";
import { toast } from "sonner";
import {
  computeJobsSummary,
  type JobActionKind,
  type JobRecord,
} from "../api/jobs";
import type { ServiceStatusSnapshot } from "../api/status";
import { AppShell } from "../components/AppShell";
import { HeaderStatusBar } from "../components/HeaderStatusBar";
import { QUEUE_ICONS } from "../components/iconography";
import type { NavSection } from "../components/navigation";
import { QueueList } from "../components/QueueList";

const nowSeconds = Math.floor(Date.now() / 1000);

const SAMPLE_JOBS: JobRecord[] = [
  {
    id: "job-frontend-code-1",
    revision: 4,
    state: "running",
    phase: "running",
    desiredState: "running",
    source: "code",
    kind: "index",
    trigger: "tool",
    projectRoot: "X:/code/workspaces/main/frontend",
    requestedMode: "incremental",
    effectiveMode: "incremental",
    waitingOn: null,
    queuePosition: null,
    stalled: false,
    degradation: "healthy",
    capabilities: {
      pausable: true,
      resumable: false,
      cancellable: true,
      retryable: false,
      deletable: false,
    },
    progress: {
      step: "embed + upsert chunks",
      completed: 142,
      total: 220,
      lastUpdated: nowSeconds - 2,
    },
    confirmedChunkProgress: {
      completed: 1420,
      lastUpdated: nowSeconds - 2,
    },
    estimatedRemainingSeconds: 26,
    runtimeSeconds: 44,
    createdAt: nowSeconds - 46,
    startedAt: nowSeconds - 44,
    finishedAt: null,
    stateChangedAt: nowSeconds - 44,
    result: null,
    errorKind: null,
    remediation: null,
    attempt: 1,
  },
  {
    id: "job-core-vault-2",
    revision: 2,
    state: "running",
    phase: "awaiting_admission",
    desiredState: "running",
    source: "vault",
    kind: "index",
    trigger: "watcher",
    projectRoot: "X:/code/vaultspec-core",
    requestedMode: "incremental",
    effectiveMode: "incremental",
    waitingOn: "admission",
    queuePosition: 1,
    stalled: false,
    degradation: "healthy",
    capabilities: {
      pausable: true,
      resumable: false,
      cancellable: true,
      retryable: false,
      deletable: false,
    },
    progress: null,
    confirmedChunkProgress: null,
    estimatedRemainingSeconds: null,
    runtimeSeconds: 12,
    createdAt: nowSeconds - 12,
    startedAt: nowSeconds - 12,
    finishedAt: null,
    stateChangedAt: nowSeconds - 12,
    result: null,
    errorKind: null,
    remediation: null,
    attempt: 1,
  },
  {
    id: "job-rag-paused-3",
    revision: 3,
    state: "paused",
    phase: "paused",
    desiredState: "paused",
    source: "code",
    kind: "index",
    trigger: "tool",
    projectRoot: "X:/code/vaultspec-rag",
    requestedMode: "rebuild",
    effectiveMode: "rebuild",
    waitingOn: null,
    queuePosition: null,
    stalled: false,
    degradation: "healthy",
    capabilities: {
      pausable: false,
      resumable: true,
      cancellable: true,
      retryable: false,
      deletable: false,
    },
    progress: {
      step: "chunk + embed",
      completed: 180,
      total: 400,
      lastUpdated: nowSeconds - 190,
    },
    confirmedChunkProgress: null,
    estimatedRemainingSeconds: null,
    runtimeSeconds: 95,
    createdAt: nowSeconds - 300,
    startedAt: nowSeconds - 295,
    finishedAt: null,
    stateChangedAt: nowSeconds - 190,
    result: null,
    errorKind: null,
    remediation: null,
    attempt: 1,
  },
  {
    id: "job-frontend-vault-4",
    revision: 2,
    state: "succeeded",
    phase: "done",
    desiredState: "running",
    source: "vault",
    kind: "index",
    trigger: "watcher",
    projectRoot: "X:/code/workspaces/main/frontend",
    requestedMode: "incremental",
    effectiveMode: "incremental",
    waitingOn: null,
    queuePosition: null,
    stalled: false,
    degradation: "healthy",
    capabilities: {
      pausable: false,
      resumable: false,
      cancellable: false,
      retryable: false,
      deletable: true,
    },
    progress: {
      step: "upsert",
      completed: 34,
      total: 34,
      lastUpdated: nowSeconds - 320,
    },
    confirmedChunkProgress: null,
    estimatedRemainingSeconds: null,
    runtimeSeconds: 4.2,
    createdAt: nowSeconds - 325,
    startedAt: nowSeconds - 324,
    finishedAt: nowSeconds - 320,
    stateChangedAt: nowSeconds - 320,
    result: "+3 /12 -1 (4200ms)",
    errorKind: null,
    remediation: null,
    attempt: 1,
  },
  {
    id: "job-broken-doc-5",
    revision: 2,
    state: "failed",
    phase: "failed",
    desiredState: "running",
    source: "document",
    kind: "index",
    trigger: "tool",
    projectRoot: "X:/code/workspaces/main/indexing-fix",
    requestedMode: "incremental",
    effectiveMode: "incremental",
    waitingOn: null,
    queuePosition: null,
    stalled: false,
    degradation: "healthy",
    capabilities: {
      pausable: false,
      resumable: false,
      cancellable: false,
      retryable: true,
      deletable: true,
    },
    progress: {
      step: "chunk",
      completed: 14,
      total: 40,
      lastUpdated: nowSeconds - 900,
    },
    confirmedChunkProgress: null,
    estimatedRemainingSeconds: null,
    runtimeSeconds: 18,
    createdAt: nowSeconds - 920,
    startedAt: nowSeconds - 918,
    finishedAt: nowSeconds - 900,
    stateChangedAt: nowSeconds - 900,
    result: "Could not read a locked file in this folder.",
    errorKind: "io_error",
    remediation: "Close programs holding the file open and retry.",
    attempt: 1,
  },
];

const SAMPLE_STATUS: ServiceStatusSnapshot = {
  runState: "running",
  serving: true,
  errorCount: 1,
  activeJobsCount: 2,
  indexing24h: 18,
  searches24h: 64,
  searches24hHasMore: false,
  updatedAt: Date.now(),
};

function QueuePagePreview({
  initialJobs = SAMPLE_JOBS,
  status = SAMPLE_STATUS,
}: {
  initialJobs?: JobRecord[];
  status?: ServiceStatusSnapshot;
}) {
  const [jobs, setJobs] = useState<JobRecord[]>(initialJobs);
  const summary = computeJobsSummary(jobs);

  const sections: NavSection[] = [
    {
      id: "primary",
      label: "Navigation",
      items: [
        { id: "search", label: "Search", icon: MagnifyingGlass },
        { id: "status", label: "Status", icon: Pulse },
        {
          id: "queue",
          label: "Queue",
          icon: QUEUE_ICONS.nav,
          badge: summary.active > 0 ? summary.active : undefined,
        },
      ],
    },
  ];

  const handleAction = (job: JobRecord, action: JobActionKind) => {
    if (action === "delete") {
      setJobs((prev) => prev.filter((item) => item.id !== job.id));
      toast.success("Removed from queue");
      return;
    }
    if (action === "pause") {
      setJobs((prev) =>
        prev.map((item) =>
          item.id === job.id
            ? {
                ...item,
                state: "paused",
                phase: "paused",
                capabilities: {
                  ...item.capabilities,
                  pausable: false,
                  resumable: true,
                },
              }
            : item,
        ),
      );
      toast.success("Update paused");
      return;
    }
    if (action === "resume") {
      setJobs((prev) =>
        prev.map((item) =>
          item.id === job.id
            ? {
                ...item,
                state: "running",
                phase: "running",
                capabilities: {
                  ...item.capabilities,
                  pausable: true,
                  resumable: false,
                },
              }
            : item,
        ),
      );
      toast.success("Update resumed");
      return;
    }
    if (action === "cancel") {
      setJobs((prev) =>
        prev.map((item) =>
          item.id === job.id
            ? {
                ...item,
                state: "cancelled",
                phase: "cancelled",
                capabilities: {
                  pausable: false,
                  resumable: false,
                  cancellable: false,
                  retryable: true,
                  deletable: true,
                },
              }
            : item,
        ),
      );
      toast.success("Update cancelled");
      return;
    }
    if (action === "retry") {
      setJobs((prev) =>
        prev.map((item) =>
          item.id === job.id
            ? {
                ...item,
                state: "running",
                phase: "running",
                attempt: item.attempt + 1,
                result: null,
                remediation: null,
                capabilities: {
                  pausable: true,
                  resumable: false,
                  cancellable: true,
                  retryable: false,
                  deletable: false,
                },
              }
            : item,
        ),
      );
      toast.success("Retry started");
    }
  };

  return (
    <AppShell
      title="Vaultspec RAG"
      sections={sections}
      activeSectionId="queue"
      onSelectSection={() => {}}
      headerAccessory={<HeaderStatusBar status={status} />}
    >
      <div className="queue-page">
        <div className="queue-page-inner">
          <QueueList
            jobs={jobs}
            summary={summary}
            serviceStatus={status}
            onRefresh={() => {}}
            onJobAction={handleAction}
          />
        </div>
      </div>
    </AppShell>
  );
}

const meta: Meta<typeof QueuePagePreview> = {
  title: "Pages/QueuePage",
  component: QueuePagePreview,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Desktop: Story = {};

export const Mobile: Story = {
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};

export const Empty: Story = {
  args: {
    initialJobs: [],
    status: {
      ...SAMPLE_STATUS,
      errorCount: 0,
      activeJobsCount: 0,
    },
  },
};
