import type { Meta, StoryObj } from "@storybook/react-vite";
import { Text } from "./Text";

interface SwatchSpec {
  name: string;
  variable: string;
}

const SEMANTIC_GROUPS: ReadonlyArray<{
  title: string;
  swatches: SwatchSpec[];
}> = [
  {
    title: "Surfaces",
    swatches: [
      { name: "Canvas", variable: "--surface-canvas" },
      { name: "Navigation", variable: "--surface-nav" },
      { name: "Primary", variable: "--surface-primary" },
      { name: "Elevated", variable: "--surface-elevated" },
      { name: "Subtle", variable: "--surface-subtle" },
      { name: "Hover", variable: "--surface-hover" },
      { name: "Active", variable: "--surface-active" },
    ],
  },
  {
    title: "Borders & Text",
    swatches: [
      { name: "Border subtle", variable: "--border-subtle" },
      { name: "Border strong", variable: "--border-strong" },
      { name: "Text primary", variable: "--text-primary" },
      { name: "Text secondary", variable: "--text-secondary" },
      { name: "Text muted", variable: "--text-muted" },
      { name: "Text on accent", variable: "--text-on-accent" },
    ],
  },
  {
    title: "Principal Accent (Green) & Complementary (Light Cream)",
    swatches: [
      { name: "Accent primary", variable: "--accent-primary" },
      { name: "Accent hover", variable: "--accent-primary-hover" },
      { name: "Accent soft", variable: "--accent-primary-soft" },
      { name: "Accent text", variable: "--accent-primary-text" },
      { name: "Complementary", variable: "--accent-complementary" },
      { name: "Complementary hover", variable: "--accent-complementary-hover" },
      {
        name: "Complementary border",
        variable: "--accent-complementary-border",
      },
      { name: "Complementary text", variable: "--accent-complementary-text" },
      { name: "Focus ring", variable: "--focus-ring" },
    ],
  },
  {
    title: "Status",
    swatches: [
      { name: "Success", variable: "--status-success" },
      { name: "Success soft", variable: "--status-success-soft" },
      { name: "Warning", variable: "--status-warning" },
      { name: "Warning soft", variable: "--status-warning-soft" },
      { name: "Danger", variable: "--status-danger" },
      { name: "Danger soft", variable: "--status-danger-soft" },
    ],
  },
];

function PaletteGallery() {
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
      <div>
        <Text variant="heading-lg">Color Palette</Text>
        <Text variant="body-sm" tone="secondary">
          Semantic variables defined in palette.css. Toggle Light / Dark /
          System in the Storybook toolbar to inspect every token.
        </Text>
      </div>

      {SEMANTIC_GROUPS.map((group) => (
        <section
          key={group.title}
          style={{
            display: "flex",
            flexDirection: "column",
            gap: "var(--space-3)",
          }}
        >
          <Text variant="label" tone="muted">
            {group.title}
          </Text>
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(11.25rem, 1fr))",
              gap: "var(--space-3)",
            }}
          >
            {group.swatches.map((swatch) => (
              <div
                key={swatch.variable}
                style={{
                  display: "flex",
                  flexDirection: "column",
                  borderRadius: "var(--radius-md)",
                  overflow: "hidden",
                  border: "var(--border-width) solid var(--border-subtle)",
                  backgroundColor: "var(--surface-primary)",
                }}
              >
                <div
                  style={{
                    height: "3.5rem",
                    backgroundColor: `var(${swatch.variable})`,
                    borderBottom:
                      "var(--border-width) solid var(--border-subtle)",
                  }}
                />
                <div
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    gap: "var(--space-0-5)",
                    padding: "var(--space-2) var(--space-3)",
                  }}
                >
                  <Text as="span" variant="body-sm" weight="semibold">
                    {swatch.name}
                  </Text>
                  <Text as="code" variant="caption" tone="muted">
                    {swatch.variable}
                  </Text>
                </div>
              </div>
            ))}
          </div>
        </section>
      ))}
    </div>
  );
}

const meta: Meta<typeof PaletteGallery> = {
  title: "Foundations/Palette",
  component: PaletteGallery,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const SemanticTokens: Story = {};
