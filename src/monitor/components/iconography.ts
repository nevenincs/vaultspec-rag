import type { ComponentType } from "react";
import {
  ArrowCounterClockwise,
  ArrowsClockwise,
  BookOpenText,
  BookmarkSimple,
  Broadcast,
  CaretDown,
  CaretRight,
  CheckCircle,
  CircleDashed,
  Clock,
  ClockCounterClockwise,
  Code,
  Copy,
  Crosshair,
  Cube,
  DotsThreeVertical,
  Eye,
  FileText,
  Flask,
  Folders,
  FolderSimple,
  Function as FunctionIcon,
  Funnel,
  GitBranch,
  HardDrives,
  Hash,
  Info,
  LinkSimple,
  ListChecks,
  ListNumbers,
  MagnifyingGlass,
  MinusCircle,
  Package,
  Pause,
  PauseCircle,
  Play,
  PlusCircle,
  Question,
  Queue,
  Scales,
  ShieldCheck,
  SortAscending,
  SpinnerGap,
  SquaresFour,
  Stack,
  StopCircle,
  Tag,
  Trash,
  Warning,
  WarningCircle,
  type IconProps,
} from "@phosphor-icons/react";
import type { QuerySegmentKind } from "./search-syntax";

export type MonitorIcon = ComponentType<IconProps>;

/** Search source / document type icons. */
export const SOURCE_ICONS: Record<string, MonitorIcon> = {
  combined: SquaresFour,
  all: SquaresFour,
  code: Code,
  codebase: Code,
  vault: BookOpenText,
  document: FileText,
};

/** Vault record type icons. */
export const DOC_TYPE_ICONS: Record<string, MonitorIcon> = {
  adr: Scales,
  plan: ListChecks,
  research: Flask,
  reference: BookmarkSimple,
  audit: ShieldCheck,
  exec: ClockCounterClockwise,
};

/** Query inclusion, exclusion, and filter operator icons. */
export const OPERATOR_ICONS: Record<
  Exclude<QuerySegmentKind, "text">,
  MonitorIcon
> = {
  only: Crosshair,
  include: PlusCircle,
  exclude: MinusCircle,
  filter: Funnel,
  meta: Tag,
};

/** Code and document scope attribution icons (v2 structured scopes). */
export const SCOPE_ICONS = {
  module: Package,
  class: Cube,
  function: FunctionIcon,
  section: Hash,
} as const;

/** Repository & worktree icons. */
export const WORKSPACE_ICONS = {
  allRepositories: Folders,
  project: FolderSimple,
  worktree: GitBranch,
  watching: Eye,
} as const;

/** Data & collection health state icons for monitored projects and worktrees. */
export const DATA_STATE_ICONS = {
  ready: CheckCircle,
  updating: SpinnerGap,
  notAdded: CircleDashed,
  missingFiles: Warning,
  emptyCollection: Warning,
  unsupportedFormat: Warning,
} as const;

/** Status, activity, and action icons. */
export const STATUS_ICONS = {
  healthy: CheckCircle,
  warning: Warning,
  error: WarningCircle,
  info: Info,
  indexing: Stack,
  search: MagnifyingGlass,
  maxResults: ListNumbers,
  syntaxHelp: Question,
  copyPath: LinkSimple,
  copyContent: Copy,
  storage: HardDrives,
  liveUpdates: Broadcast,
  update: ArrowsClockwise,
  rebuild: ArrowCounterClockwise,
  remove: Trash,
  expand: CaretRight,
  collapse: CaretDown,
  add: PlusCircle,
} as const;

/** Queue page icons. */
export const QUEUE_ICONS = {
  nav: Queue,
  filter: Funnel,
  sort: SortAscending,
  menu: DotsThreeVertical,
  waiting: Clock,
  pause: Pause,
  paused: PauseCircle,
  resume: Play,
  cancel: StopCircle,
  cancelled: MinusCircle,
  retry: ArrowCounterClockwise,
  details: Info,
} as const;

export function resolveSourceIcon(source?: string | null): MonitorIcon {
  if (!source) return SOURCE_ICONS.combined;
  return SOURCE_ICONS[source.toLowerCase()] ?? FileText;
}

export function resolveResultIcon(params: {
  docType?: string | null;
  source?: string | null;
  language?: string | null;
}): MonitorIcon {
  const docKey = params.docType?.toLowerCase();
  if (docKey && DOC_TYPE_ICONS[docKey]) {
    return DOC_TYPE_ICONS[docKey];
  }
  const sourceKey = params.source?.toLowerCase();
  if (sourceKey && SOURCE_ICONS[sourceKey]) {
    return SOURCE_ICONS[sourceKey];
  }
  if (params.language) {
    return SOURCE_ICONS.code;
  }
  return FileText;
}
