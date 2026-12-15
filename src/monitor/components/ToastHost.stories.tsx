import type { Meta, StoryObj } from "@storybook/react-vite";
import { Warning, WarningCircle } from "@phosphor-icons/react";
import { toast } from "sonner";
import { Button } from "./Button";

function ToastTriggers() {
  return (
    <div
      style={{
        display: "flex",
        flexWrap: "wrap",
        gap: "var(--space-3)",
        padding: "var(--space-6)",
      }}
    >
      <Button
        variant="secondary"
        leadingIcon={Warning}
        onClick={() =>
          toast.warning("Partial search results", {
            description: "vaultspec-core: index is currently updating.",
            duration: 6000,
          })
        }
      >
        Trigger warning
      </Button>
      <Button
        variant="danger"
        leadingIcon={WarningCircle}
        onClick={() =>
          toast.error("Search failed", {
            description:
              "Monitor access requires the owner link printed at startup.",
            duration: 7000,
          })
        }
      >
        Trigger error
      </Button>
    </div>
  );
}

const meta: Meta<typeof ToastTriggers> = {
  title: "Primitives/Toast",
  component: ToastTriggers,
  parameters: {
    layout: "centered",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const WarningAndError: Story = {};
