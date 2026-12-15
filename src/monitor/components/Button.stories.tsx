import type { Meta, StoryObj } from "@storybook/react-vite";
import {
  ArrowsClockwise,
  CaretRight,
  List,
  Plus,
  Trash,
} from "@phosphor-icons/react";
import { Button, type ButtonSize, type ButtonVariant } from "./Button";
import { Text } from "./Text";

const VARIANTS: ReadonlyArray<ButtonVariant> = [
  "primary",
  "secondary",
  "ghost",
  "danger",
];

const SIZES: ReadonlyArray<ButtonSize> = ["sm", "md", "lg"];

function ButtonGallery() {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: "var(--space-6)",
        padding: "var(--space-6)",
        backgroundColor: "var(--surface-canvas)",
        minHeight: "100dvh",
      }}
    >
      <section
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "var(--space-3)",
        }}
      >
        <Text variant="label" tone="muted">
          Variants
        </Text>
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: "var(--space-3)",
          }}
        >
          {VARIANTS.map((variant) => (
            <Button key={variant} variant={variant}>
              {variant}
            </Button>
          ))}
          <Button variant="secondary" active>
            active
          </Button>
          <Button variant="primary" disabled>
            disabled
          </Button>
        </div>
      </section>

      <section
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "var(--space-3)",
        }}
      >
        <Text variant="label" tone="muted">
          Sizes
        </Text>
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: "var(--space-3)",
          }}
        >
          {SIZES.map((size) => (
            <Button key={size} variant="primary" size={size}>
              Size {size}
            </Button>
          ))}
        </div>
      </section>

      <section
        style={{
          display: "flex",
          flexDirection: "column",
          gap: "var(--space-3)",
        }}
      >
        <Text variant="label" tone="muted">
          With Phosphor Icons
        </Text>
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            gap: "var(--space-3)",
          }}
        >
          <Button variant="primary" leadingIcon={Plus}>
            Add repository
          </Button>
          <Button variant="secondary" leadingIcon={ArrowsClockwise}>
            Refresh
          </Button>
          <Button variant="ghost" trailingIcon={CaretRight}>
            Details
          </Button>
          <Button variant="danger" leadingIcon={Trash}>
            Evict
          </Button>
          <Button
            variant="ghost"
            iconOnly
            leadingIcon={List}
            aria-label="Open menu"
          />
        </div>
      </section>
    </div>
  );
}

const meta: Meta<typeof Button> = {
  title: "Primitives/Button",
  component: Button,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const AllStyles: Story = {
  render: () => <ButtonGallery />,
};

export const Playground: Story = {
  parameters: {
    layout: "centered",
  },
  args: {
    variant: "primary",
    size: "md",
    children: "Action",
  },
};
