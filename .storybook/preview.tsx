import type { Preview } from "@storybook/react-vite";
import "@fontsource-variable/open-sans";
import "../src/monitor/styles/palette.css";
import "../src/monitor/styles/tokens.css";
import "../src/monitor/styles/base.css";
import "../src/monitor/styles/button.css";
import "../src/monitor/styles/input.css";
import "../src/monitor/styles/code.css";
import "../src/monitor/styles/modal.css";
import "../src/monitor/styles/toast.css";
import "../src/monitor/styles/select.css";
import "../src/monitor/styles/repository-menu.css";
import "../src/monitor/styles/text.css";
import "../src/monitor/styles/shell.css";
import "../src/monitor/styles/status-bar.css";
import "../src/monitor/styles/search.css";
import "../src/monitor/styles/status.css";
import "../src/monitor/styles/queue.css";
import { ToastHost } from "../src/monitor/components/ToastHost";
import { ThemeProvider, type ThemePreference } from "../src/monitor/theme";

const preview: Preview = {
  globalTypes: {
    theme: {
      description: "Color theme",
      toolbar: {
        title: "Theme",
        icon: "mirror",
        items: [
          { value: "system", title: "System" },
          { value: "light", title: "Light" },
          { value: "dark", title: "Dark" },
        ],
        dynamicTitle: true,
      },
    },
  },
  initialGlobals: {
    theme: "system",
  },
  parameters: {
    layout: "fullscreen",
  },
  decorators: [
    (Story, context) => {
      const theme = (context.globals.theme ?? "system") as ThemePreference;
      return (
        <ThemeProvider forcedPreference={theme}>
          <Story />
          <ToastHost />
        </ThemeProvider>
      );
    },
  ],
};

export default preview;
