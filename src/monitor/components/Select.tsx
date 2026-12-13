import {
  useEffect,
  useRef,
  useState,
  type ComponentType,
  type KeyboardEvent,
} from "react";
import { CaretDown, Check, type IconProps } from "@phosphor-icons/react";
import { Button } from "./Button";
import { Modal } from "./Modal";

export interface SelectOption {
  value: string;
  label: string;
  description?: string;
  icon?: ComponentType<IconProps>;
}

export interface SelectProps {
  label: string;
  value: string;
  options: ReadonlyArray<SelectOption>;
  onChange: (value: string) => void;
  leadingIcon?: ComponentType<IconProps>;
  placeholder?: string;
  disabled?: boolean;
  className?: string;
}

export function Select({
  label,
  value,
  options,
  onChange,
  leadingIcon,
  placeholder = "Select...",
  disabled = false,
  className,
}: SelectProps) {
  const [open, setOpen] = useState(false);
  const listRef = useRef<HTMLDivElement>(null);

  const selected = options.find((option) => option.value === value);
  const triggerIcon = selected?.icon ?? leadingIcon;
  const triggerText = selected ? selected.label : placeholder;

  useEffect(() => {
    if (!open) return;
    const frame = window.requestAnimationFrame(() => {
      const list = listRef.current;
      if (!list) return;
      const selectedEl = list.querySelector<HTMLButtonElement>(
        '[role="option"][aria-selected="true"]',
      );
      const firstEl = list.querySelector<HTMLButtonElement>('[role="option"]');
      (selectedEl ?? firstEl)?.focus();
    });
    return () => window.cancelAnimationFrame(frame);
  }, [open]);

  const handleListKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    const list = listRef.current;
    if (!list) return;
    const items = Array.from(
      list.querySelectorAll<HTMLButtonElement>('[role="option"]'),
    );
    if (items.length === 0) return;

    const currentIndex = items.findIndex(
      (item) => item === document.activeElement,
    );

    if (event.key === "ArrowDown") {
      event.preventDefault();
      items[(currentIndex + 1 + items.length) % items.length].focus();
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      items[(currentIndex - 1 + items.length) % items.length].focus();
    } else if (event.key === "Home") {
      event.preventDefault();
      items[0].focus();
    } else if (event.key === "End") {
      event.preventDefault();
      items[items.length - 1].focus();
    }
  };

  return (
    <div className={`ui-select${className ? ` ${className}` : ""}`}>
      <Button
        variant="secondary"
        size="md"
        disabled={disabled}
        leadingIcon={triggerIcon}
        trailingIcon={CaretDown}
        className="ui-select-trigger"
        aria-label={`${label}: ${triggerText}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
      >
        <span className="ui-select-value">{triggerText}</span>
      </Button>

      <Modal open={open} onClose={() => setOpen(false)} title={label} size="sm">
        <div
          ref={listRef}
          role="listbox"
          aria-label={label}
          className="ui-select-list"
          onKeyDown={handleListKeyDown}
        >
          {options.map((option) => {
            const isSelected = option.value === value;
            const OptionIcon = option.icon;
            return (
              <Button
                key={option.value}
                variant="ghost"
                size="md"
                fullWidth
                active={isSelected}
                role="option"
                aria-selected={isSelected}
                className="ui-select-option"
                onClick={() => {
                  onChange(option.value);
                  setOpen(false);
                }}
              >
                <span className="ui-select-option-main">
                  {OptionIcon ? (
                    <OptionIcon
                      size="1.0625rem"
                      weight={isSelected ? "fill" : "regular"}
                      className="ui-select-option-icon"
                      aria-hidden="true"
                    />
                  ) : null}
                  <span className="ui-select-option-text">
                    <span className="ui-select-option-label">
                      {option.label}
                    </span>
                    {option.description ? (
                      <span className="ui-select-option-desc">
                        {option.description}
                      </span>
                    ) : null}
                  </span>
                </span>
                {isSelected ? (
                  <Check
                    size="0.875rem"
                    weight="bold"
                    className="ui-select-check"
                    aria-hidden="true"
                  />
                ) : null}
              </Button>
            );
          })}
        </div>
      </Modal>
    </div>
  );
}
