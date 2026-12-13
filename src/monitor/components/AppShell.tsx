import { useState, type ReactNode } from "react";
import { HeaderMenu } from "./HeaderMenu";
import { SidebarNav } from "./SidebarNav";
import { Text } from "./Text";
import type { HeaderMenuAction, NavSection } from "./navigation";

interface AppShellProps {
  title: string;
  sections: NavSection[];
  activeSectionId: string;
  onSelectSection: (id: string) => void;
  defaultCollapsed?: boolean;
  collapsed?: boolean;
  onToggleCollapse?: () => void;
  persistSidebarWidth?: boolean;
  headerActions?: HeaderMenuAction[];
  headerAccessory?: ReactNode;
  children?: ReactNode;
}

export function AppShell({
  title,
  sections,
  activeSectionId,
  onSelectSection,
  defaultCollapsed = false,
  collapsed: controlledCollapsed,
  onToggleCollapse,
  persistSidebarWidth = false,
  headerActions = [],
  headerAccessory,
  children,
}: AppShellProps) {
  const [internalCollapsed, setInternalCollapsed] = useState(defaultCollapsed);
  const collapsed = controlledCollapsed ?? internalCollapsed;

  const handleToggleCollapse = () => {
    if (onToggleCollapse) {
      onToggleCollapse();
    } else {
      setInternalCollapsed((prev) => !prev);
    }
  };

  const activeItem = sections
    .flatMap((section) => section.items)
    .find((item) => item.id === activeSectionId);

  return (
    <div className={`app-shell${collapsed ? " is-sidebar-collapsed" : ""}`}>
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>
      <header className="shell-header">
        <div className="shell-header-left">
          <Text as="span" variant="body" weight="semibold" tone="primary">
            {title}
          </Text>
          {activeItem ? (
            <>
              <Text as="span" variant="body" tone="muted" aria-hidden="true">
                /
              </Text>
              <Text as="span" variant="body" tone="secondary" truncate>
                {activeItem.label}
              </Text>
            </>
          ) : null}
        </div>
        <div className="shell-header-right">
          {headerAccessory}
          <div className="shell-header-desktop-menu">
            <HeaderMenu actions={headerActions} placement="bottom-end" />
          </div>
        </div>
      </header>

      <div className="shell-body">
        <SidebarNav
          sections={sections}
          activeId={activeSectionId}
          onSelect={onSelectSection}
          collapsed={collapsed}
          onToggleCollapse={handleToggleCollapse}
          persistWidth={persistSidebarWidth}
          mobileMenuActions={headerActions}
        />

        <main id="main-content" className="shell-main" tabIndex={-1}>
          {children}
        </main>
      </div>
    </div>
  );
}
