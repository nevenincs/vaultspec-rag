import { MagnifyingGlass } from "@phosphor-icons/react";
import { useServiceStatus } from "./api/status";
import { AppShell } from "./components/AppShell";
import { HeaderStatusBar } from "./components/HeaderStatusBar";
import { ToastHost } from "./components/ToastHost";
import type { NavSection } from "./components/navigation";
import { SearchPage } from "./pages/SearchPage";
import { ThemeProvider } from "./theme";
import { usePersistedState } from "./use-persisted-state";

const SECTIONS: NavSection[] = [
  {
    id: "primary",
    label: "Navigation",
    items: [{ id: "search", label: "Search", icon: MagnifyingGlass }],
  },
];

const VALID_SECTION_IDS = new Set(
  SECTIONS.flatMap((section) => section.items.map((item) => item.id)),
);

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
  const serviceStatus = useServiceStatus();

  return (
    <ThemeProvider>
      <AppShell
        title="Vaultspec RAG"
        sections={SECTIONS}
        activeSectionId={activeSectionId}
        onSelectSection={setActiveSectionId}
        collapsed={sidebarCollapsed}
        onToggleCollapse={() => setSidebarCollapsed((prev) => !prev)}
        persistSidebarWidth
        headerAccessory={<HeaderStatusBar status={serviceStatus} />}
      >
        {activeSectionId === "search" ? <SearchPage /> : null}
      </AppShell>
      <ToastHost />
    </ThemeProvider>
  );
}
