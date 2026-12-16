import type { Node, Edge } from '@xyflow/react'

// Execution types (defined early for use in data types)
export type StepExecutionState = 'idle' | 'running' | 'completed' | 'failed' | 'skipped'

export type FreshnessStatus = 'fresh' | 'stale' | 'missing' | 'no_outputs' | 'unknown'

// Data types for typed data nodes
export type DataType =
  | 'image'
  | 'video'
  | 'csv'
  | 'json'
  | 'txt'
  | 'image_directory'
  | 'data_folder'

export interface LoopConfig {
  over: string // e.g. "$raw_images" — data var to iterate over
  into: string // e.g. "$processed_images" — data var to collect outputs into
  parallel?: boolean
  filter?: string // Glob pattern, e.g. "*.jpg"
}

export interface StepData {
  name: string
  task: string
  inputs: Record<string, string>
  outputs: Record<string, string>
  args: Record<string, unknown>
  optional: boolean
  disabled?: boolean
  loop?: LoopConfig
  group?: string
  executionState?: StepExecutionState
  freshnessStatus?: FreshnessStatus
  // Type information from task schema (populated on load)
  inputTypes?: Record<string, DataType>
  outputTypes?: Record<string, DataType>
  // Index signature for React Flow compatibility
  [key: string]: unknown
}

export interface GroupNodeData {
  groupName: string
  memberIds: string[]
  color: string
  isZoomedOut?: boolean
  isSelected?: boolean
  anyGroupSelected?: boolean
  onGroupClick?: () => void
  onGroupDoubleClick?: () => void
  // Index signature for React Flow compatibility
  [key: string]: unknown
}

export interface ParameterData {
  name: string
  value: unknown // string | number | boolean
  isAutoParamRef?: boolean // Marker on auto-generated parameter reference nodes
  // Index signature for React Flow compatibility
  [key: string]: unknown
}

// Data node - typed file/directory data
export interface DataNodeData {
  key: string // Programmatic identifier for $references (e.g., "gaze_csv")
  name: string // Display name (e.g., "Gaze Positions")
  type: DataType // The semantic data type
  path: string // File/directory path
  description?: string // Optional description
  pattern?: string // Optional file pattern for directories
  nested_in?: string // Parent data node this file/dir lives inside (e.g. "$processed")
  exists?: boolean // Runtime: does path exist?
  pulseError?: boolean // Animation flag for error state
  // Index signature for React Flow compatibility
  [key: string]: unknown
}

export interface ConditionData {
  name: string
  predicate?: string // built-in predicate id (exists, is_file, ...)
  script?: string // custom condition script path
  inputs: Record<string, string>
  args: Record<string, unknown>
  negate?: boolean
  optional?: boolean
  disabled?: boolean
  group?: string
  /** Runtime: evaluated boolean result (unknown until run). */
  result?: boolean
  /** Runtime: evaluation state for UI. */
  executionState?: StepExecutionState
  // Index signature for React Flow compatibility
  [key: string]: unknown
}

export interface SwitchData {
  name: string
  condition: string // bool ref: "$<condition>" or "$<param>"
  data?: string // payload ref: "$<data>"
  optional?: boolean
  disabled?: boolean
  group?: string
  /** Runtime: taken branch (unknown until run). */
  taken?: 'then' | 'else'
  executionState?: StepExecutionState
  // Index signature for React Flow compatibility
  [key: string]: unknown
}

export type StepNode = Node<StepData, 'step'>
export type ParameterNode = Node<ParameterData, 'parameter'>
export type DataNode = Node<DataNodeData, 'data'>
export type GroupNode = Node<GroupNodeData, 'group'>
export type ConditionNode = Node<ConditionData, 'condition'>
export type SwitchNode = Node<SwitchData, 'switch'>
export type PipelineNode =
  | StepNode
  | ParameterNode
  | DataNode
  | GroupNode
  | ConditionNode
  | SwitchNode

export interface EditorOptions {
  autoSave: boolean
}

export interface ExecutionOptions {
  parallel: boolean
  maxWorkers: number | null
}

// Data section entry in YAML (for serialization)
export interface DataEntry {
  type: DataType
  path: string
  name?: string // Display name (optional, falls back to key)
  description?: string
  pattern?: string
  nested_in?: string // Parent data node this file/dir lives inside (e.g. "$processed")
}

// A file inside a directory data node, used by the directory file picker.
export interface DataFileEntry {
  name: string
  path: string // path relative to the directory root
  size: number
}

/** Target of the in-graph preview window. */
export interface PreviewTarget {
  /** Data node key this target belongs to. Empty for ad-hoc file previews. */
  rootKey: string
  name: string
  /** Full display path (raw node path, extended by drill-down). */
  path: string
  type: DataType
  /** Path relative to the rootKey node's directory. Empty = the node itself. */
  relPath?: string
  /** Parent data node key when the file lives inside a directory node. */
  nestedIn?: string
  /** Force the source-code view even for otherwise renderable formats (Show Code). */
  sourceOnly?: boolean
}

export interface ConditionConfig {
  script: string
  inputs?: Record<string, string>
  args?: Record<string, unknown>
}

export interface FeedbackEdgeData {
  feedback: true
  groupName: string
  multiPass: {
    schedule?: Record<string, unknown>[]
    expressions?: Record<string, string>
    count?: number
    condition?: ConditionConfig
    feedback: Record<string, string>
  }
}

export interface PipelineGraph {
  variables: Record<string, string>
  parameters: Record<string, unknown>
  data: Record<string, DataEntry> // NEW: Data nodes section
  nodes: PipelineNode[]
  edges: Edge[]
  editor?: EditorOptions
  execution?: ExecutionOptions
  hasLayout?: boolean // True if positions were loaded from YAML
  multiPassGroups?: Record<string, unknown>
}

export interface EditorState {
  configPath: string | null
  tasksDir: string
  workspaceDir: string | null
  isWorkspaceMode: boolean
}

export interface PipelineInfo {
  name: string // Display name (parent directory name)
  path: string // Absolute path to pipeline.yml
  relative_path: string // Path relative to workspace directory
}

export interface ArgSchema {
  type: string
  default?: unknown
  description: string
  required?: boolean
  choices?: string[]
}

// Input/output schema with optional type for validation
export interface InputOutputSchema {
  description: string
  type?: DataType // Optional type for connection validation
}

export interface TaskInfo {
  name: string
  path: string
  description: string
  inputs: Record<string, InputOutputSchema>
  outputs: Record<string, InputOutputSchema>
  args: Record<string, ArgSchema>
}

// Execution types
export type RunMode = 'step' | 'from_step' | 'to_step' | 'to_data' | 'all' | 'parallel' | 'group'

export type ExecutionStatus = 'idle' | 'running' | 'cancelled' | 'completed' | 'failed'

/**
 * Runtime state of the logic board, evaluated against the current filesystem.
 * Used to fade non-taken branches and disable their run controls.
 */
export interface LogicStatus {
  conditions: Record<string, boolean>
  branches: Record<string, 'then' | 'else'>
  errors: Record<string, string>
}

export interface RunRequest {
  mode: RunMode
  step_name?: string
  step_names?: string[] // For parallel mode
  data_name?: string
  group_name?: string // For group mode
}

// Per-step terminal output for parallel execution
export interface StepTerminalState {
  output: string
  status: StepExecutionState
}

// Validation types
export type ValidationLevel = 'warning' | 'error' | 'info'

export interface ValidationWarning {
  level: ValidationLevel
  message: string
  step?: string
  input_output?: string
}

export interface ValidationResult {
  warnings: ValidationWarning[]
}

// Clean types
export interface CleanPreviewPath {
  name: string
  path: string
  exists: boolean
  is_dir?: boolean
  entry_count?: number
  sample?: string[]
  inside_pipeline?: boolean
}

export interface CleanPreview {
  paths: CleanPreviewPath[]
  skipped_source?: CleanPreviewPath[]
  output_root?: CleanPreviewPath | null
}

export interface CleanResultItem {
  path: string
  success: boolean
  action: 'trashed' | 'deleted' | 'skipped'
  error: string | null
}

export interface CleanResult {
  results: CleanResultItem[]
  cleaned_count: number
  failed_count: number
}

// Re-export types from hooks for convenience
export type { FreshnessInfo } from '../hooks/useFreshness'
export type { BlockReason, RunEligibility } from '../hooks/useRunEligibility'
