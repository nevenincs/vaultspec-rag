import type {
  ButtonHTMLAttributes,
  ComponentType,
  ReactNode,
  Ref,
} from "react";
import type { IconProps } from "@phosphor-icons/react";

export type ButtonVariant = "primary" | "secondary" | "ghost" | "danger";
export type ButtonSize = "sm" | "md" | "lg";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  iconOnly?: boolean;
  active?: boolean;
  fullWidth?: boolean;
  leadingIcon?: ComponentType<IconProps>;
  trailingIcon?: ComponentType<IconProps>;
  iconWeight?: IconProps["weight"];
  ref?: Ref<HTMLButtonElement>;
  children?: ReactNode;
}

const ICON_SIZE: Record<ButtonSize, string> = {
  sm: "1rem",
  md: "1.125rem",
  lg: "1.25rem",
};

export function Button({
  variant = "secondary",
  size = "md",
  iconOnly = false,
  active = false,
  fullWidth = false,
  leadingIcon: LeadingIcon,
  trailingIcon: TrailingIcon,
  iconWeight = "regular",
  type = "button",
  className,
  children,
  ref,
  ...rest
}: ButtonProps) {
  const iconSize = ICON_SIZE[size];
  const classes = [
    "ui-button",
    `ui-button--${variant}`,
    `ui-button--${size}`,
    iconOnly ? "ui-button--icon-only" : "",
    active ? "is-active" : "",
    fullWidth ? "ui-button--full" : "",
    className ?? "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <button ref={ref} type={type} className={classes} {...rest}>
      {LeadingIcon ? (
        <LeadingIcon
          size={iconSize}
          weight={iconWeight}
          className="ui-button-icon"
          aria-hidden="true"
        />
      ) : null}
      {children}
      {TrailingIcon ? (
        <TrailingIcon
          size={iconSize}
          weight={iconWeight}
          className="ui-button-icon"
          aria-hidden="true"
        />
      ) : null}
    </button>
  );
}
