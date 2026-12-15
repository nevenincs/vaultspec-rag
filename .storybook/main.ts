import type { StorybookConfig } from "@storybook/react-vite";

const config: StorybookConfig = {
  stories: ["../src/monitor/**/*.stories.@(ts|tsx)"],
  framework: "@storybook/react-vite",
  core: {
    disableTelemetry: true,
  },
  viteFinal(viteConfig) {
    viteConfig.plugins = (viteConfig.plugins ?? []).filter((plugin) => {
      if (
        plugin &&
        typeof plugin === "object" &&
        "name" in plugin &&
        plugin.name === "local-rag-monitor"
      ) {
        return false;
      }
      return true;
    });
    viteConfig.server = {
      ...viteConfig.server,
      allowedHosts: true,
    };
    return viteConfig;
  },
};

export default config;
