import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { Button } from "./Button";
import { Modal, type ModalSize } from "./Modal";
import { Text } from "./Text";

function InteractiveModal({ size = "md" }: { size?: ModalSize }) {
  const [open, setOpen] = useState(true);
  return (
    <>
      <Button variant="primary" onClick={() => setOpen(true)}>
        Open modal
      </Button>
      <Modal
        open={open}
        onClose={() => setOpen(false)}
        title="Centered modal"
        description="Reusable centered dialog for selectors, filters, and reference panels."
        size={size}
      >
        <Text variant="body" tone="secondary">
          Press Escape or click outside to close. Adapts cleanly across desktop
          and mobile viewports.
        </Text>
      </Modal>
    </>
  );
}

const meta: Meta<typeof InteractiveModal> = {
  title: "Primitives/Modal",
  component: InteractiveModal,
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Small: Story = {
  args: { size: "sm" },
};

export const Medium: Story = {
  args: { size: "md" },
};

export const Large: Story = {
  args: { size: "lg" },
};
