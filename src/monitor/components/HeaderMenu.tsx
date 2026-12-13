import {
  useEffect,
  useId,
  useRef,
  useState,
  type ComponentType,
  type KeyboardEvent as ReactKeyboardEvent,
} from "react";
import {
  Check,
  Desktop,
  DotsThreeVertical,
  List,
  Moon,
  Sun,
  type IconProps,
} from "@phosphor-icons/react";
import { useTheme, type ThemePreference } from "../theme";
import { Button } from "./Button";
import { Text } from "./Text";
import type { HeaderMenuAction } from "./navigation";

interface HeaderMenuProps {
  actions?: HeaderMenuAction[];
  placement?: "bottom-end" | "top-end";
  triggerLabel?: string;
  triggerIcon?: ComponentType<IconProps>;
}

const THEME_OPTIONS: ReadonlyArray<{
  value: ThemePreference;
  label: string;
  icon: typeof Desktop;
}> = [
  { value: "system", label: "System", icon: Desktop },
  { value: "light", label: "Light", icon: Sun },
  { value: "dark", label: "Dark", icon: Moon },
];

export function HeaderMenu({
  actions = [],
  placement = "bottom-end",
  triggerLabel = "Open menu",
  triggerIcon,
}: HeaderMenuProps) {
  const { preference, setPreference } = useTheme();
  const [open, setOpen] = useState(false);
  const openFocusTargetRef = useRef<"first" | "last">("first");
  const containerRef = useRef<HTMLDivElement>(null);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuId = useId();
  const TriggerIcon =
    triggerIcon ?? (placement === "top-end" ? List : DotsThreeVertical);

  const getMenuItems = (): HTMLButtonElement[] => {
    if (!menuRef.current) return [];
    return Array.from(
      menuRef.current.querySelectorAll<HTMLButtonElement>(
        '[role="menuitem"], [role="menuitemradio"]',
      ),
    ).filter((item) => !item.disabled);
  };

  useEffect(() => {
    if (!open) return;

    const frame = window.requestAnimationFrame(() => {
      const items = getMenuItems();
      if (items.length === 0) return;
      const target =
        openFocusTargetRef.current === "last"
          ? items[items.length - 1]
          : items[0];
      target.focus();
    });

    const onPointerDown = (event: MouseEvent) => {
      if (
        containerRef.current &&
        !containerRef.current.contains(event.target as Node)
      ) {
        setOpen(false);
      }
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.stopPropagation();
        setOpen(false);
        triggerRef.current?.focus();
      }
    };

    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      window.cancelAnimationFrame(frame);
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [open]);

  const handleTriggerKeyDown = (
    event: ReactKeyboardEvent<HTMLButtonElement>,
  ) => {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      openFocusTargetRef.current = "first";
      setOpen(true);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      openFocusTargetRef.current = "last";
      setOpen(true);
    }
  };

  const handleMenuKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const items = getMenuItems();
    if (items.length === 0) return;

    const currentIndex = items.findIndex(
      (item) => item === document.activeElement,
    );

    if (event.key === "ArrowDown") {
      event.preventDefault();
      const next = items[(currentIndex + 1 + items.length) % items.length];
      next.focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      const prev = items[(currentIndex - 1 + items.length) % items.length];
      prev.focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      items[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      items[items.length - 1].focus();
    } else if (event.key === "Tab") {
      setOpen(false);
    }
  };

  return (
    <div className="header-menu" ref={containerRef}>
      <Button
        ref={triggerRef}
        variant="ghost"
        size="md"
        iconOnly
        leadingIcon={TriggerIcon}
        iconWeight={TriggerIcon === DotsThreeVertical ? "bold" : "regular"}
        aria-label={triggerLabel}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        onKeyDown={handleTriggerKeyDown}
        onClick={() => {
          openFocusTargetRef.current = "first";
          setOpen((prev) => !prev);
        }}
      />

      {open ? (
        <div
          ref={menuRef}
          id={menuId}
          role="menu"
          aria-label={triggerLabel}
          className={`header-menu-popover header-menu-popover--${placement}`}
          onKeyDown={handleMenuKeyDown}
        >
          <Text
            as="div"
            variant="label"
            tone="muted"
            className="header-menu-section-label"
            aria-hidden="true"
          >
            Appearance
          </Text>
          {THEME_OPTIONS.map((option) => {
            const selected = preference === option.value;
            return (
              <Button
                key={option.value}
                variant="ghost"
                size="md"
                fullWidth
                active={selected}
                leadingIcon={option.icon}
                iconWeight={selected ? "fill" : "regular"}
                role="menuitemradio"
                aria-checked={selected}
                tabIndex={-1}
                className="header-menu-item"
                onClick={() => {
                  setPreference(option.value);
                  setOpen(false);
                  triggerRef.current?.focus();
                }}
              >
                <span className="header-menu-item-label">{option.label}</span>
                {selected ? (
                  <Check
                    size="0.875rem"
                    weight="bold"
                    className="header-menu-check"
                    aria-hidden="true"
                  />
                ) : null}
              </Button>
            );
          })}

          {actions.length > 0 ? (
            <>
              <div className="header-menu-divider" role="separator" />
              {actions.map((action) => (
                <Button
                  key={action.id}
                  variant="ghost"
                  size="md"
                  fullWidth
                  leadingIcon={action.icon}
                  role="menuitem"
                  tabIndex={-1}
                  className="header-menu-item"
                  onClick={() => {
                    action.onSelect();
                    setOpen(false);
                    triggerRef.current?.focus();
                  }}
                >
                  <span className="header-menu-item-label">{action.label}</span>
                </Button>
              ))}
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
