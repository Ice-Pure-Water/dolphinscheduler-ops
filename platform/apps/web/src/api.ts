import type { ProjectOverview, TaskDefinition } from './types'

export async function fetchProject(): Promise<ProjectOverview> {
  const response = await fetch('/api/v1/projects/jp-official-data')
  if (!response.ok) throw new Error(`API returned ${response.status}`)
  return response.json() as Promise<ProjectOverview>
}

export async function fetchTask(): Promise<TaskDefinition> {
  const response = await fetch('/api/v1/tasks/jp-weekly-ingestion')
  if (!response.ok) throw new Error(`API returned ${response.status}`)
  return response.json() as Promise<TaskDefinition>
}
