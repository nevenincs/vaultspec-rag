import type { HTMLAttributes, ReactNode } from "react";

export type TextVariant =
  | "heading-lg"
  | "heading-md"
  | "heading-sm"
  | "body"
  | "body-sm"
  | "label"
  | "caption"
  | "code";

export type TextTone =
  | "primary"
  | "secondary"
  | "muted"
  | "accent"
  | "success"
  | "warning"
  | "danger";

export type TextWeight = "regular" | "medium" | "semibold" | "bold";

export type TextElement =
  | "h1"
  | "h2"
  | "h3"
  | "h4"
  | "h5"
  | "h6"
  | "p"
  | "span"
  | "div"
  | "label"
  | "code";

export interface TextProps extends HTMLAttributes<HTMLElement> {
  as?: TextElement;
  variant?: TextVariant;
  tone?: TextTone;
  weight?: TextWeight;
  truncate?: boolean;
  children?: ReactNode;
}

const DEFAULT_ELEMENT: Record<TextVariant, TextElement> = {
  "heading-lg": "h1",
  "heading-md": "h2",
  "heading-sm": "h3",
  body: "p",
  "body-sm": "p",
  label: "span",
  caption: "span",
  code: "code",
};

export function Text({
  as,
  variant = "body",
  tone = "primary",
  weight,
  truncate = false,
  className,
  children,
  ...rest
}: TextProps) {
  const Component = as ?? DEFAULT_ELEMENT[variant];
  const classes = [
    "ui-text",
    `ui-text--${variant}`,
    `ui-text--tone-${tone}`,
    weight ? `ui-text--weight-${weight}` : "",
    truncate ? "ui-text--truncate" : "",
    className ?? "",
  ]
    .filter(Boolean)
    .join(" ");

  return (
    <Component className={classes} {...rest}>
      {children}
    </Component>
  );
}
