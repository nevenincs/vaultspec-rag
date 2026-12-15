import type { Meta, StoryObj } from "@storybook/react-vite";
import { Text, type TextTone, type TextVariant } from "./Text";

const VARIANTS: ReadonlyArray<{ variant: TextVariant; sample: string }> = [
  { variant: "heading-lg", sample: "Heading Large — Monitor Overview" },
  { variant: "heading-md", sample: "Heading Medium — Active Work" },
  { variant: "heading-sm", sample: "Heading Small — Section Title" },
  {
    variant: "body",
    sample: "Body — Open Sans default body copy for operator diagnostics.",
  },
  {
    variant: "body-sm",
    sample: "Body Small — Secondary descriptions and table rows.",
  },
  { variant: "label", sample: "Label — Section Header" },
  { variant: "caption", sample: "Caption — Updated 3 seconds ago" },
  { variant: "code", sample: "http://127.0.0.1:5420/api/monitor" },
];

const TONES: ReadonlyArray<TextTone> = [
  "primary",
  "secondary",
  "muted",
  "accent",
  "success",
  "warning",
  "danger",
];

function TypographyGallery() {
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
          Type Scale (Open Sans + Monospace)
        </Text>
        <div
          style={{
            display: "flex",
            flexDirection: "column",
            gap: "var(--space-3)",
            padding: "var(--space-4)",
            borderRadius: "var(--radius-md)",
            border: "var(--border-width) solid var(--border-subtle)",
            backgroundColor: "var(--surface-primary)",
          }}
        >
          {VARIANTS.map(({ variant, sample }) => (
            <div
              key={variant}
              style={{
                display: "flex",
                flexDirection: "column",
                gap: "var(--space-1)",
              }}
            >
              <Text variant="caption" tone="muted">
                {variant}
              </Text>
              <Text variant={variant}>{sample}</Text>
            </div>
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
          Semantic Tones
        </Text>
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: "var(--space-4)",
            padding: "var(--space-4)",
            borderRadius: "var(--radius-md)",
            border: "var(--border-width) solid var(--border-subtle)",
            backgroundColor: "var(--surface-primary)",
          }}
        >
          {TONES.map((tone) => (
            <Text key={tone} variant="body" weight="semibold" tone={tone}>
              {tone}
            </Text>
          ))}
        </div>
      </section>
    </div>
  );
}

const meta: Meta<typeof Text> = {
  title: "Foundations/Text",
  component: Text,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const AllStyles: Story = {
  render: () => <TypographyGallery />,
};

export const Playground: Story = {
  parameters: {
    layout: "centered",
  },
  args: {
    variant: "heading-md",
    tone: "primary",
    children: "Vaultspec RAG Monitor",
  },
};
