export interface UnitNode {
  id: string
  type: string
  position: { x: number; y: number }
  data: {
    label: string
    unitId: string
    version: string
    detail: string
    inputs: string[]
    outputs: string[]
    executor: string
  }
}

export interface TaskDefinition {
  id: string
  name: string
  projectId: string
  status: string
  revision: string
  isDemo: boolean
  description: string
  nodes: UnitNode[]
  edges: Array<{ id: string; source: string; target: string; label?: string }>
}

export interface ProjectOverview {
  id: string
  name: string
  isDemo: boolean
  taskCount: number
  modules: string[]
  recentRuns: Array<{ id: string; taskName: string; status: string; summary: string; happenedAt: string }>
}
