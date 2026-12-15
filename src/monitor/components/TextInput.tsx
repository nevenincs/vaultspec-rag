import type { ComponentType, InputHTMLAttributes, Ref } from "react";
import { X, type IconProps } from "@phosphor-icons/react";
import { Button } from "./Button";

export type TextInputSize = "sm" | "md" | "lg";

export interface TextInputProps extends Omit<
  InputHTMLAttributes<HTMLInputElement>,
  "size"
> {
  size?: TextInputSize;
  leadingIcon?: ComponentType<IconProps>;
  monospace?: boolean;
  onClear?: () => void;
  clearLabel?: string;
  containerClassName?: string;
  ref?: Ref<HTMLInputElement>;
}

const ICON_SIZE: Record<TextInputSize, string> = {
  sm: "0.9375rem",
  md: "1rem",
  lg: "1.125rem",
};

export function TextInput({
  size = "md",
  leadingIcon: LeadingIcon,
  monospace = false,
  onClear,
  clearLabel = "Clear",
  containerClassName,
  className,
  value,
  disabled,
  type = "text",
  ref,
  ...rest
}: TextInputProps) {
  const hasValue = typeof value === "string" ? value.length > 0 : false;
  const wrapClasses = [
    "ui-input-wrap",
    `ui-input-wrap--${size}`,
    disabled ? "is-disabled" : "",
    containerClassName ?? "",
  ]
    .filter(Boolean)
    .join(" ");

  const inputClasses = [
    "ui-input",
    monospace ? "ui-input--mono" : "",
    className ?? "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <div className={wrapClasses}>
      {LeadingIcon ? (
        <LeadingIcon
          size={ICON_SIZE[size]}
          weight="regular"
          className="ui-input-icon"
          aria-hidden="true"
        />
      ) : null}

      <input
        ref={ref}
        type={type}
        value={value}
        disabled={disabled}
        className={inputClasses}
        {...rest}
      />

      {onClear && hasValue && !disabled ? (
        <Button
          variant="ghost"
          size="sm"
          iconOnly
          leadingIcon={X}
          aria-label={clearLabel}
          className="ui-input-clear"
          onClick={onClear}
        />
      ) : null}
    </div>
  );
}
