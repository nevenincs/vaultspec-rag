import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import "@fontsource-variable/open-sans";
import "./styles/palette.css";
import "./styles/tokens.css";
import "./styles/base.css";
import "./styles/button.css";
import "./styles/input.css";
import "./styles/code.css";
import "./styles/modal.css";
import "./styles/toast.css";
import "./styles/select.css";
import "./styles/repository-menu.css";
import "./styles/text.css";
import "./styles/shell.css";
import "./styles/status-bar.css";
import "./styles/search.css";
import "./styles/status.css";
import "./styles/queue.css";
import { App } from "./App";

const root = document.getElementById("root");
if (!root) throw new Error("The monitor entry point is missing.");
createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
