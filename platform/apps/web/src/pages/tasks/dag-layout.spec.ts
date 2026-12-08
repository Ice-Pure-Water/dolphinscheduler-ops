import { describe, expect, it } from 'vitest'
import { layoutTaskDag } from './dag-layout'

const nodes = [
  { id: 'join', type: 'default', position: { x: 900, y: 0 }, data: { label: 'Join' } },
  { id: 'source-b', type: 'default', position: { x: 240, y: 120 }, data: { label: 'Source B' } },
  { id: 'source-a', type: 'default', position: { x: 0, y: 0 }, data: { label: 'Source A' } },
  { id: 'sink', type: 'default', position: { x: 1200, y: 0 }, data: { label: 'Sink' } },
]
const edges = [
  { source: 'source-a', target: 'join' },
  { source: 'source-b', target: 'join' },
  { source: 'join', target: 'sink' },
]

describe('layoutTaskDag', () => {
  it('lays out desktop branches in dependency layers without changing the task definition', () => {
    const originalNodes = structuredClone(nodes)
    const originalEdges = structuredClone(edges)
    const result = layoutTaskDag(nodes, edges, 1440)

    expect(result.find(node => node.id === 'source-a')?.position.x).toBe(0)
    expect(result.find(node => node.id === 'source-b')?.position.x).toBe(0)
    expect(result.find(node => node.id === 'join')?.position.x).toBe(208)
    expect(result.find(node => node.id === 'sink')?.position.x).toBe(416)
    expect(result.find(node => node.id === 'source-a')?.position.y).not.toBe(result.find(node => node.id === 'source-b')?.position.y)
    expect(nodes).toEqual(originalNodes)
    expect(edges).toEqual(originalEdges)
  })

  it('orders the narrow layout from dependencies rather than the node array', () => {
    const result = layoutTaskDag(nodes, edges, 375)

    expect(result.map(node => node.id).sort()).toEqual(nodes.map(node => node.id).sort())
    expect(result.find(node => node.id === 'source-a')?.data.sequence).toBeLessThan(result.find(node => node.id === 'join')?.data.sequence as number)
    expect(result.find(node => node.id === 'source-b')?.data.sequence).toBeLessThan(result.find(node => node.id === 'join')?.data.sequence as number)
    expect(result.find(node => node.id === 'join')?.data.sequence).toBeLessThan(result.find(node => node.id === 'sink')?.data.sequence as number)
    expect(result.every(node => node.data.layout === 'vertical')).toBe(true)
  })
})
