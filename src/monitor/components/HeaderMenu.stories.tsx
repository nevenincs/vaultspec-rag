import type { Meta, StoryObj } from "@storybook/react-vite";
import { ArrowsClockwise, GearSix } from "@phosphor-icons/react";
import { HeaderMenu } from "./HeaderMenu";

const meta: Meta<typeof HeaderMenu> = {
  title: "Shell/HeaderMenu",
  component: HeaderMenu,
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const DesktopRightPopup: Story = {
  args: {
    placement: "bottom-end",
    actions: [
      {
        id: "refresh",
        label: "Refresh",
        icon: ArrowsClockwise,
        onSelect: () => {},
      },
      {
        id: "preferences",
        label: "Preferences",
        icon: GearSix,
        onSelect: () => {},
      },
    ],
  },
};

export const MobileBottomPopup: Story = {
  args: {
    placement: "top-end",
    actions: [
      {
        id: "refresh",
        label: "Refresh",
        icon: ArrowsClockwise,
        onSelect: () => {},
      },
    ],
  },
};
