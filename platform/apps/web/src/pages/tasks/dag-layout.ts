export interface DagLayoutNode {
  id: string
  position: { x: number; y: number }
  data: Record<string, unknown>
}

export interface DagLayoutEdge {
  source: string
  target: string
}

export type DisplayDagNode<T extends DagLayoutNode> = T & {
  type: 'unit'
  selected: boolean
  position: { x: number; y: number }
  data: T['data'] & { sequence: number; layout: 'horizontal' | 'vertical' }
}

function topologicalOrder(nodes: DagLayoutNode[], edges: DagLayoutEdge[]) {
  const sourceOrder = new Map(nodes.map((node, index) => [node.id, index]))
  const indegree = new Map(nodes.map(node => [node.id, 0]))
  const outgoing = new Map(nodes.map(node => [node.id, [] as string[]]))
  for (const edge of edges) {
    if (!indegree.has(edge.source) || !indegree.has(edge.target)) continue
    indegree.set(edge.target, (indegree.get(edge.target) ?? 0) + 1)
    outgoing.get(edge.source)?.push(edge.target)
  }

  const ready = nodes.filter(node => indegree.get(node.id) === 0).map(node => node.id)
  const ordered: string[] = []
  while (ready.length) {
    ready.sort((a, b) => (sourceOrder.get(a) ?? 0) - (sourceOrder.get(b) ?? 0))
    const id = ready.shift()!
    ordered.push(id)
    for (const target of outgoing.get(id) ?? []) {
      const remaining = (indegree.get(target) ?? 1) - 1
      indegree.set(target, remaining)
      if (remaining === 0) ready.push(target)
    }
  }
  return [...ordered, ...nodes.map(node => node.id).filter(id => !ordered.includes(id))]
}

/** Calculate display-only positions; never mutates the task definition. */
export function layoutTaskDag<T extends DagLayoutNode>(nodes: T[], edges: DagLayoutEdge[], viewportWidth: number): DisplayDagNode<T>[] {
  const narrow = viewportWidth <= 600
  const ordered = topologicalOrder(nodes, edges)
  const rank = new Map(ordered.map((id, index) => [id, index]))
  const level = new Map(nodes.map(node => [node.id, 0]))

  for (const id of ordered) {
    for (const edge of edges) {
      if (edge.source === id && level.has(edge.target)) {
        level.set(edge.target, Math.max(level.get(edge.target) ?? 0, (level.get(id) ?? 0) + 1))
      }
    }
  }

  const layers = new Map<number, string[]>()
  for (const id of ordered) {
    const depth = level.get(id) ?? 0
    layers.set(depth, [...(layers.get(depth) ?? []), id])
  }
  const row = new Map<string, number>()
  for (const ids of layers.values()) {
    ids.forEach((id, index) => row.set(id, (index - (ids.length - 1) / 2) * 124))
  }

  const narrowX = Math.max(0, (viewportWidth - 206) / 2)
  return nodes.map((node, index) => ({
    ...node,
    type: 'unit',
    selected: false,
    position: narrow
      ? { x: narrowX, y: (rank.get(node.id) ?? index) * 96 }
      : { x: (level.get(node.id) ?? 0) * 208, y: row.get(node.id) ?? 0 },
    data: { ...node.data, sequence: (rank.get(node.id) ?? index) + 1, layout: narrow ? 'vertical' : 'horizontal' },
  }))
}
