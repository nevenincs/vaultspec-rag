import {
  useCallback,
  useRef,
  useState,
  type KeyboardEvent,
  type PointerEvent,
} from "react";
import { SidebarSimple } from "@phosphor-icons/react";
import {
  readPersistedValue,
  writePersistedValue,
} from "../use-persisted-state";
import { Button } from "./Button";
import { HeaderMenu } from "./HeaderMenu";
import type { HeaderMenuAction, NavSection } from "./navigation";

interface SidebarNavProps {
  sections: NavSection[];
  activeId: string;
  onSelect: (id: string) => void;
  collapsed: boolean;
  onToggleCollapse: () => void;
  persistWidth?: boolean;
  mobileMenuActions?: HeaderMenuAction[];
}

const MIN_WIDTH_REM = 8.5;
const MAX_WIDTH_REM = 18;
const SIDEBAR_WIDTH_KEY = "sidebar-width-rem";

const isValidSidebarWidth = (value: unknown): value is number | null =>
  value === null ||
  (typeof value === "number" &&
    Number.isFinite(value) &&
    value >= MIN_WIDTH_REM &&
    value <= MAX_WIDTH_REM);

function rootFontSizePx(): number {
  if (typeof window === "undefined") return 16;
  const parsed = Number.parseFloat(
    window.getComputedStyle(document.documentElement).fontSize,
  );
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 16;
}

export function SidebarNav({
  sections,
  activeId,
  onSelect,
  collapsed,
  onToggleCollapse,
  persistWidth = false,
  mobileMenuActions = [],
}: SidebarNavProps) {
  const [customWidthRem, setCustomWidthRem] = useState<number | null>(() =>
    persistWidth
      ? readPersistedValue<number | null>(
          SIDEBAR_WIDTH_KEY,
          null,
          isValidSidebarWidth,
        )
      : null,
  );
  const [resizing, setResizing] = useState(false);
  const sidebarRef = useRef<HTMLElement>(null);
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startWidthPx: number;
    remBase: number;
  } | null>(null);

  const updateCustomWidth = useCallback(
    (next: number | null) => {
      setCustomWidthRem(next);
      if (persistWidth) {
        writePersistedValue(SIDEBAR_WIDTH_KEY, next);
      }
    },
    [persistWidth],
  );

  const allItems = sections.flatMap((section) => section.items);

  const handleResizeStart = useCallback(
    (event: PointerEvent<HTMLDivElement>) => {
      if (collapsed || !sidebarRef.current || event.button !== 0) return;
      event.preventDefault();
      event.currentTarget.setPointerCapture(event.pointerId);

      dragRef.current = {
        pointerId: event.pointerId,
        startX: event.clientX,
        startWidthPx: sidebarRef.current.getBoundingClientRect().width,
        remBase: rootFontSizePx(),
      };
      setResizing(true);
      document.documentElement.classList.add("is-resizing-sidebar");
    },
    [collapsed],
  );

  const handleResizeMove = useCallback(
    (event: PointerEvent<HTMLDivElement>) => {
      const drag = dragRef.current;
      if (!drag || event.pointerId !== drag.pointerId) return;

      const nextWidthRem =
        (drag.startWidthPx + (event.clientX - drag.startX)) / drag.remBase;
      const clamped = Math.min(
        MAX_WIDTH_REM,
        Math.max(MIN_WIDTH_REM, nextWidthRem),
      );
      updateCustomWidth(clamped);
    },
    [updateCustomWidth],
  );

  const handleResizeEnd = useCallback((event: PointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || event.pointerId !== drag.pointerId) return;

    dragRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    setResizing(false);
    document.documentElement.classList.remove("is-resizing-sidebar");
  }, []);

  const handleResizeKeyDown = useCallback(
    (event: KeyboardEvent<HTMLDivElement>) => {
      if (collapsed || !sidebarRef.current) return;
      const currentRem =
        customWidthRem ??
        sidebarRef.current.getBoundingClientRect().width / rootFontSizePx();
      const step = event.shiftKey ? 2 : 1;

      if (event.key === "ArrowLeft") {
        event.preventDefault();
        updateCustomWidth(Math.max(MIN_WIDTH_REM, currentRem - step));
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        updateCustomWidth(Math.min(MAX_WIDTH_REM, currentRem + step));
      } else if (event.key === "Home") {
        event.preventDefault();
        updateCustomWidth(MIN_WIDTH_REM);
      } else if (event.key === "End") {
        event.preventDefault();
        updateCustomWidth(MAX_WIDTH_REM);
      } else if (event.key === "Enter" || event.key === "0") {
        event.preventDefault();
        updateCustomWidth(null);
      }
    },
    [collapsed, customWidthRem, updateCustomWidth],
  );

  const sidebarStyle =
    !collapsed && customWidthRem !== null
      ? { width: `${customWidthRem}rem` }
      : undefined;

  const ariaWidthNow =
    customWidthRem !== null ? Math.round(customWidthRem * 10) / 10 : undefined;

  return (
    <>
      <aside
        ref={sidebarRef}
        style={sidebarStyle}
        className={`shell-sidebar${collapsed ? " is-collapsed" : ""}${resizing ? " is-resizing" : ""}`}
        aria-label="Navigation sidebar"
      >
        <nav className="sidebar-scroll" aria-label="Primary navigation">
          <ul className="sidebar-list">
            {allItems.map((item) => {
              const active = item.id === activeId;
              return (
                <li key={item.id}>
                  <Button
                    variant="ghost"
                    size="md"
                    fullWidth={!collapsed}
                    iconOnly={collapsed}
                    active={active}
                    leadingIcon={item.icon}
                    iconWeight={active ? "fill" : "regular"}
                    className="sidebar-item"
                    aria-current={active ? "page" : undefined}
                    aria-label={collapsed ? item.label : undefined}
                    title={collapsed ? item.label : undefined}
                    onClick={() => onSelect(item.id)}
                  >
                    {!collapsed ? (
                      <>
                        <span className="sidebar-item-label">{item.label}</span>
                        {item.badge !== undefined ? (
                          <span className="sidebar-item-badge">
                            {item.badge}
                          </span>
                        ) : null}
                      </>
                    ) : null}
                  </Button>
                </li>
              );
            })}
          </ul>
        </nav>

        <div className="sidebar-footer">
          <Button
            variant="ghost"
            size="md"
            fullWidth={!collapsed}
            iconOnly={collapsed}
            leadingIcon={SidebarSimple}
            className="sidebar-collapse-btn"
            aria-label={collapsed ? "Expand navigation" : "Collapse navigation"}
            aria-expanded={!collapsed}
            title={collapsed ? "Expand navigation" : "Collapse navigation"}
            onClick={onToggleCollapse}
          >
            {!collapsed ? (
              <span className="sidebar-collapse-label">Collapse</span>
            ) : null}
          </Button>
        </div>

        {!collapsed ? (
          <div
            role="separator"
            tabIndex={0}
            aria-orientation="vertical"
            aria-label="Resize navigation sidebar"
            aria-valuemin={MIN_WIDTH_REM}
            aria-valuemax={MAX_WIDTH_REM}
            aria-valuenow={ariaWidthNow}
            aria-valuetext={
              ariaWidthNow !== undefined ? `${ariaWidthNow} rem` : "Auto width"
            }
            title="Drag or use Left/Right arrows to resize · Double-click or press Enter to fit content"
            className="sidebar-resizer"
            onPointerDown={handleResizeStart}
            onPointerMove={handleResizeMove}
            onPointerUp={handleResizeEnd}
            onPointerCancel={handleResizeEnd}
            onKeyDown={handleResizeKeyDown}
            onDoubleClick={() => updateCustomWidth(null)}
          />
        ) : null}
      </aside>

      <nav className="shell-bottom-nav" aria-label="Mobile navigation">
        <div className="bottom-nav-items">
          {allItems.map((item) => {
            const Icon = item.icon;
            const active = item.id === activeId;
            return (
              <Button
                key={item.id}
                variant="ghost"
                size="sm"
                active={active}
                className="bottom-nav-item"
                aria-current={active ? "page" : undefined}
                onClick={() => onSelect(item.id)}
              >
                <Icon
                  size="1.25rem"
                  weight={active ? "fill" : "regular"}
                  aria-hidden="true"
                />
                <span className="bottom-nav-label">{item.label}</span>
              </Button>
            );
          })}
        </div>
        <div className="bottom-nav-menu">
          <HeaderMenu
            actions={mobileMenuActions}
            placement="top-end"
            triggerLabel="Open options menu"
          />
        </div>
      </nav>
    </>
  );
}
