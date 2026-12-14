import { useMemo, useState } from "react";
import { MagnifyingGlass, Pulse } from "@phosphor-icons/react";
import { useServiceStatus } from "./api/status";
import { AppShell } from "./components/AppShell";
import { HeaderStatusBar } from "./components/HeaderStatusBar";
import { QUEUE_ICONS } from "./components/iconography";
import { ToastHost } from "./components/ToastHost";
import type { NavSection } from "./components/navigation";
import { QueuePage } from "./pages/QueuePage";
import { SearchPage } from "./pages/SearchPage";
import { StatusPage } from "./pages/StatusPage";
import { ThemeProvider } from "./theme";
import { usePersistedState } from "./use-persisted-state";

const VALID_SECTION_IDS = new Set(["search", "status", "queue"]);

const isValidSection = (value: unknown): value is string =>
  typeof value === "string" && VALID_SECTION_IDS.has(value);

const isBoolean = (value: unknown): value is boolean =>
  typeof value === "boolean";

export function App() {
  const [activeSectionId, setActiveSectionId] = usePersistedState<string>(
    "active-tab",
    "search",
    isValidSection,
  );
  const [sidebarCollapsed, setSidebarCollapsed] = usePersistedState<boolean>(
    "sidebar-collapsed",
    false,
    isBoolean,
  );
  const [statusRefreshTick, setStatusRefreshTick] = useState(0);
  const serviceStatus = useServiceStatus(10000, statusRefreshTick);
  const activeJobsBadge =
    serviceStatus.activeJobsCount && serviceStatus.activeJobsCount > 0
      ? serviceStatus.activeJobsCount
      : undefined;

  const sections = useMemo<NavSection[]>(
    () => [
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
            badge: activeJobsBadge,
          },
        ],
      },
    ],
    [activeJobsBadge],
  );

  return (
    <ThemeProvider>
      <AppShell
        title="Vaultspec RAG"
        sections={sections}
        activeSectionId={activeSectionId}
        onSelectSection={setActiveSectionId}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed((prev) => !prev)}
        persistSidebarWidth
        headerAccessory={<HeaderStatusBar status={serviceStatus} />}
      >
        {activeSectionId === "search" ? <SearchPage /> : null}
        {activeSectionId === "status" ? (
          <StatusPage
            serviceStatus={serviceStatus}
            onRefreshServiceStatus={() =>
              setStatusRefreshTick((prev) => prev + 1)
            }
          />
        ) : null}
        {activeSectionId === "queue" ? (
          <QueuePage
            serviceStatus={serviceStatus}
            onRefreshServiceStatus={() =>
              setStatusRefreshTick((prev) => prev + 1)
            }
          />
        ) : null}
      </AppShell>
      <ToastHost />
    </ThemeProvider>
  );
}
