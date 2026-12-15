import { useState } from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { ALL_REPOSITORIES_VALUE } from "./RepositoryFilterMenu";
import { SAMPLE_REPOSITORIES } from "./RepositoryFilterMenu.stories";
import { SearchPrompt } from "./SearchPrompt";

function InteractiveSearchPrompt({
  initialQuery = "",
}: {
  initialQuery?: string;
}) {
  const [query, setQuery] = useState(initialQuery);
  const [repository, setRepository] = useState(ALL_REPOSITORIES_VALUE);
  const [documentType, setDocumentType] = useState("combined");
  const [maxResults, setMaxResults] = useState(10);

  return (
    <div className="search-page" style={{ padding: "var(--space-6)" }}>
      <SearchPrompt
        query={query}
        onQueryChange={setQuery}
        repository={repository}
        repositories={SAMPLE_REPOSITORIES}
        onRepositoryChange={setRepository}
        documentType={documentType}
        onDocumentTypeChange={setDocumentType}
        maxResults={maxResults}
        onMaxResultsChange={setMaxResults}
      />
    </div>
  );
}

const meta: Meta<typeof InteractiveSearchPrompt> = {
  title: "Search/SearchPrompt",
  component: InteractiveSearchPrompt,
  parameters: {
    layout: "fullscreen",
  },
};

export default meta;
type Story = StoryObj<typeof meta>;

export const Empty: Story = {
  args: {
    initialQuery: "",
  },
};

export const WithSyntaxHighlighting: Story = {
  args: {
    initialQuery:
      "gpu lock scope around forward pass exclude:tests,docs include:locale only:prod type:adr lang:python meta.owner=ops",
  },
};

export const Mobile: Story = {
  args: {
    initialQuery: "retry backoff exclude:tests only:prod",
  },
  globals: {
    viewport: { value: "mobile1", isRotated: false },
  },
};
