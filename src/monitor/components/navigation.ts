import type { ComponentType } from "react";
import type { IconProps } from "@phosphor-icons/react";

export interface NavItem {
  id: string;
  label: string;
  icon: ComponentType<IconProps>;
  badge?: string | number;
}

export interface NavSection {
  id: string;
  label: string;
  items: NavItem[];
}

export interface HeaderMenuAction {
  id: string;
  label: string;
  icon?: ComponentType<IconProps>;
  onSelect: () => void;
}
